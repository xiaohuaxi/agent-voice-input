"""Offline unit tests for v0.9-3 desktop GUI scene awareness & non-Git workspace support."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from agent_voice_input.app_scope import (  # noqa: E402
    IdeTitleInfo,
    classify_window_category,
    is_antigravity_ide_window,
    is_claude_desktop_window,
    is_codex_desktop_window,
    is_terminal_window,
    parse_ide_window_title,
)
from agent_voice_input.asr_base import (  # noqa: E402
    BaseAsrProvider,
    _coerce_context,
    _normalize_single_hop_text,
)
from agent_voice_input.asr_providers import (  # noqa: E402
    ChatAudioAsrProvider,
    GeminiAudioProvider,
)
from agent_voice_input.http_transport import HttpRequest, HttpResponse  # noqa: E402
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.audio_proc import pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.config import Config, resolve_credentials  # noqa: E402
from agent_voice_input.daemon import (  # noqa: E402
    VoiceInputDaemon,
    _window_from_mapping,
    build_pipeline_summary,
    run_pipeline_once,
)
from agent_voice_input.platform_macos import SHIM_SCHEMA_VERSION, MacOSPlatform, _APPLE_SEP, read_mac_shim_source  # noqa: E402
from agent_voice_input.platform_wsl import ForegroundWindow, PasteOutcome, WslPlatform  # noqa: E402
from agent_voice_input.prompts import (  # noqa: E402
    REFINER_GENERAL_SYSTEM_PROMPT,
    SINGLE_HOP_GENERAL_SYSTEM_PROMPT,
)
from agent_voice_input.refiner import GeminiRefiner, OpenAICompatibleRefiner  # noqa: E402
from agent_voice_input.refiner_core import _clean_out, build_refiner_request_blocks  # noqa: E402
from agent_voice_input.refiner_responses import OpenAIResponsesRefiner  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.workspace_ctx import (  # noqa: E402
    BUILTIN_AGENT_HOTWORDS,
    SessionMatch,
    is_wsl_slow_mount_path,
    read_git_status_summary,
    read_repo_core_files,
    read_workspace_shallow_files,
    resolve_ide_workspace_cwd,
)
from agent_voice_input.workspace_agy import (  # noqa: E402
    discover_antigravity_ide_prior_sessions,
    resolve_antigravity_ide_session,
    resolve_antigravity_ide_session_by_title,
)
from agent_voice_input.workspace_claude import (  # noqa: E402
    _extract_cowork_folders,
    _parse_claude_desktop_page_url,
    _parse_claude_desktop_window_title,
    resolve_claude_desktop_session_by_title,
)
from agent_voice_input.workspace_codex import resolve_codex_desktop_session_by_title  # noqa: E402
from agent_voice_input._remote_probe import _normalize_cwd, encode_claude_project_dir  # noqa: E402


def _norm_real(path: str | Path) -> str:
    """Return canonicalized realpath matching ``_normalize_cwd`` (identical to ``os.path.realpath`` on POSIX)."""
    return _normalize_cwd(os.path.realpath(str(path)))


def _claude_app_support_dir(home: Path) -> Path:
    """Return platform-appropriate Claude Desktop base directory under isolated ``home``."""
    return (home / "AppData" / "Roaming") if os.name == "nt" else (home / "Library" / "Application Support")


def _try_symlink(target: str | Path, link: Path) -> bool:
    """Create OS symlink; return False only on unprivileged Windows WinError 1314."""
    try:
        os.symlink(target, link)
        return True
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            return False
        raise


def _voiced_wav(duration_ms: int = 450, amp: int = 6000) -> bytes:
    n_samples = int(16000 * duration_ms / 1000)
    pcm = bytearray()
    for i in range(n_samples):
        val = amp if (i // 32) % 2 == 0 else -amp
        pcm.extend(int(val).to_bytes(2, "little", signed=True))
    return pack_pcm16_mono_wav(bytes(pcm), sample_rate=16000)


def _json_resp(payload: object) -> HttpResponse:
    return HttpResponse(200, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8"))


class _DummyAsr(BaseAsrProvider):
    provider_name = "dashscope"

    def __init__(self, text: str = "测试口述草稿", *, env: dict[str, str] | None = None) -> None:
        self.text = text
        self.env = env
        self.seen_contexts: list[AsrContext] = []

    def transcribe(
        self, wav_bytes: bytes, context: AsrContext | None = None, *, is_cancelled: object = None
    ,
        **_kw: object,) -> AsrResult:
        del wav_bytes, is_cancelled
        self.seen_contexts.append(_coerce_context(context, env=self.env))
        return AsrResult(text=self.text, provider="dashscope", model="qwen3-asr-flash", latency_ms=10)


class _DummyPlatform:
    def __init__(self, fg: ForegroundWindow | None = None) -> None:
        self.fg = fg or ForegroundWindow(100, "Cursor", "a.py — repo — Cursor")

    def is_allowed_terminal(self, win: ForegroundWindow) -> bool:
        return win.process.lower() in ("windowsterminal.exe", "ghostty")

    def get_foreground_window(self) -> ForegroundWindow:
        return self.fg

    def start_recording(self, runtime_dir: Path, **kw: object) -> None:
        del runtime_dir, kw

    def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
        return _voiced_wav(), "pulse"

    def cancel_recording(self) -> None:
        pass

    def beep(self, kind: str) -> None:
        del kind

    def hud(self, state: str, **kw: object) -> None:
        del state, kw

    def deliver_text(self, text: str, seq_id: int, target_hwnd: int = 0, **kw: object) -> PasteOutcome:
        del text, seq_id, target_hwnd, kw
        return PasteOutcome(True, True, "ok", self.fg.process)

    def close(self, *, deadline: float | None = None) -> None:
        pass


def _write_agy_brain_session(
    brain_root: Path,
    cid: str,
    records: list[dict[str, object]],
    *,
    mtime: float,
    workspace_uris: list[str] | None = None,
) -> Path:
    cid_dir = brain_root / cid
    logs_dir = cid_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    tp = logs_dir / "transcript_full.jsonl"
    tp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
    os.utime(tp, (mtime, mtime))
    if workspace_uris is not None:
        sub_dir = cid_dir / ".system_generated" / "subagents"
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "sub1.json").write_text(json.dumps({"workspaceUris": workspace_uris}), encoding="utf-8")
    return tp


class DesktopGuiContextV093Tests(unittest.TestCase):
    def test_parse_ide_window_title_matrix(self) -> None:
        valid_cases = [
            (ForegroundWindow(1, "Cursor", "● a.py — agent-voice-input — Cursor"), IdeTitleInfo(root_name="agent-voice-input")),
            (ForegroundWindow(2, "Code - Insiders.exe", "a.py - agent-voice-input - Visual Studio Code - Insiders [Administrator]"), IdeTitleInfo(root_name="agent-voice-input")),
            (ForegroundWindow(3, "Windsurf", "foo - copy.py — my-repo — Windsurf"), IdeTitleInfo(root_name="my-repo")),
            (ForegroundWindow(4, "Antigravity", "x.py — repo [WSL: Ubuntu] — Antigravity"), IdeTitleInfo(root_name="repo", remote_kind="wsl")),
            (ForegroundWindow(5, "Code.exe", "x.py — repo [SSH: prod] — Visual Studio Code"), IdeTitleInfo(root_name="repo", remote_kind="remote")),
            (ForegroundWindow(6, "Code", "x.py — repo [Dev Container: Python 3] — Visual Studio Code"), IdeTitleInfo(root_name="repo", remote_kind="container")),
            (ForegroundWindow(7, "Cursor", "bot.py — next.js — Cursor"), IdeTitleInfo(root_name="next.js")),
            (ForegroundWindow(8, "Cursor", "Q4产品规划 — Cursor"), IdeTitleInfo(root_name="Q4产品规划")),
            (ForegroundWindow(17, "Antigravity", "main.py — New Chat — Antigravity", bundle_id="com.google.antigravity"), IdeTitleInfo(root_name="New Chat")),
            (ForegroundWindow(18, "Code", "app.py — New Conversation — Visual Studio Code"), IdeTitleInfo(root_name="New Conversation")),
            (ForegroundWindow(20, "Zed", "my-proj — src/main.rs", bundle_id="dev.zed.zed"), IdeTitleInfo(root_name="my-proj")),
            (ForegroundWindow(30, "pycharm64.exe", "proj – [~/repos/proj] – app.py"), IdeTitleInfo(root_name="proj", explicit_path="~/repos/proj")),
            (ForegroundWindow(31, "IntelliJ IDEA", "proj [~/repos/proj] – Main.kt", bundle_id="com.jetbrains.intellij"), IdeTitleInfo(root_name="proj", explicit_path="~/repos/proj")),
            (ForegroundWindow(32, "goland64.exe", "svc – handler.go – GoLand"), IdeTitleInfo(root_name="svc")),
            (ForegroundWindow(40, "Xcode", "VoiceApp — View.swift", bundle_id="com.apple.dt.xcode"), IdeTitleInfo(root_name="VoiceApp")),
            (ForegroundWindow(42, "sublime_text.exe", "~/repos/proj/src/a.py (proj) - Sublime Text (UNREGISTERED)"), IdeTitleInfo(root_name="proj", explicit_path="~/repos/proj/src/a.py")),
        ]
        for win, expected in valid_cases:
            self.assertEqual(parse_ide_window_title(win), expected, msg=f"mismatch for {win}")

        for bad_win in (
            ForegroundWindow(10, "Code.exe", "main.py - Visual Studio Code"),
            ForegroundWindow(11, "Code.exe", "Welcome - Visual Studio Code"),
            ForegroundWindow(12, "Cursor.exe", "Settings — Cursor"),
            ForegroundWindow(13, "Code.exe", "Untitled-1 - Visual Studio Code"),
            ForegroundWindow(14, "Code.exe", "my-proj (Workspace) - Visual Studio Code"),
            ForegroundWindow(15, "Antigravity", "Antigravity", bundle_id="com.google.antigravity"),
            ForegroundWindow(16, "Antigravity", "Agent Manager — Antigravity"),
            ForegroundWindow(21, "Zed", "empty project", bundle_id="dev.zed.zed"),
            ForegroundWindow(22, "Zed", "main.rs", bundle_id="dev.zed.zed"),
            ForegroundWindow(33, "pycharm64.exe", "Welcome to PyCharm"),
            ForegroundWindow(41, "Xcode", "Welcome to Xcode", bundle_id="com.apple.dt.xcode"),
            ForegroundWindow(43, "sublime_text.exe", "notes.txt - Sublime Text"),
        ):
            self.assertIsNone(parse_ide_window_title(bad_win), msg=f"should reject {bad_win}")

        self.assertTrue(is_antigravity_ide_window(ForegroundWindow(50, "Antigravity", "x", bundle_id="com.google.antigravity")))
        self.assertFalse(is_antigravity_ide_window(ForegroundWindow(51, "Cursor", "x")))

    def test_macos_ax_document_shim_and_osascript_compat(self) -> None:
        self.assertEqual(SHIM_SCHEMA_VERSION, 6)
        shim_src = read_mac_shim_source()
        self.assertIn("kAXDocumentAttribute", shim_src)
        self.assertNotIn("import Carbon", shim_src)
        self.assertNotIn("requestAccess", shim_src)

        plat = MacOSPlatform(Config(), env={"PATH": ""}, shim_cmd_factory=lambda: None)
        try:
            for osa_out in (
                _APPLE_SEP.join(["Cursor", "com.todesktop.230313mzl4w4u92", "501", "a.py — repo — Cursor"]),
                _APPLE_SEP.join(["Cursor", "com.todesktop.230313mzl4w4u92", "501", "a.py — repo — Cursor", "missing value"]),
                _APPLE_SEP.join(["Cursor", "com.todesktop.230313mzl4w4u92", "501", "a.py — repo — Cursor", "vscode-remote://ssh-remote+prod/app/a.py"]),
            ):
                cp = subprocess.CompletedProcess(["osascript"], 0, stdout=osa_out + "\n", stderr="")
                with mock.patch.object(plat, "_run_osascript", return_value=cp):
                    self.assertEqual(plat.get_foreground_window().document, "")

            valid_doc = "file:///Users/demo/repos/my-repo/src/main.py"
            osa_5 = _APPLE_SEP.join(["Cursor", "com.todesktop.230313mzl4w4u92", "501", "main.py — my-repo — Cursor", valid_doc])
            cp_ok = subprocess.CompletedProcess(["osascript"], 0, stdout=osa_5 + "\n", stderr="")
            with mock.patch.object(plat, "_run_osascript", return_value=cp_ok):
                self.assertEqual(plat.get_foreground_window().document, valid_doc)
        finally:
            plat.close()

        mapped = _window_from_mapping(
            {"hwnd": 12, "process": "Xcode", "title": "App — Foo.swift", "document": "file:///Users/demo/App/Foo.swift"}
        )
        self.assertEqual(mapped.document, "file:///Users/demo/App/Foo.swift")

    def test_resolve_ide_workspace_cwd_git_nongit_and_disambiguation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repos, work, docs, desktop = home / "repos", home / "work", home / "Documents", home / "Desktop"
            for d in (repos, work, docs, desktop):
                d.mkdir(parents=True)

            # 1. Non-Git ordinary folders in ~/Documents or ~/Desktop accepted when unique
            q4_dir = docs / "Q4产品规划"
            q4_dir.mkdir()
            (q4_dir / "路线图.md").write_text("# Q4\n", encoding="utf-8")
            self.assertEqual(
                resolve_ide_workspace_cwd(ForegroundWindow(1, "Cursor", "路线图.md — Q4产品规划 — Cursor"), home=home, wsl=False),
                _norm_real(q4_dir),
            )
            desk_notes = desktop / "reading-notes"
            desk_notes.mkdir()
            self.assertEqual(
                resolve_ide_workspace_cwd(ForegroundWindow(2, "Code", "ch1.md — reading-notes — Visual Studio Code"), home=home, wsl=False),
                _norm_real(desk_notes),
            )

            # 2a. Two non-Git directories with same name -> ""
            (docs / "dup-folder").mkdir()
            (desktop / "dup-folder").mkdir()
            self.assertEqual(
                resolve_ide_workspace_cwd(ForegroundWindow(3, "Cursor", "a.md — dup-folder — Cursor"), home=home, wsl=False),
                "",
            )

            # 2b. One Git repo + one plain folder -> prefers the sole Git repo; symlink deduplicates by inode
            git_app, plain_app, code_dir = repos / "app", work / "app", home / "code"
            (git_app / ".git").mkdir(parents=True)
            plain_app.mkdir()
            code_dir.mkdir()
            _try_symlink(git_app, code_dir / "app")
            for hwnd in (4, 5):
                self.assertEqual(
                    resolve_ide_workspace_cwd(ForegroundWindow(hwnd, "Cursor", "main.py — app — Cursor"), home=home, wsl=False),
                    _norm_real(git_app),
                )

            # 2c. Two distinct Git repos with same name (either on disk or via known_cwds) -> strictly returns ""
            old_known_app = Path(td) / "external_old" / "app"
            (old_known_app / ".git").mkdir(parents=True)
            self.assertEqual(
                resolve_ide_workspace_cwd(
                    ForegroundWindow(6, "Cursor", "main.py — app — Cursor"),
                    home=home,
                    known_cwds=[str(old_known_app)],
                    wsl=False,
                ),
                "",
            )
            (plain_app / ".git").write_text("gitdir: /tmp/fake-wt\n", encoding="utf-8")
            self.assertEqual(
                resolve_ide_workspace_cwd(ForegroundWindow(6, "Cursor", "main.py — app — Cursor"), home=home, wsl=False),
                "",
            )

            # 3. macOS AXDocument: monorepo subpackage match, single-file .git walk, & external file fallback
            mono_root = repos / "monorepo"
            (mono_root / ".git").mkdir(parents=True)
            sub_pkg = mono_root / "packages" / "web-ui"
            (sub_pkg / "src").mkdir(parents=True)
            f_sub = sub_pkg / "src" / "App.tsx"
            f_sub.write_text("export default 1;\n", encoding="utf-8")
            zshrc = home / ".zshrc"
            zshrc.write_text("# zsh\n", encoding="utf-8")

            self.assertEqual(
                resolve_ide_workspace_cwd(
                    ForegroundWindow(7, "Cursor", "App.tsx — web-ui — Cursor", document=f_sub.as_uri()), home=home, wsl=False
                ),
                _norm_real(sub_pkg),
            )
            self.assertEqual(
                resolve_ide_workspace_cwd(
                    ForegroundWindow(8, "Code", "App.tsx - Visual Studio Code", document=f_sub.as_uri()), home=home, wsl=False
                ),
                _norm_real(mono_root),
            )
            self.assertEqual(
                resolve_ide_workspace_cwd(
                    ForegroundWindow(9, "Cursor", ".zshrc — monorepo — Cursor", document=zshrc.as_uri()), home=home, wsl=False
                ),
                _norm_real(mono_root),
            )
            self.assertEqual(
                resolve_ide_workspace_cwd(
                    ForegroundWindow(10, "Code", "a.py — monorepo [SSH: prod] — Visual Studio Code"), home=home, wsl=False
                ),
                "",
            )

    def test_nongit_shallow_files_and_privacy_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            docs_proj = home / "Documents" / "季度产品方案"
            for sub in ("specs", ".hidden", "node_modules/pkg", ".venv/lib"):
                (docs_proj / sub).mkdir(parents=True)
            (docs_proj / "Q4架构设计.md").write_text("# arch\n", encoding="utf-8")
            (docs_proj / "budget_forecast.xlsx").write_bytes(b"xlsx")
            (docs_proj / "~$budget_forecast.xlsx").write_bytes(b"lock")
            (docs_proj / "specs" / "api_schema.yaml").write_text("openapi: 3.1.0\n", encoding="utf-8")
            (docs_proj / ".hidden" / "secret_note.md").write_text("no\n", encoding="utf-8")
            (docs_proj / "node_modules" / "pkg" / "noise_dep.js").write_text("1\n", encoding="utf-8")
            (docs_proj / ".venv" / "lib" / "venv_mod.py").write_text("1\n", encoding="utf-8")
            (home / "私人身份证扫描.pdf").write_bytes(b"pdf")
            (home / "personal_tax_2026.xlsx").write_bytes(b"xlsx")

            shallow = read_workspace_shallow_files(str(docs_proj), home=home, wsl=False)
            for wanted in ("Q4架构设计.md", "budget_forecast.xlsx", "api_schema.yaml"):
                self.assertIn(wanted, shallow)
            for unwanted in ("~$budget_forecast.xlsx", "secret_note.md", "noise_dep.js", "venv_mod.py"):
                self.assertNotIn(unwanted, shallow)

            # Privacy guardrails: ~, /, /tmp, /Users, /home/<user> (including APFS case variants) -> [] & ZERO os.scandir!
            with mock.patch("agent_voice_input.workspace_ctx.os.scandir") as mock_scandir:
                for forbidden in (
                    str(home), "/", "/tmp", "/PRIVATE/TMP", "/Users", "/users", "/home/alice", "/Users/alice", "/users/demo"
                ):
                    self.assertEqual(read_workspace_shallow_files(forbidden, home=home, wsl=False), [])
                self.assertEqual(mock_scandir.call_count, 0)

            env = {"HOME": str(home), "OPENROUTER_API_KEY": "sk-or-test"}
            cfg = Config()
            cfg.refiner.provider = "openrouter"
            rt = tmp / "rt"
            rt.mkdir(mode=0o700)
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, env=env, proc_root=tmp / "noproc")
            seen_bodies: list[dict[str, object]] = []

            def _fake_transport(req: HttpRequest) -> HttpResponse:
                seen_bodies.append(json.loads(req.body.decode("utf-8")))
                return _json_resp({"choices": [{"message": {"content": "请查看 Q4架构设计.md 与 api_schema.yaml。"}}]})

            refiner = OpenAICompatibleRefiner(
                cfg, resolve_credentials(cfg, env), provider_name="openrouter", env=env, transport=_fake_transport
            )
            asr = _DummyAsr("请查看 Q4 架构设计点 md 与 api schema 点 yaml", env=env)
            ide_win = ForegroundWindow(210, "Cursor", "Q4架构设计.md — 季度产品方案 — Cursor")

            res1 = run_pipeline_once(
                _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                platform=_DummyPlatform(ide_win), origin_window=ide_win, audio_source="winmm", dry_run=True, env=env,
            )
            self.assertTrue(res1.ok)
            for stem in ("Q4架构设计", "budget_forecast", "api_schema"):
                self.assertIn(stem, asr.seen_contexts[-1].hotwords)
            user_msg = str(seen_bodies[-1]["messages"][1]["content"])  # type: ignore[index]
            self.assertIn("workspace_files (local folder; spelling reference only):", user_msg)
            self.assertIn("Q4架构设计.md", user_msg)
            self.assertNotIn("私人身份证扫描", user_msg)

            with mock.patch("agent_voice_input.workspace_ctx.os.scandir") as mock_scan2:
                res2 = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(ide_win), origin_window=ide_win, audio_source="winmm", dry_run=True, env=env,
                )
                self.assertTrue(res2.ok)
                self.assertEqual(mock_scan2.call_count, 0)

            cli_rollout = tmp / "rollout-cli.jsonl"
            cli_rollout.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "cli-doc-1", "source": "cli", "cwd": str(docs_proj)}}) + "\n",
                encoding="utf-8",
            )
            snap_doc = tracker.sync_session(
                SessionMatch(cli="codex", session_id="cli-doc-1", jsonl_path=str(cli_rollout), cwd=str(docs_proj))
            )
            assert snap_doc is not None
            self.assertIn("Q4架构设计", snap_doc.hotwords)
            _, git_ctx_doc = tracker.get_refiner_context(snap_doc.session_key, include_git_status=True)
            self.assertIn("workspace_files (local folder; spelling reference only):", git_ctx_doc)

            cli_home_rollout = tmp / "rollout-home.jsonl"
            cli_home_rollout.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "cli-home-1", "source": "cli", "cwd": str(home)}}) + "\n",
                encoding="utf-8",
            )
            snap_home = tracker.sync_session(
                SessionMatch(cli="codex", session_id="cli-home-1", jsonl_path=str(cli_home_rollout), cwd=str(home))
            )
            assert snap_home is not None
            self.assertNotIn("私人身份证扫描", snap_home.hotwords)
            self.assertNotIn("personal_tax_2026", snap_home.hotwords)
            _, git_ctx_home = tracker.get_refiner_context(snap_home.session_key, include_git_status=True)
            self.assertNotIn("私人身份证扫描", git_ctx_home)

    @unittest.skipIf(os.name == "nt", "POSIX/WSL2-only: Linux /mnt/ slow-mount symlink guards")
    def test_wsl2_slow_mount_zero_io_and_zero_git_spawns(self) -> None:
        with mock.patch("os.stat", side_effect=AssertionError("os.stat forbidden")), mock.patch(
            "os.path.realpath", side_effect=AssertionError("realpath forbidden")
        ):
            for slow in (
                "/mnt/c/Users/dev/proj", "/mnt/d/work", "/mnt/wslg/distro",
                "//server/share/repo", r"\\wsl$\Ubuntu\home\user", r"C:\Users\dev\repo",
            ):
                self.assertTrue(is_wsl_slow_mount_path(slow, wsl=True))
            self.assertFalse(is_wsl_slow_mount_path("/mnt/c/Users/dev/proj", wsl=False))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repos = home / "repos"
            repos.mkdir(parents=True)
            win_link = repos / "win-proj"
            os.symlink("/mnt/c/Users/demo/win-proj", win_link)
            linux_repo = repos / "linux-proj"
            (linux_repo / ".git").mkdir(parents=True)
            wsl_env = {"HOME": str(home), "WSL_DISTRO_NAME": "Ubuntu"}

            # Also verify /mnt/ evidence inside Antigravity transcript never triggers realpath on /mnt/
            ide_brain = home / ".gemini" / "antigravity" / "brain"
            _write_agy_brain_session(
                ide_brain,
                "wsl-mnt-ev-1111",
                [
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "check"},
                    {
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "content": "reading",
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/mnt/d/sleeping_hdd/big.txt"}}],
                    },
                ],
                mtime=time.time() - 5,
                workspace_uris=["file:///mnt/d/sleeping_hdd"],
            )
            orig_lstat = os.lstat
            orig_stat = os.stat

            def _no_mnt_lstat(p: object, *a: object, **kw: object):
                s = os.fsdecode(p)  # type: ignore[arg-type]
                if s == "/mnt" or s.startswith("/mnt/"):
                    raise AssertionError(f"lstat called on WSL slow mount: {s}")
                return orig_lstat(p, *a, **kw)  # type: ignore[arg-type]

            def _no_mnt_stat(p: object, *a: object, **kw: object):
                s = os.fsdecode(p)  # type: ignore[arg-type]
                if s == "/mnt" or s.startswith("/mnt/"):
                    raise AssertionError(f"stat called on WSL slow mount: {s}")
                return orig_stat(p, *a, **kw)  # type: ignore[arg-type]

            with mock.patch("agent_voice_input.workspace_ctx.subprocess.run") as mock_run, mock.patch(
                "os.lstat", side_effect=_no_mnt_lstat
            ), mock.patch("os.stat", side_effect=_no_mnt_stat), mock.patch(
                "agent_voice_input.workspace_ctx._HOST_IS_WSL", True
            ):
                # Stripped env ({}) still honors _HOST_IS_WSL; explicit Windows path in JetBrains title never falls back to local repo!
                self.assertTrue(is_wsl_slow_mount_path("/mnt/d/work", env={}))
                self.assertEqual(
                    resolve_ide_workspace_cwd(
                        ForegroundWindow(1, "Code.exe", "a.py — win-proj — Visual Studio Code"), home=home, env=wsl_env
                    ),
                    "",
                )
                self.assertEqual(
                    resolve_ide_workspace_cwd(
                        ForegroundWindow(2, "pycharm64.exe", r"linux-proj – [C:\work\linux-proj] – app.py"),
                        home=home,
                        env=wsl_env,
                    ),
                    "",
                )
                self.assertEqual(
                    resolve_ide_workspace_cwd(
                        ForegroundWindow(3, "pycharm64.exe", r"linux-proj – [\\server\share\linux-proj]"),
                        home=home,
                        env=wsl_env,
                    ),
                    "",
                )
                for bad in ("/mnt/c/Users/demo/win-proj", str(win_link)):
                    self.assertEqual(read_git_status_summary(bad, env=wsl_env), ("", []))
                    self.assertEqual(read_repo_core_files(bad, env=wsl_env), [])
                    self.assertEqual(read_workspace_shallow_files(bad, home=home, env=wsl_env), [])
                self.assertIsNone(resolve_antigravity_ide_session(str(win_link), home=home, env=wsl_env))
                self.assertIsNone(resolve_antigravity_ide_session(str(linux_repo), home=home, env=wsl_env))
                self.assertEqual(mock_run.call_count, 0)

    def test_antigravity_ide_session_resolution_and_incremental_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a, repo_b = home / "repos" / "repo-a", home / "repos" / "repo-b"
            for r in (repo_a, repo_b):
                (r / ".git").mkdir(parents=True)
            (repo_a / "alpha_engine.py").write_text("class AlphaCore: pass\n", encoding="utf-8")

            cli_brain = home / ".gemini" / "antigravity-cli" / "brain"
            ide_brain = home / ".gemini" / "antigravity" / "brain"
            now_ts = 1_760_000_000.0

            # CLI brain, subagent, [agy-run], stale (>6h), and cross-repo sessions MUST be rejected
            _write_agy_brain_session(
                cli_brain, "cli-only-1111",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>cli secret</USER_REQUEST>"}],
                mtime=now_ts - 10, workspace_uris=[repo_a.as_uri()],
            )
            _write_agy_brain_session(
                ide_brain, "subagent-2222",
                [{"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "[Message] timestamp=2026-11-19T00:00:00Z sender=parent <subagent_reminder>"}],
                mtime=now_ts - 5, workspace_uris=[repo_a.as_uri()],
            )
            _write_agy_brain_session(
                ide_brain, "agyrun-3333",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>[agy-run] worker</USER_REQUEST>"}],
                mtime=now_ts - 5, workspace_uris=[repo_a.as_uri()],
            )
            _write_agy_brain_session(
                ide_brain, "stale-4444",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "old"}],
                mtime=now_ts - 25000, workspace_uris=[repo_a.as_uri()],
            )
            _write_agy_brain_session(
                ide_brain, "cross-repo-b-5555",
                [
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "check repo b"},
                    {
                        "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "reading files",
                        "tool_calls": [
                            *[{"name": "read_file", "args": {"Path": str(repo_b / f"b{i}.py")}} for i in range(1, 5)],
                            {"name": "read_file", "args": {"Path": str(repo_a / "alpha_engine.py")}},
                        ],
                    },
                ],
                mtime=now_ts - 15,
            )
            # Pasted Working Directory / top-level cwd / SSH remote URI / symlink+'..' combo MUST NOT spoof Repo-A!
            (repo_b / "sub").mkdir()
            has_ext_link = _try_symlink(repo_b, repo_a / "ext_b_link")
            has_sub_link = _try_symlink(repo_b / "sub", repo_a / "sub_b_link")
            _write_agy_brain_session(
                ide_brain, "pasted-cwd-veto-5556",
                [
                    {
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "cwd": str(repo_a),
                        "content": f"<USER_REQUEST>Command Working Directory: {repo_a}</USER_REQUEST>",
                    },
                ],
                mtime=now_ts - 12,
                workspace_uris=[repo_b.as_uri()],
            )
            _write_agy_brain_session(
                ide_brain, "ssh-remote-veto-5558",
                [
                    {
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": f"<USER_REQUEST>hi</USER_REQUEST>\n<ADDITIONAL_METADATA>\nActive Document: {repo_a / 'alpha_engine.py'}\n</ADDITIONAL_METADATA>",
                    },
                ],
                mtime=now_ts - 11,
                workspace_uris=["vscode-remote://ssh-remote+prod/home/dev/repo-a"],
            )
            symlink_escape_lines = (
                f"Combo: {repo_a / 'sub_b_link'}/../b1.py\n"
                f"Other: {repo_a / 'ext_b_link' / 'b2.py'}\n"
                if (has_ext_link and has_sub_link)
                else ""
            )
            _write_agy_brain_session(
                ide_brain, "dotdot-escape-5557",
                [
                    {
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": (
                            f"<USER_REQUEST>hi</USER_REQUEST>\n"
                            f"<ADDITIONAL_METADATA>\nActive Document: {repo_a}/../repo-b/b1.py\n"
                            f"{symlink_escape_lines}</ADDITIONAL_METADATA>"
                        ),
                    },
                ],
                mtime=now_ts - 10,
            )
            self.assertIsNone(resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=now_ts, wsl=False))

            # Valid Repo-A session matched via L3 tool_calls + L2 <ADDITIONAL_METADATA>
            long_turn = "我们在调试 ZypheronDispatcher 模块的缓存逻辑。" + ("背景填充文本 " * 9000)
            tp_a1 = _write_agy_brain_session(
                ide_brain, "ide-repo-a-6666",
                [
                    {
                        "source": "SYSTEM",
                        "type": "SYSTEM_PROMPT",
                        "content": f"Active Workspaces:\n- {repo_a}\nCommand Working Directory: {repo_a}\n",
                    },
                    {
                        "source": "USER_EXPLICIT", "type": "USER_INPUT",
                        "content": f"<USER_REQUEST>{long_turn}</USER_REQUEST>\n<ADDITIONAL_METADATA>\nActive Document: {repo_a / 'alpha_engine.py'}\n</ADDITIONAL_METADATA>",
                    },
                    {
                        "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "content": "好的，已定位 ZypheronDispatcher 与 alpha_engine.py。",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": str(repo_a / "alpha_engine.py")}},
                            {"name": "read_file", "args": {"TargetFile": str(repo_a / "core.py")}},
                            {"name": "read_file", "args": {"Path": str(home / ".gemini" / "SKILL.md")}},
                        ],
                    },
                ],
                mtime=now_ts - 400,
            )
            m1 = resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=now_ts, wsl=False)
            assert m1 is not None
            self.assertEqual((m1.session_id, m1.matched_by), ("ide-repo-a-6666", "ide_brain"))

            # Newer blank 'unknown' session does not suppress matching; parallel same-cwd session picks latest mtime
            tp_blank = _write_agy_brain_session(
                ide_brain, "blank-new-7777",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>你好</USER_REQUEST>"}],
                mtime=now_ts - 30,
            )
            m_with_blank = resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=now_ts, wsl=False)
            assert m_with_blank is not None
            self.assertEqual(m_with_blank.session_id, "ide-repo-a-6666")
            tp_blank.unlink()

            tp_a2 = _write_agy_brain_session(
                ide_brain, "ide-repo-a-8888",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>新窗口任务</USER_REQUEST>"}],
                mtime=now_ts - 200, workspace_uris=[repo_a.as_uri()],
            )
            m_latest = resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=now_ts, wsl=False)
            assert m_latest is not None
            self.assertEqual(m_latest.session_id, "ide-repo-a-8888")
            tp_a2.unlink()

            # 2-turn incremental byte_offset & sealed 50K chunk byte-identity without calling sync_session
            os.utime(tp_a1, (now_ts - 60, now_ts - 60))
            rt = tmp / "rt"
            rt.mkdir(mode=0o700)
            env = {"HOME": str(home), "OPENROUTER_API_KEY": "sk-or-test"}
            cfg = Config()
            cfg.refiner.provider = "openrouter"
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, env=env, proc_root=tmp / "noproc")
            sync_session_calls = [0]
            orig_sync_session = tracker.sync_session

            def _spy_sync_session(*a: object, **kw: object):
                sync_session_calls[0] += 1
                return orig_sync_session(*a, **kw)  # type: ignore[arg-type]

            tracker.sync_session = _spy_sync_session  # type: ignore[method-assign]
            payloads: list[dict[str, object]] = []

            def _transport(req: HttpRequest) -> HttpResponse:
                payloads.append(json.loads(req.body.decode("utf-8")))
                return _json_resp({"choices": [{"message": {"content": "检查 ZypheronDispatcher。"}}]})

            refiner = OpenAICompatibleRefiner(
                cfg, resolve_credentials(cfg, env), provider_name="openrouter", env=env, transport=_transport
            )
            asr = _DummyAsr("检查 zypheron dispatcher", env=env)
            agy_win = ForegroundWindow(
                305, "Antigravity", "alpha_engine.py — repo-a — Antigravity", bundle_id="com.google.antigravity"
            )

            with mock.patch("agent_voice_input.workspace_agy.time.time", return_value=now_ts):
                r1 = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(agy_win), origin_window=agy_win, audio_source="winmm", dry_run=True, env=env,
                )
            self.assertTrue(r1.ok)
            self.assertEqual(sync_session_calls[0], 0)
            assert r1.session is not None
            self.assertEqual(r1.session.session_key, "agy:ide-repo-a-6666")
            self.assertIn("ZypheronDispatcher", asr.seen_contexts[-1].hotwords)
            offset_1 = r1.session.byte_offset
            self.assertGreater(offset_1, 0)
            chunks_1, _ = build_refiner_request_blocks(
                cfg, "draft1", session_key=r1.session.session_key, tracker=tracker, mode="agent"
            )
            self.assertGreaterEqual(len(chunks_1), 2)
            sealed_chunk_0 = chunks_1[0]
            sys_prompt_1 = payloads[-1]["messages"][0]["content"]  # type: ignore[index]

            with open(tp_a1, "a", encoding="utf-8") as af:
                af.write(
                    json.dumps(
                        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>再看看 KestrelRouter 的超时设置</USER_REQUEST>"},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            os.utime(tp_a1, (now_ts - 10, now_ts - 10))

            with mock.patch("agent_voice_input.workspace_agy.time.time", return_value=now_ts):
                r2 = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(agy_win), origin_window=agy_win, audio_source="winmm", dry_run=True, env=env,
                )
            self.assertTrue(r2.ok)
            self.assertEqual(sync_session_calls[0], 0)
            assert r2.session is not None
            self.assertGreater(r2.session.byte_offset, offset_1)
            self.assertIn("KestrelRouter", asr.seen_contexts[-1].hotwords)
            chunks_2, _ = build_refiner_request_blocks(
                cfg, "draft2", session_key=r2.session.session_key, tracker=tracker, mode="agent"
            )
            self.assertEqual(chunks_2[0], sealed_chunk_0)
            self.assertEqual(payloads[-1]["messages"][0]["content"], sys_prompt_1)  # type: ignore[index]

            # Switching foreground IDE to a subpackage updates workspace cwd while preserving session turns
            sub_pkg = repo_a / "subpkg"
            sub_pkg.mkdir()
            (sub_pkg / "sub_widget.ts").write_text("export const x = 1;\n", encoding="utf-8")
            snap_sub = tracker.sync_ide_session(
                SessionMatch(
                    cli="agy",
                    session_id="ide-repo-a-6666",
                    jsonl_path=str(tp_a1),
                    cwd=_norm_real(sub_pkg),
                    matched_by="ide_brain",
                )
            )
            self.assertEqual(snap_sub.match.cwd, _norm_real(sub_pkg))
            _, git_ctx_sub = tracker.get_refiner_context(snap_sub.session_key, workspace_cwd=str(sub_pkg))
            self.assertIn(f"cwd: {_norm_real(sub_pkg)}", git_ctx_sub)

    def test_desktop_agent_window_detection_and_general_mode_isolation(self) -> None:
        # Codex / ChatGPT Desktop positive matrix (including tight dashes and non-CLI bracket tags)
        for codex_win in (
            ForegroundWindow(101, "ChatGPT", "New chat", bundle_id="com.openai.codex"),
            ForegroundWindow(102, "Codex", "Codex", bundle_id="com.openai.codex"),
            ForegroundWindow(103, "ChatGPT.exe", "ChatGPT"),
            ForegroundWindow(104, "Codex.exe", "Codex"),
            ForegroundWindow(105, "Codex.exe", "Refactor auth - Codex"),
            ForegroundWindow(106, "Codex.exe", "New chat — ChatGPT"),
            ForegroundWindow(107, "Codex.app", "Project – Codex"),
            ForegroundWindow(108, "Codex.exe", "Plan—Codex"),
            ForegroundWindow(109, "Codex.exe", "Plan-ChatGPT"),
            ForegroundWindow(110, "Codex.exe", "Run [#42] — ChatGPT"),
            ForegroundWindow(112, "Codex.exe", "Review [codex:notes] - Codex"),
            ForegroundWindow(113, "Codex.exe", "Braille ⠋ demo — ChatGPT"),
            ForegroundWindow(115, "Codex.exe", "Draft [unclosed - Codex"),
        ):
            self.assertTrue(is_codex_desktop_window(codex_win), msg=f"missed {codex_win}")

        # Claude Desktop positive matrix
        for claude_win in (
            ForegroundWindow(111, "Claude.exe", "Issue [#42] - Claude"),
            ForegroundWindow(114, "Claude.exe", "Asterisk ✳ note - Claude"),
            ForegroundWindow(2, "Claude", "Claude", bundle_id="com.anthropic.claudefordesktop"),
            ForegroundWindow(3, "Claude.exe", "Claude"),
            ForegroundWindow(4, "Claude.exe", "Architecture question - Claude"),
        ):
            self.assertTrue(is_claude_desktop_window(claude_win), msg=f"missed {claude_win}")

        # Strict negative matrix: terminals, CLI spinners/tags, bare processes, and non-agent apps
        for non_desktop_agent in (
            ForegroundWindow(1, "ChatGPT", "New chat", bundle_id="com.openai.chat"),
            ForegroundWindow(5, "claude.exe", "✳ repo [#abcd1234]"),
            ForegroundWindow(6, "claude.exe", "claude — ~/repos/app"),
            ForegroundWindow(7, "claude.exe", r"C:\Users\demo\.local\bin\claude.exe"),
            ForegroundWindow(8, "claude.exe", ""),
            ForegroundWindow(81, "WindowsTerminal.exe", "codex"),
            ForegroundWindow(82, "WindowsTerminal.exe", "codex [#abcd1234]"),
            ForegroundWindow(83, "WindowsTerminal.exe", "[codex:550e8400-e29b-41d4-a716-446655440000]"),
            ForegroundWindow(84, "Ghostty", "codex — ~/repos/app", bundle_id="com.mitchellh.ghostty"),
            ForegroundWindow(85, "Terminal", "Codex", bundle_id="com.apple.Terminal"),
            ForegroundWindow(86, "codex.exe", "codex [#abcd1234]"),
            ForegroundWindow(87, "codex.exe", "[codex:550e8400-e29b-41d4-a716-446655440000]"),
            ForegroundWindow(88, "codex.exe", "550e8400-e29b-41d4-a716-446655440000"),
            ForegroundWindow(89, "codex.exe", "codex — ~/repos/app"),
            ForegroundWindow(90, "codex.exe", r"C:\Users\demo\.cargo\bin\codex.exe"),
            ForegroundWindow(91, "codex.exe", "⠋ Working - Codex"),
            ForegroundWindow(92, "codex.exe", "repo [codex:abcd1234] - Codex"),
            ForegroundWindow(93, "codex.exe", ""),
            ForegroundWindow(94, "codex.exe", "repo [§abcdef] - Codex"),
            ForegroundWindow(95, "codex.exe", "repo [codex:#abcdef12] - Codex"),
            ForegroundWindow(96, "codex.exe", "- Codex"),
            ForegroundWindow(97, "codex.exe", "mycodex"),
            ForegroundWindow(98, "codex.exe", "⠋ Working"),
            ForegroundWindow(20, "QQMusic.exe", "周杰伦"),
            ForegroundWindow(22, "Safari", "GitHub", bundle_id="com.apple.Safari"),
            ForegroundWindow(23, "Notion.exe", "Roadmap"),
        ):
            self.assertFalse(is_codex_desktop_window(non_desktop_agent), msg=f"codex fp on {non_desktop_agent}")
            self.assertFalse(is_claude_desktop_window(non_desktop_agent), msg=f"claude fp on {non_desktop_agent}")

        self.assertEqual(_coerce_context(AsrContext(mode="general")).mode, "general")
        self.assertEqual(_coerce_context({"mode": "general"}).mode, "general")
        self.assertEqual(_clean_out("  正常文本  ", fallback="原稿兜底文本"), "正常文本")
        self.assertEqual(
            _normalize_single_hop_text('<vocabulary_hints read_only="true">Alpha</vocabulary_hints>\n单跳清理结果'),
            "单跳清理结果",
        )

        cfg = Config()
        env = {"OPENAI_API_KEY": "sk-openai-test", "GEMINI_API_KEY": "gm-test", "OPENROUTER_API_KEY": "or-test"}
        creds = resolve_credentials(cfg, env)

        resp_reqs: list[dict[str, object]] = []

        def _resp_transport(req: HttpRequest) -> HttpResponse:
            resp_reqs.append(json.loads(req.body.decode("utf-8")))
            sse = (
                'data: {"type":"response.output_text.delta","delta":"请问 LoRA 微调怎么做？"}\n\n'
                'data: {"type":"response.completed","response":{"usage":{"input_tokens":50,"output_tokens":10}}}\n\n'
            )
            return HttpResponse(200, {"content-type": "text/event-stream"}, sse.encode("utf-8"))

        r_resp = OpenAIResponsesRefiner(cfg, creds, provider_name="openai", env=env, transport=_resp_transport)
        out_gen = r_resp.refine("请问 lora 微调怎么做", mode="general")
        self.assertEqual(out_gen.text, "请问 LoRA 微调怎么做？")
        user_txt = resp_reqs[-1]["input"][-1]["content"][0]["text"]  # type: ignore[index]
        self.assertNotIn("<target_app_hint", user_txt)
        self.assertLess(user_txt.index("<asr_draft_to_clean>"), user_txt.index("<task_reminder>"))

        gem_reqs: list[dict[str, object]] = []

        def _gem_transport(req: HttpRequest) -> HttpResponse:
            gem_reqs.append(json.loads(req.body.decode("utf-8")))
            return _json_resp({"candidates": [{"content": {"parts": [{"text": "明天见"}]}}]})

        from agent_voice_input.prompts import CODEX_NO_TOOLS_NOTE, INLINE_HOTWORDS_SYSTEM_ADDENDUM

        GeminiRefiner(cfg, creds, env=env, transport=_gem_transport).refine("明天见", mode="general")
        self.assertEqual(
            gem_reqs[-1]["systemInstruction"]["parts"][0]["text"],  # type: ignore[index]
            f"{REFINER_GENERAL_SYSTEM_PROMPT}{CODEX_NO_TOOLS_NOTE}{INLINE_HOTWORDS_SYSTEM_ADDENDUM}",
        )
        self.assertNotIn("<target_app_hint", gem_reqs[-1]["contents"][0]["parts"][0]["text"])  # type: ignore[index]

        sh_reqs: list[dict[str, object]] = []

        def _sh_gem_transport(req: HttpRequest) -> HttpResponse:
            sh_reqs.append(json.loads(req.body.decode("utf-8")))
            return _json_resp(
                {"candidates": [{"content": {"parts": [{"text": "帮我对比一下 FlashAttention 和 PagedAttention。"}]}}]}
            )

        cfg_sh = Config()
        cfg_sh.asr.provider = "gemini"
        cfg_sh.refiner.provider = "off"
        sh_asr = GeminiAudioProvider(cfg_sh, creds, env=env, transport=_sh_gem_transport)
        chatgpt_win = ForegroundWindow(401, "ChatGPT", "New chat", bundle_id="com.openai.chat")
        with tempfile.TemporaryDirectory() as td:
            tracker = SessionTracker(home_dir=td, runtime_dir=Path(td) / "rt", env=env, proc_root=Path(td) / "np")
            res_sh = run_pipeline_once(
                _voiced_wav(), cfg=cfg_sh, creds=creds, tracker=tracker, asr_provider=sh_asr,
                platform=_DummyPlatform(chatgpt_win), origin_window=chatgpt_win, audio_source="winmm", dry_run=True, env=env,
            )
        self.assertTrue(res_sh.ok)
        self.assertEqual((res_sh.mode, res_sh.final_text), ("general", "帮我对比一下 FlashAttention 和 PagedAttention。"))
        self.assertEqual(sh_reqs[-1]["systemInstruction"]["parts"][0]["text"], SINGLE_HOP_GENERAL_SYSTEM_PROMPT)  # type: ignore[index]
        parts = sh_reqs[-1]["contents"][0]["parts"]  # type: ignore[index]
        self.assertIn("inlineData", parts[0])
        self.assertIn("<task_reminder>", parts[1]["text"])
        self.assertNotIn("<target_app_hint", json.dumps(parts, ensure_ascii=False))

        chat_reqs: list[dict[str, object]] = []

        def _sh_chat_transport(req: HttpRequest) -> HttpResponse:
            chat_reqs.append(json.loads(req.body.decode("utf-8")))
            return _json_resp({"choices": [{"message": {"content": "收到，马上到"}}]})

        cfg_chat = Config()
        cfg_chat.asr.provider = "openrouter"
        cfg_chat.asr.model = "google/gemini-3.5-flash-lite"
        chat_asr = ChatAudioAsrProvider(cfg_chat, creds, provider_name="openrouter", env=env, transport=_sh_chat_transport)
        chat_res = chat_asr.transcribe(_voiced_wav(), AsrContext(mode="general", single_hop_prepared=True))
        self.assertEqual(chat_res.text, "收到，马上到")
        u_items = chat_reqs[-1]["messages"][1]["content"]  # type: ignore[index]
        self.assertEqual(u_items[0]["type"], "input_audio")
        self.assertNotIn("<target_app_hint", json.dumps(u_items, ensure_ascii=False))

    def test_daemon_concurrent_stage2_propagates_workspace_cwd_and_general_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home, rt = tmp / "home", tmp / "rt"
            rt.mkdir(mode=0o700)
            proj = home / "Documents" / "设计评审文档"
            proj.mkdir(parents=True)
            (proj / "LatencyReport2026.md").write_text("# Latency\n", encoding="utf-8")

            env = {"HOME": str(home), "OPENROUTER_API_KEY": "sk-or-test"}
            cfg = Config()
            cfg.hotkey.debounce_ms = 0
            cfg.refiner.provider = "openrouter"
            seen_user_msgs: list[str] = []

            def _transport(req: HttpRequest) -> HttpResponse:
                seen_user_msgs.append(str(json.loads(req.body.decode("utf-8"))["messages"][1]["content"]))
                return _json_resp({"choices": [{"message": {"content": "已确认结果"}}]})

            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_DummyPlatform(),
                asr_provider=_DummyAsr("已确认结果", env=env),
                refiner=OpenAICompatibleRefiner(
                    cfg, resolve_credentials(cfg, env), provider_name="openrouter", env=env, transport=_transport
                ),
                tracker=SessionTracker(home_dir=home, runtime_dir=rt, env=env, proc_root=tmp / "noproc"),
                paste_settle_sec=0.0,
            )
            try:
                for idx, win in enumerate(
                    (
                        ForegroundWindow(501, "Cursor", "LatencyReport2026.md — 设计评审文档 — Cursor"),
                        ForegroundWindow(502, "WeChat", "项目群", bundle_id="com.tencent.xinwechat"),
                    ),
                    start=1,
                ):
                    daemon.handle_trigger("toggle", win, silent_hud=True)
                    daemon.handle_trigger("toggle", win, silent_hud=True)
                    deadline = time.monotonic() + 2.5
                    while time.monotonic() < deadline and len(daemon.recent_results) < idx:
                        time.sleep(0.02)
                self.assertEqual(len(seen_user_msgs), 2)
                self.assertIn("LatencyReport2026.md", seen_user_msgs[0])
                self.assertNotIn("LatencyReport2026.md", seen_user_msgs[1])
                self.assertNotIn("<target_app_hint", seen_user_msgs[1])
            finally:
                daemon.close()

    def test_agy20_desktop_db_title_binding_disambiguation_isolation_and_daemon(self) -> None:
        def _create_agy20_db(db_path: Path, rows: list[tuple[object, ...]]) -> None:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        source TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        agent_name TEXT
                    )
                    """
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                conn.commit()

        def _write_pbtxt(root: Path, cid: str, mtime: float) -> Path:
            p = root / "annotations" / f"{cid}.pbtxt"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("last_user_view_time {}\n", encoding="utf-8")
            os.utime(p, (mtime, mtime))
            return p

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "alpha-app"
            repo_b = home / "repos" / "beta-app"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            (repo_a / "ZephyrPipeline.py").write_text("class ZephyrEngine: pass\n", encoding="utf-8")
            (repo_b / "OrbitWorker.py").write_text("class OrbitWorker: pass\n", encoding="utf-8")

            ide_root = home / ".gemini" / "antigravity"
            ide_brain = ide_root / "brain"
            cli_brain = home / ".gemini" / "antigravity-cli" / "brain"
            db_path = ide_root / "conversation_summaries.db"
            # 2026-11-23T10:00:00Z — newer than the 09:xx DB timestamps below
            now_ts = 1_795_428_000.0

            # 1. Transcripts on disk (AGY 2.0 standalone format: no SYSTEM/subagents L1 evidence!)
            _write_agy_brain_session(
                ide_brain,
                "cid-exact-a",
                [
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Refactor QuartzScheduler queue</USER_REQUEST>"},
                    {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Updating QuartzScheduler."},
                ],
                mtime=now_ts - 120,
            )
            _write_agy_brain_session(
                ide_brain,
                "cid-old-5d",
                [
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Old five day task on OrbitWorker</USER_REQUEST>"},
                ],
                mtime=now_ts - 5 * 86400,
            )
            _write_agy_brain_session(
                ide_brain,
                "cid-noworkspace",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Brainstorm NebulaDraft notes</USER_REQUEST>"}],
                mtime=now_ts - 60,
            )
            _write_agy_brain_session(
                ide_brain,
                "cid-remote-only",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Check RemoteBoxCluster</USER_REQUEST>"}],
                mtime=now_ts - 50,
            )
            _write_agy_brain_session(
                ide_brain,
                "cid-trunc-en",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Long English title session</USER_REQUEST>"}],
                mtime=now_ts - 40,
            )
            _write_agy_brain_session(
                ide_brain,
                "cid-trunc-cjk",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>中文长标题会话</USER_REQUEST>"}],
                mtime=now_ts - 35,
            )
            _write_agy_brain_session(
                ide_brain,
                "cid-exact-over-prefix",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Exact literal ellipsis title</USER_REQUEST>"}],
                mtime=now_ts - 90,
            )
            _write_agy_brain_session(
                ide_brain,
                "cid-short-prefix",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Short prefix trap</USER_REQUEST>"}],
                mtime=now_ts - 30,
            )
            _write_agy_brain_session(
                ide_brain,
                "cid-dup-old",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Duplicate older</USER_REQUEST>"}],
                mtime=now_ts - 600,
            )
            _write_agy_brain_session(
                ide_brain,
                "cid-dup-active",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Duplicate active via pbtxt</USER_REQUEST>"}],
                mtime=now_ts - 800,
            )
            # Isolation traps: CLI source, avi-refiner, subagent parent, nesting_depth, CLI-only brain, bad cid
            for trap_cid in ("cid-cli-src", "cid-refiner", "cid-child-parent", "cid-nested", "cid-sub-file"):
                _write_agy_brain_session(
                    ide_brain,
                    trap_cid,
                    [
                        {
                            "source": "SYSTEM" if trap_cid == "cid-sub-file" else "USER_EXPLICIT",
                            "type": "SYSTEM_MESSAGE" if trap_cid == "cid-sub-file" else "USER_INPUT",
                            "content": "[Message] sender=parent <subagent_reminder>" if trap_cid == "cid-sub-file" else "trap",
                        }
                    ],
                    mtime=now_ts - 10,
                )
            _write_agy_brain_session(
                cli_brain,
                "cid-only-in-cli-brain",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>CLI brain secret</USER_REQUEST>"}],
                mtime=now_ts - 5,
            )
            # Duplicate title: cid-dup-old has newer DB timestamp, but cid-dup-active has newer annotations/<cid>.pbtxt mtime
            _write_pbtxt(ide_root, "cid-dup-old", now_ts - 500)
            _write_pbtxt(ide_root, "cid-dup-active", now_ts - 5)

            _create_agy20_db(
                db_path,
                [
                    ("cid-exact-a", "Refactor QuartzScheduler", json.dumps([repo_a.as_uri()]), "2026-11-23T09:00:00.123456789Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-old-5d", "Audit OrbitWorker Retries", json.dumps([repo_b.as_uri()]), "2026-11-18T08:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-noworkspace", "Brainstorm NebulaDraft", "", "2026-11-23T09:01:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-remote-only", "Remote Prod Debug", json.dumps(["vscode-remote://ssh-remote+prod/home/dev/app", "ssh://prod/srv/app", f"file://{home}"]), "2026-11-23T09:02:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-trunc-en", "Investigate Antigravity 2.0 Window Title Binding", json.dumps([repo_a.as_uri()]), "2026-11-23T09:03:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-trunc-cjk", "修复语音输入桌面窗口上下文路由问题", json.dumps([repo_a.as_uri()]), "2026-11-23T09:04:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-exact-over-prefix", "Investigate Antigravity 2...", json.dumps([repo_b.as_uri()]), "2026-11-23T08:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-short-prefix", "Fix bug in parser", json.dumps([repo_a.as_uri()]), "2026-11-23T09:05:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-dup-old", "Shared Title Session", json.dumps([repo_a.as_uri()]), "2026-11-23T09:10:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-dup-active", "Shared Title Session", json.dumps([repo_a.as_uri()]), "2026-11-23T08:10:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-cli-src", "CLI Source Trap", json.dumps([repo_a.as_uri()]), "2026-11-23T09:20:00Z", "CORTEX_TRAJECTORY_SOURCE_CLI", "", 0, ""),
                    ("cid-refiner", "Refiner Trap", json.dumps([repo_a.as_uri()]), "2026-11-23T09:20:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, "avi-refiner"),
                    ("cid-child-parent", "Child Parent Trap", json.dumps([repo_a.as_uri()]), "2026-11-23T09:20:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "cid-exact-a", 0, ""),
                    ("cid-nested", "Nested Depth Trap", json.dumps([repo_a.as_uri()]), "2026-11-23T09:20:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 1, ""),
                    ("cid-sub-file", "Subagent File Trap", json.dumps([repo_a.as_uri()]), "2026-11-23T09:20:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-only-in-cli-brain", "CLI Brain Only Trap", json.dumps([repo_a.as_uri()]), "2026-11-23T09:20:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("../escape-cid", "Path Traversal Trap", json.dumps([repo_a.as_uri()]), "2026-11-23T09:20:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ],
            )

            # 1) Exact match + workspace_uris + multi-window isolation + 5-day-old session still matches
            m_a = resolve_antigravity_ide_session_by_title("  Refactor QuartzScheduler  ", home=home, wsl=False)
            assert m_a is not None
            self.assertEqual((m_a.session_id, m_a.matched_by, m_a.cwd), ("cid-exact-a", "ide_db_title", _norm_real(repo_a)))

            m_b = resolve_antigravity_ide_session_by_title("Audit OrbitWorker Retries", home=home, wsl=False)
            assert m_b is not None
            self.assertEqual((m_b.session_id, m_b.cwd), ("cid-old-5d", _norm_real(repo_b)))

            # 2) Empty workspace_uris & remote-only/broad URIs -> cwd="" but session still binds
            m_no_ws = resolve_antigravity_ide_session_by_title("Brainstorm NebulaDraft", home=home, wsl=False)
            assert m_no_ws is not None
            self.assertEqual((m_no_ws.session_id, m_no_ws.cwd), ("cid-noworkspace", ""))

            m_rem = resolve_antigravity_ide_session_by_title("Remote Prod Debug", home=home, wsl=False)
            assert m_rem is not None
            self.assertEqual((m_rem.session_id, m_rem.cwd), ("cid-remote-only", ""))

            # 3) Truncated prefix ("..." and Unicode "…"), short prefix rejection, and cross-repo exact+prefix fail-closed
            # "Investigate Antigravity 2..." matches exact cid-exact-over-prefix (repo_b) AND prefix cid-trunc-en (repo_a) -> fail-closed None!
            self.assertIsNone(
                resolve_antigravity_ide_session_by_title("Investigate Antigravity 2...", home=home, wsl=False)
            )

            m_trunc_en = resolve_antigravity_ide_session_by_title("Investigate Antigravity 2.0 Win...", home=home, wsl=False)
            assert m_trunc_en is not None
            self.assertEqual(m_trunc_en.session_id, "cid-trunc-en")

            m_trunc_uni = resolve_antigravity_ide_session_by_title("Investigate Antigravity 2.0 Win\u2026", home=home, wsl=False)
            assert m_trunc_uni is not None
            self.assertEqual(m_trunc_uni.session_id, "cid-trunc-en")

            m_trunc_cjk = resolve_antigravity_ide_session_by_title("修复语音输入...", home=home, wsl=False)
            assert m_trunc_cjk is not None
            self.assertEqual(m_trunc_cjk.session_id, "cid-trunc-cjk")

            self.assertIsNone(resolve_antigravity_ide_session_by_title("Fix...", home=home, wsl=False))
            self.assertIsNone(resolve_antigravity_ide_session_by_title("修复...", home=home, wsl=False))

            # 4) Duplicate title disambiguated by annotations/<cid>.pbtxt mtime
            m_dup = resolve_antigravity_ide_session_by_title("Shared Title Session", home=home, wsl=False)
            assert m_dup is not None
            self.assertEqual((m_dup.session_id, m_dup.cwd), ("cid-dup-active", _norm_real(repo_a)))

            # 5) Strict isolation traps & generic reject titles
            for rejected in (
                "", "   ", "New Conversation", "New Chat", "Antigravity", "Settings", "Welcome",
                "CLI Source Trap", "Refiner Trap", "Child Parent Trap", "Nested Depth Trap",
                "Subagent File Trap", "CLI Brain Only Trap", "Path Traversal Trap",
            ):
                self.assertIsNone(
                    resolve_antigravity_ide_session_by_title(rejected, home=home, wsl=False),
                    msg=f"should reject {rejected!r}",
                )

            # 6) WAL live visibility: uncheckpointed write from open writer is immediately visible via mode=ro
            _write_agy_brain_session(
                ide_brain,
                "cid-live-wal",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Live WAL write</USER_REQUEST>"}],
                mtime=now_ts,
            )
            with contextlib.closing(sqlite3.connect(str(db_path))) as live_w:
                live_w.execute("PRAGMA wal_autocheckpoint=0")
                live_w.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("cid-live-wal", "Live WAL Realtime Title", json.dumps([repo_a.as_uri()]), "2026-11-23T09:59:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                )
                live_w.commit()
                m_wal = resolve_antigravity_ide_session_by_title("Live WAL Realtime Title", home=home, wsl=False)
                assert m_wal is not None
                self.assertEqual(m_wal.session_id, "cid-live-wal")

            # 7) End-to-end daemon pipeline: binds AGY 2.0 session AND populates workspace_cwd for file hotwords/context
            env = {"HOME": str(home), "OPENROUTER_API_KEY": "sk-or-test"}
            cfg = Config()
            cfg.refiner.provider = "openrouter"
            rt = tmp / "rt"
            rt.mkdir(mode=0o700)
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, env=env, proc_root=tmp / "noproc")
            seen_user_msgs: list[str] = []

            def _transport(req: HttpRequest) -> HttpResponse:
                seen_user_msgs.append(str(json.loads(req.body.decode("utf-8"))["messages"][-1]["content"]))
                return _json_resp({"choices": [{"message": {"content": "检查 QuartzScheduler 和 ZephyrPipeline.py。"}}]})

            refiner = OpenAICompatibleRefiner(
                cfg, resolve_credentials(cfg, env), provider_name="openrouter", env=env, transport=_transport
            )
            asr = _DummyAsr("检查 quartz scheduler 和 zephyr pipeline", env=env)
            agy20_win = ForegroundWindow(
                601, "Antigravity", "Refactor QuartzScheduler", bundle_id="com.google.antigravity"
            )
            res = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                tracker=tracker,
                asr_provider=asr,
                refiner=refiner,
                platform=_DummyPlatform(agy20_win),
                origin_window=agy20_win,
                audio_source="winmm",
                dry_run=True,
                env=env,
            )
            self.assertTrue(res.ok)
            assert res.session is not None
            self.assertEqual(res.session.session_key, "agy:cid-exact-a")
            self.assertEqual(res.session.match.matched_by, "ide_db_title")
            self.assertEqual(res.session.match.cwd, _norm_real(repo_a))
            self.assertIn("QuartzScheduler", asr.seen_contexts[-1].hotwords)
            self.assertIn("ZephyrPipeline", asr.seen_contexts[-1].hotwords)
            self.assertIn("ZephyrPipeline.py", seen_user_msgs[-1])

            # New Conversation in AGY 2.0 returns no session and does not cross-bind old sessions
            agy20_new = ForegroundWindow(
                602, "Antigravity", "New Conversation", bundle_id="com.google.antigravity"
            )
            res_new = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg,
                tracker=tracker,
                asr_provider=asr,
                refiner=refiner,
                platform=_DummyPlatform(agy20_new),
                origin_window=agy20_new,
                audio_source="winmm",
                dry_run=True,
                env=env,
            )
            self.assertTrue(res_new.ok)
            self.assertIsNone(res_new.session)

            # 8) Minimal schema (missing optional filter cols), symlink DB rejection, corrupt DB graceful degradation,
            #    and legacy VS Code Fork title path compatibility
            ide2_root = home / ".gemini" / "antigravity-ide"
            ide2_brain = ide2_root / "brain"
            _write_agy_brain_session(
                ide2_brain,
                "cid-min-schema",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Minimal schema row</USER_REQUEST>"}],
                mtime=now_ts - 15,
            )
            min_db = ide2_root / "conversation_summaries.db"
            min_db.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(str(min_db))) as mconn:
                mconn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, workspace_uris TEXT)")
                mconn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
                    ("cid-min-schema", "Minimal Schema Title", json.dumps(["file:///mnt/c/Users/demo/proj", repo_b.as_uri()])),
                )
                mconn.commit()
            m_min = resolve_antigravity_ide_session_by_title("Minimal Schema Title", home=home, wsl=(os.name != "nt"))
            assert m_min is not None
            self.assertEqual((m_min.session_id, m_min.cwd), ("cid-min-schema", _norm_real(repo_b)))
            min_db.unlink()

            # Symlink DB must be ignored
            real_ext_db = tmp / "external.db"
            _create_agy20_db(
                real_ext_db,
                [("cid-min-schema", "Symlink DB Title", "", "2026-11-23T09:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, "")],
            )
            if _try_symlink(real_ext_db, min_db):
                self.assertIsNone(resolve_antigravity_ide_session_by_title("Symlink DB Title", home=home, wsl=False))
                min_db.unlink()

            db_path.write_bytes(b"not a valid sqlite database")
            self.assertIsNone(resolve_antigravity_ide_session_by_title("Refactor QuartzScheduler", home=home, wsl=False))
            legacy_tp = _write_agy_brain_session(
                ide_brain,
                "cid-legacy-fork",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Legacy Fork Alpha</USER_REQUEST>"}],
                mtime=now_ts - 20,
                workspace_uris=[repo_a.as_uri()],
            )
            self.assertTrue(legacy_tp.is_file())
            legacy_win = ForegroundWindow(
                603, "Antigravity", "ZephyrPipeline.py — alpha-app — Antigravity", bundle_id="com.google.antigravity"
            )
            # Present-but-corrupt DB must fail closed and veto legacy brain/ fallback
            with mock.patch("agent_voice_input.workspace_agy.time.time", return_value=now_ts):
                res_corrupt = run_pipeline_once(
                    _voiced_wav(),
                    cfg=cfg,
                    tracker=tracker,
                    asr_provider=asr,
                    refiner=refiner,
                    platform=_DummyPlatform(legacy_win),
                    origin_window=legacy_win,
                    audio_source="winmm",
                    dry_run=True,
                    env=env,
                )
            self.assertTrue(res_corrupt.ok)
            self.assertIsNone(res_corrupt.session)
            self.assertEqual(res_corrupt.workspace_cwd, "")

            # True legacy fork without conversation_summaries.db still falls back to ide_brain
            db_path.unlink()
            with mock.patch("agent_voice_input.workspace_agy.time.time", return_value=now_ts):
                res_legacy = run_pipeline_once(
                    _voiced_wav(),
                    cfg=cfg,
                    tracker=tracker,
                    asr_provider=asr,
                    refiner=refiner,
                    platform=_DummyPlatform(legacy_win),
                    origin_window=legacy_win,
                    audio_source="winmm",
                    dry_run=True,
                    env=env,
                )
            self.assertTrue(res_legacy.ok)
            assert res_legacy.session is not None
            self.assertEqual(res_legacy.session.session_key, "agy:cid-legacy-fork")
            self.assertEqual(res_legacy.session.match.matched_by, "ide_brain")
            tracker.close()

    def test_agy20_review_regressions_authoritative_cwd_ranking_sql_pushdown_and_structured_uris(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "proj-a"
            repo_b = home / "repos" / "proj-b"
            repo_plain = home / "repos" / "repo"
            repo_dot = home / "repos" / ("repo_dot" if os.name == "nt" else "repo.")
            for d in (repo_a, repo_b, repo_plain, repo_dot):
                d.mkdir(parents=True)
            (repo_a / "LocalOnlySentinel.py").write_text("x = 1\n", encoding="utf-8")

            ide_root = home / ".gemini" / "antigravity"
            ide_brain = ide_root / "brain"
            db_path = ide_root / "conversation_summaries.db"
            # Base timestamp T = 2026-11-23T09:00:00Z
            base_t = 1_795_424_400.0

            def _write_pb(cid: str, mtime: float) -> None:
                p = ide_root / "annotations" / f"{cid}.pbtxt"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("viewed {}\n", encoding="utf-8")
                os.utime(p, (mtime, mtime))

            # P1 #3: Project A viewed more recently (ann_mtime = T+10, db_lmt = T+0) MUST beat
            # Project B generating in background (ann_mtime = T-60, db_lmt = T+100)!
            _write_agy_brain_session(
                ide_brain, "cid-view-a",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Foreground A</USER_REQUEST>"}],
                mtime=base_t,
            )
            _write_agy_brain_session(
                ide_brain, "cid-bg-b",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Background B</USER_REQUEST>"}],
                mtime=base_t + 100,
            )
            _write_pb("cid-view-a", base_t + 10)
            _write_pb("cid-bg-b", base_t - 60)

            # P2 #4: >220 newer unrelated rows MUST NOT push out older exact or prefix targets
            _write_agy_brain_session(
                ide_brain, "cid-old-221-exact",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Old 221 exact</USER_REQUEST>"}],
                mtime=base_t - 86400,
            )
            _write_agy_brain_session(
                ide_brain, "cid-old-222-prefix",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Old 222 prefix</USER_REQUEST>"}],
                mtime=base_t - 86401,
            )

            # P2 #5: Trailing-dot directory name preserved & malformed URI skipped without ValueError
            _write_agy_brain_session(
                ide_brain, "cid-dot-dir",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Trailing dot dir</USER_REQUEST>"}],
                mtime=base_t - 10,
            )
            _write_agy_brain_session(
                ide_brain, "cid-bad-uri-skip",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Malformed URI recovery</USER_REQUEST>"}],
                mtime=base_t - 10,
            )

            # P1 #1: Transcript containing SYSTEM cwd must NEVER backfill cwd when ide_db_title gives cwd=""
            tp_empty_cwd = _write_agy_brain_session(
                ide_brain, "cid-auth-empty-cwd",
                [
                    {"source": "SYSTEM", "type": "SYSTEM_PROMPT", "cwd": str(repo_a), "content": f"Working Directory: {repo_a}"},
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Remote task alpha</USER_REQUEST>"},
                ],
                mtime=base_t - 5,
            )
            # Rich prior in repo_a so we can test switching cid from repo_a -> empty cwd clears prior!
            _write_agy_brain_session(
                ide_brain, "cid-prior-repo-a",
                [
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Inspect QuartzPriorEngine " + ("x" * 1600)},
                    {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Updated QuartzPriorEngine " + ("y" * 1600)},
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Check QuartzPriorEngine2 " + ("x" * 800)},
                    {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done QuartzPriorEngine2 " + ("y" * 800)},
                ],
                mtime=base_t - 500,
            )

            rows: list[tuple[object, ...]] = [
                ("cid-view-a", "Duplicate Foreground Title", json.dumps([repo_a.as_uri()]), "2026-11-23T09:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-bg-b", "Duplicate Foreground Title", json.dumps([repo_b.as_uri()]), "2026-11-23T09:01:40Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-old-221-exact", "Ancient Exact Session 221", json.dumps([repo_a.as_uri()]), "2025-01-01T00:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-old-222-prefix", "Ancient Truncated Prefix Conversation Beyond 220 Rows", json.dumps([repo_b.as_uri()]), "2025-01-01T00:00:01Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-dot-dir", "Trailing Dot Workspace", json.dumps([repo_dot.as_uri()]), "2026-11-23T09:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-bad-uri-skip", "Malformed URI Workspace", json.dumps(["file://[invalid/path", repo_a.as_uri()]), "2026-11-23T09:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-prior-repo-a", "Prior Repo A", json.dumps([repo_a.as_uri()]), "2026-11-22T09:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
            ]
            # Insert 220 newer unrelated rows
            for i in range(220):
                rows.append((
                    f"cid-noise-{i:03d}",
                    f"Unrelated Noise Conversation {i:03d}",
                    json.dumps([repo_b.as_uri()]),
                    f"2026-11-23T12:{i // 60:02d}:{i % 60:02d}Z",
                    "CORTEX_TRAJECTORY_SOURCE_CASCADE",
                    "",
                    0,
                    "",
                ))

            db_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        source TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        agent_name TEXT
                    )
                    """
                )
                conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
                conn.commit()

            # Verify P1-B4a: cross-repo duplicate title (repo_a vs repo_b) fails closed instead of cross-binding
            self.assertIsNone(
                resolve_antigravity_ide_session_by_title("Duplicate Foreground Title", home=home, wsl=False)
            )

            # Verify P2 #4: SQL pushdown finds row #221 (exact) and #222 (prefix) despite 220 newer unrelated rows
            m_221 = resolve_antigravity_ide_session_by_title("Ancient Exact Session 221", home=home, wsl=False)
            assert m_221 is not None
            self.assertEqual(m_221.session_id, "cid-old-221-exact")
            m_222 = resolve_antigravity_ide_session_by_title("Ancient Truncated Prefix...", home=home, wsl=False)
            assert m_222 is not None
            self.assertEqual(m_222.session_id, "cid-old-222-prefix")

            # Verify P2 #5: Trailing-dot directory preserved (never stripped to 'repo') & bad URI skipped safely
            m_dot = resolve_antigravity_ide_session_by_title("Trailing Dot Workspace", home=home, wsl=False)
            assert m_dot is not None
            self.assertEqual(m_dot.cwd, _norm_real(repo_dot))
            self.assertNotEqual(m_dot.cwd, _norm_real(repo_plain))

            m_bad_skip = resolve_antigravity_ide_session_by_title("Malformed URI Workspace", home=home, wsl=False)
            assert m_bad_skip is not None
            self.assertEqual(m_bad_skip.cwd, _norm_real(repo_a))

            # Verify P1 #1a: First sync with ide_db_title + cwd="" ignores transcript SYSTEM cwd and never scans local git/files
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            tracker = SessionTracker(home_dir=home, runtime_dir=tmp / "rt1", env=env, proc_root=tmp / "noproc")
            try:
                with mock.patch.object(tracker, "_get_git_info", wraps=tracker._get_git_info) as spy_git, mock.patch(
                    "agent_voice_input.session_ctx.read_workspace_shallow_files",
                    wraps=read_workspace_shallow_files,
                ) as spy_shallow:
                    snap_empty = tracker.sync_ide_session(
                        SessionMatch(
                            cli="agy",
                            session_id="cid-auth-empty-cwd",
                            jsonl_path=str(tp_empty_cwd),
                            cwd="",
                            matched_by="ide_db_title",
                        )
                    )
                    self.assertEqual(snap_empty.match.cwd, "")
                    st_empty = tracker.get_state(snap_empty.session_key)
                    assert st_empty is not None
                    self.assertEqual(st_empty.cwd, "")
                    self.assertEqual(snap_empty.git_status, "")
                    self.assertNotIn("LocalOnlySentinel", snap_empty.hotwords)
                    self.assertEqual(spy_git.call_count, 0)
                    self.assertEqual(spy_shallow.call_count, 0)
                    prior_blk, _, git_ctx = tracker.get_refiner_context_with_prior(snap_empty.session_key)
                    self.assertEqual(prior_blk, "")
                    self.assertEqual(git_ctx, "")
            finally:
                tracker.close()

            # Verify P1 #1b: Same cid transitioning from local workspace -> empty/remote cwd clears cached cwd & prior refs
            tracker2 = SessionTracker(
                home_dir=home, runtime_dir=tmp / "rt2", env=env, proc_root=tmp / "noproc", cold_start_fallback="auto"
            )
            try:
                snap_local = tracker2.sync_ide_session(
                    SessionMatch(
                        cli="agy",
                        session_id="cid-auth-empty-cwd",
                        jsonl_path=str(tp_empty_cwd),
                        cwd=str(repo_a),
                        matched_by="ide_db_title",
                    )
                )
                self.assertEqual(snap_local.match.cwd, str(repo_a))
                self.assertTrue(snap_local.prior_hotwords_used)
                self.assertIn("QuartzPriorEngine", snap_local.hotwords)
                prior_before, _, git_before = tracker2.get_refiner_context_with_prior(snap_local.session_key)
                self.assertIn("QuartzPriorEngine", prior_before)
                self.assertIn("LocalOnlySentinel.py", git_before)

                with mock.patch.object(tracker2, "_get_git_info", wraps=tracker2._get_git_info) as spy_git2:
                    snap_cleared = tracker2.sync_ide_session(
                        SessionMatch(
                            cli="agy",
                            session_id="cid-auth-empty-cwd",
                            jsonl_path=str(tp_empty_cwd),
                            cwd="",
                            matched_by="ide_db_title",
                        )
                    )
                    self.assertEqual(snap_cleared.match.cwd, "")
                    self.assertFalse(snap_cleared.prior_hotwords_used)
                    self.assertNotIn("QuartzPriorEngine", snap_cleared.hotwords)
                    self.assertNotIn("LocalOnlySentinel", snap_cleared.hotwords)
                    self.assertEqual(spy_git2.call_count, 0)
                    st_after = tracker2.get_state(snap_cleared.session_key)
                    assert st_after is not None
                    self.assertEqual(st_after.cwd, "")
                    self.assertEqual(st_after.cold_start_prior_chunk, "")
                    self.assertEqual(st_after.cold_start_prior_hotwords, ())
                    prior_after, _, git_after = tracker2.get_refiner_context_with_prior(snap_cleared.session_key)
                    self.assertEqual(prior_after, "")
                    self.assertEqual(git_after, "")
            finally:
                tracker2.close()

    def test_agy20_round2_concurrent_empty_cwd_placeholder_51_prefix_fullwidth_and_wsl_uri(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "proj-a"
            repo_new_chat = home / "repos" / "New Chat"
            repo_wsl_dot = home / "repos" / "wsl-proj."
            for d in (repo_a, repo_new_chat, repo_wsl_dot):
                d.mkdir(parents=True)
            (repo_new_chat / "NewChatSecret.py").write_text("x = 1\n", encoding="utf-8")
            (repo_new_chat / "main.py").write_text("y = 2\n", encoding="utf-8")

            ide_root = home / ".gemini" / "antigravity"
            ide_brain = ide_root / "brain"
            db_path = ide_root / "conversation_summaries.db"
            base_t = 1_795_424_400.0

            def _write_pb(cid: str, mtime: float) -> None:
                p = ide_root / "annotations" / f"{cid}.pbtxt"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("viewed {}\n", encoding="utf-8")
                os.utime(p, (mtime, mtime))

            rows: list[tuple[object, ...]] = []
            # 3a) 51 sessions sharing the same display prefix; the OLDEST #51 has newest annotations/<cid>.pbtxt mtime
            for i in range(51):
                cid = f"cid-pfx-{i:02d}"
                _write_agy_brain_session(
                    ide_brain,
                    cid,
                    [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>Prefix item {i}</USER_REQUEST>"}],
                    mtime=base_t + (50 - i),
                )
                # Make i==50 the oldest DB row yet the most recently viewed in annotations/
                lmt_sec = 50 - i
                rows.append((
                    cid,
                    f"Shared Display Prefix Conversation Item {i:02d}",
                    json.dumps([repo_a.as_uri()]),
                    f"2026-11-23T09:00:{lmt_sec:02d}Z",
                    "CORTEX_TRAJECTORY_SOURCE_CASCADE",
                    "",
                    0,
                    "",
                ))
                _write_pb(cid, base_t + (500 if i == 50 else i))

            # 3b) Fullwidth ideographic whitespace around DB title
            _write_agy_brain_session(
                ide_brain,
                "cid-fullwidth",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>全角空格标题</USER_REQUEST>"}],
                mtime=base_t,
            )
            rows.append((
                "cid-fullwidth",
                "\u3000中文标题\u3000",
                json.dumps([repo_a.as_uri()]),
                "2026-11-23T09:10:00Z",
                "CORTEX_TRAJECTORY_SOURCE_CASCADE",
                "",
                0,
                "",
            ))

            # 4) WSL vscode-remote://wsl+Ubuntu/... structured URI (preserving trailing dot; rejecting ssh-remote+)
            _write_agy_brain_session(
                ide_brain,
                "cid-wsl-uri",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>WSL workspace</USER_REQUEST>"}],
                mtime=base_t,
            )
            _write_agy_brain_session(
                ide_brain,
                "cid-ssh-uri",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>SSH workspace</USER_REQUEST>"}],
                mtime=base_t,
            )
            wsl_uri = f"vscode-remote://wsl+Ubuntu{repo_wsl_dot}"
            rows.append((
                "cid-wsl-uri",
                "WSL Structured Workspace",
                json.dumps(["vscode-remote://wsl+Ubuntu/mnt/c/Users/demo/slow", wsl_uri]),
                "2026-11-23T09:11:00Z",
                "CORTEX_TRAJECTORY_SOURCE_CASCADE",
                "",
                0,
                "",
            ))
            rows.append((
                "cid-ssh-uri",
                "SSH Structured Workspace",
                json.dumps(["vscode-remote://ssh-remote+prod/srv/project"]),
                "2026-11-23T09:12:00Z",
                "CORTEX_TRAJECTORY_SOURCE_CASCADE",
                "",
                0,
                "",
            ))

            # 1) Prepare prior & current session for deterministic concurrent empty-cwd writeback race
            _write_agy_brain_session(
                ide_brain,
                "cid-race-prior",
                [
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Inspect RaceGuardEngine " + ("x" * 1600)},
                    {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Updated RaceGuardEngine " + ("y" * 1600)},
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Verify RaceGuardEngine2 " + ("x" * 800)},
                    {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done RaceGuardEngine2 " + ("y" * 800)},
                ],
                mtime=base_t - 500,
            )
            tp_race_cur = _write_agy_brain_session(
                ide_brain,
                "cid-race-cur",
                [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Cold race start</USER_REQUEST>"}],
                mtime=base_t - 10,
            )
            rows.append((
                "cid-race-prior",
                "Race Prior Session",
                json.dumps([repo_a.as_uri()]),
                "2026-11-22T09:00:00Z",
                "CORTEX_TRAJECTORY_SOURCE_CASCADE",
                "",
                0,
                "",
            ))

            db_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        source TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        agent_name TEXT
                    )
                    """
                )
                conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
                conn.commit()

            # Verify 3a: 51st (oldest) prefix candidate with newest pbtxt mtime wins (no LIMIT 50 truncation)
            m_51 = resolve_antigravity_ide_session_by_title("Shared Display Prefix...", home=home, wsl=False)
            assert m_51 is not None
            self.assertEqual(m_51.session_id, "cid-pfx-50")

            # Verify 3b: Fullwidth whitespace stripped consistently with Python str.strip()
            m_fw = resolve_antigravity_ide_session_by_title("中文标题", home=home, wsl=False)
            assert m_fw is not None
            self.assertEqual(m_fw.session_id, "cid-fullwidth")

            # Verify 4: WSL vscode-remote://wsl+... resolves on WSL (preserving trailing dot), rejects ssh-remote+ & non-WSL
            if os.name != "nt":
                env_wsl_ubuntu = {"HOME": str(home), "WSL_DISTRO_NAME": "Ubuntu"}
                m_wsl = resolve_antigravity_ide_session_by_title(
                    "WSL Structured Workspace", home=home, wsl=True, env=env_wsl_ubuntu
                )
                assert m_wsl is not None
                self.assertEqual(m_wsl.cwd, os.path.realpath(repo_wsl_dot))
                m_wsl_nonhost = resolve_antigravity_ide_session_by_title(
                    "WSL Structured Workspace", home=home, wsl=False, env=env_wsl_ubuntu
                )
                assert m_wsl_nonhost is not None
                self.assertEqual(m_wsl_nonhost.cwd, "")
                m_ssh = resolve_antigravity_ide_session_by_title(
                    "SSH Structured Workspace", home=home, wsl=True, env=env_wsl_ubuntu
                )
                assert m_ssh is not None
                self.assertEqual(m_ssh.cwd, "")

            # Verify 1: Deterministic concurrent interleave — switching cid to cwd="" mid-discovery blocks stale prior writeback
            env = {"HOME": str(home), "OPENROUTER_API_KEY": "sk-or-test", "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            tracker_race = SessionTracker(
                home_dir=home, runtime_dir=tmp / "rt_race", env=env, proc_root=tmp / "noproc", cold_start_fallback="auto"
            )
            try:
                entered_query = threading.Event()
                release_query = threading.Event()
                orig_get_prior = tracker_race._get_prior_candidates_cached

                def _blocking_get_prior(cwd: str, *, scope: str = "cli"):
                    res = orig_get_prior(cwd, scope=scope)
                    entered_query.set()
                    release_query.wait(timeout=5.0)
                    return res

                t_exc: list[BaseException] = []

                def _thread_a() -> None:
                    try:
                        tracker_race.sync_ide_session(
                            SessionMatch(
                                cli="agy",
                                session_id="cid-race-cur",
                                jsonl_path=str(tp_race_cur),
                                cwd=str(repo_a),
                                matched_by="ide_db_title",
                            ),
                            include_git_info=False,
                        )
                    except BaseException as exc:
                        t_exc.append(exc)

                with mock.patch.object(tracker_race, "_get_prior_candidates_cached", side_effect=_blocking_get_prior):
                    th = threading.Thread(target=_thread_a)
                    th.start()
                    self.assertTrue(entered_query.wait(timeout=5.0))
                    # Thread B transitions same cid to authoritative empty cwd="" while Thread A's prior query is in flight
                    tracker_race.sync_ide_session(
                        SessionMatch(
                            cli="agy",
                            session_id="cid-race-cur",
                            jsonl_path=str(tp_race_cur),
                            cwd="",
                            matched_by="ide_db_title",
                        ),
                        include_git_info=False,
                    )
                    release_query.set()
                    th.join(timeout=5.0)
                self.assertEqual(t_exc, [])
                st_race = tracker_race.get_state("agy:cid-race-cur")
                assert st_race is not None
                self.assertEqual(st_race.cwd, "")
                self.assertEqual(st_race.cold_start_prior_chunk, "")
                self.assertEqual(st_race.cold_start_prior_hotwords, ())
            finally:
                tracker_race.close()

            # Verify 2: Bare placeholder "New Chat" (no document) does NOT fall back to ~/repos/New Chat,
            # while multi-segment legacy title & explicit document still bind ~/repos/New Chat!
            cfg = Config()
            cfg.refiner.provider = "openrouter"
            rt_ph = tmp / "rt_ph"
            rt_ph.mkdir(mode=0o700)
            tracker_ph = SessionTracker(home_dir=home, runtime_dir=rt_ph, env=env, proc_root=tmp / "noproc")
            seen_msgs: list[str] = []

            def _transport(req: HttpRequest) -> HttpResponse:
                seen_msgs.append(str(json.loads(req.body.decode("utf-8"))["messages"][-1]["content"]))
                return _json_resp({"choices": [{"message": {"content": "好的。"}}]})

            refiner = OpenAICompatibleRefiner(
                cfg, resolve_credentials(cfg, env), provider_name="openrouter", env=env, transport=_transport
            )
            asr = _DummyAsr("测试文本", env=env)
            try:
                win_bare = ForegroundWindow(701, "Antigravity", "New Chat", bundle_id="com.google.antigravity")
                res_bare = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker_ph, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(win_bare), origin_window=win_bare, audio_source="winmm", dry_run=True, env=env,
                )
                self.assertTrue(res_bare.ok)
                self.assertIsNone(res_bare.session)
                self.assertNotIn("NewChatSecret", asr.seen_contexts[-1].hotwords)
                self.assertNotIn("NewChatSecret.py", seen_msgs[-1])

                win_legacy = ForegroundWindow(
                    702, "Antigravity", "main.py — New Chat — Antigravity", bundle_id="com.google.antigravity"
                )
                res_legacy = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker_ph, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(win_legacy), origin_window=win_legacy, audio_source="winmm", dry_run=True, env=env,
                )
                self.assertTrue(res_legacy.ok)
                self.assertIn("NewChatSecret", asr.seen_contexts[-1].hotwords)
                self.assertIn("NewChatSecret.py", seen_msgs[-1])

                win_with_doc = ForegroundWindow(
                    703, "Antigravity", "New Chat", bundle_id="com.google.antigravity",
                    document=(repo_new_chat / "main.py").as_uri(),
                )
                res_doc = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker_ph, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(win_with_doc), origin_window=win_with_doc, audio_source="winmm", dry_run=True, env=env,
                )
                self.assertTrue(res_doc.ok)
                self.assertIn("NewChatSecret", asr.seen_contexts[-1].hotwords)
                self.assertIn("NewChatSecret.py", seen_msgs[-1])
            finally:
                tracker_ph.close()

    def test_is_codex_desktop_window_and_category_invariants(self) -> None:
        # macOS unified ChatGPT/Codex desktop & Windows ChatGPT.exe / Codex.exe desktop titles
        for desktop_win in (
            ForegroundWindow(1, "ChatGPT", "Refactor auth", bundle_id="com.openai.codex"),
            ForegroundWindow(2, "Codex", "New Chat", bundle_id="com.openai.codex"),
            ForegroundWindow(3, "ChatGPT.exe", "Refactor auth"),
            ForegroundWindow(4, "ChatGPT.exe", "ChatGPT"),
            ForegroundWindow(5, "Codex.exe", "Codex"),
            ForegroundWindow(6, "Codex.exe", "Refactor auth - Codex"),
            ForegroundWindow(7, "Codex.exe", "Plan — ChatGPT"),
            ForegroundWindow(8, "ChatGPT", "Any title"),
        ):
            self.assertTrue(is_codex_desktop_window(desktop_win), msg=f"missed {desktop_win}")
            self.assertEqual(
                classify_window_category(desktop_win, is_terminal=is_terminal_window),
                "general_gui",
                msg=f"category must remain general_gui for {desktop_win}",
            )

        # Terminals, SSH clients, CLI codex.exe, legacy com.openai.chat, and unrelated apps MUST be False
        for non_desktop_win in (
            ForegroundWindow(10, "WindowsTerminal.exe", "codex"),
            ForegroundWindow(11, "WindowsTerminal.exe", "Refactor auth - Codex"),
            ForegroundWindow(12, "Ghostty", "Codex", bundle_id="com.mitchellh.ghostty"),
            ForegroundWindow(13, "Terminal", "ChatGPT", bundle_id="com.apple.Terminal"),
            ForegroundWindow(14, "putty.exe", "Codex"),
            ForegroundWindow(15, "codex.exe", "codex [#abcd1234]"),
            ForegroundWindow(16, "codex.exe", "⠋ Working - Codex"),
            ForegroundWindow(17, "codex.exe", "codex — ~/repos/app"),
            ForegroundWindow(18, "codex.exe", ""),
            ForegroundWindow(19, "ChatGPT", "New chat", bundle_id="com.openai.chat"),
            ForegroundWindow(20, "Cursor", "a.py — repo — Cursor", bundle_id="com.todesktop.230313mzl4w4u92"),
            ForegroundWindow(21, "Chrome.exe", "ChatGPT"),
        ):
            self.assertFalse(is_codex_desktop_window(non_desktop_win), msg=f"false positive for {non_desktop_win}")

        self.assertTrue(is_terminal_window(ForegroundWindow(30, "WindowsTerminal.exe", "zsh")))
        self.assertTrue(is_terminal_window(ForegroundWindow(31, "Ghostty", "zsh", bundle_id="com.mitchellh.ghostty")))
        self.assertTrue(is_terminal_window(ForegroundWindow(32, "putty.exe", "devbox")))
        self.assertFalse(is_terminal_window(ForegroundWindow(33, "ChatGPT", "Chat", bundle_id="com.openai.codex")))

    def test_codex_desktop_session_binding_cloud_veto_promotion_and_security(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "nebula-core"
            repo_b = home / "repos" / "other-proj"
            repo_dot = home / "repos" / "repo."
            for r in (repo_a, repo_b, repo_dot):
                r.mkdir(parents=True)
            (repo_a / "NebulaEngine.py").write_text("class NebulaEngine: pass\n", encoding="utf-8")
            (repo_b / "OtherTool.py").write_text("x = 1\n", encoding="utf-8")
            (repo_dot / "DotMod.py").write_text("y = 2\n", encoding="utf-8")

            codex_dir = home / ".codex"
            sessions_day = codex_dir / "sessions" / "2026" / "11" / "23"
            sessions_day.mkdir(parents=True)
            sqlite_dir = codex_dir / "sqlite"
            sqlite_dir.mkdir(parents=True)
            codex_db = sqlite_dir / "codex.db"
            state_db = codex_dir / "state_5.sqlite"

            def _write_codex_rollout(
                path: Path,
                sid: str,
                cwd: str,
                turns: list[tuple[str, str]],
                *,
                source: object = "vscode",
                extra_meta: dict[str, object] | None = None,
            ) -> Path:
                path.parent.mkdir(parents=True, exist_ok=True)
                meta_payload: dict[str, object] = {"id": sid, "cwd": cwd, "source": source}
                if extra_meta:
                    meta_payload.update(extra_meta)
                lines = [json.dumps({"type": "session_meta", "payload": meta_payload}, ensure_ascii=False)]
                for role, text in turns:
                    lines.append(
                        json.dumps(
                            {
                                "type": "response_item",
                                "payload": {
                                    "type": "message",
                                    "role": role,
                                    "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
                                },
                            },
                            ensure_ascii=False,
                        )
                    )
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return path

            long_pad = "背景上下文填充数据 " * 8000
            rp_local_a = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T10-00-00-tid-local-a.jsonl",
                "tid-local-a",
                str(repo_a),
                [
                    ("user", f"请排查 QuartzBatcher 的缓存过期问题。{long_pad}"),
                    ("assistant", "好的，已定位 NebulaEngine.py 中的 QuartzBatcher。"),
                ],
                source="vscode",
            )
            rp_dup_old = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T09-00-00-tid-dup-old.jsonl",
                "tid-dup-old",
                str(repo_a),
                [("user", "old dup"), ("assistant", "old")],
            )
            rp_dup_new = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T10-05-00-tid-dup-new.jsonl",
                "tid-dup-new",
                str(repo_a),
                [("user", "new dup"), ("assistant", "new")],
            )
            rp_fw = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T10-06-00-tid-fullwidth.jsonl",
                "tid-fullwidth",
                str(repo_a),
                [("user", "全角标题会话")],
            )
            rp_trunc_en = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T10-07-00-tid-trunc-en.jsonl",
                "tid-trunc-en",
                str(repo_a),
                [("user", "long en title")],
            )
            rp_trunc_cjk = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T10-08-00-tid-trunc-cjk.jsonl",
                "tid-trunc-cjk",
                str(repo_a),
                [("user", "中文截断标题")],
            )
            rp_exact_ellip = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T10-09-00-tid-exact-ellip.jsonl",
                "tid-exact-ellip",
                str(repo_a),
                [("user", "literal ellipsis")],
            )
            rp_dot = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T10-10-00-tid-dot-dir.jsonl",
                "tid-dot-dir",
                str(repo_dot),
                [("user", "dot dir")],
            )
            rp_cloud_trap = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T08-00-00-tid-cloud-shadow.jsonl",
                "tid-cloud-shadow",
                str(repo_b),
                [("user", "Old local repo task that must NEVER bind for cloud chat")],
            )
            rp_fallback_scan = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T10-11-00-tid-sessions-scan.jsonl",
                "tid-sessions-scan",
                str(repo_a),
                [("user", "Found via sessions/ fallback scan")],
            )
            rp_archived = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T10-12-00-tid-archived.jsonl",
                "tid-archived",
                str(repo_a),
                [("user", "Archived thread")],
            )
            # Security trap rollouts
            rp_outside = _write_codex_rollout(
                tmp / "outside-sessions.jsonl",
                "tid-outside",
                str(repo_a),
                [("user", "Outside sessions root")],
            )
            rp_symlink = sessions_day / "rollout-symlink.jsonl"
            _try_symlink(rp_local_a, rp_symlink)
            rp_empty = sessions_day / "rollout-empty.jsonl"
            rp_empty.write_bytes(b"")
            rp_subagent_dict = _write_codex_rollout(
                sessions_day / "rollout-sub-dict.jsonl",
                "tid-sub-dict",
                str(repo_a),
                [("user", "Subagent dict")],
                source={"subagent": "review"},
            )
            rp_subagent_str = _write_codex_rollout(
                sessions_day / "rollout-sub-str.jsonl",
                "tid-sub-str",
                str(repo_a),
                [("user", "Subagent str")],
                source="subagent",
            )
            rp_subagent_parent = _write_codex_rollout(
                sessions_day / "rollout-sub-parent.jsonl",
                "tid-sub-parent",
                str(repo_a),
                [("user", "Subagent parent")],
                extra_meta={"parent_thread_id": "tid-local-a"},
            )
            # Rich historical CLI Codex session in repo_a for cold-start prior reuse
            _write_codex_rollout(
                codex_dir / "sessions" / "2026" / "11" / "22" / "rollout-2026-11-22T10-00-00-tid-prior-cli.jsonl",
                "tid-prior-cli",
                str(repo_a),
                [
                    ("user", "Analyze HeliosPriorToken " + ("a" * 1600)),
                    ("assistant", "Fixed HeliosPriorToken " + ("b" * 1600)),
                    ("user", "Verify HeliosPriorToken2 " + ("c" * 800)),
                    ("assistant", "Confirmed HeliosPriorToken2 " + ("d" * 800)),
                ],
                source="cli",
            )
            rp_cold = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T10-15-00-tid-cold-new.jsonl",
                "tid-cold-new",
                str(repo_a),
                [("user", "刚开启的新 Codex 桌面任务")],
                source="vscode",
            )

            with contextlib.closing(sqlite3.connect(str(state_db))) as sconn:
                sconn.execute("PRAGMA journal_mode=WAL")
                sconn.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY,
                        name TEXT,
                        cwd TEXT,
                        rollout_path TEXT,
                        originator TEXT,
                        archived INTEGER DEFAULT 0,
                        recency_at_ms INTEGER,
                        updated_at INTEGER
                    )
                    """
                )
                sconn.executemany(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("tid-local-a", "Refactor QuartzBatcher", str(repo_a), str(rp_local_a), "Codex Desktop", 0, 1_760_000_100_000, 1_760_000_100),
                        ("tid-dup-old", "Duplicate Local Title", str(repo_a), str(rp_dup_old), "Codex Desktop", 0, 1_760_000_050_000, 1_760_000_050),
                        ("tid-dup-new", "Duplicate Local Title", str(repo_a), str(rp_dup_new), "codex_work_desktop", 0, 1_760_000_200_000, 1_760_000_200),
                        ("tid-fullwidth", "\u3000全角中文任务\u3000", str(repo_a), str(rp_fw), "Codex Desktop", 0, 1_760_000_110_000, 1_760_000_110),
                        ("tid-trunc-en", "Investigate Codex Desktop Session Binding", str(repo_a), str(rp_trunc_en), "Codex Desktop", 0, 1_760_000_120_000, 1_760_000_120),
                        ("tid-trunc-cjk", "修复桌面端会话分流与热词作用域问题", str(repo_a), str(rp_trunc_cjk), "Codex Desktop", 0, 1_760_000_130_000, 1_760_000_130),
                        ("tid-exact-ellip", "Investigate Codex Desktop...", str(repo_a), str(rp_exact_ellip), "Codex Desktop", 0, 1_760_000_090_000, 1_760_000_090),
                        ("tid-dot-dir", "Trailing Dot Repo Task", str(repo_dot), str(rp_dot), "Codex Desktop", 0, 1_760_000_140_000, 1_760_000_140),
                        # Same title as cloud ChatGPT row! Must NEVER be bound when codex.db says cloud!
                        ("tid-cloud-shadow", "Weekend Travel Plan", str(repo_b), str(rp_cloud_trap), "Codex Desktop", 0, 1_760_000_300_000, 1_760_000_300),
                        ("tid-archived", "Archived Task", str(repo_a), str(rp_archived), "Codex Desktop", 1, 1_760_000_400_000, 1_760_000_400),
                        ("tid-cli-only", "CLI Only Thread", str(repo_a), str(rp_local_a), "codex_cli_rs", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-outside", "Outside Rollout Trap", str(repo_a), str(rp_outside), "Codex Desktop", 0, 1_760_000_150_000, 1_760_000_150),
                        ("tid-symlink", "Symlink Rollout Trap", str(repo_a), str(rp_symlink), "Codex Desktop", 0, 1_760_000_150_000, 1_760_000_150),
                        ("tid-empty", "Empty Rollout Trap", str(repo_a), str(rp_empty), "Codex Desktop", 0, 1_760_000_150_000, 1_760_000_150),
                        ("tid-sub-dict", "Subagent Dict Trap", str(repo_a), str(rp_subagent_dict), "Codex Desktop", 0, 1_760_000_150_000, 1_760_000_150),
                        ("tid-sub-str", "Subagent Str Trap", str(repo_a), str(rp_subagent_str), "Codex Desktop", 0, 1_760_000_150_000, 1_760_000_150),
                        ("tid-sub-parent", "Subagent Parent Trap", str(repo_a), str(rp_subagent_parent), "Codex Desktop", 0, 1_760_000_150_000, 1_760_000_150),
                        ("tid-cold-new", "Cold Start Desktop Task", str(repo_a), str(rp_cold), "Codex Desktop", 0, 1_760_000_160_000, 1_760_000_160),
                    ],
                )
                sconn.commit()

            with contextlib.closing(sqlite3.connect(str(codex_db))) as cconn:
                cconn.execute("PRAGMA journal_mode=WAL")
                cconn.execute(
                    """
                    CREATE TABLE local_thread_catalog (
                        thread_id TEXT,
                        display_title TEXT,
                        source_kind TEXT,
                        host_id TEXT,
                        cwd TEXT,
                        missing_candidate INTEGER DEFAULT 0,
                        source_recency_at TEXT,
                        updated_at INTEGER
                    )
                    """
                )
                cconn.executemany(
                    "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("tid-local-a", "Refactor QuartzBatcher", "codex", "local", str(repo_a), 0, "2026-11-23T10:00:00Z", 1_760_000_100),
                        # Duplicate local title in SAME repo: tid-dup-new has higher source_recency_at even though tid-dup-old has newer updated_at
                        ("tid-dup-old", "Duplicate Local Title", "codex", "local", str(repo_a), 0, "1760000100000", 1_760_000_999),
                        ("tid-dup-new", "Duplicate Local Title", "codex", "local", str(repo_a), 0, "1760000200000", 1_760_000_100),
                        ("tid-fullwidth", "\u3000全角中文任务\u3000", "codex", "local", str(repo_a), 0, "2026-11-23T10:06:00Z", 1_760_000_110),
                        ("tid-trunc-en", "Investigate Codex Desktop Session Binding", "codex", "local", str(repo_a), 0, "2026-11-23T10:07:00Z", 1_760_000_120),
                        ("tid-trunc-cjk", "修复桌面端会话分流与热词作用域问题", "codex", "local", str(repo_a), 0, "2026-11-23T10:08:00Z", 1_760_000_130),
                        ("tid-exact-ellip", "Investigate Codex Desktop...", "codex", "local", str(repo_a), 0, "2026-11-23T09:00:00Z", 1_760_000_090),
                        ("tid-dot-dir", "Trailing Dot Repo Task", "codex", "local", str(repo_dot), 0, "2026-11-23T10:10:00Z", 1_760_000_140),
                        # Cloud ChatGPT rows (explicit veto even though older local row & state_5.sqlite share title!)
                        (None, "Weekend Travel Plan", "chatgpt", "chatgpt:u1", None, 0, "2026-11-23T12:00:00Z", 1_760_000_900),
                        ("tid-cloud-shadow", "Weekend Travel Plan", "codex", "local", str(repo_b), 0, "2026-11-23T08:00:00Z", 1_760_000_100),
                        ("tid-cloud-host", "Remote Cloud Host Chat", "codex", "remote:box1", str(repo_a), 0, "2026-11-23T11:00:00Z", 1_760_000_200),
                        ("tid-empty-cwd", "Empty CWD Chat", "codex", "local", "", 0, "2026-11-23T11:00:00Z", 1_760_000_200),
                        ("tid-missing-cand", "Missing Candidate Task", "codex", "local", str(repo_a), 1, "2026-11-23T11:00:00Z", 1_760_000_200),
                        # Missing in state_5.sqlite -> resolved by sessions/ fallback scan
                        ("tid-sessions-scan", "Sessions Fallback Scan Task", "codex", "local", str(repo_a), 0, "2026-11-23T10:11:00Z", 1_760_000_145),
                        ("tid-archived", "Archived Task", "codex", "local", str(repo_a), 0, "2026-11-23T10:12:00Z", 1_760_000_146),
                        # Security traps
                        ("tid-outside", "Outside Rollout Trap", "codex", "local", str(repo_a), 0, "2026-11-23T10:15:00Z", 1_760_000_150),
                        ("tid-symlink", "Symlink Rollout Trap", "codex", "local", str(repo_a), 0, "2026-11-23T10:15:00Z", 1_760_000_150),
                        ("tid-empty", "Empty Rollout Trap", "codex", "local", str(repo_a), 0, "2026-11-23T10:15:00Z", 1_760_000_150),
                        ("tid-sub-dict", "Subagent Dict Trap", "codex", "local", str(repo_a), 0, "2026-11-23T10:15:00Z", 1_760_000_150),
                        ("tid-sub-str", "Subagent Str Trap", "codex", "local", str(repo_a), 0, "2026-11-23T10:15:00Z", 1_760_000_150),
                        ("tid-sub-parent", "Subagent Parent Trap", "codex", "local", str(repo_a), 0, "2026-11-23T10:15:00Z", 1_760_000_150),
                        ("../escape-tid", "Traversal Thread ID Trap", "codex", "local", str(repo_a), 0, "2026-11-23T10:15:00Z", 1_760_000_150),
                        ("tid-broad-home", "Broad Home CWD Trap", "codex", "local", str(home), 0, "2026-11-23T10:15:00Z", 1_760_000_150),
                        ("tid-broad-root", "Broad Root CWD Trap", "codex", "local", "/", 0, "2026-11-23T10:15:00Z", 1_760_000_150),
                        ("tid-wsl-mnt", "WSL Slow Mount Trap", "codex", "local", "/mnt/c/Users/demo/proj", 0, "2026-11-23T10:15:00Z", 1_760_000_150),
                        ("tid-cold-new", "Cold Start Desktop Task", "codex", "local", str(repo_a), 0, "2026-11-23T10:16:00Z", 1_760_000_160),
                    ],
                )
                cconn.commit()

            # 1) Exact match, duplicate recency ordering, fullwidth strip, truncated prefix, trailing-dot cwd, Windows suffix
            m_local = resolve_codex_desktop_session_by_title("Refactor QuartzBatcher", home=home, wsl=False)
            assert m_local is not None
            self.assertEqual(
                (m_local.cli, m_local.session_id, m_local.matched_by, m_local.cwd, m_local.jsonl_path),
                ("codex", "tid-local-a", "codex_desktop_db", _norm_real(repo_a), os.path.realpath(rp_local_a)),
            )

            m_win_suf = resolve_codex_desktop_session_by_title("Refactor QuartzBatcher - Codex", home=home, wsl=False)
            assert m_win_suf is not None
            self.assertEqual(m_win_suf.session_id, "tid-local-a")

            m_dup = resolve_codex_desktop_session_by_title("Duplicate Local Title", home=home, wsl=False)
            assert m_dup is not None
            self.assertEqual((m_dup.session_id, m_dup.cwd), ("tid-dup-new", _norm_real(repo_a)))

            m_fw = resolve_codex_desktop_session_by_title("全角中文任务", home=home, wsl=False)
            assert m_fw is not None
            self.assertEqual(m_fw.session_id, "tid-fullwidth")

            m_exact_over_pfx = resolve_codex_desktop_session_by_title("Investigate Codex Desktop...", home=home, wsl=False)
            assert m_exact_over_pfx is not None
            self.assertEqual(m_exact_over_pfx.session_id, "tid-exact-ellip")

            m_trunc_en = resolve_codex_desktop_session_by_title("Investigate Codex Desktop Session...", home=home, wsl=False)
            assert m_trunc_en is not None
            self.assertEqual(m_trunc_en.session_id, "tid-trunc-en")

            m_trunc_uni = resolve_codex_desktop_session_by_title("Investigate Codex Desktop Session\u2026", home=home, wsl=False)
            assert m_trunc_uni is not None
            self.assertEqual(m_trunc_uni.session_id, "tid-trunc-en")

            m_trunc_cjk = resolve_codex_desktop_session_by_title("修复桌面端会话...", home=home, wsl=False)
            assert m_trunc_cjk is not None
            self.assertEqual(m_trunc_cjk.session_id, "tid-trunc-cjk")

            m_dot = resolve_codex_desktop_session_by_title("Trailing Dot Repo Task", home=home, wsl=False)
            assert m_dot is not None
            self.assertEqual(m_dot.cwd, _norm_real(repo_dot))

            m_scan = resolve_codex_desktop_session_by_title("Sessions Fallback Scan Task", home=home, wsl=False)
            assert m_scan is not None
            self.assertEqual((m_scan.session_id, m_scan.jsonl_path), ("tid-sessions-scan", os.path.realpath(rp_fallback_scan)))

            # 2) Cloud ChatGPT explicit veto, placeholders, short prefixes, archived, and security traps
            for rejected in (
                "", "   ", "ChatGPT", "Codex", "New Chat", "New Conversation",
                "Settings", "Preferences", "Welcome", "About", "Search",
                "Fix...", "修复...",
                "Weekend Travel Plan", "Remote Cloud Host Chat", "Empty CWD Chat",
                "Missing Candidate Task", "Archived Task",
                "Outside Rollout Trap", "Symlink Rollout Trap", "Empty Rollout Trap",
                "Subagent Dict Trap", "Subagent Str Trap", "Subagent Parent Trap",
                "Traversal Thread ID Trap", "Broad Home CWD Trap", "Broad Root CWD Trap",
            ):
                self.assertIsNone(
                    resolve_codex_desktop_session_by_title(rejected, home=home, wsl=False),
                    msg=f"should reject {rejected!r}",
                )

            # WSL /mnt/ slow mount cwd rejected with zero stat/lstat on /mnt/
            orig_lstat, orig_stat = os.lstat, os.stat

            def _guard_mnt(fn):
                def _wrapped(p: object, *a: object, **kw: object):
                    s = os.fsdecode(p)  # type: ignore[arg-type]
                    if s == "/mnt" or s.startswith("/mnt/"):
                        raise AssertionError(f"touched /mnt/: {s}")
                    return fn(p, *a, **kw)
                return _wrapped

            with mock.patch("os.lstat", side_effect=_guard_mnt(orig_lstat)), mock.patch(
                "os.stat", side_effect=_guard_mnt(orig_stat)
            ):
                self.assertIsNone(
                    resolve_codex_desktop_session_by_title("WSL Slow Mount Trap", home=home, wsl=True)
                )

            # 3) WAL uncheckpointed live visibility via mode=ro
            rp_wal = _write_codex_rollout(
                sessions_day / "rollout-2026-11-23T11-00-00-tid-live-wal.jsonl",
                "tid-live-wal",
                str(repo_a),
                [("user", "WAL live task")],
            )
            with contextlib.closing(sqlite3.connect(str(codex_db))) as live_w:
                live_w.execute("PRAGMA wal_autocheckpoint=0")
                live_w.execute(
                    "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("tid-live-wal", "Live WAL Codex Task", "codex", "local", str(repo_a), 0, "2026-11-23T11:00:00Z", 1_760_000_800),
                )
                live_w.commit()
                m_wal = resolve_codex_desktop_session_by_title("Live WAL Codex Task", home=home, wsl=False)
                assert m_wal is not None
                self.assertEqual((m_wal.session_id, m_wal.jsonl_path), ("tid-live-wal", os.path.realpath(rp_wal)))

            # 4) End-to-end daemon pipeline: dynamic promotion vs cloud ChatGPT general isolation
            env = {"HOME": str(home), "OPENROUTER_API_KEY": "sk-or-test", "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            cfg = Config()
            cfg.refiner.provider = "openrouter"
            rt = tmp / "rt"
            rt.mkdir(mode=0o700)
            tracker = SessionTracker(
                home_dir=home, runtime_dir=rt, env=env, proc_root=tmp / "noproc", cold_start_fallback="auto"
            )
            seen_payloads: list[dict[str, object]] = []

            def _transport(req: HttpRequest) -> HttpResponse:
                seen_payloads.append(json.loads(req.body.decode("utf-8")))
                return _json_resp({"choices": [{"message": {"content": "检查 QuartzBatcher。"}}]})

            refiner = OpenAICompatibleRefiner(
                cfg, resolve_credentials(cfg, env), provider_name="openrouter", env=env, transport=_transport
            )
            asr = _DummyAsr("检查 quartz batcher", env=env)
            try:
                # 4a) Local Codex Desktop task promotes general_gui -> agent + workspace + 50K chunk cache
                win_local = ForegroundWindow(801, "ChatGPT", "Refactor QuartzBatcher", bundle_id="com.openai.codex")
                r1 = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(win_local), origin_window=win_local, audio_source="winmm", dry_run=True, env=env,
                )
                self.assertTrue(r1.ok)
                self.assertEqual(r1.mode, "agent")
                assert r1.session is not None
                self.assertEqual(r1.session.session_key, "codex:tid-local-a")
                self.assertEqual(r1.session.match.matched_by, "codex_desktop_db")
                self.assertEqual(r1.session.match.cwd, _norm_real(repo_a))
                ctx1 = asr.seen_contexts[-1]
                self.assertEqual(ctx1.mode, "agent")
                self.assertIn("QuartzBatcher", ctx1.hotwords)
                self.assertIn("NebulaEngine", ctx1.hotwords)
                msgs1 = seen_payloads[-1]["messages"]  # type: ignore[index]
                self.assertNotIn("<target_app_hint", str(msgs1[-1]["content"]))
                self.assertIn("NebulaEngine.py", str(msgs1[-1]["content"]))
                offset1 = r1.session.byte_offset
                self.assertGreater(offset1, 0)
                chunks1, _ = build_refiner_request_blocks(
                    cfg, "draft1", session_key=r1.session.session_key, tracker=tracker, mode="agent"
                )
                self.assertGreaterEqual(len(chunks1), 2)

                # Turn 2 incremental append preserves sealed chunk 0
                with open(rp_local_a, "a", encoding="utf-8") as af:
                    af.write(
                        json.dumps(
                            {
                                "type": "response_item",
                                "payload": {
                                    "type": "message",
                                    "role": "user",
                                    "content": [{"type": "input_text", "text": "再核对 VortexPool 的并发锁"}],
                                },
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                r2 = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(win_local), origin_window=win_local, audio_source="winmm", dry_run=True, env=env,
                )
                self.assertTrue(r2.ok)
                assert r2.session is not None
                self.assertGreater(r2.session.byte_offset, offset1)
                self.assertIn("VortexPool", asr.seen_contexts[-1].hotwords)
                chunks2, _ = build_refiner_request_blocks(
                    cfg, "draft2", session_key=r2.session.session_key, tracker=tracker, mode="agent"
                )
                self.assertEqual(chunks2[0], chunks1[0])

                # 4b) Cold-start Codex Desktop task reuses same-repo historical Codex CLI session!
                win_cold = ForegroundWindow(802, "ChatGPT", "Cold Start Desktop Task", bundle_id="com.openai.codex")
                r_cold = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(win_cold), origin_window=win_cold, audio_source="winmm", dry_run=True, env=env,
                )
                self.assertTrue(r_cold.ok)
                self.assertEqual(r_cold.mode, "agent")
                assert r_cold.session is not None
                self.assertIn("HeliosPriorToken", asr.seen_contexts[-1].hotwords)
                prior_blk, _, _ = tracker.get_refiner_context_with_prior(r_cold.session.session_key)
                self.assertIn("HeliosPriorToken", prior_blk)

                # 4c) Cloud ChatGPT chat stays general with zero workspace/session crosstalk!
                win_cloud = ForegroundWindow(803, "ChatGPT", "Weekend Travel Plan", bundle_id="com.openai.codex")
                r_cloud = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(win_cloud), origin_window=win_cloud, audio_source="winmm", dry_run=True, env=env,
                )
                self.assertTrue(r_cloud.ok)
                self.assertEqual(r_cloud.mode, "general")
                self.assertIsNone(r_cloud.session)
                ctx_cloud = asr.seen_contexts[-1]
                self.assertEqual(ctx_cloud.mode, "general")
                self.assertNotIn("NebulaEngine", ctx_cloud.hotwords)
                self.assertNotIn("OtherTool", ctx_cloud.hotwords)
                self.assertNotIn("<target_app_hint", str(seen_payloads[-1]["messages"][-1]["content"]))  # type: ignore[index]

                # 4d) Explicit mode="general" must NOT promote even for a local Codex Desktop task
                r_forced_gen = run_pipeline_once(
                    _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                    platform=_DummyPlatform(win_local), origin_window=win_local, audio_source="winmm", dry_run=True, env=env,
                    mode="general",
                )
                self.assertTrue(r_forced_gen.ok)
                self.assertEqual(r_forced_gen.mode, "general")
                self.assertIsNone(r_forced_gen.session)

                # 4e) Concurrent writeback guard for matched_by="codex_desktop_db"
                entered_q = threading.Event()
                release_q = threading.Event()
                orig_prior_fn = tracker._get_prior_candidates_cached
                repo_a_real = os.path.realpath(str(repo_a))

                def _block_prior(cwd: str, *, scope: str = "cli"):
                    res_p = orig_prior_fn(cwd, scope=scope)
                    if os.path.realpath(cwd) == repo_a_real and not entered_q.is_set():
                        entered_q.set()
                        release_q.wait(timeout=5.0)
                    return res_p

                race_errs: list[BaseException] = []

                def _race_worker() -> None:
                    try:
                        tracker.sync_ide_session(
                            SessionMatch(
                                cli="codex",
                                session_id="tid-race-codex",
                                jsonl_path=str(rp_cold),
                                cwd=str(repo_a),
                                matched_by="codex_desktop_db",
                            ),
                            include_git_info=False,
                        )
                    except BaseException as exc:
                        race_errs.append(exc)

                with mock.patch.object(tracker, "_get_prior_candidates_cached", side_effect=_block_prior):
                    th = threading.Thread(target=_race_worker)
                    th.start()
                    self.assertTrue(entered_q.wait(timeout=5.0))
                    tracker.sync_ide_session(
                        SessionMatch(
                            cli="codex",
                            session_id="tid-race-codex",
                            jsonl_path=str(rp_cold),
                            cwd=str(repo_b),
                            matched_by="codex_desktop_db",
                        ),
                        include_git_info=False,
                    )
                    release_q.set()
                    th.join(timeout=5.0)
                self.assertEqual(race_errs, [])
                st_cx_race = tracker.get_state("codex:tid-race-codex")
                assert st_cx_race is not None
                self.assertEqual(st_cx_race.cwd, str(repo_b))
                self.assertEqual(st_cx_race.cold_start_prior_chunk, "")
                self.assertEqual(st_cx_race.cold_start_prior_hotwords, ())
            finally:
                tracker.close()

            # 5) Degradation paths:
            # 5a) Corrupt codex.db -> graceful None (no exception, no fallback to state_5)
            backup_codex_bytes = codex_db.read_bytes()
            for wal_ext in ("-wal", "-shm"):
                p_ext = codex_db.with_name(codex_db.name + wal_ext)
                if p_ext.exists():
                    p_ext.unlink()
            codex_db.write_bytes(b"corrupt sqlite header")
            self.assertIsNone(resolve_codex_desktop_session_by_title("Refactor QuartzBatcher", home=home, wsl=False))

            # 5b) Symlink codex.db -> rejected cleanly
            ext_db = tmp / "ext_codex.db"
            ext_db.write_bytes(backup_codex_bytes)
            codex_db.unlink()
            if _try_symlink(ext_db, codex_db):
                self.assertIsNone(resolve_codex_desktop_session_by_title("Refactor QuartzBatcher", home=home, wsl=False))
                codex_db.unlink()

            # 5c) codex.db absent -> falls back to state_5.sqlite (filters archived=1 & originator='codex_cli_rs')
            m_fb_desk = resolve_codex_desktop_session_by_title("Refactor QuartzBatcher", home=home, wsl=False)
            assert m_fb_desk is not None
            self.assertEqual((m_fb_desk.session_id, m_fb_desk.cwd), ("tid-local-a", _norm_real(repo_a)))
            m_fb_work = resolve_codex_desktop_session_by_title("Duplicate Local Title", home=home, wsl=False)
            assert m_fb_work is not None
            self.assertEqual(m_fb_work.session_id, "tid-dup-new")
            self.assertIsNone(resolve_codex_desktop_session_by_title("Archived Task", home=home, wsl=False))
            self.assertIsNone(resolve_codex_desktop_session_by_title("CLI Only Thread", home=home, wsl=False))
            self.assertIsNone(resolve_codex_desktop_session_by_title("Outside Rollout Trap", home=home, wsl=False))

            # 5d) state_5.sqlite missing while codex.db present -> falls back to sessions/ scan by thread_id
            codex_db.write_bytes(backup_codex_bytes)
            for wal_ext in ("", "-wal", "-shm"):
                p_st = state_db.with_name(state_db.name + wal_ext)
                if p_st.exists():
                    p_st.unlink()
            m_no_state = resolve_codex_desktop_session_by_title("Refactor QuartzBatcher", home=home, wsl=False)
            assert m_no_state is not None
            self.assertEqual((m_no_state.session_id, m_no_state.jsonl_path), ("tid-local-a", os.path.realpath(rp_local_a)))

            # 5e) Both codex.db absent and state_5.sqlite corrupt -> graceful None
            codex_db.unlink()
            state_db.write_bytes(b"corrupt state_5")
            self.assertIsNone(resolve_codex_desktop_session_by_title("Refactor QuartzBatcher", home=home, wsl=False))

    def test_codex_desktop_astra_review_regressions(self) -> None:
        """Regression tests for Astra cold review: P1 #1/#2 & P2 #3/#4/#5/#6."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "alpha-repo"
            repo_b = home / "repos" / "beta-repo"
            for r in (repo_a, repo_b):
                r.mkdir(parents=True)
            (repo_a / "AlphaCore.py").write_text("class AlphaCore: pass\n", encoding="utf-8")
            (repo_b / "BetaCore.py").write_text("class BetaCore: pass\n", encoding="utf-8")

            codex_dir = home / ".codex"
            sessions_day = codex_dir / "sessions" / "2026" / "11" / "23"
            sessions_day.mkdir(parents=True)
            sqlite_dir = codex_dir / "sqlite"
            sqlite_dir.mkdir(parents=True)
            codex_db = sqlite_dir / "codex.db"
            state_db = codex_dir / "state_5.sqlite"

            def _mk_rollout(path: Path, sid: str, cwd: str, text: str, *, source: object = "vscode") -> Path:
                path.parent.mkdir(parents=True, exist_ok=True)
                lines = [
                    json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": cwd, "source": source}}, ensure_ascii=False),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
                        },
                        ensure_ascii=False,
                    ),
                ]
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return path

            rp_newer_local = _mk_rollout(sessions_day / "rollout-tid-newer-local.jsonl", "tid-newer-local", str(repo_a), "local newer")
            rp_pfx_local = _mk_rollout(sessions_day / "rollout-tid-pfx-local.jsonl", "tid-pfx-local", str(repo_a), "prefix local")
            rp_win_plan = _mk_rollout(sessions_day / "rollout-tid-win-plan.jsonl", "tid-win-plan", str(repo_a), "win plan local")
            rp_xrepo_a = _mk_rollout(sessions_day / "rollout-tid-xrepo-a.jsonl", "tid-xrepo-a", str(repo_a), "xrepo a")
            rp_xrepo_b = _mk_rollout(sessions_day / "rollout-tid-xrepo-b.jsonl", "tid-xrepo-b", str(repo_b), "xrepo b")
            rp_drift_a = _mk_rollout(sessions_day / "rollout-tid-drift-a.jsonl", "tid-drift-a", str(repo_a), "drift thread a")
            rp_drift_b = _mk_rollout(sessions_day / "rollout-tid-drift-b.jsonl", "tid-drift-b", str(repo_b), "drift thread b")
            rp_arch_keep = _mk_rollout(sessions_day / "rollout-tid-arch-keep.jsonl", "tid-arch-keep", str(repo_a), "archived rollout")
            rp_rel_dot = _mk_rollout(sessions_day / "rollout-tid-rel-dot.jsonl", "tid-rel-dot", str(repo_a), "relative dot")
            rp_rel_sub = _mk_rollout(sessions_day / "rollout-tid-rel-sub.jsonl", "tid-rel-sub", str(repo_a), "relative sub")
            rp_file_uri = _mk_rollout(sessions_day / "rollout-tid-file-uri.jsonl", "tid-file-uri", str(repo_a), "file uri cwd")
            rp_lit_build = _mk_rollout(sessions_day / "rollout-tid-lit-build.jsonl", "tid-lit-build", str(repo_a), "literal ellipsis local")

            # P2 #4 invalid meta files
            rp_no_meta = sessions_day / "rollout-tid-no-meta.jsonl"
            rp_no_meta.write_text(
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": []}}) + "\n",
                encoding="utf-8",
            )
            rp_bad_json = sessions_day / "rollout-tid-bad-json.jsonl"
            rp_bad_json.write_text("{broken json line\n", encoding="utf-8")
            rp_id_mismatch = _mk_rollout(
                sessions_day / "rollout-tid-id-mismatch.jsonl", "tid-someone-else", str(repo_a), "wrong session id"
            )
            rp_exceeded = _mk_rollout(sessions_day / "rollout-tid-exceeded.jsonl", "tid-exceeded", str(repo_a), "exceeded")

            with contextlib.closing(sqlite3.connect(str(state_db))) as sconn:
                sconn.execute("PRAGMA journal_mode=WAL")
                sconn.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY,
                        name TEXT,
                        cwd TEXT,
                        rollout_path TEXT,
                        originator TEXT,
                        archived INTEGER DEFAULT 0,
                        recency_at_ms INTEGER,
                        updated_at INTEGER
                    )
                    """
                )
                sconn.executemany(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("tid-newer-local", "Dual Cloud Local Title", str(repo_a), str(rp_newer_local), "Codex Desktop", 0, 1_760_000_900_000, 1_760_000_900),
                        ("tid-pfx-local", "Shared Cloud Prefix Local Task", str(repo_a), str(rp_pfx_local), "Codex Desktop", 0, 1_760_000_900_000, 1_760_000_900),
                        ("tid-win-plan", "Plan — ChatGPT", str(repo_a), str(rp_win_plan), "Codex Desktop", 0, 1_760_000_900_000, 1_760_000_900),
                        ("tid-xrepo-a", "Cross Repo Ambiguous Title", str(repo_a), str(rp_xrepo_a), "Codex Desktop", 0, 1_760_000_900_000, 1_760_000_900),
                        ("tid-xrepo-b", "Cross Repo Ambiguous Title", str(repo_b), str(rp_xrepo_b), "Codex Desktop", 0, 1_760_000_100_000, 1_760_000_100),
                        ("tid-drift-a", "Optimize AlphaCore Pipeline", str(repo_a), str(rp_drift_a), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-drift-b", "Inspect BetaCore Metrics", str(repo_b), str(rp_drift_b), "Codex Desktop", 0, 1_760_000_400_000, 1_760_000_400),
                        ("tid-arch-keep", "Archived Guard Task", str(repo_a), str(rp_arch_keep), "Codex Desktop", 1, 1_760_000_500_000, 1_760_000_500),
                        ("tid-no-meta", "Missing Session Meta", str(repo_a), str(rp_no_meta), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-bad-json", "Corrupt Session Meta", str(repo_a), str(rp_bad_json), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-id-mismatch", "Mismatched Meta ID", str(repo_a), str(rp_id_mismatch), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-exceeded", "Exceeded Meta Line", str(repo_a), str(rp_exceeded), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-rel-dot", "Relative Dot CWD", ".", str(rp_rel_dot), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-rel-sub", "Relative Sub CWD", "relative/dir", str(rp_rel_sub), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-file-uri", "File URI CWD Task", repo_a.as_uri(), str(rp_file_uri), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-lit-build", "Investigate build...", str(repo_a), str(rp_lit_build), "Codex Desktop", 0, 1_760_000_900_000, 1_760_000_900),
                    ],
                )
                sconn.commit()

            with contextlib.closing(sqlite3.connect(str(codex_db))) as cconn:
                cconn.execute("PRAGMA journal_mode=WAL")
                cconn.execute(
                    """
                    CREATE TABLE local_thread_catalog (
                        thread_id TEXT,
                        display_title TEXT,
                        source_kind TEXT,
                        host_id TEXT,
                        cwd TEXT,
                        missing_candidate INTEGER DEFAULT 0,
                        source_recency_at TEXT,
                        updated_at INTEGER
                    )
                    """
                )
                cconn.executemany(
                    "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        # P1 #1(a): Local row is NEWER than cloud row with the same title -> MUST still veto!
                        ("tid-newer-local", "Dual Cloud Local Title", "codex", "local", str(repo_a), 0, "2026-11-23T12:00:00Z", 1_760_000_900),
                        ("tid-older-cloud", "Dual Cloud Local Title", "chatgpt", "chatgpt:u1", None, 0, "2026-11-23T08:00:00Z", 1_760_000_100),
                        # P1 #1(b): Truncated prefix hits both newer local and older cloud -> MUST veto!
                        ("tid-pfx-local", "Shared Cloud Prefix Local Task", "codex", "local", str(repo_a), 0, "2026-11-23T12:00:00Z", 1_760_000_900),
                        ("tid-pfx-cloud", "Shared Cloud Prefix Cloud Chat", "chatgpt", "chatgpt:u1", None, 0, "2026-11-23T08:00:00Z", 1_760_000_100),
                        # P1 #1(c): Windows raw title "Plan — ChatGPT" matches local AND stripped "Plan" matches cloud -> MUST veto!
                        ("tid-win-plan", "Plan — ChatGPT", "codex", "local", str(repo_a), 0, "2026-11-23T12:00:00Z", 1_760_000_900),
                        ("tid-cloud-plan", "Plan", "chatgpt", "chatgpt:u1", None, 0, "2026-11-23T08:00:00Z", 1_760_000_100),
                        # P1 #1(d): Cross-repo same-title ambiguity -> MUST return None!
                        ("tid-xrepo-a", "Cross Repo Ambiguous Title", "codex", "local", str(repo_a), 0, "2026-11-23T12:00:00Z", 1_760_000_900),
                        ("tid-xrepo-b", "Cross Repo Ambiguous Title", "codex", "local", str(repo_b), 0, "2026-11-23T08:00:00Z", 1_760_000_100),
                        # P1 #2 delivery drift targets
                        ("tid-drift-a", "Optimize AlphaCore Pipeline", "codex", "local", str(repo_a), 0, "2026-11-23T10:00:00Z", 1_760_000_500),
                        ("tid-drift-b", "Inspect BetaCore Metrics", "codex", "local", str(repo_b), 0, "2026-11-23T09:00:00Z", 1_760_000_400),
                        ("tid-cloud-drift", "Casual Cloud Question", "chatgpt", "chatgpt:u1", None, 0, "2026-11-23T11:00:00Z", 1_760_000_600),
                        # P2 #3 archived guard target
                        ("tid-arch-keep", "Archived Guard Task", "codex", "local", str(repo_a), 0, "2026-11-23T10:00:00Z", 1_760_000_500),
                        # P2 #4 invalid meta targets
                        ("tid-no-meta", "Missing Session Meta", "codex", "local", str(repo_a), 0, "2026-11-23T10:00:00Z", 1_760_000_500),
                        ("tid-bad-json", "Corrupt Session Meta", "codex", "local", str(repo_a), 0, "2026-11-23T10:00:00Z", 1_760_000_500),
                        ("tid-id-mismatch", "Mismatched Meta ID", "codex", "local", str(repo_a), 0, "2026-11-23T10:00:00Z", 1_760_000_500),
                        ("tid-exceeded", "Exceeded Meta Line", "codex", "local", str(repo_a), 0, "2026-11-23T10:00:00Z", 1_760_000_500),
                        # P2 #5 relative cwd & file:// URI targets
                        ("tid-rel-dot", "Relative Dot CWD", "codex", "local", ".", 0, "2026-11-23T10:00:00Z", 1_760_000_500),
                        ("tid-rel-sub", "Relative Sub CWD", "codex", "local", "relative/dir", 0, "2026-11-23T10:00:00Z", 1_760_000_500),
                        ("tid-file-uri", "File URI CWD Task", "codex", "local", repo_a.as_uri(), 0, "2026-11-23T10:00:00Z", 1_760_000_500),
                        # Merged exact+prefix cloud veto: local literal "Investigate build..." vs cloud "Investigate build failures"
                        ("tid-lit-build", "Investigate build...", "codex", "local", str(repo_a), 0, "2026-11-23T12:00:00Z", 1_760_000_900),
                        ("tid-cloud-build", "Investigate build failures", "chatgpt", "chatgpt:u1", None, 0, "2026-11-23T08:00:00Z", 1_760_000_100),
                    ],
                )
                cconn.commit()

            # --- Verify P1 #1(a)(b)(c)(d) + merged exact/prefix cloud veto ---
            self.assertIsNone(resolve_codex_desktop_session_by_title("Dual Cloud Local Title", home=home, wsl=False))
            self.assertIsNone(resolve_codex_desktop_session_by_title("Shared Cloud Prefix...", home=home, wsl=False))
            self.assertIsNone(resolve_codex_desktop_session_by_title("Plan — ChatGPT", home=home, wsl=False))
            self.assertIsNone(resolve_codex_desktop_session_by_title("Cross Repo Ambiguous Title", home=home, wsl=False))
            self.assertIsNone(resolve_codex_desktop_session_by_title("Investigate build...", home=home, wsl=False))

            # --- Verify P2 #4 (missing/corrupt/mismatched/exceeded session_meta) ---
            for bad_meta_title in ("Missing Session Meta", "Corrupt Session Meta", "Mismatched Meta ID"):
                self.assertIsNone(
                    resolve_codex_desktop_session_by_title(bad_meta_title, home=home, wsl=False),
                    msg=f"should reject {bad_meta_title}",
                )
            with mock.patch("agent_voice_input.workspace_codex._read_bounded_line", return_value=(b'{"type":"session_meta"}', True)):
                self.assertIsNone(resolve_codex_desktop_session_by_title("Exceeded Meta Line", home=home, wsl=False))

            # --- Verify P2 #5 (relative cwd rejected; file:// URI accepted) ---
            self.assertIsNone(resolve_codex_desktop_session_by_title("Relative Dot CWD", home=home, wsl=False))
            self.assertIsNone(resolve_codex_desktop_session_by_title("Relative Sub CWD", home=home, wsl=False))
            m_uri = resolve_codex_desktop_session_by_title("File URI CWD Task", home=home, wsl=False)
            assert m_uri is not None
            self.assertEqual((m_uri.session_id, m_uri.cwd), ("tid-file-uri", _norm_real(repo_a)))

            # --- Verify P1 #2 (same-window Codex Desktop pre-delivery drift check via real MacOSPlatform.deliver_text) ---
            env = {"HOME": str(home), "OPENROUTER_API_KEY": "sk-or-test", "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            cfg = Config()
            cfg.refiner.provider = "openrouter"
            rt = tmp / "rt_drift"
            rt.mkdir(mode=0o700)
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, env=env, proc_root=tmp / "noproc")
            refiner = OpenAICompatibleRefiner(
                cfg,
                resolve_credentials(cfg, env),
                provider_name="openrouter",
                env=env,
                transport=lambda _req: _json_resp({"choices": [{"message": {"content": "优化 AlphaCore 管线。"}}]}),
            )
            asr = _DummyAsr("优化 alpha core 管线", env=env)
            plat = MacOSPlatform(cfg, env=env, shim_cmd_factory=lambda: None)
            try:
                orig_win = ForegroundWindow(901, "ChatGPT", "Optimize AlphaCore Pipeline", bundle_id="com.openai.codex")
                copied_texts: list[str] = []
                pasted_texts: list[str] = []

                def _fake_copy(txt: str) -> bool:
                    copied_texts.append(txt)
                    return True

                def _fake_post_cmd_v(*_a: object, **_kw: object) -> tuple[bool, str, str]:
                    pasted_texts.append("cmd_v")
                    return True, "ok", "ChatGPT"

                # (i) Same hwnd switches to cloud ChatGPT chat -> intercepted, clipboard only, session_conflict
                cloud_fg = ForegroundWindow(901, "ChatGPT", "Casual Cloud Question", bundle_id="com.openai.codex")
                with mock.patch.object(plat, "get_foreground_window", return_value=cloud_fg), mock.patch.object(
                    plat, "_query_paste_foreground_window", return_value=cloud_fg
                ), mock.patch.object(plat, "_copy_to_clipboard", side_effect=_fake_copy), mock.patch.object(
                    plat, "beep"
                ), mock.patch.object(plat, "_post_cmd_v", side_effect=_fake_post_cmd_v):
                    res_cloud_drift = run_pipeline_once(
                        _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                        platform=plat, origin_window=orig_win, audio_source="winmm", dry_run=False, env=env,
                    )
                self.assertTrue(res_cloud_drift.ok)
                assert res_cloud_drift.paste is not None
                self.assertFalse(res_cloud_drift.paste.pasted)
                self.assertTrue(res_cloud_drift.paste.clipboard)
                self.assertEqual(res_cloud_drift.paste.reason, "session_conflict")
                sum_cd = build_pipeline_summary(1, res_cloud_drift)
                self.assertEqual(sum_cd["delivery_status"], "copied")
                self.assertEqual(sum_cd["paste_reason"], "session_conflict")
                self.assertEqual(pasted_texts, [])
                self.assertEqual(len(copied_texts), 1)

                # (ii) Same hwnd switches to ANOTHER local Codex thread -> intercepted, clipboard only, session_conflict
                other_fg = ForegroundWindow(901, "ChatGPT", "Inspect BetaCore Metrics", bundle_id="com.openai.codex")
                with mock.patch.object(plat, "get_foreground_window", return_value=other_fg), mock.patch.object(
                    plat, "_query_paste_foreground_window", return_value=other_fg
                ), mock.patch.object(plat, "_copy_to_clipboard", side_effect=_fake_copy), mock.patch.object(
                    plat, "beep"
                ), mock.patch.object(plat, "_post_cmd_v", side_effect=_fake_post_cmd_v):
                    res_other_drift = run_pipeline_once(
                        _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                        platform=plat, origin_window=orig_win, audio_source="winmm", dry_run=False, env=env,
                    )
                self.assertTrue(res_other_drift.ok)
                assert res_other_drift.paste is not None
                self.assertFalse(res_other_drift.paste.pasted)
                self.assertTrue(res_other_drift.paste.clipboard)
                self.assertEqual(res_other_drift.paste.reason, "session_conflict")
                self.assertEqual(build_pipeline_summary(2, res_other_drift)["delivery_status"], "copied")
                self.assertEqual(pasted_texts, [])

                # (iii) Same hwnd title tweaks slightly (truncated) but still resolves to SAME thread_id -> pastes normally!
                same_tid_fg = ForegroundWindow(901, "ChatGPT", "Optimize AlphaCore...", bundle_id="com.openai.codex")
                with mock.patch.object(plat, "get_foreground_window", return_value=same_tid_fg), mock.patch.object(
                    plat, "_query_paste_foreground_window", return_value=same_tid_fg
                ), mock.patch.object(plat, "_copy_to_clipboard", side_effect=_fake_copy), mock.patch.object(
                    plat, "beep"
                ), mock.patch.object(plat, "_post_cmd_v", side_effect=_fake_post_cmd_v):
                    res_same_tid = run_pipeline_once(
                        _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                        platform=plat, origin_window=orig_win, audio_source="winmm", dry_run=False, env=env,
                    )
                self.assertTrue(res_same_tid.ok)
                assert res_same_tid.paste is not None
                self.assertTrue(res_same_tid.paste.pasted)
                self.assertEqual(build_pipeline_summary(3, res_same_tid)["delivery_status"], "pasted")
                self.assertEqual(len(pasted_texts), 1)

                # (iv) Sampling exception during verification -> conservatively falls back to copied/focus_changed!
                with mock.patch.object(
                    plat, "_query_paste_foreground_window", side_effect=RuntimeError("AX timeout")
                ), mock.patch.object(plat, "_copy_to_clipboard", side_effect=_fake_copy), mock.patch.object(
                    plat, "beep"
                ), mock.patch.object(plat, "_post_cmd_v", side_effect=_fake_post_cmd_v):
                    res_sample_err = run_pipeline_once(
                        _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                        platform=plat, origin_window=orig_win, audio_source="winmm", dry_run=False, env=env,
                    )
                self.assertTrue(res_sample_err.ok)
                assert res_sample_err.paste is not None
                self.assertFalse(res_sample_err.paste.pasted)
                self.assertTrue(res_sample_err.paste.clipboard)
                self.assertEqual(res_sample_err.paste.reason, "focus_changed")
                self.assertEqual(build_pipeline_summary(4, res_sample_err)["delivery_status"], "copied")
                self.assertEqual(len(pasted_texts), 1)

                # (v) Window switches from local Codex thread -> cloud ChatGPT DURING key-release wait -> post-wait check intercepts!
                from agent_voice_input import platform_macos as _pmac

                fg_seq = iter([orig_win, cloud_fg])
                key_seq = iter([True, False])
                with mock.patch.object(
                    plat,
                    "_query_paste_foreground_window",
                    side_effect=lambda *, deadline=None: next(fg_seq),
                ) as mock_fg, mock.patch.object(plat, "_has_managed_shim", return_value=True), mock.patch.object(
                    plat,
                    "_query_shim_key_state",
                    side_effect=lambda *, immediate=False, timeout_sec=0.8, deadline=None: next(key_seq),
                ) as mock_ks, mock.patch(
                    "agent_voice_input.platform_macos.invoke_same_window_verifier",
                    wraps=_pmac.invoke_same_window_verifier,
                ) as mock_verify, mock.patch.object(plat, "_flush_shim_events"), mock.patch.object(
                    plat, "_shim_supports_paste_clip", return_value=False
                ), mock.patch.object(plat, "_copy_to_clipboard", side_effect=_fake_copy), mock.patch.object(
                    plat, "beep"
                ), mock.patch.object(plat, "_post_cmd_v", side_effect=_fake_post_cmd_v):
                    res_key_wait_drift = run_pipeline_once(
                        _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                        platform=plat, origin_window=orig_win, audio_source="winmm", dry_run=False, env=env,
                    )
                self.assertTrue(res_key_wait_drift.ok)
                assert res_key_wait_drift.paste is not None
                self.assertFalse(res_key_wait_drift.paste.pasted)
                self.assertTrue(res_key_wait_drift.paste.clipboard)
                self.assertEqual(res_key_wait_drift.paste.reason, "session_conflict")
                self.assertEqual(build_pipeline_summary(5, res_key_wait_drift)["delivery_status"], "copied")
                self.assertEqual(len(pasted_texts), 1)
                self.assertEqual(mock_fg.call_count, 2)
                self.assertEqual(mock_ks.call_count, 2)
                self.assertEqual(mock_verify.call_count, 2)

                # (vi) Real WslPlatform.deliver_text: empty ForegroundWindow(hwnd=0, process="", title="")
                # MUST fail closed via _make_codex_desktop_same_window_verifier and send force_clipboard_only=True
                wsl_plat = WslPlatform(cfg, env=env, shim_cmd_factory=lambda: ["true"])
                try:
                    wsl_rpcs: list[dict[str, object]] = []

                    def _fake_wsl_rpc(
                        req: dict[str, object],
                        timeout_sec: float = 5.0,
                        *,
                        deadline: float | None = None,
                        raise_not_sent: bool = False,
                    ) -> dict[str, object]:
                        del timeout_sec, deadline, raise_not_sent
                        wsl_rpcs.append(dict(req))
                        return {"pasted": False, "clipboard": True, "reason": "focus_changed", "fg_process": ""}

                    orig_wsl_win = ForegroundWindow(901, "ChatGPT.exe", "Optimize AlphaCore Pipeline")
                    with mock.patch.object(
                        wsl_plat, "get_foreground_window", return_value=ForegroundWindow(hwnd=0, process="", title="")
                    ), mock.patch.object(wsl_plat, "_dispatch_paste_rpc", side_effect=_fake_wsl_rpc):
                        res_wsl_empty = run_pipeline_once(
                            _voiced_wav(), cfg=cfg, tracker=tracker, asr_provider=asr, refiner=refiner,
                            platform=wsl_plat, origin_window=orig_wsl_win, audio_source="winmm", dry_run=False, env=env,
                        )
                    self.assertTrue(res_wsl_empty.ok)
                    assert res_wsl_empty.paste is not None
                    self.assertFalse(res_wsl_empty.paste.pasted)
                    self.assertTrue(res_wsl_empty.paste.clipboard)
                    self.assertEqual(res_wsl_empty.paste.reason, "focus_changed")
                    self.assertEqual(len(wsl_rpcs), 1)
                    self.assertEqual(wsl_rpcs[0].get("cmd"), "paste")
                    self.assertIs(wsl_rpcs[0].get("force_clipboard_only"), True)
                finally:
                    wsl_plat.close()
            finally:
                plat.close()
                tracker.close()

            # --- Verify P2 #3 (state_5.sqlite present-but-unverifiable MUST NOT bypass archived=1) ---
            state_backup = state_db.read_bytes()
            for ext in ("-wal", "-shm"):
                p_ext = state_db.with_name(state_db.name + ext)
                if p_ext.exists():
                    p_ext.unlink()

            # (3a) Locked state_5.sqlite (OperationalError) -> None
            orig_open_ro = __import__("agent_voice_input.workspace_ctx", fromlist=["_open_readonly_sqlite"])._open_readonly_sqlite

            class _LockedConn:
                def execute(self, *_a: object, **_kw: object):
                    raise sqlite3.OperationalError("database is locked")

                def close(self) -> None:
                    pass

            with mock.patch(
                "agent_voice_input.workspace_ctx._open_readonly_sqlite",
                side_effect=lambda dbp, *, wsl: _LockedConn() if dbp.name == "state_5.sqlite" else orig_open_ro(dbp, wsl=wsl),
            ):
                self.assertIsNone(resolve_codex_desktop_session_by_title("Archived Guard Task", home=home, wsl=False))

            # (3b) Corrupt state_5.sqlite -> None (never falls back to sessions/ scan to resurrect archived=1!)
            state_db.write_bytes(b"corrupt state_5 bytes")
            self.assertIsNone(resolve_codex_desktop_session_by_title("Archived Guard Task", home=home, wsl=False))

            # (3c) state_5.sqlite missing 'archived' column -> None
            state_db.unlink()
            with contextlib.closing(sqlite3.connect(str(state_db))) as no_arch_conn:
                no_arch_conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, name TEXT, cwd TEXT, rollout_path TEXT, originator TEXT)")
                no_arch_conn.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?)",
                    ("tid-arch-keep", "Archived Guard Task", str(repo_a), str(rp_arch_keep), "Codex Desktop"),
                )
                no_arch_conn.commit()
            self.assertIsNone(resolve_codex_desktop_session_by_title("Archived Guard Task", home=home, wsl=False))

            # Restore valid state_5.sqlite
            state_db.write_bytes(state_backup)

            # --- Verify P1 #1(e) & missing source_kind fail-closed & P2 #5 on state_5.sqlite fallback ---
            # codex.db exists but locked/corrupt -> MUST NOT fall back to state_5.sqlite
            with mock.patch(
                "agent_voice_input.workspace_ctx._open_readonly_sqlite",
                side_effect=lambda dbp, *, wsl: _LockedConn() if dbp.name == "codex.db" else orig_open_ro(dbp, wsl=wsl),
            ):
                self.assertIsNone(resolve_codex_desktop_session_by_title("Optimize AlphaCore Pipeline", home=home, wsl=False))

            # codex.db missing required 'source_kind' column -> fail-closed None (never falls back to state_5.sqlite!)
            for ext in ("", "-wal", "-shm"):
                p_c = codex_db.with_name(codex_db.name + ext)
                if p_c.exists():
                    p_c.unlink()
            with contextlib.closing(sqlite3.connect(str(codex_db))) as no_sk_conn:
                no_sk_conn.execute(
                    "CREATE TABLE local_thread_catalog (thread_id TEXT, display_title TEXT, host_id TEXT, cwd TEXT)"
                )
                no_sk_conn.execute(
                    "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?)",
                    ("tid-drift-a", "Optimize AlphaCore Pipeline", "local", str(repo_a)),
                )
                no_sk_conn.commit()
            self.assertIsNone(resolve_codex_desktop_session_by_title("Optimize AlphaCore Pipeline", home=home, wsl=False))

            # Remove codex.db -> state_5.sqlite fallback also rejects relative cwd "." / "relative/dir" & cross-repo dup
            for ext in ("", "-wal", "-shm"):
                p_c = codex_db.with_name(codex_db.name + ext)
                if p_c.exists():
                    p_c.unlink()
            self.assertIsNone(resolve_codex_desktop_session_by_title("Relative Dot CWD", home=home, wsl=False))
            self.assertIsNone(resolve_codex_desktop_session_by_title("Relative Sub CWD", home=home, wsl=False))
            self.assertIsNone(resolve_codex_desktop_session_by_title("Cross Repo Ambiguous Title", home=home, wsl=False))

            # --- Verify P2 #6: concurrent repo A -> repo B cold-start prior read-back isolation ---
            _mk_rollout(
                codex_dir / "sessions" / "2026" / "11" / "21" / "rollout-prior-a.jsonl",
                "tid-prior-a",
                str(repo_a),
                "Inspect AlphaOnlyPriorToken " + ("a" * 3500),
                source="cli",
            )
            # Ensure >= 4 turns for sweet-spot prior in both repo_a and repo_b
            for p_file, sid_p, cwd_p, tok_p in (
                (codex_dir / "sessions" / "2026" / "11" / "21" / "rollout-prior-a.jsonl", "tid-prior-a", str(repo_a), "AlphaOnlyPriorToken"),
                (codex_dir / "sessions" / "2026" / "11" / "21" / "rollout-prior-b.jsonl", "tid-prior-b", str(repo_b), "BetaOnlyPriorToken"),
            ):
                p_file.parent.mkdir(parents=True, exist_ok=True)
                p_lines = [
                    json.dumps({"type": "session_meta", "payload": {"id": sid_p, "cwd": cwd_p, "source": "cli"}}),
                    *[
                        json.dumps(
                            {
                                "type": "response_item",
                                "payload": {
                                    "type": "message",
                                    "role": r,
                                    "content": [{"type": "input_text" if r == "user" else "output_text", "text": f"{tok_p} " + ("z" * 1000)}],
                                },
                            }
                        )
                        for r in ("user", "assistant", "user", "assistant")
                    ],
                ]
                p_file.write_text("\n".join(p_lines) + "\n", encoding="utf-8")

            tracker_ab = SessionTracker(
                home_dir=home, runtime_dir=tmp / "rt_ab", env=env, proc_root=tmp / "noproc", cold_start_fallback="auto"
            )
            try:
                a_entered = threading.Event()
                a_release = threading.Event()
                orig_prior = tracker_ab._get_prior_candidates_cached

                def _interleaved_prior(cwd: str, *, scope: str = "cli"):
                    res_p = orig_prior(cwd, scope=scope)
                    if os.path.realpath(cwd) == os.path.realpath(repo_a):
                        a_entered.set()
                        a_release.wait(timeout=5.0)
                    return res_p

                snap_a_box: list[object] = []
                err_box: list[BaseException] = []

                def _thread_a() -> None:
                    try:
                        snap_a_box.append(
                            tracker_ab.sync_ide_session(
                                SessionMatch(
                                    cli="codex",
                                    session_id="tid-ab-race",
                                    jsonl_path=str(rp_drift_a),
                                    cwd=str(repo_a),
                                    matched_by="codex_desktop_db",
                                ),
                                include_git_info=False,
                            )
                        )
                    except BaseException as exc:
                        err_box.append(exc)

                with mock.patch.object(tracker_ab, "_get_prior_candidates_cached", side_effect=_interleaved_prior):
                    th_a = threading.Thread(target=_thread_a)
                    th_a.start()
                    self.assertTrue(a_entered.wait(timeout=5.0))
                    # Thread B switches same session_key to repo_b and populates BetaOnlyPriorToken
                    snap_b = tracker_ab.sync_ide_session(
                        SessionMatch(
                            cli="codex",
                            session_id="tid-ab-race",
                            jsonl_path=str(rp_drift_a),
                            cwd=str(repo_b),
                            matched_by="codex_desktop_db",
                        ),
                        include_git_info=False,
                    )
                    self.assertIn("BetaOnlyPriorToken", snap_b.hotwords)
                    a_release.set()
                    th_a.join(timeout=5.0)

                self.assertEqual(err_box, [])
                self.assertEqual(len(snap_a_box), 1)
                snap_a = snap_a_box[0]
                self.assertEqual(snap_a.match.cwd, str(repo_a))  # type: ignore[attr-defined]
                self.assertNotIn("BetaOnlyPriorToken", snap_a.hotwords)  # type: ignore[attr-defined]
                st_ab = tracker_ab.get_state("codex:tid-ab-race")
                assert st_ab is not None
                self.assertEqual(st_ab.cold_start_prior_cwd, _norm_real(repo_b))

                # P2 #6 non-destructive read-back: stale repo_a read returns "" WITHOUT clearing repo_b's cached prior!
                stale_prior_a, _, _ = tracker_ab.get_refiner_context_with_prior(
                    "codex:tid-ab-race", workspace_cwd=str(repo_a)
                )
                self.assertEqual(stale_prior_a, "")
                self.assertFalse(st_ab.cold_start_prior_retired)
                self.assertIn("BetaOnlyPriorToken", st_ab.cold_start_prior_hotwords)
                fresh_prior_b, _, _ = tracker_ab.get_refiner_context_with_prior(
                    "codex:tid-ab-race", workspace_cwd=str(repo_b)
                )
                self.assertIn("BetaOnlyPriorToken", fresh_prior_b)
            finally:
                tracker_ab.close()

    def test_batch1_agy_cross_repo_disambiguation_and_ann_mtime_ranking(self) -> None:
        """P1-B4a/b: AGY 2.0 cross-repo ambiguity fails closed; same-repo ranks by max(ann_mtime, db_lmt, tp_mtime)."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "proj-a"
            repo_b = home / "repos" / "proj-b"
            for d in (repo_a, repo_b):
                d.mkdir(parents=True)
            ide_root = home / ".gemini" / "antigravity"
            ide_brain = ide_root / "brain"
            db_path = ide_root / "conversation_summaries.db"
            base_t = 1_795_424_400.0  # 2026-11-23T09:00:00Z

            def _write_pb(cid: str, mtime: float) -> None:
                p = ide_root / "annotations" / f"{cid}.pbtxt"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("viewed {}\n", encoding="utf-8")
                os.utime(p, (mtime, mtime))

            def _mk_sess(cid: str, mtime: float) -> None:
                _write_agy_brain_session(
                    ide_brain,
                    cid,
                    [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>{cid}</USER_REQUEST>"}],
                    mtime=mtime,
                )

            # 1) Cross-repo exact duplicate & truncated prefix collision -> MUST return None
            _mk_sess("cid-xrepo-a", base_t + 100)
            _mk_sess("cid-xrepo-b", base_t + 10)
            _write_pb("cid-xrepo-a", base_t + 500)
            _mk_sess("cid-xpfx-a", base_t + 100)
            _mk_sess("cid-xpfx-b", base_t + 10)
            # 2) Ambiguous local vs empty workspace & remote-only vs remote-only -> MUST return None
            _mk_sess("cid-mix-local", base_t + 100)
            _mk_sess("cid-mix-empty", base_t + 10)
            _mk_sess("cid-rem-1", base_t + 100)
            _mk_sess("cid-rem-2", base_t + 10)
            # 3) Same-repo: old session WITH annotation vs brand-new session WITHOUT annotation -> new wins!
            _mk_sess("cid-same-old-ann", base_t + 10)
            _write_pb("cid-same-old-ann", base_t + 20)
            _mk_sess("cid-same-new-noann", base_t + 500)
            # 4) Same-repo equal db_lmt/tp_mtime: recently viewed annotation wins tiebreak
            _mk_sess("cid-tie-plain", base_t + 300)
            _mk_sess("cid-tie-ann", base_t + 300)
            _write_pb("cid-tie-ann", base_t + 300)
            # 5) Both empty workspace -> allowed to rank by latest real activity
            _mk_sess("cid-empty-old", base_t + 10)
            _write_pb("cid-empty-old", base_t + 20)
            _mk_sess("cid-empty-new", base_t + 400)

            rows = [
                ("cid-xrepo-a", "Cross Repo Exact Dup", json.dumps([repo_a.as_uri()]), "2026-11-23T09:01:40Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-xrepo-b", "Cross Repo Exact Dup", json.dumps([repo_b.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-xpfx-a", "Shared Prefix Cross Repo Alpha", json.dumps([repo_a.as_uri()]), "2026-11-23T09:01:40Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-xpfx-b", "Shared Prefix Cross Repo Beta", json.dumps([repo_b.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-mix-local", "Mixed Local Empty Dup", json.dumps([repo_a.as_uri()]), "2026-11-23T09:01:40Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-mix-empty", "Mixed Local Empty Dup", "", "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-rem-1", "Two Remote Only Dup", json.dumps(["vscode-remote://ssh-remote+box1/srv/a"]), "2026-11-23T09:01:40Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-rem-2", "Two Remote Only Dup", json.dumps(["vscode-remote://ssh-remote+box2/srv/b"]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-same-old-ann", "Same Repo Old Ann Vs New", json.dumps([repo_a.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-same-new-noann", "Same Repo Old Ann Vs New", json.dumps([repo_a.as_uri()]), "2026-11-23T09:08:20Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-tie-plain", "Same Repo Tiebreak", json.dumps([repo_a.as_uri()]), "2026-11-23T09:05:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-tie-ann", "Same Repo Tiebreak", json.dumps([repo_a.as_uri()]), "2026-11-23T09:05:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-empty-old", "Both Empty Workspace", "", "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("cid-empty-new", "Both Empty Workspace", "", "2026-11-23T09:06:40Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
            ]
            db_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        source TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        agent_name TEXT
                    )
                    """
                )
                conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
                conn.commit()

            env = {"HOME": str(home), "WSL_DISTRO_NAME": ""}
            self.assertIsNone(resolve_antigravity_ide_session_by_title("Cross Repo Exact Dup", home=home, wsl=False, env=env))
            self.assertIsNone(resolve_antigravity_ide_session_by_title("Shared Prefix Cross Repo...", home=home, wsl=False, env=env))
            self.assertIsNone(resolve_antigravity_ide_session_by_title("Mixed Local Empty Dup", home=home, wsl=False, env=env))
            self.assertIsNone(resolve_antigravity_ide_session_by_title("Two Remote Only Dup", home=home, wsl=False, env=env))

            m_new = resolve_antigravity_ide_session_by_title("Same Repo Old Ann Vs New", home=home, wsl=False, env=env)
            assert m_new is not None
            self.assertEqual((m_new.session_id, m_new.cwd), ("cid-same-new-noann", _norm_real(repo_a)))

            m_tie = resolve_antigravity_ide_session_by_title("Same Repo Tiebreak", home=home, wsl=False, env=env)
            assert m_tie is not None
            self.assertEqual(m_tie.session_id, "cid-tie-ann")

            m_emp = resolve_antigravity_ide_session_by_title("Both Empty Workspace", home=home, wsl=False, env=env)
            assert m_emp is not None
            self.assertEqual((m_emp.session_id, m_emp.cwd), ("cid-empty-new", ""))

    def test_batch1_agy_prior_db_read_failure_fails_closed(self) -> None:
        """P1-B5: Present-but-unreadable conversation_summaries.db skips legacy brain/ fallback for that root."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "proj-a"
            repo_a.mkdir(parents=True)
            ide_root = home / ".gemini" / "antigravity"
            ide_brain = ide_root / "brain"
            ide2_root = home / ".gemini" / "antigravity-ide"
            ide2_brain = ide2_root / "brain"
            db_path = ide_root / "conversation_summaries.db"
            base_t = 1_795_424_400.0

            rich_turns = [
                {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Inspect VetoLeakToken " + ("a" * 1600)},
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Updated VetoLeakToken " + ("b" * 1600)},
                {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Verify VetoLeakToken2 " + ("c" * 800)},
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done VetoLeakToken2 " + ("d" * 800)},
            ]
            _write_agy_brain_session(ide_brain, "cid-legacy-veto", rich_turns, mtime=base_t - 10, workspace_uris=[repo_a.as_uri()])
            _write_agy_brain_session(ide2_brain, "cid-other-root", rich_turns, mtime=base_t - 20, workspace_uris=[repo_a.as_uri()])

            env = {"HOME": str(home), "WSL_DISTRO_NAME": ""}
            # DB absent -> both roots discover via legacy brain/
            cands_no_db = discover_antigravity_ide_prior_sessions(str(repo_a), home=home, wsl=False, env=env)
            self.assertEqual({c["session_id"] for c in cands_no_db}, {"cid-legacy-veto", "cid-other-root"})

            # 1) Corrupt DB -> root 1 fails closed (never resurrects cid-legacy-veto), root 2 unaffected
            db_path.write_bytes(b"corrupt sqlite bytes")
            cands_corrupt = discover_antigravity_ide_prior_sessions(str(repo_a), home=home, wsl=False, env=env)
            self.assertEqual({c["session_id"] for c in cands_corrupt}, {"cid-other-root"})

            # 2) Missing required conversation_id column -> root 1 fails closed
            db_path.unlink()
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute("CREATE TABLE conversation_summaries (title TEXT)")
                conn.commit()
            cands_bad_schema = discover_antigravity_ide_prior_sessions(str(repo_a), home=home, wsl=False, env=env)
            self.assertEqual({c["session_id"] for c in cands_bad_schema}, {"cid-other-root"})

            # 3) Locked DB (OperationalError on query) -> root 1 fails closed
            class _LockedConn:
                def execute(self, *_a: object, **_kw: object):
                    raise sqlite3.OperationalError("database is locked")

                def close(self) -> None:
                    pass

            with mock.patch(
                "agent_voice_input.workspace_agy.open_readonly_sqlite",
                side_effect=lambda *_a, **_kw: contextlib.nullcontext(_LockedConn()),
            ):
                cands_locked = discover_antigravity_ide_prior_sessions(str(repo_a), home=home, wsl=False, env=env)
            self.assertEqual({c["session_id"] for c in cands_locked}, {"cid-other-root"})

            # 4) Symlink DB -> root 1 fails closed
            ext_db = tmp / "ext.db"
            ext_db.write_bytes(b"")
            db_path.unlink()
            if _try_symlink(ext_db, db_path):
                cands_symlink = discover_antigravity_ide_prior_sessions(str(repo_a), home=home, wsl=False, env=env)
                self.assertEqual({c["session_id"] for c in cands_symlink}, {"cid-other-root"})

    def test_batch1_wsl_uri_percent2b_distro_check_codex_archived_and_tight_dash(self) -> None:
        """P1-B6a/b (wsl%2B + distro check), Codex archived multi-cand filtering, and P2-bridge-misc (c) tight-dash strip."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "proj-a"
            repo_a.mkdir(parents=True)

            # --- Part A: WSL vscode-remote://wsl%2B<distro> decoding & WSL_DISTRO_NAME check ---
            ide_root = home / ".gemini" / "antigravity"
            ide_brain = ide_root / "brain"
            agy_db = ide_root / "conversation_summaries.db"
            base_t = 1_795_424_400.0
            rich_turns = [
                {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Inspect WslDistroToken " + ("a" * 1600)},
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Updated WslDistroToken " + ("b" * 1600)},
                {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Verify WslDistroToken2 " + ("c" * 800)},
                {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done WslDistroToken2 " + ("d" * 800)},
            ]
            for cid in ("cid-enc-u", "cid-other-d", "cid-empty-d"):
                _write_agy_brain_session(ide_brain, cid, rich_turns, mtime=base_t)

            agy_db.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(str(agy_db))) as conn:
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        source TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        agent_name TEXT
                    )
                    """
                )
                conn.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("cid-enc-u", "Encoded Ubuntu URI", json.dumps([f"vscode-remote://wsl%2BUbuntu{repo_a}"]), "2026-11-23T09:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-other-d", "Other Distro URI", json.dumps([f"vscode-remote://wsl%2BDebian{repo_a}"]), "2026-11-23T09:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-empty-d", "Empty Distro URI", json.dumps([f"vscode-remote://wsl%2B{repo_a}"]), "2026-11-23T09:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ],
                )
                conn.commit()

            env_ubuntu = {"HOME": str(home), "WSL_DISTRO_NAME": "ubuntu"}
            env_unset = {"HOME": str(home), "WSL_DISTRO_NAME": ""}
            if os.name != "nt":
                m_enc = resolve_antigravity_ide_session_by_title("Encoded Ubuntu URI", home=home, wsl=True, env=env_ubuntu)
                assert m_enc is not None
                self.assertEqual(m_enc.cwd, os.path.realpath(repo_a))

                m_other_d = resolve_antigravity_ide_session_by_title("Other Distro URI", home=home, wsl=True, env=env_ubuntu)
                assert m_other_d is not None
                self.assertEqual(m_other_d.cwd, "")

                m_empty_d = resolve_antigravity_ide_session_by_title("Empty Distro URI", home=home, wsl=True, env=env_ubuntu)
                assert m_empty_d is not None
                self.assertEqual(m_empty_d.cwd, "")

                # Unset WSL_DISTRO_NAME remains backward-compatible
                m_compat = resolve_antigravity_ide_session_by_title("Encoded Ubuntu URI", home=home, wsl=True, env=env_unset)
                assert m_compat is not None
                self.assertEqual(m_compat.cwd, os.path.realpath(repo_a))

                # Prior scan also enforces distro match
                priors_u = discover_antigravity_ide_prior_sessions(str(repo_a), home=home, wsl=True, env=env_ubuntu)
                self.assertEqual([c["session_id"] for c in priors_u], ["cid-enc-u"])

            # --- Part B: Codex same-repo duplicate archived filtering & WSL distro URI & tight-dash suffix ---
            codex_dir = home / ".codex"
            sessions_day = codex_dir / "sessions" / "2026" / "11" / "23"
            sessions_day.mkdir(parents=True)
            sqlite_dir = codex_dir / "sqlite"
            sqlite_dir.mkdir(parents=True)
            codex_db = sqlite_dir / "codex.db"
            state_db = codex_dir / "state_5.sqlite"

            def _mk_rollout(sid: str) -> Path:
                p = sessions_day / f"rollout-{sid}.jsonl"
                p.write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": str(repo_a), "source": "vscode"}}) + "\n"
                    + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": sid}]}}) + "\n",
                    encoding="utf-8",
                )
                return p

            rp_arch_new = _mk_rollout("tid-arch-new")
            rp_act_mid = _mk_rollout("tid-act-mid")
            rp_act_old = _mk_rollout("tid-act-old")
            rp_all_arch1 = _mk_rollout("tid-all-arch-1")
            rp_all_arch2 = _mk_rollout("tid-all-arch-2")
            rp_cloud_act = _mk_rollout("tid-cloud-act")
            rp_cloud_arch = _mk_rollout("tid-cloud-arch")
            rp_wsl_ok = _mk_rollout("tid-wsl-ok")
            rp_wsl_bad = _mk_rollout("tid-wsl-bad")
            rp_tight = _mk_rollout("tid-tight-dash")

            with contextlib.closing(sqlite3.connect(str(state_db))) as sconn:
                sconn.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY,
                        name TEXT,
                        cwd TEXT,
                        rollout_path TEXT,
                        originator TEXT,
                        archived INTEGER DEFAULT 0,
                        recency_at_ms INTEGER,
                        updated_at INTEGER
                    )
                    """
                )
                sconn.executemany(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("tid-arch-new", "Dup With Archived", str(repo_a), str(rp_arch_new), "Codex Desktop", 1, 1_760_000_900_000, 1_760_000_900),
                        ("tid-act-mid", "Dup With Archived", str(repo_a), str(rp_act_mid), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-act-old", "Dup With Archived", str(repo_a), str(rp_act_old), "Codex Desktop", 0, 1_760_000_100_000, 1_760_000_100),
                        ("tid-all-arch-1", "All Archived Dup", str(repo_a), str(rp_all_arch1), "Codex Desktop", 1, 1_760_000_900_000, 1_760_000_900),
                        ("tid-all-arch-2", "All Archived Dup", str(repo_a), str(rp_all_arch2), "Codex Desktop", 1, 1_760_000_500_000, 1_760_000_500),
                        ("tid-cloud-act", "Cloud Veto With Arch", str(repo_a), str(rp_cloud_act), "Codex Desktop", 0, 1_760_000_900_000, 1_760_000_900),
                        ("tid-cloud-arch", "Cloud Veto With Arch", str(repo_a), str(rp_cloud_arch), "Codex Desktop", 1, 1_760_000_500_000, 1_760_000_500),
                        ("tid-wsl-ok", "Codex WSL Good Distro", f"vscode-remote://wsl%2BUbuntu{repo_a}", str(rp_wsl_ok), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-wsl-bad", "Codex WSL Bad Distro", f"vscode-remote://wsl%2BDebian{repo_a}", str(rp_wsl_bad), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                        ("tid-tight-dash", "Fix Parser", str(repo_a), str(rp_tight), "Codex Desktop", 0, 1_760_000_500_000, 1_760_000_500),
                    ],
                )
                sconn.commit()

            with contextlib.closing(sqlite3.connect(str(codex_db))) as cconn:
                cconn.execute(
                    """
                    CREATE TABLE local_thread_catalog (
                        thread_id TEXT,
                        display_title TEXT,
                        source_kind TEXT,
                        host_id TEXT,
                        cwd TEXT,
                        missing_candidate INTEGER DEFAULT 0,
                        source_recency_at TEXT,
                        updated_at INTEGER
                    )
                    """
                )
                cconn.executemany(
                    "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("tid-arch-new", "Dup With Archived", "codex", "local", str(repo_a), 0, "2026-11-23T12:00:00Z", 1_760_000_900),
                        ("tid-act-mid", "Dup With Archived", "codex", "local", str(repo_a), 0, "2026-11-23T11:00:00Z", 1_760_000_500),
                        ("tid-act-old", "Dup With Archived", "codex", "local", str(repo_a), 0, "2026-11-23T10:00:00Z", 1_760_000_100),
                        ("tid-all-arch-1", "All Archived Dup", "codex", "local", str(repo_a), 0, "2026-11-23T12:00:00Z", 1_760_000_900),
                        ("tid-all-arch-2", "All Archived Dup", "codex", "local", str(repo_a), 0, "2026-11-23T11:00:00Z", 1_760_000_500),
                        ("tid-cloud-act", "Cloud Veto With Arch", "codex", "local", str(repo_a), 0, "2026-11-23T12:00:00Z", 1_760_000_900),
                        ("tid-cloud-arch", "Cloud Veto With Arch", "codex", "local", str(repo_a), 0, "2026-11-23T11:00:00Z", 1_760_000_500),
                        ("tid-cloud-row", "Cloud Veto With Arch", "chatgpt", "chatgpt:u1", None, 0, "2026-11-23T08:00:00Z", 1_760_000_050),
                        ("tid-wsl-ok", "Codex WSL Good Distro", "codex", "local", f"vscode-remote://wsl%2BUbuntu{repo_a}", 0, "2026-11-23T11:00:00Z", 1_760_000_500),
                        ("tid-wsl-bad", "Codex WSL Bad Distro", "codex", "local", f"vscode-remote://wsl%2BDebian{repo_a}", 0, "2026-11-23T11:00:00Z", 1_760_000_500),
                        ("tid-tight-dash", "Fix Parser", "codex", "local", str(repo_a), 0, "2026-11-23T11:00:00Z", 1_760_000_500),
                    ],
                )
                cconn.commit()

            # Same-repo duplicate with newer archived=1 -> skips archived and picks active tid-act-mid!
            m_act = resolve_codex_desktop_session_by_title("Dup With Archived", home=home, wsl=False, env=env_unset)
            assert m_act is not None
            self.assertEqual(m_act.session_id, "tid-act-mid")

            # All archived -> None
            self.assertIsNone(resolve_codex_desktop_session_by_title("All Archived Dup", home=home, wsl=False, env=env_unset))

            # Cloud veto still blocks even with archived siblings
            self.assertIsNone(resolve_codex_desktop_session_by_title("Cloud Veto With Arch", home=home, wsl=False, env=env_unset))

            # Codex WSL %2B + distro match
            if os.name != "nt":
                m_cx_wsl = resolve_codex_desktop_session_by_title("Codex WSL Good Distro", home=home, wsl=True, env=env_ubuntu)
                assert m_cx_wsl is not None
                self.assertEqual((m_cx_wsl.session_id, m_cx_wsl.cwd), ("tid-wsl-ok", os.path.realpath(repo_a)))
                self.assertIsNone(resolve_codex_desktop_session_by_title("Codex WSL Bad Distro", home=home, wsl=True, env=env_ubuntu))

            # Tight-dash Windows Codex title stripping ("Fix Parser-Codex", "Fix Parser—Codex", "Fix Parser–Codex", "Fix Parser-ChatGPT")
            for tight_title in ("Fix Parser-Codex", "Fix Parser\u2014Codex", "Fix Parser\u2013Codex", "Fix Parser-ChatGPT"):
                self.assertTrue(is_codex_desktop_window(ForegroundWindow(1, "Codex.exe", tight_title)))
                m_td = resolve_codex_desktop_session_by_title(tight_title, home=home, wsl=False, env=env_unset)
                assert m_td is not None, f"failed to strip tight-dash title {tight_title!r}"
                self.assertEqual(m_td.session_id, "tid-tight-dash")

            # IDE parser must NOT strip hyphenated folder names like "claude-code"
            self.assertEqual(
                parse_ide_window_title(ForegroundWindow(2, "Code.exe", "app.py — claude-code — Visual Studio Code")),
                IdeTitleInfo(root_name="claude-code"),
            )

    def test_r2_agy_title_no_transcript_multiroots_db_failclosed_legacy_wsl_uri_and_git_env(self) -> None:
        """R2 polish regressions: AGY full-row veto/multi-root set/DB fail-closed, legacy wsl%2B URI, and git env isolation."""
        from agent_voice_input.workspace_agy import (
            _AGY_REMOTE_URI_SENTINEL,
            _decode_agy_uri_or_path,
            _query_agy_ide_db_title_rows,
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "proj-a"
            repo_b = home / "repos" / "proj-b"
            repo_c = home / "repos" / "proj-c"
            for d in (repo_a, repo_b, repo_c):
                d.mkdir(parents=True)
            ide_root = home / ".gemini" / "antigravity"
            ide_brain = ide_root / "brain"
            ide2_root = home / ".gemini" / "antigravity-ide"
            ide2_brain = ide2_root / "brain"
            db_path = ide_root / "conversation_summaries.db"
            db2_path = ide2_root / "conversation_summaries.db"
            base_t = 1_795_424_400.0

            def _mk_sess(broot: Path, cid: str, mtime: float, **kw: object) -> Path:
                return _write_agy_brain_session(
                    broot,
                    cid,
                    [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>{cid}</USER_REQUEST>"}],
                    mtime=mtime,
                    **kw,  # type: ignore[arg-type]
                )

            def _write_db(path: Path, rows: list[tuple[object, ...]]) -> None:
                path.parent.mkdir(parents=True, exist_ok=True)
                with contextlib.closing(sqlite3.connect(str(path))) as conn:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS conversation_summaries (
                            conversation_id TEXT PRIMARY KEY,
                            title TEXT,
                            workspace_uris TEXT,
                            last_modified_time TEXT,
                            source TEXT,
                            parent_conversation_id TEXT,
                            nesting_depth INTEGER,
                            agent_name TEXT
                        )
                        """
                    )
                    conn.execute("DELETE FROM conversation_summaries")
                    conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
                    conn.commit()

            # --- Item 1: No-transcript cross-repo veto, multi-root workspace full set, and truncated exact+prefix ---
            _mk_sess(ide_brain, "cid-xrepo-has-tp", base_t + 10)
            # cid-xrepo-no-tp intentionally has NO transcript file on disk yet
            _mk_sess(ide_brain, "cid-same-has-tp", base_t + 10)
            # cid-same-no-tp intentionally has NO transcript file on disk yet (same repo_a)
            _mk_sess(ide_brain, "cid-multi-ab", base_t + 10)
            _mk_sess(ide_brain, "cid-multi-ac", base_t + 20)
            _mk_sess(ide_brain, "cid-multi-same-1", base_t + 10)
            _mk_sess(ide_brain, "cid-multi-same-2", base_t + 300)
            _mk_sess(ide_brain, "cid-trunc-exact-a", base_t + 10)
            _mk_sess(ide_brain, "cid-trunc-pfx-b", base_t + 200)
            _mk_sess(ide_brain, "cid-trunc-same-exact", base_t + 10)
            _mk_sess(ide_brain, "cid-trunc-same-pfx", base_t + 400)
            _mk_sess(ide_brain, "cid-multi-unres-local", base_t + 10)
            _mk_sess(ide_brain, "cid-multi-unres-remote", base_t + 20)

            _write_db(
                db_path,
                [
                    ("cid-xrepo-has-tp", "New Session Cross Repo Veto", json.dumps([repo_a.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-xrepo-no-tp", "New Session Cross Repo Veto", json.dumps([repo_b.as_uri()]), "2026-11-23T09:05:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-same-has-tp", "New Session Same Repo OK", json.dumps([repo_a.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-same-no-tp", "New Session Same Repo OK", json.dumps([repo_a.as_uri()]), "2026-11-23T09:05:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-multi-ab", "Multi Root Diff Set", json.dumps([repo_a.as_uri(), repo_b.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-multi-ac", "Multi Root Diff Set", json.dumps([repo_a.as_uri(), repo_c.as_uri()]), "2026-11-23T09:00:20Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-multi-same-1", "Multi Root Same Set", json.dumps([repo_a.as_uri(), repo_b.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-multi-same-2", "Multi Root Same Set", json.dumps([repo_b.as_uri(), repo_a.as_uri()]), "2026-11-23T09:05:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-trunc-exact-a", "Deploy Cluster Alpha...", json.dumps([repo_a.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-trunc-pfx-b", "Deploy Cluster Alpha Production", json.dumps([repo_b.as_uri()]), "2026-11-23T09:03:20Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-trunc-same-exact", "Build Pipeline Beta\u2026", json.dumps([repo_a.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-trunc-same-pfx", "Build Pipeline Beta Release", json.dumps([repo_a.as_uri()]), "2026-11-23T09:06:40Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-multi-unres-local", "Unresolved URI Multi", json.dumps([repo_a.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-multi-unres-remote", "Unresolved URI Multi", json.dumps(["vscode-remote://ssh-remote+prod/srv/x"]), "2026-11-23T09:00:20Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ],
            )
            env_local = {"HOME": str(home), "WSL_DISTRO_NAME": ""}
            # No-transcript row in repo_b vetoes cross-repo match on repo_a!
            self.assertIsNone(resolve_antigravity_ide_session_by_title("New Session Cross Repo Veto", home=home, wsl=False, env=env_local))
            # No-transcript row in SAME repo_a converges and selects the valid-transcript candidate
            m_same_nt = resolve_antigravity_ide_session_by_title("New Session Same Repo OK", home=home, wsl=False, env=env_local)
            assert m_same_nt is not None
            self.assertEqual((m_same_nt.session_id, m_same_nt.cwd), ("cid-same-has-tp", _norm_real(repo_a)))
            # Multi-root workspace: [A, B] vs [A, C] fails closed even though primary ws is A for both
            self.assertIsNone(resolve_antigravity_ide_session_by_title("Multi Root Diff Set", home=home, wsl=False, env=env_local))
            # Multi-root workspace: [A, B] vs [B, A] has identical frozenset -> picks latest activity
            m_multi_same = resolve_antigravity_ide_session_by_title("Multi Root Same Set", home=home, wsl=False, env=env_local)
            assert m_multi_same is not None
            self.assertEqual(m_multi_same.session_id, "cid-multi-same-2")
            # Truncated title ("..." / "…"): cross-repo exact vs prefix fails closed; same-repo converges and picks latest
            self.assertIsNone(resolve_antigravity_ide_session_by_title("Deploy Cluster Alpha...", home=home, wsl=False, env=env_local))
            m_trunc_same = resolve_antigravity_ide_session_by_title("Build Pipeline Beta\u2026", home=home, wsl=False, env=env_local)
            assert m_trunc_same is not None
            self.assertEqual(m_trunc_same.session_id, "cid-trunc-same-pfx")
            # Unresolved raw URI in multi-row pool fails closed
            self.assertIsNone(resolve_antigravity_ide_session_by_title("Unresolved URI Multi", home=home, wsl=False, env=env_local))

            # --- Item 2: _query_agy_ide_db_title_rows (rows, db_ok) & dual-root fail-closed ---
            ide2_root.mkdir(parents=True, exist_ok=True)
            self.assertEqual(_query_agy_ide_db_title_rows(ide2_root, wsl=False), ([], True))
            # Present-but-corrupt second root DB fails closed even when first root DB matches!
            db2_path.write_bytes(b"corrupt secondary agy db")
            self.assertEqual(_query_agy_ide_db_title_rows(ide2_root, wsl=False), ([], False))
            self.assertIsNone(resolve_antigravity_ide_session_by_title("New Session Same Repo OK", home=home, wsl=False, env=env_local))
            # Missing required column in second root DB -> fail closed
            db2_path.unlink()
            with contextlib.closing(sqlite3.connect(str(db2_path))) as c_bad:
                c_bad.execute("CREATE TABLE conversation_summaries (conversation_id TEXT)")
                c_bad.commit()
            self.assertEqual(_query_agy_ide_db_title_rows(ide2_root, wsl=False), ([], False))
            self.assertIsNone(resolve_antigravity_ide_session_by_title("New Session Same Repo OK", home=home, wsl=False, env=env_local))
            # Symlink DB in second root -> fail closed
            ext_db = tmp / "ext_r2.db"
            _write_db(ext_db, [])
            db2_path.unlink()
            if _try_symlink(ext_db, db2_path):
                self.assertEqual(_query_agy_ide_db_title_rows(ide2_root, wsl=False), ([], False))
                self.assertIsNone(resolve_antigravity_ide_session_by_title("New Session Same Repo OK", home=home, wsl=False, env=env_local))
                db2_path.unlink()
            # Lock timeout on second root DB -> fail closed
            _write_db(db2_path, [])
            orig_open_ro = __import__("agent_voice_input.workspace_agy", fromlist=["open_readonly_sqlite"]).open_readonly_sqlite

            class _LockedAgyConn:
                def execute(self, *_a: object, **_kw: object):
                    raise sqlite3.OperationalError("database is locked")

                def close(self) -> None:
                    pass

            with mock.patch(
                "agent_voice_input.workspace_agy.open_readonly_sqlite",
                side_effect=lambda p, **kw: (
                    contextlib.nullcontext(_LockedAgyConn())
                    if Path(p).parent.name == "antigravity-ide"
                    else orig_open_ro(p, **kw)
                ),
            ):
                self.assertIsNone(resolve_antigravity_ide_session_by_title("New Session Same Repo OK", home=home, wsl=False, env=env_local))
            db2_path.unlink()
            db_path.unlink()

            # --- Item 3: Legacy brain/ _decode_agy_uri_or_path aligns wsl%2B + WSL_DISTRO_NAME & cache key ---
            if os.name != "nt":
                env_u = {"HOME": str(home), "WSL_DISTRO_NAME": "Ubuntu"}
                env_d = {"HOME": str(home), "WSL_DISTRO_NAME": "Debian"}
                uri_u = f"vscode-remote://wsl%2BUbuntu{repo_a}"
                uri_d = f"vscode-remote://wsl%2BDebian{repo_a}"
                self.assertEqual(_decode_agy_uri_or_path(uri_u, home, wsl=True, env=env_u), str(repo_a))
                self.assertEqual(_decode_agy_uri_or_path(uri_d, home, keep_remote_sentinel=True, wsl=True, env=env_u), _AGY_REMOTE_URI_SENTINEL)
                self.assertEqual(_decode_agy_uri_or_path(uri_d, home, keep_remote_sentinel=False, wsl=True, env=env_u), "")
                self.assertEqual(_decode_agy_uri_or_path(uri_u, home, keep_remote_sentinel=True, wsl=False, env=env_local), _AGY_REMOTE_URI_SENTINEL)

                # End-to-end legacy brain/ resolution & prior discovery with wsl%2B distro isolation (and cache key isolation)
                for p in list(ide_brain.iterdir()):
                    if p.is_dir():
                        shutil.rmtree(p)
                rich_wsl = [
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>Work on {repo_a}</USER_REQUEST>\n<ADDITIONAL_METADATA>\nActive Document: {repo_a / 'a.py'}\n</ADDITIONAL_METADATA>"},
                    {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done " + ("x" * 2000)},
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Next " + ("y" * 1000)},
                    {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "All good " + ("z" * 1000)},
                ]
                _write_agy_brain_session(ide_brain, "cid-legacy-wsl-u", rich_wsl, mtime=base_t - 5, workspace_uris=[uri_u])
                # Same file probed under Debian MUST NOT match (and must not poison cache for Ubuntu!)
                self.assertIsNone(resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=base_t, wsl=True, env=env_d))
                self.assertEqual(discover_antigravity_ide_prior_sessions(str(repo_a), home=home, wsl=True, env=env_d), [])
                # Now under Ubuntu it MUST resolve and discover as prior!
                m_leg_u = resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=base_t, wsl=True, env=env_u)
                assert m_leg_u is not None
                self.assertEqual(m_leg_u.session_id, "cid-legacy-wsl-u")
                priors_leg_u = discover_antigravity_ide_prior_sessions(str(repo_a), home=home, wsl=True, env=env_u)
                self.assertEqual([c["session_id"] for c in priors_leg_u], ["cid-legacy-wsl-u"])
                # Under non-WSL host, vscode-remote://wsl%2B... must NOT match local repo
                self.assertIsNone(resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=base_t, wsl=False, env=env_local))

            # --- Item 4: read_git_status_summary & read_repo_core_files honor caller env (no host GIT_DIR leak) ---
            if shutil.which("git") is not None:
                git_repo = home / "repos" / "isolated-git"
                git_repo.mkdir(parents=True)
                base_git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
                base_git_env.update({"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com"})
                subprocess.run(["git", "init", "-q"], cwd=str(git_repo), env=base_git_env, check=True)
                (git_repo / "core_engine.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "core_engine.py"], cwd=str(git_repo), env=base_git_env, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(git_repo), env=base_git_env, check=True)
                (git_repo / "dirty_module.py").write_text("y = 2\n", encoding="utf-8")

                iso_git_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home)}
                seen_envs: list[dict[str, str]] = []
                orig_subproc_run = subprocess.run

                def _spy_git_run(*args: object, **kwargs: object):
                    if isinstance(kwargs.get("env"), dict):
                        seen_envs.append(dict(kwargs["env"]))  # type: ignore[arg-type]
                    return orig_subproc_run(*args, **kwargs)  # type: ignore[arg-type]

                with mock.patch.dict(
                    os.environ,
                    {"GIT_DIR": str(tmp / "nonexistent-host-git-dir"), "GIT_WORK_TREE": str(tmp / "nonexistent-wt")},
                    clear=False,
                ), mock.patch("agent_voice_input.workspace_ctx.subprocess.run", side_effect=_spy_git_run):
                    status_txt, status_hw = read_git_status_summary(str(git_repo), wsl=False, env=iso_git_env)
                    core_files = read_repo_core_files(str(git_repo), wsl=False, env=iso_git_env)

                self.assertIn("dirty_module.py", status_txt)
                self.assertIn("dirty_module.py", status_hw)
                self.assertIn("core_engine.py", core_files)
                self.assertGreaterEqual(len(seen_envs), 2)
                for captured in seen_envs:
                    self.assertEqual(captured.get("GIT_NO_LAZY_FETCH"), "1")
                    self.assertNotIn("GIT_DIR", captured)
                    self.assertNotIn("GIT_WORK_TREE", captured)

    def test_r3_agy_veto_out_unresolved_multiroot_and_legacy_sys_cwd_keep_remote(self) -> None:
        """R3 polish items 1-3: veto_out reasons, unresolved multi-root disambiguation, and legacy sys_cwds keep_remote."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            shared = home / "repos" / "shared-core"
            shared.mkdir(parents=True)
            ide_root = home / ".gemini" / "antigravity"
            ide_brain = ide_root / "brain"
            db_path = ide_root / "conversation_summaries.db"
            base_t = 1_795_424_400.0
            env_u = {"HOME": str(home), "WSL_DISTRO_NAME": "Ubuntu"}

            def _mk_sess(cid: str, mtime: float) -> Path:
                return _write_agy_brain_session(
                    ide_brain,
                    cid,
                    [{"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>{cid}</USER_REQUEST>"}],
                    mtime=mtime,
                )

            _mk_sess("cid-del-a", base_t + 10)
            _mk_sess("cid-del-b", base_t + 20)
            _mk_sess("cid-same-del-1", base_t + 10)
            _mk_sess("cid-same-del-2", base_t + 300)
            _mk_sess("cid-wsl-mix-1", base_t + 10)
            _mk_sess("cid-wsl-mix-2", base_t + 20)
            # cid-single-no-tp and cid-multi-no-tp-1/2 intentionally have NO transcripts on disk

            deleted_a = (home / "repos" / "deleted-a").as_uri()
            deleted_b = (home / "repos" / "deleted-b").as_uri()
            debian_uri = f"vscode-remote://wsl%2BDebian{home / 'repos' / 'other-wsl'}"

            db_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        source TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        agent_name TEXT
                    )
                    """
                )
                conn.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("cid-del-a", "Shared Plus Deleted Diff", json.dumps([shared.as_uri(), deleted_a]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-del-b", "Shared Plus Deleted Diff", json.dumps([shared.as_uri(), deleted_b]), "2026-11-23T09:00:20Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-same-del-1", "Shared Plus Deleted Same", json.dumps([shared.as_uri(), deleted_a]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-same-del-2", "Shared Plus Deleted Same", json.dumps([shared.as_uri(), deleted_a + "/"]), "2026-11-23T09:05:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-wsl-mix-1", "Shared Plus Foreign WSL", json.dumps([shared.as_uri(), debian_uri]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-wsl-mix-2", "Shared Plus Foreign WSL", json.dumps([shared.as_uri()]), "2026-11-23T09:00:20Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-single-no-tp", "Brand New No Transcript", json.dumps([shared.as_uri()]), "2026-11-23T09:01:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-multi-no-tp-1", "Multi No Transcript", json.dumps([shared.as_uri()]), "2026-11-23T09:01:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-multi-no-tp-2", "Multi No Transcript", json.dumps([shared.as_uri()]), "2026-11-23T09:02:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ],
                )
                conn.commit()

            eff_wsl = os.name != "nt"

            # 1. [shared, deleted-A] vs [shared, deleted-B] -> ambiguous_workspace veto
            v_del: list[str] = []
            self.assertIsNone(
                resolve_antigravity_ide_session_by_title("Shared Plus Deleted Diff", home=home, wsl=eff_wsl, env=env_u, veto_out=v_del)
            )
            self.assertEqual(v_del, ["ambiguous_workspace"])

            # 2. [shared, deleted-A] vs [shared, deleted-A/] -> same normalized unresolved set -> converges
            v_same: list[str] = []
            m_same = resolve_antigravity_ide_session_by_title("Shared Plus Deleted Same", home=home, wsl=eff_wsl, env=env_u, veto_out=v_same)
            assert m_same is not None
            self.assertEqual(m_same.session_id, "cid-same-del-2")
            self.assertEqual(v_same, [])

            # 3. [shared, wsl+Debian/...] vs [shared] -> ambiguous_workspace veto
            v_wsl: list[str] = []
            self.assertIsNone(
                resolve_antigravity_ide_session_by_title("Shared Plus Foreign WSL", home=home, wsl=eff_wsl, env=env_u, veto_out=v_wsl)
            )
            self.assertEqual(v_wsl, ["ambiguous_workspace"])

            # 4. Single/multi matched DB rows without valid transcript -> no_transcript veto
            v_nt1: list[str] = []
            self.assertIsNone(
                resolve_antigravity_ide_session_by_title("Brand New No Transcript", home=home, wsl=eff_wsl, env=env_u, veto_out=v_nt1)
            )
            self.assertEqual(v_nt1, ["no_transcript"])

            v_nt2: list[str] = []
            self.assertIsNone(
                resolve_antigravity_ide_session_by_title("Multi No Transcript", home=home, wsl=eff_wsl, env=env_u, veto_out=v_nt2)
            )
            self.assertEqual(v_nt2, ["no_transcript"])

            # 5. Clean title miss leaves veto_out empty (allows legacy fallback)
            v_miss: list[str] = []
            self.assertIsNone(
                resolve_antigravity_ide_session_by_title("Unmatched Legacy Title", home=home, wsl=eff_wsl, env=env_u, veto_out=v_miss)
            )
            self.assertEqual(v_miss, [])

            # 6. Corrupt DB -> db_error veto
            db_path.write_bytes(b"corrupted sqlite header")
            v_err: list[str] = []
            self.assertIsNone(
                resolve_antigravity_ide_session_by_title("Unmatched Legacy Title", home=home, wsl=eff_wsl, env=env_u, veto_out=v_err)
            )
            self.assertEqual(v_err, ["db_error"])
            db_path.unlink()

            # 7. Item 3: Legacy brain/ top-level cwd with foreign WSL URI keeps remote sentinel and blocks L2 fallback
            if os.name != "nt":
                shutil.rmtree(ide_brain)
                _write_agy_brain_session(
                    ide_brain,
                    "cid-remote-top-cwd",
                    [
                        {"source": "SYSTEM", "type": "SYSTEM_INFO", "cwd": f"vscode-remote://wsl%2BDebian{shared}", "content": "init"},
                        {
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": f"<USER_REQUEST>Check local</USER_REQUEST>\n<ADDITIONAL_METADATA>\nActive Document: {shared / 'main.py'}\n</ADDITIONAL_METADATA>",
                        },
                    ],
                    mtime=base_t - 5,
                )
                # Foreign distro top-level cwd MUST classify as "other" and NOT fall through to L2 local metadata!
                self.assertIsNone(resolve_antigravity_ide_session(str(shared), home=home, now_ts=base_t, wsl=True, env=env_u))
                # Under matching Debian distro, top-level cwd decodes locally and matches!
                env_d = {"HOME": str(home), "WSL_DISTRO_NAME": "Debian"}
                m_deb = resolve_antigravity_ide_session(str(shared), home=home, now_ts=base_t, wsl=True, env=env_d)
                assert m_deb is not None
                self.assertEqual(m_deb.session_id, "cid-remote-top-cwd")

                # 8. SYSTEM Active Workspaces structured URI (no top-level cwd/workspaceUris) records remote sentinel
                #    and blocks L2 ADDITIONAL_METADATA fallback to local same-named path on Ubuntu.
                shutil.rmtree(ide_brain)
                _write_agy_brain_session(
                    ide_brain,
                    "cid-remote-sys-active-ws",
                    [
                        {
                            "source": "SYSTEM",
                            "type": "SYSTEM_PROMPT",
                            "content": f"<user_information>\nActive Workspaces:\n- vscode-remote://wsl%2BDebian{shared}\n</user_information>",
                        },
                        {
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": f"<USER_REQUEST>Check local</USER_REQUEST>\n<ADDITIONAL_METADATA>\nActive Document: {shared / 'main.py'}\n</ADDITIONAL_METADATA>",
                        },
                    ],
                    mtime=base_t - 5,
                )
                self.assertIsNone(resolve_antigravity_ide_session(str(shared), home=home, now_ts=base_t, wsl=True, env=env_u))
                m_sys_deb = resolve_antigravity_ide_session(str(shared), home=home, now_ts=base_t, wsl=True, env=env_d)
                assert m_sys_deb is not None
                self.assertEqual(m_sys_deb.session_id, "cid-remote-sys-active-ws")

            # Absolute paths with spaces continue matching via _AGY_IDE_WS_CWD_RE alongside file:// URIs
            spaced_ws = home / "repos" / "my spaced app"
            spaced_ws.mkdir(parents=True)
            shutil.rmtree(ide_brain)
            _write_agy_brain_session(
                ide_brain,
                "cid-spaced-sys-ws",
                [
                    {
                        "source": "SYSTEM",
                        "type": "SYSTEM_PROMPT",
                        "content": f"Active Workspaces:\n- {spaced_ws}\n",
                    },
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Hi</USER_REQUEST>"},
                ],
                mtime=base_t - 5,
            )
            m_spaced = resolve_antigravity_ide_session(str(spaced_ws), home=home, now_ts=base_t, wsl=eff_wsl, env=env_u)
            assert m_spaced is not None
            self.assertEqual(m_spaced.session_id, "cid-spaced-sys-ws")

            # 9. CLI _extract_agy_cwd keeps strict leading-'/' regex and rejects file://fileserver/... URIs
            from agent_voice_input._remote_probe import _extract_agy_cwd

            cli_uri_tp = home / "cli_remote_file_uri.jsonl"
            cli_uri_tp.write_text(
                json.dumps(
                    {
                        "source": "SYSTEM",
                        "type": "SYSTEM_PROMPT",
                        "content": f"<user_information>\nActive Workspaces:\n- file://fileserver{shared}\n</user_information>",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(_extract_agy_cwd(cli_uri_tp, wsl=False), "")
            self.assertEqual(_extract_agy_cwd(cli_uri_tp, wsl=True), "")


class TestClaudeDesktopContextBinding(unittest.TestCase):
    """Offline tests for Claude Desktop (Code + Cowork) binding, security guards, and Chat fallback."""

    @staticmethod
    def _write_claude_turn_jsonl(
        path: Path,
        sid: str,
        turns: list[tuple[str, str]],
        *,
        cwd: str = "",
        extra_lines: list[dict[str, object]] | None = None,
        is_sidechain: bool = False,
        use_snake_sid: bool = False,
    ) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if extra_lines:
            for item in extra_lines:
                lines.append(json.dumps(item, ensure_ascii=False))
        for role, text in turns:
            rec: dict[str, object] = {
                "type": role,
                "isSidechain": is_sidechain,
                "message": {"role": role, "content": [{"type": "text", "text": text}]},
            }
            if use_snake_sid:
                rec["session_id"] = sid
            else:
                rec["sessionId"] = sid
            if cwd:
                rec["cwd"] = cwd
            lines.append(json.dumps(rec, ensure_ascii=False))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_app_scope_is_claude_desktop_window_matrix(self) -> None:
        # Positive cases
        for win in (
            ForegroundWindow(process="Claude", bundle_id="com.anthropic.claudefordesktop", title="Claude"),
            ForegroundWindow(process="Claude", bundle_id="com.anthropic.claudefordesktop", title="Fix bug - Claude Code"),
            ForegroundWindow(process="Claude", bundle_id="COM.ANTHROPIC.CLAUDEFORDESKTOP", title="Weekly Plan — Claude"),
            ForegroundWindow(process="Claude", bundle_id="", title="Fix bug - Claude Code"),
            ForegroundWindow(process="Claude.exe", bundle_id="", title="Weekly Plan — Claude"),
            ForegroundWindow(process="Claude.exe", bundle_id="", title="Claude"),
        ):
            self.assertTrue(is_claude_desktop_window(win), f"expected True for {win}")
            self.assertEqual(classify_window_category(win, is_terminal=is_terminal_window), "general_gui")

        # Negative cases (terminals, CLI spinners/tags, browsers, other desktop apps)
        for win in (
            ForegroundWindow(process="Ghostty", bundle_id="com.mitchellh.ghostty", title="claude · repo"),
            ForegroundWindow(process="Terminal", bundle_id="com.apple.terminal", title="Claude"),
            ForegroundWindow(process="iTerm2", bundle_id="com.googlecode.iterm2", title="Fix bug - Claude Code"),
            ForegroundWindow(process="WindowsTerminal.exe", bundle_id="", title="claude [#abcd1234]"),
            ForegroundWindow(process="putty.exe", bundle_id="", title="Claude"),
            ForegroundWindow(process="claude", bundle_id="", title="✳ Fixing auth - Claude Code"),
            ForegroundWindow(process="claude", bundle_id="", title="⠋ Thinking - Claude"),
            ForegroundWindow(process="claude", bundle_id="", title="repo [#abcd1234] - Claude"),
            ForegroundWindow(process="Google Chrome", bundle_id="com.google.Chrome", title="Chat - Claude"),
            ForegroundWindow(process="ChatGPT", bundle_id="com.openai.codex", title="Claude"),
            ForegroundWindow(process="", bundle_id="", title="Claude"),
        ):
            self.assertFalse(is_claude_desktop_window(win), f"expected False for {win}")

    def test_title_parsing_and_code_resolution_dual_roots_and_guards(self) -> None:
        # Title parsing edge cases
        self.assertEqual(_parse_claude_desktop_window_title(""), ("", ""))
        self.assertEqual(_parse_claude_desktop_window_title("Claude"), ("", ""))
        self.assertEqual(_parse_claude_desktop_window_title("Claude Code"), ("", ""))
        self.assertEqual(_parse_claude_desktop_window_title("New Session - Claude Code"), ("", ""))
        self.assertEqual(_parse_claude_desktop_window_title("New Chat - Claude"), ("", ""))
        self.assertEqual(_parse_claude_desktop_window_title("Random Title (Admin)"), ("", ""))
        self.assertEqual(_parse_claude_desktop_window_title("Fix Auth - Claude Code [Administrator]"), ("code", "Fix Auth"))
        self.assertEqual(_parse_claude_desktop_window_title("Fix Auth—Claude Code"), ("code", "Fix Auth"))
        self.assertEqual(_parse_claude_desktop_window_title("Weekly Plan – Claude"), ("cowork", "Weekly Plan"))
        self.assertEqual(_parse_claude_desktop_window_title("No Suffix At All"), ("", ""))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "alpha-app"
            repo_b = home / "repos" / "beta-app"
            real_target = home / "repos" / "gamma-real"
            for d in (repo_a, repo_b, real_target):
                d.mkdir(parents=True)
            link_gamma = home / "repos" / "gamma-link"
            has_link_gamma = _try_symlink(real_target, link_gamma)

            env = {"HOME": str(home)}
            official_acct = (
                _claude_app_support_dir(home) / "Claude" / "claude-code-sessions" / "org1" / "acct1"
            )
            third_party_acct = (
                _claude_app_support_dir(home) / "Claude-3p" / "claude-code-sessions" / "org2" / "acct2"
            )
            official_acct.mkdir(parents=True)
            third_party_acct.mkdir(parents=True)
            # Noise dirs & invalid files that must be safely skipped
            (official_acct.parent / "skills-plugin").mkdir(parents=True)
            (official_acct / "local_bad_json.json").write_text("{not-json", encoding="utf-8")
            (official_acct / "local_list.json").write_text("[]", encoding="utf-8")
            (official_acct / "local_empty_title.json").write_text(json.dumps({"title": ""}), encoding="utf-8")
            (official_acct / "local_oversized.json").write_bytes(b" " * (1048576 + 16))
            sym_target = tmp / "outside.json"
            sym_target.write_text(json.dumps({"title": "Symlink Meta"}), encoding="utf-8")
            _try_symlink(sym_target, official_acct / "local_symlink.json")

            def _mk_code_session(
                acct_dir: Path,
                meta_name: str,
                cli_sid: str,
                title: str,
                cwd: str,
                *,
                session_id_override: str | None = None,
                fp_real: str = "",
                is_archived: bool = False,
                env_id: str = "",
                last_focused: int = 1795446000000,
                last_activity: int = 1795446000000,
                create_jsonl: bool = True,
                jsonl_cwd_encode: str | None = None,
                is_sidechain: bool = False,
                jsonl_sid_override: str = "",
            ) -> Path | None:
                payload: dict[str, object] = {
                    "sessionId": f"local_{cli_sid}" if session_id_override is None else session_id_override,
                    "cliSessionId": cli_sid,
                    "title": title,
                    "cwd": cwd,
                    "isArchived": is_archived,
                    "lastFocusedAt": last_focused,
                    "lastActivityAt": last_activity,
                    "createdAt": last_activity - 1000,
                }
                if fp_real:
                    payload["folderPlace"] = {"cwd": cwd, "realPath": fp_real}
                if env_id:
                    payload["startedFromEnvironmentId"] = env_id
                (acct_dir / f"local_{meta_name}.json").write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )
                if not create_jsonl:
                    return None
                enc_src = jsonl_cwd_encode if jsonl_cwd_encode is not None else cwd
                enc = encode_claude_project_dir(enc_src, wsl=False)[0]
                tp = home / ".claude" / "projects" / enc / f"{cli_sid}.jsonl"
                self._write_claude_turn_jsonl(
                    tp,
                    jsonl_sid_override or cli_sid,
                    [("user", f"Work on {title}"), ("assistant", "Done.")],
                    cwd=cwd,
                    is_sidechain=is_sidechain,
                )
                return tp

            # 1) Official root exact match + 3P root exact match + Chinese/English truncated prefix
            sid_off = "aaaa1111-1111-4111-8111-111111111111"
            sid_3p = "bbbb2222-2222-4222-8222-222222222222"
            sid_cn = "cccc3333-3333-4333-8333-333333333333"
            sid_gamma = "dddd4444-4444-4444-8444-444444444444"
            _mk_code_session(official_acct, "off1", sid_off, "Official Pipeline Refactor", str(repo_a))
            _mk_code_session(third_party_acct, "3p1", sid_3p, "ThirdParty Stream Optimization", str(repo_b))
            _mk_code_session(third_party_acct, "cn1", sid_cn, "排查守护进程并发竞态问题", str(repo_a))
            # Symlinked cwd where transcript lives under folderPlace.realPath encoded dir
            if has_link_gamma:
                _mk_code_session(
                    third_party_acct,
                    "gamma1",
                    sid_gamma,
                    "Gamma Symlink Repo Task",
                    str(link_gamma),
                    fp_real=str(real_target),
                    jsonl_cwd_encode=str(real_target),
                )

            m_off = resolve_claude_desktop_session_by_title("Official Pipeline Refactor - Claude Code", home=home, wsl=False, env=env)
            assert m_off is not None
            self.assertEqual(m_off.cli, "claude")
            self.assertEqual(m_off.session_id, sid_off)
            self.assertEqual(m_off.matched_by, "claude_desktop_code")
            self.assertEqual(Path(m_off.cwd).resolve(), repo_a.resolve())

            m_3p = resolve_claude_desktop_session_by_title("ThirdParty Stream... - Claude Code", home=home, wsl=False, env=env)
            assert m_3p is not None
            self.assertEqual(m_3p.session_id, sid_3p)
            self.assertEqual(Path(m_3p.cwd).resolve(), repo_b.resolve())

            # Too-short English truncated prefix rejected
            self.assertIsNone(resolve_claude_desktop_session_by_title("Third... - Claude Code", home=home, wsl=False, env=env))
            # Chinese truncated prefix >= 4 chars matched
            m_cn = resolve_claude_desktop_session_by_title("排查守护进… - Claude Code", home=home, wsl=False, env=env)
            assert m_cn is not None
            self.assertEqual(m_cn.session_id, sid_cn)
            # Symlinked folderPlace.realPath lookup
            if has_link_gamma:
                m_gamma = resolve_claude_desktop_session_by_title("Gamma Symlink Repo Task - Claude Code", home=home, wsl=False, env=env)
                assert m_gamma is not None
                self.assertEqual(m_gamma.session_id, sid_gamma)
                self.assertEqual(Path(m_gamma.cwd).resolve(), real_target.resolve())

            # 2) Archived session ignored
            _mk_code_session(official_acct, "arch1", "eeee5555-5555-4555-8555-555555555555", "Archived Code Task", str(repo_a), is_archived=True)
            self.assertIsNone(resolve_claude_desktop_session_by_title("Archived Code Task - Claude Code", home=home, wsl=False, env=env))

            # 3) Cross-repo conflict across Claude & Claude-3p fails closed
            _mk_code_session(official_acct, "conf_a", "11110000-0000-4000-8000-000000000001", "Shared Duplicate Title", str(repo_a))
            _mk_code_session(third_party_acct, "conf_b", "11110000-0000-4000-8000-000000000002", "Shared Duplicate Title", str(repo_b))
            self.assertIsNone(resolve_claude_desktop_session_by_title("Shared Duplicate Title - Claude Code", home=home, wsl=False, env=env))

            # 4) Non-local startedFromEnvironmentId fails closed; "local" passes
            _mk_code_session(official_acct, "cloud_env", "22220000-0000-4000-8000-000000000001", "Cloud Env Session", str(repo_a), env_id="env_cloud_01")
            self.assertIsNone(resolve_claude_desktop_session_by_title("Cloud Env Session - Claude Code", home=home, wsl=False, env=env))
            _mk_code_session(official_acct, "local_env", "22220000-0000-4000-8000-000000000002", "Explicit Local Env", str(repo_a), env_id="local")
            m_loc = resolve_claude_desktop_session_by_title("Explicit Local Env - Claude Code", home=home, wsl=False, env=env)
            assert m_loc is not None
            self.assertEqual(m_loc.session_id, "22220000-0000-4000-8000-000000000002")

            # 5) Same-repo multi-candidate with distinct active SIDs (e.g. Claude + Claude-3p) fails closed without URL,
            #    while exact epitaxy/code page_url cleanly disambiguates each one!
            sid_old = "33330000-0000-4000-8000-000000000001"
            sid_new = "33330000-0000-4000-8000-000000000002"
            _mk_code_session(official_acct, sid_old, sid_old, "Same Repo Tiebreak", str(repo_a), last_focused=1795446100000, last_activity=1795446900000)
            _mk_code_session(third_party_acct, sid_new, sid_new, "Same Repo Tiebreak", str(repo_a), last_focused=1795446500000, last_activity=1795446200000)
            self.assertIsNone(resolve_claude_desktop_session_by_title("Same Repo Tiebreak - Claude Code", home=home, wsl=False, env=env))
            m_tie_url = resolve_claude_desktop_session_by_title(
                "Same Repo Tiebreak - Claude Code",
                page_url=f"app://localhost/epitaxy/local_{sid_old}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_tie_url is not None
            self.assertEqual(m_tie_url.session_id, sid_old)
            # Blank /epitaxy or /new route MUST fail closed even if title matches
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Official Pipeline Refactor - Claude Code",
                    page_url="app://localhost/epitaxy",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Official Pipeline Refactor - Claude Code",
                    page_url="app://localhost/new",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )
            # Duplicate same local_<uuid> across Claude & Claude-3p pointing to different cliSessionIds fails closed
            dup_local = "33339999-0000-4000-8000-000000000009"
            _mk_code_session(
                official_acct,
                dup_local,
                "33339999-1111-4000-8000-000000000001",
                "Dup Local A",
                str(repo_a),
                session_id_override=f"local_{dup_local}",
            )
            _mk_code_session(
                third_party_acct,
                dup_local,
                "33339999-2222-4000-8000-000000000002",
                "Dup Local B",
                str(repo_a),
                session_id_override=f"local_{dup_local}",
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Dup Local A - Claude Code",
                    page_url=f"app://localhost/epitaxy/local_{dup_local}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )
            # R2 P0: filename local_A.json whose internal sessionId is local_B (or missing) MUST be rejected
            spoof_a = "33338888-0000-4000-8000-000000000001"
            spoof_b = "33338888-0000-4000-8000-000000000002"
            _mk_code_session(
                official_acct,
                spoof_a,
                spoof_b,
                "Spoofed Internal Id Code",
                str(repo_a),
                session_id_override=f"local_{spoof_b}",
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Spoofed Internal Id Code - Claude Code",
                    page_url=f"app://localhost/epitaxy/local_{spoof_a}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )
            missing_id_local = "33338888-0000-4000-8000-000000000003"
            _mk_code_session(
                official_acct,
                missing_id_local,
                missing_id_local,
                "Missing Internal Id Code",
                str(repo_a),
                session_id_override="",
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Missing Internal Id Code - Claude Code",
                    page_url=f"app://localhost/epitaxy/local_{missing_id_local}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )
            # R2 P1 + R3 #1: untrusted host / port / userinfo / about:rejected fails closed (never falls back to title scanning)
            for bad_origin_url in (
                "about:rejected",
                f"app://user:pass@localhost/epitaxy/local_{sid_old}",
                f"app://evil.host/epitaxy/local_{sid_old}",
                f"app://localhost:8080/epitaxy/local_{sid_old}",
                f"https://evil.example/code/local_{sid_old}",
                f"https://claude.ai:8443/code/local_{sid_old}",
                f"http://localhost/epitaxy/local_{sid_old}",
            ):
                self.assertIsNone(
                    resolve_claude_desktop_session_by_title(
                        "Official Pipeline Refactor - Claude Code",
                        page_url=bad_origin_url,
                        home=home,
                        wsl=False,
                        env=env,
                    ),
                    f"expected None for untrusted URL {bad_origin_url!r}",
                )
            # Trusted https://claude.ai/code/local_<uuid> resolves cleanly
            m_https_code = resolve_claude_desktop_session_by_title(
                "Same Repo Tiebreak - Claude Code",
                page_url=f"https://claude.ai/code/local_{sid_old}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_https_code is not None
            self.assertEqual(m_https_code.session_id, sid_old)

            # 6) Brand-new empty session (no JSONL yet) degrades cleanly without grabbing older sibling
            _mk_code_session(official_acct, "blank_old", "44440000-0000-4000-8000-000000000001", "Fresh Blank Session", str(repo_a), last_focused=1795446100000, create_jsonl=True)
            _mk_code_session(official_acct, "blank_new", "44440000-0000-4000-8000-000000000002", "Fresh Blank Session", str(repo_a), last_focused=1795446900000, create_jsonl=False)
            self.assertIsNone(resolve_claude_desktop_session_by_title("Fresh Blank Session - Claude Code", home=home, wsl=False, env=env))

            # 7) Security guards & strict SID verification (no filename-stem fallback, no corrupt non-empty JSONL)
            _mk_code_session(official_acct, "broad_home", "55550000-0000-4000-8000-000000000001", "Broad Home Dir", str(home))
            self.assertIsNone(resolve_claude_desktop_session_by_title("Broad Home Dir - Claude Code", home=home, wsl=False, env=env))
            _mk_code_session(official_acct, "trav_sid", "../escape", "Traversal Sid", str(repo_a), create_jsonl=False)
            self.assertIsNone(resolve_claude_desktop_session_by_title("Traversal Sid - Claude Code", home=home, wsl=False, env=env))
            _mk_code_session(official_acct, "sidechain_s", "55550000-0000-4000-8000-000000000002", "Sidechain Jsonl", str(repo_a), is_sidechain=True)
            self.assertIsNone(resolve_claude_desktop_session_by_title("Sidechain Jsonl - Claude Code", home=home, wsl=False, env=env))
            _mk_code_session(official_acct, "mismatch_s", "55550000-0000-4000-8000-000000000003", "Mismatch Sid Jsonl", str(repo_a), jsonl_sid_override="other-sid")
            self.assertIsNone(resolve_claude_desktop_session_by_title("Mismatch Sid Jsonl - Claude Code", home=home, wsl=False, env=env))
            # Transcript missing explicit sessionId (filename stem alone MUST NOT pass!)
            sid_nosid = "55550000-0000-4000-8000-000000000006"
            _mk_code_session(official_acct, "no_sid_tp", sid_nosid, "No Explicit Sid Jsonl", str(repo_a), create_jsonl=False)
            enc_a = encode_claude_project_dir(str(repo_a), wsl=False)[0]
            nosid_path = home / ".claude" / "projects" / enc_a / f"{sid_nosid}.jsonl"
            nosid_path.parent.mkdir(parents=True, exist_ok=True)
            nosid_path.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")
            self.assertIsNone(resolve_claude_desktop_session_by_title("No Explicit Sid Jsonl - Claude Code", home=home, wsl=False, env=env))
            # Non-empty corrupt primary JSONL rejected
            sid_corrupt = "55550000-0000-4000-8000-000000000007"
            _mk_code_session(official_acct, "corrupt_tp", sid_corrupt, "Corrupt NonEmpty Jsonl", str(repo_a), create_jsonl=False)
            corrupt_path = home / ".claude" / "projects" / enc_a / f"{sid_corrupt}.jsonl"
            corrupt_path.write_text("{corrupt json\nnot valid\n", encoding="utf-8")
            self.assertIsNone(resolve_claude_desktop_session_by_title("Corrupt NonEmpty Jsonl - Claude Code", home=home, wsl=False, env=env))
            # Symlink JSONL rejected
            sid_sym_tp = "55550000-0000-4000-8000-000000000004"
            _mk_code_session(official_acct, "sym_tp", sid_sym_tp, "Symlink Transcript", str(repo_a), create_jsonl=False)
            ext_tp = tmp / "external_tp.jsonl"
            self._write_claude_turn_jsonl(ext_tp, sid_sym_tp, [("user", "hi")], cwd=str(repo_a))
            sym_tp_path = home / ".claude" / "projects" / enc_a / f"{sid_sym_tp}.jsonl"
            _try_symlink(ext_tp, sym_tp_path)
            self.assertIsNone(resolve_claude_desktop_session_by_title("Symlink Transcript - Claude Code", home=home, wsl=False, env=env))
            # WSL /mnt/ rejected
            _mk_code_session(official_acct, "wsl_mnt", "55550000-0000-4000-8000-000000000005", "Wsl Slow Mount", "/mnt/c/Users/dev/repo", create_jsonl=False)
            self.assertIsNone(resolve_claude_desktop_session_by_title("Wsl Slow Mount - Claude Code", home=home, wsl=True, env=env))
            if os.name == "nt":
                # On Windows, wsl=True short-circuits before scanning AppData/Roaming; warm local_wsl_mnt.json once before counting cache hits.
                self.assertIsNotNone(resolve_claude_desktop_session_by_title("Official Pipeline Refactor - Claude Code", home=home, wsl=False, env=env))

            # 8) Incremental stat-keyed metadata cache avoids re-reading unchanged files & refreshes on mtime/size change
            read_calls = 0
            orig_read_text = Path.read_text

            def _counting_read_text(self_p: Path, *args: object, **kwargs: object) -> str:
                nonlocal read_calls
                if self_p.name.startswith("local_") and self_p.suffix == ".json":
                    read_calls += 1
                return orig_read_text(self_p, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(Path, "read_text", _counting_read_text):
                # Already cached from calls above -> 0 disk reads
                m_cached = resolve_claude_desktop_session_by_title("Official Pipeline Refactor - Claude Code", home=home, wsl=False, env=env)
                assert m_cached is not None
                self.assertEqual(read_calls, 0)
                # Update one metadata file's title -> only that changed file is re-read
                target_meta = official_acct / "local_off1.json"
                meta_obj = json.loads(orig_read_text(target_meta, encoding="utf-8"))
                meta_obj["title"] = "Official Pipeline Refactor Updated"
                target_meta.write_text(json.dumps(meta_obj), encoding="utf-8")
                m_updated = resolve_claude_desktop_session_by_title("Official Pipeline Refactor Updated - Claude Code", home=home, wsl=False, env=env)
                assert m_updated is not None
                self.assertEqual(m_updated.session_id, sid_off)
                self.assertEqual(read_calls, 1)

            # 9) R2 P1: transient OSError MUST NOT write negative cache, MUST fail closed during title scan, and recover on next call
            sid_transient = "66661111-1111-4111-8111-111111111111"
            _mk_code_session(official_acct, sid_transient, sid_transient, "Transient IO Session", str(repo_a))
            transient_meta = official_acct / f"local_{sid_transient}.json"
            fail_once = {"armed": True}
            io_attempts = 0

            def _flaky_read_text(self_p: Path, *args: object, **kwargs: object) -> str:
                nonlocal io_attempts
                if self_p.name == transient_meta.name:
                    io_attempts += 1
                    if fail_once["armed"]:
                        fail_once["armed"] = False
                        raise OSError("transient disk error")
                return orig_read_text(self_p, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(Path, "read_text", _flaky_read_text):
                # Title scan hits OSError on transient_meta -> MUST fail closed even for an unrelated cached session
                self.assertIsNone(
                    resolve_claude_desktop_session_by_title("Official Pipeline Refactor Updated - Claude Code", home=home, wsl=False, env=env)
                )
                # Next call without modifying transient_meta recovers cleanly (no negative cache entry!)
                m_rec = resolve_claude_desktop_session_by_title("Transient IO Session - Claude Code", home=home, wsl=False, env=env)
                assert m_rec is not None
                self.assertEqual(m_rec.session_id, sid_transient)
                self.assertEqual(io_attempts, 2)

            # Direct URL lookup also recovers after transient OSError without negative cache
            sid_transient_url = "66662222-2222-4222-8222-222222222222"
            _mk_code_session(official_acct, sid_transient_url, sid_transient_url, "Transient URL Session", str(repo_a))
            transient_url_meta = official_acct / f"local_{sid_transient_url}.json"
            fail_url_once = {"armed": True}
            url_io_attempts = 0

            def _flaky_url_read(self_p: Path, *args: object, **kwargs: object) -> str:
                nonlocal url_io_attempts
                if self_p.name == transient_url_meta.name:
                    url_io_attempts += 1
                    if fail_url_once["armed"]:
                        fail_url_once["armed"] = False
                        raise OSError("transient EIO")
                return orig_read_text(self_p, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(Path, "read_text", _flaky_url_read):
                self.assertIsNone(
                    resolve_claude_desktop_session_by_title(
                        "Transient URL Session - Claude Code",
                        page_url=f"app://localhost/epitaxy/local_{sid_transient_url}",
                        home=home,
                        wsl=False,
                        env=env,
                    )
                )
                m_rec_url = resolve_claude_desktop_session_by_title(
                    "Transient URL Session - Claude Code",
                    page_url=f"app://localhost/epitaxy/local_{sid_transient_url}",
                    home=home,
                    wsl=False,
                    env=env,
                )
                assert m_rec_url is not None
                self.assertEqual(m_rec_url.session_id, sid_transient_url)
                self.assertEqual(url_io_attempts, 2)

            # 9b) R3 #2: lstat & scandir PermissionError propagate had_io_error (fail closed), while FileNotFoundError skips cleanly
            orig_lstat = os.lstat

            def _perm_err_lstat(p: object, *a: object, **kw: object) -> os.stat_result:
                if os.path.basename(os.fspath(p)) == transient_meta.name:  # type: ignore[arg-type]
                    raise PermissionError("EACCES on sibling candidate")
                return orig_lstat(p, *a, **kw)  # type: ignore[arg-type]

            with mock.patch("agent_voice_input.workspace_claude.os.lstat", side_effect=_perm_err_lstat):
                # Title fallback MUST fail closed when a sibling candidate's lstat raises PermissionError
                self.assertIsNone(
                    resolve_claude_desktop_session_by_title(
                        "Official Pipeline Refactor Updated - Claude Code", home=home, wsl=False, env=env
                    )
                )
                # Direct URL lookup on that unreadable file also fails closed
                self.assertIsNone(
                    resolve_claude_desktop_session_by_title(
                        "Transient IO Session - Claude Code",
                        page_url=f"app://localhost/epitaxy/local_{sid_transient}",
                        home=home,
                        wsl=False,
                        env=env,
                    )
                )

            def _enoent_lstat(p: object, *a: object, **kw: object) -> os.stat_result:
                if os.path.basename(os.fspath(p)) == transient_meta.name:  # type: ignore[arg-type]
                    raise FileNotFoundError("vanished mid-scan")
                return orig_lstat(p, *a, **kw)  # type: ignore[arg-type]

            with mock.patch("agent_voice_input.workspace_claude.os.lstat", side_effect=_enoent_lstat):
                m_enoent_ok = resolve_claude_desktop_session_by_title(
                    "Official Pipeline Refactor Updated - Claude Code", home=home, wsl=False, env=env
                )
                assert m_enoent_ok is not None
                self.assertEqual(m_enoent_ok.session_id, sid_off)

            orig_scandir = os.scandir

            def _perm_err_scandir(p: object = "."):
                if os.path.basename(os.fspath(p)) == "org2":  # type: ignore[arg-type]
                    raise PermissionError("EACCES on Claude-3p org dir")
                return orig_scandir(p)  # type: ignore[arg-type]

            with mock.patch("agent_voice_input.workspace_claude.os.scandir", side_effect=_perm_err_scandir):
                self.assertIsNone(
                    resolve_claude_desktop_session_by_title(
                        "Official Pipeline Refactor Updated - Claude Code", home=home, wsl=False, env=env
                    )
                )
                self.assertIsNone(
                    resolve_claude_desktop_session_by_title(
                        "Transient URL Session - Claude Code",
                        page_url=f"app://localhost/epitaxy/local_{sid_transient_url}",
                        home=home,
                        wsl=False,
                        env=env,
                    )
                )

            # 10) R2 P1 + R3 #3: long progress prefix (>64 lines) binds cleanly; strict remaining-byte & 512 physical-line caps hold
            sid_long_ok = "66663333-3333-4333-8333-333333333333"
            _mk_code_session(official_acct, sid_long_ok, sid_long_ok, "Long Prefix Valid Session", str(repo_a), create_jsonl=False)
            long_ok_tp = home / ".claude" / "projects" / enc_a / f"{sid_long_ok}.jsonl"
            progress_prefix = [{"type": "progress", "sessionId": sid_long_ok, "step": i} for i in range(80)]
            self._write_claude_turn_jsonl(
                long_ok_tp,
                sid_long_ok,
                [("user", "Line 81 real dialogue turn"), ("assistant", "Confirmed.")],
                cwd=str(repo_a),
                extra_lines=progress_prefix,
            )
            m_long_ok = resolve_claude_desktop_session_by_title(
                "Long Prefix Valid Session - Claude Code",
                page_url=f"app://localhost/epitaxy/local_{sid_long_ok}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_long_ok is not None
            self.assertEqual(m_long_ok.session_id, sid_long_ok)

            sid_long_foreign = "66664444-4444-4444-8444-444444444444"
            _mk_code_session(official_acct, sid_long_foreign, sid_long_foreign, "Long Prefix Foreign Sid", str(repo_a), create_jsonl=False)
            long_bad_tp = home / ".claude" / "projects" / enc_a / f"{sid_long_foreign}.jsonl"
            bad_prefix = [{"type": "progress", "sessionId": sid_long_foreign, "step": i} for i in range(74)]
            bad_prefix.append({"type": "progress", "sessionId": "foreign-sid-line-75", "step": 74})
            self._write_claude_turn_jsonl(
                long_bad_tp,
                sid_long_foreign,
                [("user", "Line 76 turn"), ("assistant", "Ack.")],
                cwd=str(repo_a),
                extra_lines=bad_prefix,
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Long Prefix Foreign Sid - Claude Code",
                    page_url=f"app://localhost/epitaxy/local_{sid_long_foreign}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

            # R3 #3a: 1 MiB oversized single line MUST stop at 512 KiB + 1 without draining the whole line
            from agent_voice_input.workspace_claude import _validate_claude_desktop_jsonl

            sid_giant = "66665555-5555-4555-8555-555555555555"
            giant_tp = tmp / "giant_single_line.jsonl"
            giant_line = (
                '{"type":"progress","sessionId":"'
                + sid_giant
                + '","blob":"'
                + ("x" * (1024 * 1024))
                + '"}\n'
            )
            valid_tail = json.dumps(
                {"type": "user", "sessionId": sid_giant, "message": {"role": "user", "content": "after giant"}}
            ) + "\n"
            giant_tp.write_text(giant_line + valid_tail, encoding="utf-8")
            bytes_consumed = 0
            orig_builtin_open = open

            class _CountingBinaryFile:
                def __init__(self, inner):
                    self._inner = inner

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return self._inner.__exit__(*exc)

                def readline(self, limit: int = -1) -> bytes:
                    nonlocal bytes_consumed
                    chunk = self._inner.readline(limit)
                    bytes_consumed += len(chunk)
                    return chunk

            def _counting_open(path, mode="r", *args, **kwargs):
                fh = orig_builtin_open(path, mode, *args, **kwargs)
                if path == giant_tp and "b" in mode:
                    return _CountingBinaryFile(fh)
                return fh

            with mock.patch("builtins.open", side_effect=_counting_open):
                ok_giant, _ = _validate_claude_desktop_jsonl(giant_tp, sid_giant)
            self.assertFalse(ok_giant)
            self.assertLessEqual(bytes_consumed, 524288 + 1)
            self.assertLess(bytes_consumed, 600_000)

            # R3 #3b: 512 blank physical lines MUST count toward the 512-line cap (line 513 not penetrated)
            sid_blanks = "66666666-6666-4666-8666-666666666666"
            blanks_tp = tmp / "blank_lines_overflow.jsonl"
            blanks_tp.write_text(
                ("\n" * 512)
                + json.dumps(
                    {"type": "user", "sessionId": sid_blanks, "message": {"role": "user", "content": "line 513"}}
                )
                + "\n",
                encoding="utf-8",
            )
            ok_blanks, _ = _validate_claude_desktop_jsonl(blanks_tp, sid_blanks)
            self.assertFalse(ok_blanks)

            # R4 #2: valid head dialogue followed by oversized progress line containing nested "isSidechain": true
            # MUST stop cleanly on byte cap and still pass based on fully parsed JSON lines
            sid_nested_sc = "66667777-7777-4777-8777-777777777777"
            nested_sc_tp = tmp / "oversized_progress_nested_sidechain.jsonl"
            head_turn = json.dumps(
                {"type": "user", "sessionId": sid_nested_sc, "message": {"role": "user", "content": "Main session prompt"}}
            ) + "\n"
            oversized_prog = (
                '{"type":"progress","sessionId":"'
                + sid_nested_sc
                + '","data":{"message":{"isSidechain": true}},"blob":"'
                + ("y" * (600 * 1024))
                + '"}\n'
            )
            nested_sc_tp.write_text(head_turn + oversized_prog, encoding="utf-8")
            ok_nested_sc, resolved_nested_sc = _validate_claude_desktop_jsonl(nested_sc_tp, sid_nested_sc)
            self.assertTrue(ok_nested_sc)
            self.assertEqual(resolved_nested_sc, sid_nested_sc)

    def test_cowork_resolution_audit_dedup_authoritative_cwd_and_prior_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            docs_dir = home / "Documents" / "launch-notes"
            extra_dir = home / "Documents" / "budget-sheets"
            docs_dir.mkdir(parents=True)
            extra_dir.mkdir(parents=True)
            (docs_dir / "LaunchChecklist.md").write_text("# Checklist\n", encoding="utf-8")
            env = {"HOME": str(home)}

            cowork_acct = (
                _claude_app_support_dir(home) / "Claude" / "local-agent-mode-sessions" / "org1" / "acct1"
            )
            cowork_3p_acct = (
                _claude_app_support_dir(home) / "Claude-3p" / "local-agent-mode-sessions" / "org2" / "acct2"
            )
            cowork_acct.mkdir(parents=True)
            cowork_3p_acct.mkdir(parents=True)

            def _mk_cowork(
                acct: Path,
                raw_sid: str,
                cli_sid: str,
                title: str,
                *,
                folders: list[str] | None = None,
                folder_kinds: list[dict[str, str]] | None = None,
                last_activity: int = 1795446000000,
                primary_turns: list[tuple[str, str]] | None = None,
                audit_lines: list[dict[str, object]] | None = None,
                primary_extra_lines: list[dict[str, object]] | None = None,
            ) -> Path:
                sid8 = raw_sid[:8]
                sdir = acct / sid8
                (sdir / "outputs").mkdir(parents=True, exist_ok=True)
                meta: dict[str, object] = {
                    "sessionId": f"local_{raw_sid}",
                    "cliSessionId": cli_sid,
                    "title": title,
                    "cwd": str(sdir / "outputs"),  # internal sandbox outputs dir — MUST NEVER become match.cwd
                    "userSelectedFolders": folders if folders is not None else [],
                    "isArchived": False,
                    "lastActivityAt": last_activity,
                    "createdAt": last_activity - 1000,
                }
                if folder_kinds is not None:
                    meta["resolvedFolderKinds"] = folder_kinds
                (acct / f"local_{raw_sid}.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
                if primary_turns is not None:
                    p_tp = sdir / ".claude" / "projects" / "session" / f"{cli_sid}.jsonl"
                    self._write_claude_turn_jsonl(
                        p_tp,
                        cli_sid,
                        primary_turns,
                        extra_lines=primary_extra_lines,
                    )
                if audit_lines is not None:
                    (sdir / "audit.jsonl").write_text(
                        "\n".join(json.dumps(x, ensure_ascii=False) for x in audit_lines) + "\n",
                        encoding="utf-8",
                    )
                return sdir

            # 1) 0 mounted folders -> cwd == "", never sandbox outputs; requires /cowork/local_<uuid> route!
            sid_zero = "1000aaaa-1111-4111-8111-111111111111"
            raw_zero = "a1111111-0000-4000-8000-000000000001"
            _mk_cowork(
                cowork_acct,
                raw_zero,
                sid_zero,
                "No Folder Cowork",
                folders=[],
                primary_extra_lines=[{"type": "system", "cwd": "/private/var/empty", "sessionId": sid_zero}],
                primary_turns=[("user", "Summarize Q3 roadmap"), ("assistant", "Here is the Q3 summary.")],
            )
            # Same title WITHOUT route URL or WITH cloud Chat route MUST fail closed (P0-1 regression)
            self.assertIsNone(resolve_claude_desktop_session_by_title("No Folder Cowork - Claude", home=home, wsl=False, env=env))
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "No Folder Cowork - Claude",
                    page_url="app://localhost/chat/9999aaaa",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "No Folder Cowork - Claude",
                    page_url="app://localhost/new",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )
            # With exact /cowork/local_<uuid> route -> resolves cleanly
            m_zero = resolve_claude_desktop_session_by_title(
                "No Folder Cowork - Claude",
                page_url=f"app://localhost/cowork/local_{raw_zero}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_zero is not None
            self.assertEqual(m_zero.matched_by, "claude_desktop_cowork")
            self.assertEqual(m_zero.session_id, sid_zero)
            self.assertEqual(m_zero.cwd, "")

            # 2) Single local folder + non-local filtered out (display matching & reordered explicit paths & dict map & fail-safe)
            sid_one = "2000bbbb-2222-4222-8222-222222222222"
            raw_one = "b2222222-0000-4000-8000-000000000002"
            _mk_cowork(
                cowork_3p_acct,
                raw_one,
                sid_one,
                "Single Folder Cowork",
                folders=[str(docs_dir), "/cloud/shared-drive"],
                folder_kinds=[{"display": "/cloud/shared-drive", "kind": "remote"}, {"display": "launch-notes", "kind": "local"}],
                primary_extra_lines=[{"type": "system", "cwd": "/private/var/empty", "sessionId": sid_one}],
                primary_turns=[("user", "Check LaunchChecklist"), ("assistant", "Verified LaunchChecklist.")],
            )
            m_one = resolve_claude_desktop_session_by_title(
                "Single Folder Cowork - Claude",
                page_url=f"app://localhost/cowork/local_{raw_one}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_one is not None
            self.assertEqual(Path(m_one.cwd).resolve(), docs_dir.resolve())

            # P1-3 regressions: reordered explicit-path list, dict mapping, same-length pure strings, and uninterpretable kinds
            vf_reordered, _ = _extract_cowork_folders(
                [str(docs_dir), str(extra_dir)],
                [{"path": str(extra_dir), "kind": "remote"}, {"path": str(docs_dir), "kind": "local"}],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual([Path(p).resolve() for p in vf_reordered], [docs_dir.resolve()])
            vf_dict, _ = _extract_cowork_folders(
                [str(docs_dir), str(extra_dir)],
                {str(docs_dir): "local", str(extra_dir): "remote"},
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual([Path(p).resolve() for p in vf_dict], [docs_dir.resolve()])
            vf_str_list, _ = _extract_cowork_folders(
                [str(docs_dir), str(extra_dir)],
                ["local", "remote"],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual([Path(p).resolve() for p in vf_str_list], [docs_dir.resolve()])
            vf_unknown, unres_unknown = _extract_cowork_folders(
                [str(docs_dir)],
                {"unexpected_other_path": "local"},
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual(vf_unknown, ())
            self.assertTrue(len(unres_unknown) == 1)
            # R2 P2: mixed explicit-path item (no display) + display-only item resolves local cwd cleanly
            vf_mixed, unres_mixed = _extract_cowork_folders(
                [str(docs_dir), "/cloud/shared-drive"],
                [{"path": str(docs_dir), "kind": "local"}, {"display": "shared-drive", "kind": "remote"}],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual([Path(p).resolve() for p in vf_mixed], [docs_dir.resolve()])
            self.assertEqual(unres_mixed, ())
            # Conflicting explicit path kinds or item missing both path & display still fail safe
            vf_conflict, _ = _extract_cowork_folders(
                [str(docs_dir)],
                [{"path": str(docs_dir), "kind": "local"}, {"path": str(docs_dir), "kind": "remote"}],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual(vf_conflict, ())
            vf_nodisp, _ = _extract_cowork_folders(
                [str(docs_dir), "/cloud/shared-drive"],
                [{"path": str(docs_dir), "kind": "local"}, {"kind": "remote"}],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual(vf_nodisp, ())

            # R2 P0: Cowork local_A.json whose internal sessionId is local_B (pointing to valid B dir) MUST fail closed!
            cowork_a_raw = "e5555551-0000-4000-8000-000000000001"
            cowork_b_raw = "e5555552-0000-4000-8000-000000000002"
            cowork_b_cli = "5000eeee-5555-4555-8555-555555555555"
            _mk_cowork(
                cowork_acct,
                cowork_b_raw,
                cowork_b_cli,
                "Target B Cowork",
                folders=[],
                primary_turns=[("user", "Secret B"), ("assistant", "Secret B reply")],
            )
            spoof_meta = json.loads((cowork_acct / f"local_{cowork_b_raw}.json").read_text(encoding="utf-8"))
            (cowork_acct / f"local_{cowork_a_raw}.json").write_text(json.dumps(spoof_meta), encoding="utf-8")
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Target B Cowork - Claude",
                    page_url=f"app://localhost/cowork/local_{cowork_a_raw}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

            # 3) Multiple local folders -> cwd == ""
            sid_multi = "3000cccc-3333-4333-8333-333333333333"
            raw_multi = "c3333333-0000-4000-8000-000000000003"
            _mk_cowork(
                cowork_acct,
                raw_multi,
                sid_multi,
                "Multi Folder Cowork",
                folders=[str(docs_dir), str(extra_dir)],
                primary_turns=[("user", "Compare both folders"), ("assistant", "Compared.")],
            )
            m_multi = resolve_claude_desktop_session_by_title(
                "Multi Folder Cowork - Claude",
                page_url=f"app://localhost/cowork/local_{raw_multi}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_multi is not None
            self.assertEqual(m_multi.cwd, "")

            # 4) P0-2 regression: unmounted external drive folders preserve raw unresolved paths for conflict disambiguation
            dup_cowork_raw = "d4444444-0000-4000-8000-000000000004"
            shared_cowork_sid = "4000dddd-4444-4444-8444-444444444444"
            _mk_cowork(
                cowork_acct,
                dup_cowork_raw,
                shared_cowork_sid,
                "Unmounted Drive Cowork",
                folders=["/Volumes/ExtDriveA/project"],
                primary_turns=[("user", "a"), ("assistant", "b")],
            )
            _mk_cowork(
                cowork_3p_acct,
                dup_cowork_raw,
                shared_cowork_sid,
                "Unmounted Drive Cowork",
                folders=["/Volumes/ExtDriveB/project"],
                primary_turns=[("user", "a"), ("assistant", "b")],
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Unmounted Drive Cowork - Claude",
                    page_url=f"app://localhost/cowork/local_{dup_cowork_raw}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

            # 5) P1-4 regression: audit.jsonl keeps lone desktop_app+_audit_hmac turn, then deduplicates matching uuid across incremental reads!
            sid_audit = "6000ffff-6666-4666-8666-666666666666"
            raw_audit = "f6666666-0000-4000-8000-000000000006"
            sdir_audit = _mk_cowork(
                cowork_acct,
                raw_audit,
                sid_audit,
                "Audit Fallback Cowork",
                folders=[],
                primary_turns=None,
                audit_lines=[
                    {"type": "system", "cwd": "/private/var/empty", "session_id": sid_audit},
                    {
                        "type": "user",
                        "uuid": "u-1",
                        "session_id": sid_audit,
                        "client_platform": "desktop_app",
                        "_audit_hmac": "deadbeef",
                        "_audit_timestamp": "2026-11-24T01:00:00Z",
                        "message": {"role": "user", "content": [{"type": "text", "text": "Prepare release notes for CoworkSync."}]},
                    },
                ],
            )
            m_audit = resolve_claude_desktop_session_by_title(
                "Audit Fallback Cowork - Claude",
                page_url=f"app://localhost/cowork/local_{raw_audit}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_audit is not None
            self.assertTrue(m_audit.jsonl_path.endswith("audit.jsonl"))
            self.assertEqual(m_audit.session_id, sid_audit)

            # Non-empty corrupt primary JSONL must fail closed instead of falling back to audit.jsonl (P1-2)
            sid_bad_pri = "7000aaaa-7777-4777-8777-777777777777"
            raw_bad_pri = "a7777777-0000-4000-8000-000000000007"
            sdir_bad = _mk_cowork(
                cowork_acct,
                raw_bad_pri,
                sid_bad_pri,
                "Corrupt Primary No Audit Bypass",
                folders=[],
                primary_turns=None,
                audit_lines=[
                    {"type": "user", "session_id": sid_bad_pri, "message": {"role": "user", "content": "ok"}},
                ],
            )
            bad_pri = sdir_bad / ".claude" / "projects" / "session" / f"{sid_bad_pri}.jsonl"
            bad_pri.parent.mkdir(parents=True, exist_ok=True)
            bad_pri.write_text("{broken json\nstill broken\n", encoding="utf-8")
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Corrupt Primary No Audit Bypass - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_bad_pri}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

            # P1-2: Audit with no SID or with conflicting second-line SID fails closed
            raw_nosid_audit = "a8888881-0000-4000-8000-000000000008"
            _mk_cowork(
                cowork_acct,
                raw_nosid_audit,
                "",
                "No Sid Audit",
                folders=[],
                primary_turns=None,
                audit_lines=[{"type": "user", "message": {"role": "user", "content": "orphan"}}],
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "No Sid Audit - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_nosid_audit}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )
            raw_mixed_audit = "a8888888-0000-4000-8000-000000000008"
            sid_mixed_audit = "8000aaaa-8888-4888-8888-888888888888"
            _mk_cowork(
                cowork_acct,
                raw_mixed_audit,
                sid_mixed_audit,
                "Mixed Sid Audit",
                folders=[],
                primary_turns=None,
                audit_lines=[
                    {"type": "user", "session_id": sid_mixed_audit, "message": {"role": "user", "content": "good"}},
                    {"type": "assistant", "session_id": "foreign-sid-999", "message": {"role": "assistant", "content": "leaked"}},
                ],
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Mixed Sid Audit - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_mixed_audit}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

            # 6) Chat isolation: unmatched "- Claude" title returns None
            self.assertIsNone(resolve_claude_desktop_session_by_title("日常问答 - Claude", home=home, wsl=False, env=env))

            # 7) SessionTracker checks: lone desktop_app turn preserved, incremental duplicate dropped, foreign SID isolated,
            #    authoritative_cwd preserved, and Cowork skipping CLI prior_session
            rich_cli_sid = "9999aaaa-9999-4999-8999-999999999999"
            enc_docs = encode_claude_project_dir(str(docs_dir), wsl=False)[0]
            rich_cli_tp = home / ".claude" / "projects" / enc_docs / f"{rich_cli_sid}.jsonl"
            self._write_claude_turn_jsonl(
                rich_cli_tp,
                rich_cli_sid,
                [
                    ("user", "Implement UltraSecretCliPriorToken " + ("padding " * 80)),
                    ("assistant", "Updated UltraSecretCliPriorToken " + ("details " * 80)),
                    ("user", "Verify UltraSecretCliPriorToken " + ("checks " * 80)),
                    ("assistant", "All UltraSecretCliPriorToken checks pass " + ("green " * 80)),
                ],
                cwd=str(docs_dir),
            )

            tracker = SessionTracker(home_dir=home, runtime_dir=tmp / "rt", env=env, cold_start_fallback="auto")
            try:
                # First sync: lone desktop_app+_audit_hmac user turn MUST be retained (not dropped!)
                snap_audit_1 = tracker.sync_ide_session(m_audit, cold_start_fallback="auto")
                self.assertEqual(
                    snap_audit_1.clean_turns,
                    (("user", "Prepare release notes for CoworkSync."),),
                )
                # Append backend duplicate of same uuid + dual-identity (uuid+mid vs mid-only) + distinct assistant text under same mid + foreign SID
                with open(sdir_audit / "audit.jsonl", "a", encoding="utf-8") as af:
                    af.write(
                        json.dumps(
                            {
                                "type": "user",
                                "uuid": "u-1",
                                "session_id": sid_audit,
                                "client_platform": None,
                                "_audit_hmac": "deadbeef",
                                "message": {"role": "user", "content": [{"type": "text", "text": "Prepare release notes for CoworkSync."}]},
                            }
                        )
                        + "\n"
                    )
                    af.write(
                        json.dumps(
                            {
                                "type": "user",
                                "uuid": "u-foreign",
                                "session_id": "foreign-sid-other",
                                "message": {"role": "user", "content": [{"type": "text", "text": "Foreign leaked prompt"}]},
                            }
                        )
                        + "\n"
                    )
                    af.write(
                        json.dumps(
                            {
                                "type": "assistant",
                                "uuid": "a-1",
                                "session_id": sid_audit,
                                "_audit_hmac": "cafebabe",
                                "message": {"id": "msg-a-1", "role": "assistant", "content": [{"type": "text", "text": "Drafted release notes for CoworkSync."}]},
                            }
                        )
                        + "\n"
                    )
                    # R2 P1 #4a: duplicate carrying only message.id (matching prior uuid+message.id turn) MUST be dropped
                    af.write(
                        json.dumps(
                            {
                                "type": "assistant",
                                "session_id": sid_audit,
                                "message": {"id": "msg-a-1", "role": "assistant", "content": [{"type": "text", "text": "Drafted release notes for CoworkSync."}]},
                            }
                        )
                        + "\n"
                    )
                    # R2 P1 #4b: reverse order (message.id-only first, then uuid+message.id duplicate) MUST keep once
                    af.write(
                        json.dumps(
                            {
                                "type": "user",
                                "session_id": sid_audit,
                                "message": {"id": "msg-u-2", "role": "user", "content": [{"type": "text", "text": "Check changelog."}]},
                            }
                        )
                        + "\n"
                    )
                    af.write(
                        json.dumps(
                            {
                                "type": "user",
                                "uuid": "u-2",
                                "session_id": sid_audit,
                                "message": {"id": "msg-u-2", "role": "user", "content": [{"type": "text", "text": "Check changelog."}]},
                            }
                        )
                        + "\n"
                    )
                    # R2 P1 #4c: two assistant records sharing message.id with DIFFERENT text MUST BOTH be preserved, exact repeat dropped
                    af.write(
                        json.dumps(
                            {
                                "type": "assistant",
                                "session_id": sid_audit,
                                "message": {"id": "msg-multi-2", "role": "assistant", "content": [{"type": "text", "text": "Part 1: verified dates."}]},
                            }
                        )
                        + "\n"
                    )
                    af.write(
                        json.dumps(
                            {
                                "type": "assistant",
                                "session_id": sid_audit,
                                "message": {"id": "msg-multi-2", "role": "assistant", "content": [{"type": "text", "text": "Part 2: verified links."}]},
                            }
                        )
                        + "\n"
                    )
                    af.write(
                        json.dumps(
                            {
                                "type": "assistant",
                                "session_id": sid_audit,
                                "message": {"id": "msg-multi-2", "role": "assistant", "content": [{"type": "text", "text": "Part 2: verified links."}]},
                            }
                        )
                        + "\n"
                    )
                snap_audit_2 = tracker.sync_ide_session(m_audit, cold_start_fallback="auto")
                self.assertEqual(
                    snap_audit_2.clean_turns,
                    (
                        ("user", "Prepare release notes for CoworkSync."),
                        ("assistant", "Drafted release notes for CoworkSync."),
                        ("user", "Check changelog."),
                        ("assistant", "Part 1: verified dates."),
                        ("assistant", "Part 2: verified links."),
                    ),
                )
                self.assertEqual(snap_audit_2.match.cwd, "")

                snap_zero = tracker.sync_ide_session(m_zero, cold_start_fallback="auto")
                self.assertEqual(snap_zero.match.cwd, "")

                snap_one = tracker.sync_ide_session(m_one, cold_start_fallback="auto")
                self.assertEqual(Path(snap_one.match.cwd).resolve(), docs_dir.resolve())
                self.assertFalse(snap_one.prior_hotwords_used)
                self.assertIn("LaunchChecklist", snap_one.hotwords)
                self.assertNotIn("UltraSecretCliPriorToken", snap_one.hotwords)
                prior_chunk, dialog_chunks, _ = tracker.get_refiner_context_with_prior(
                    snap_one.session_key, workspace_cwd=snap_one.match.cwd
                )
                self.assertEqual(prior_chunk, "")
                self.assertTrue(any("LaunchChecklist" in c for c in dialog_chunks))
            finally:
                tracker.close()

    def test_daemon_promotion_probe_route_and_same_window_verifier(self) -> None:
        from agent_voice_input.daemon import _Stage1State, _make_desktop_same_window_verifier

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            rt = tmp / "rt"
            repo = home / "repos" / "voice-engine"
            repo.mkdir(parents=True)
            git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            git_env.update({"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e.com", "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e.com"})
            if shutil.which("git") is not None:
                subprocess.run(["git", "init", "-q"], cwd=str(repo), env=git_env, check=True)
            else:
                (repo / ".git").mkdir(exist_ok=True)
            (repo / "router_core.py").write_text("x = 1\n", encoding="utf-8")

            env = {"HOME": str(home)}
            sid_code_1 = "1234aaaa-1111-4111-8111-111111111111"
            sid_code_2 = "5678bbbb-2222-4222-8222-222222222222"
            sid_cowork = "9012cccc-3333-4333-8333-333333333333"

            code_acct = _claude_app_support_dir(home) / "Claude-3p" / "claude-code-sessions" / "org1" / "acct1"
            code_acct.mkdir(parents=True)
            enc_repo = encode_claude_project_dir(str(repo), wsl=False)[0]
            for sid, title in (
                (sid_code_1, "Refactor Voice Router Engine"),
                (sid_code_2, "Another Code Thread"),
            ):
                (code_acct / f"local_{sid}.json").write_text(
                    json.dumps(
                        {
                            "sessionId": f"local_{sid}",
                            "cliSessionId": sid,
                            "title": title,
                            "cwd": str(repo),
                            "isArchived": False,
                            "lastFocusedAt": 1795446700000,
                        }
                    ),
                    encoding="utf-8",
                )
                self._write_claude_turn_jsonl(
                    home / ".claude" / "projects" / enc_repo / f"{sid}.jsonl",
                    sid,
                    [("user", f"Inspect {title} in router_core.py"), ("assistant", f"Reviewed {title}.")],
                    cwd=str(repo),
                )

            cowork_acct = _claude_app_support_dir(home) / "Claude" / "local-agent-mode-sessions" / "org1" / "acct1"
            cowork_acct.mkdir(parents=True)
            (cowork_acct / "local_c9012345-0000-4000-8000-000000000000.json").write_text(
                json.dumps(
                    {
                        "sessionId": "local_c9012345-0000-4000-8000-000000000000",
                        "cliSessionId": sid_cowork,
                        "title": "Design Doc Review",
                        "cwd": str(cowork_acct / "c9012345" / "outputs"),
                        "userSelectedFolders": [],
                        "isArchived": False,
                        "lastActivityAt": 1795446800000,
                    }
                ),
                encoding="utf-8",
            )
            self._write_claude_turn_jsonl(
                cowork_acct / "c9012345" / ".claude" / "projects" / "session" / f"{sid_cowork}.jsonl",
                sid_cowork,
                [("user", "Polish section 2 of Design Doc"), ("assistant", "Updated section 2.")],
            )

            class _FakePlat:
                def is_allowed_terminal(self, win: ForegroundWindow) -> bool:
                    return is_terminal_window(win)

                def get_foreground_window(self) -> ForegroundWindow:
                    return ForegroundWindow()

                def deliver_text(self, *args: object, **kwargs: object) -> PasteOutcome:
                    return PasteOutcome(True, False, "pasted", "fake")

                def hud(self, *args: object, **kwargs: object) -> None:
                    pass

                def beep(self, *args: object, **kwargs: object) -> None:
                    pass

            tracker = SessionTracker(home_dir=home, runtime_dir=rt, env=env)
            cfg = Config()
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_FakePlat(),
                asr_provider=_DummyAsr("test"),
                tracker=tracker,
            )
            try:
                # 1) probe_route for Code promotion
                r_code = daemon._execute_probe_route(
                    {
                        "bundle_id": "com.anthropic.claudefordesktop",
                        "process": "Claude",
                        "title": "Refactor Voice Router Engine - Claude Code",
                        "hwnd": 701,
                    }
                )
                self.assertTrue(r_code["ok"])
                self.assertEqual(r_code["mode"], "agent")
                self.assertEqual(r_code["matched_by"], "claude_desktop_code")
                self.assertNotIn("hotwords_scope", r_code)
                self.assertNotIn("target_app_hint", r_code)
                self.assertEqual(r_code["workspace_name"], "voice-engine")
                self.assertGreater(r_code["ctx_chars"], 0)

                # 2) probe_route for Cowork promotion (requires exact /cowork/local_<uuid> page_url)
                r_cowork = daemon._execute_probe_route(
                    {
                        "bundle_id": "com.anthropic.claudefordesktop",
                        "process": "Claude",
                        "title": "Design Doc Review - Claude",
                        "page_url": "app://localhost/cowork/local_c9012345-0000-4000-8000-000000000000",
                        "hwnd": 702,
                    }
                )
                self.assertTrue(r_cowork["ok"])
                self.assertEqual(r_cowork["mode"], "agent")
                self.assertEqual(r_cowork["matched_by"], "claude_desktop_cowork")
                self.assertEqual(r_cowork["workspace_name"], "")
                self.assertGreater(r_cowork["ctx_chars"], 0)

                # Same-titled cloud Chat (or missing page_url) MUST stay general (opposite routing!)
                for chat_url in ("app://localhost/chat/99990000", "app://localhost/new", ""):
                    r_same_title_chat = daemon._execute_probe_route(
                        {
                            "bundle_id": "com.anthropic.claudefordesktop",
                            "process": "Claude",
                            "title": "Design Doc Review - Claude",
                            "page_url": chat_url,
                            "hwnd": 702,
                        }
                    )
                    self.assertEqual(r_same_title_chat["mode"], "general")
                    self.assertEqual(r_same_title_chat["ctx_chars"], 0)

                # 3) probe_route for Chat fallback and explicit_mode="general"
                r_chat = daemon._execute_probe_route(
                    {
                        "bundle_id": "com.anthropic.claudefordesktop",
                        "process": "Claude",
                        "title": "Casual Lunch Ideas - Claude",
                        "page_url": "app://localhost/chat/11223344",
                        "hwnd": 703,
                    }
                )
                self.assertEqual(r_chat["mode"], "general")
                self.assertNotIn("target_app_hint", r_chat)
                self.assertNotIn("hotwords_scope", r_chat)
                self.assertEqual(r_chat["ctx_chars"], 0)

                r_explicit_gen = daemon._execute_probe_route(
                    {
                        "mode": "general",
                        "bundle_id": "com.anthropic.claudefordesktop",
                        "process": "Claude",
                        "title": "Refactor Voice Router Engine - Claude Code",
                        "page_url": f"app://localhost/epitaxy/local_{sid_code_1}",
                        "hwnd": 701,
                    }
                )
                self.assertEqual(r_explicit_gen["mode"], "general")
                self.assertEqual(r_explicit_gen["ctx_chars"], 0)

                # 4a) Pre-delivery same_window_verifier for URL-promoted Claude Desktop (route identity enforced!)
                orig_url = f"app://localhost/epitaxy/local_{sid_code_1}"
                orig = ForegroundWindow(
                    hwnd=701,
                    process="Claude",
                    bundle_id="com.anthropic.claudefordesktop",
                    title="Refactor Voice Router Engine - Claude Code",
                    page_url=orig_url,
                )
                st_route = _Stage1State(
                    t_total0=time.monotonic(),
                    win=orig,
                    claude_promoted_sid=sid_code_1,
                    claude_promoted_route_id=f"code:local_{sid_code_1}",
                )
                v_route = _make_desktop_same_window_verifier(st_route, tracker=tracker, env=env)
                assert v_route is not None
                # Same route -> allowed
                self.assertTrue(v_route(orig))
                # Same title but switched to another session URL, /new, /chat, or missing URL -> BLOCKED!
                for bad_url in (
                    f"app://localhost/epitaxy/local_{sid_code_2}",
                    "app://localhost/new",
                    "app://localhost/chat/12345",
                    "",
                ):
                    self.assertFalse(
                        v_route(
                            ForegroundWindow(
                                hwnd=701,
                                process="Claude",
                                bundle_id="com.anthropic.claudefordesktop",
                                title="Refactor Voice Router Engine - Claude Code",
                                page_url=bad_url,
                            )
                        ),
                        f"expected blocked for bad_url={bad_url!r}",
                    )

                # 4b) Pre-delivery same_window_verifier for title-fallback Code promotion (NEVER skips re-resolution on same title!)
                orig_no_url = ForegroundWindow(
                    hwnd=701,
                    process="Claude",
                    bundle_id="com.anthropic.claudefordesktop",
                    title="Refactor Voice Router Engine - Claude Code",
                )
                st_fb = _Stage1State(t_total0=time.monotonic(), win=orig_no_url, claude_promoted_sid=sid_code_1)
                v_fb = _make_desktop_same_window_verifier(st_fb, tracker=tracker, env=env)
                assert v_fb is not None
                self.assertTrue(v_fb(orig_no_url))
                self.assertTrue(
                    v_fb(
                        ForegroundWindow(
                            hwnd=701,
                            process="Claude",
                            bundle_id="com.anthropic.claudefordesktop",
                            title="Refactor Voice Router... - Claude Code",
                        )
                    )
                )
                # Switched to another Code thread or Chat -> blocked
                self.assertFalse(
                    v_fb(
                        ForegroundWindow(
                            hwnd=701,
                            process="Claude",
                            bundle_id="com.anthropic.claudefordesktop",
                            title="Another Code Thread - Claude Code",
                        )
                    )
                )
                self.assertFalse(
                    v_fb(
                        ForegroundWindow(
                            hwnd=701,
                            process="Claude",
                            bundle_id="com.anthropic.claudefordesktop",
                            title="Casual Lunch Ideas - Claude",
                        )
                    )
                )
                # P0-2 regression: a second active session with the SAME title appears mid-dictation ->
                # even though cur_title == orig_title, verifier MUST re-run resolver and fail closed!
                sid_dup_live = "7777dddd-4444-4444-8444-444444444444"
                (code_acct / f"local_{sid_dup_live}.json").write_text(
                    json.dumps(
                        {
                            "sessionId": f"local_{sid_dup_live}",
                            "cliSessionId": sid_dup_live,
                            "title": "Refactor Voice Router Engine",
                            "cwd": str(repo),
                            "isArchived": False,
                            "lastFocusedAt": 1795446999000,
                        }
                    ),
                    encoding="utf-8",
                )
                self._write_claude_turn_jsonl(
                    home / ".claude" / "projects" / enc_repo / f"{sid_dup_live}.jsonl",
                    sid_dup_live,
                    [("user", "New conflicting session"), ("assistant", "Ack.")],
                    cwd=str(repo),
                )
                self.assertFalse(v_fb(orig_no_url))

                # 5) Page URL parser strict origin + 36-char UUID edge cases & MacOSPlatform page_url passthrough
                valid_u = "a1b2c3d4-1111-4222-8333-444455556666"
                self.assertEqual(_parse_claude_desktop_page_url(""), ("", ""))
                self.assertEqual(_parse_claude_desktop_page_url(f"app://localhost/cowork/local_{valid_u}"), ("cowork", f"local_{valid_u}"))
                self.assertEqual(_parse_claude_desktop_page_url(f"app://localhost/cowork/local_{valid_u}/"), ("cowork", f"local_{valid_u}"))
                self.assertEqual(_parse_claude_desktop_page_url(f"app://localhost/epitaxy/local_{valid_u}"), ("code", f"local_{valid_u}"))
                self.assertEqual(_parse_claude_desktop_page_url(f"app://localhost/code/local_{valid_u}"), ("code", f"local_{valid_u}"))
                self.assertEqual(_parse_claude_desktop_page_url(f"https://claude.ai/cowork/local_{valid_u}"), ("cowork", f"local_{valid_u}"))
                self.assertEqual(_parse_claude_desktop_page_url(f"https://claude.ai/code/local_{valid_u}"), ("code", f"local_{valid_u}"))
                for bad_route in (
                    "about:rejected",
                    "app://localhost/new",
                    "https://claude.ai/chat/123",
                    "app://localhost/cowork/local_a1b2-c3d4",
                    f"app://evil.local/cowork/local_{valid_u}",
                    f"app://localhost:8080/cowork/local_{valid_u}",
                    f"app://user@localhost/cowork/local_{valid_u}",
                    f"https://evil.example/cowork/local_{valid_u}",
                    f"https://claude.ai:443/cowork/local_{valid_u}",
                    f"http://localhost/cowork/local_{valid_u}",
                    f"app://localhost/cowork/local_{valid_u}/extra",
                    f"app://localhost/prefix/cowork/local_{valid_u}",
                    f"app://localhost/cowork/local_{valid_u}//",
                    "app://localhost/cowork/local_a1\nb2",
                ):
                    self.assertEqual(_parse_claude_desktop_page_url(bad_route), ("non_session", ""), f"expected non_session for {bad_route!r}")

                plat = MacOSPlatform(Config(), env=env)
                try:
                    hint_win = ForegroundWindow(
                        hwnd=702,
                        process="Claude",
                        bundle_id="com.anthropic.claudefordesktop",
                        title="Design Doc Review - Claude",
                        ax_trusted=True,
                        page_url="app://localhost/cowork/local_c9012345-0000-4000-8000-000000000000",
                    )
                    res_hint = plat.get_foreground_window(hint=hint_win)
                    self.assertEqual(res_hint.page_url, hint_win.page_url)
                    with mock.patch.object(plat, "_has_managed_shim", return_value=True), mock.patch.object(
                        plat,
                        "_shim_rpc",
                        return_value={
                            "ok": True,
                            "hwnd": 702,
                            "process": "Claude",
                            "bundle_id": "com.anthropic.claudefordesktop",
                            "pid": 1234,
                            "title": "Design Doc Review - Claude",
                            "document": "",
                            "page_url": "app://localhost/cowork/local_c9012345-0000-4000-8000-000000000000",
                            "ax_trusted": True,
                        },
                    ):
                        res_rpc = plat.get_foreground_window()
                    self.assertEqual(res_rpc.page_url, "app://localhost/cowork/local_c9012345-0000-4000-8000-000000000000")
                finally:
                    plat.close()
            finally:
                tracker.close()


if __name__ == "__main__":
    unittest.main()
