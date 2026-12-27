"""Comprehensive offline hermetic test suite for v0.11.0 SSH Remote Linux routing & Phase 0 crosstalk veto."""
from __future__ import annotations

import ast
from dataclasses import replace
import gzip
import io
import json
import os
from pathlib import Path
import random
import select
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input import _remote_probe  # noqa: E402
from agent_voice_input import cli as cli_mod  # noqa: E402
from agent_voice_input import cli_doctor as cli_doctor_mod  # noqa: E402
from agent_voice_input import platform_macos as pmac  # noqa: E402
from agent_voice_input import session_ctx as sctx_mod  # noqa: E402
from agent_voice_input import session_title as VST  # noqa: E402
from agent_voice_input._tmux import TmuxClientInfo, TmuxPaneInfo, TmuxServerSnapshot  # noqa: E402
from agent_voice_input.app_scope import (  # noqa: E402
    classify_window_category,
    is_dedicated_ssh_client_window,
    is_remote_ide_window,
    resolve_windows_paste_chord,
)
from agent_voice_input.asr_base import BaseAsrProvider  # noqa: E402
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.audio_proc import pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    Config,
    ConfigError,
    RefinerConfig,
    RemoteConfig,
    RemoteHostConfig,
    ensure_secure_dir,
    load_config,
)
from agent_voice_input.daemon import VoiceInputDaemon, create_platform, run_pipeline_once  # noqa: E402
from agent_voice_input.platform_wsl import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.refiner_core import BaseRefiner, RefinerResult  # noqa: E402
from agent_voice_input.remote_ssh import (  # noqa: E402
    RemoteSshManager,
    build_probe_stdin_payload,
    build_safe_ssh_argv,
    decode_probe_stdout,
    resolve_ssh_executable,
)
from agent_voice_input._remote_probe import (  # noqa: E402
    _cwd_match_rank,
    _is_broad_or_unsafe_workspace_dir,
    _match_cli_process,
    _normalize_cwd,
    _read_trusted_registry_json,
    encode_claude_project_dir,
    trim_turns_chunk_aligned,
)
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.session_discovery import (  # noqa: E402
    _collect_claude_storage_matches,
    _collect_codex_storage_matches,
    _disambiguate_candidates,
    _find_storage_session_for_cli,
    _query_pid_codex_rollout_paths,
    _resolve_valid_agy_root_meta,
    _upgrade_agy_transcript_path,
    scan_proc_root_sessions,
)
from agent_voice_input.session_model import (  # noqa: E402
    SessionState,
    TitleHint,
    chunk_turns_for_refiner,
    parse_window_title_hint,
)
from agent_voice_input.session_registry import (  # noqa: E402
    EMPTY_REGISTRY_VERDICT,
    _lookup_by_short_prefix,
    _scan_nonproc_fallback_sessions,
    write_session_registry_entry,
)
from agent_voice_input.workspace_ctx import (  # noqa: E402
    SessionMatch,
    _resolve_safe_local_dir,
    resolve_ide_workspace_cwd,
)
from tests._win_test_helpers import (  # noqa: E402
    harden_private_path,
    win_base_subproc_env,
    win_live_registry_pid_context,
)


def _make_voiced_wav(duration_sec: float = 0.6) -> bytes:
    import math

    sr = 16000
    n = int(sr * duration_sec)
    samples = bytearray()
    for i in range(n):
        val = int(9000 * math.sin(2.0 * math.pi * 220.0 * (i / sr)))
        samples.extend(struct.pack("<h", val))
    return pack_pcm16_mono_wav(bytes(samples), sample_rate=sr)


def _write_fake_proc(
    proc_root: Path,
    pid: int,
    *,
    comm: str,
    ppid: int = 1,
    psid: int | None = None,
    tty_nr: int = 0,
    cwd: str = "",
    cmdline: list[str] | tuple[str, ...] = (),
    fds: dict[str, str] | None = None,
) -> Path:
    eff_psid = pid if psid is None else psid
    pdir = proc_root / str(pid)
    (pdir / "fd").mkdir(parents=True, exist_ok=True)
    stat_line = f"{pid} ({comm}) S {ppid} {eff_psid} {eff_psid} {tty_nr} 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n"
    (pdir / "stat").write_text(stat_line, encoding="utf-8")
    (pdir / "comm").write_text(f"{comm}\n", encoding="utf-8")
    eff_cmd = list(cmdline) if cmdline else [comm]
    (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in eff_cmd) + b"\x00")
    if cwd:
        os.symlink(cwd, pdir / "cwd")
    for fd_k, target in (fds or {}).items():
        os.symlink(target, pdir / "fd" / str(fd_k))
    return pdir


def _write_claude_jsonl(
    home: Path,
    sid: str,
    cwd: str,
    turns: list[tuple[str, str]],
    *,
    mtime: float | None = None,
    is_sidechain: bool = False,
) -> Path:
    encs = encode_claude_project_dir(cwd)
    pdir = home / ".claude" / "projects" / (encs[0] if encs else "-proj")
    pdir.mkdir(parents=True, exist_ok=True)
    jf = pdir / f"{sid}.jsonl"
    lines: list[str] = []
    for role, text in turns:
        rec = {
            "sessionId": sid,
            "cwd": cwd,
            "isSidechain": is_sidechain,
            "type": role,
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
        }
        lines.append(json.dumps(rec, ensure_ascii=False))
    jf.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(jf, (mtime, mtime))
    return jf


def _write_codex_jsonl(
    home: Path,
    sid: str,
    cwd: str,
    turns: list[tuple[str, str]],
    *,
    mtime: float | None = None,
    source: str = "cli",
) -> Path:
    sdir = home / ".codex" / "sessions" / "2026" / "11" / "19"
    sdir.mkdir(parents=True, exist_ok=True)
    jf = sdir / f"rollout-2026-11-19T12-00-00-{sid}.jsonl"
    lines = [
        json.dumps(
            {"type": "session_meta", "payload": {"id": sid, "source": source, "cwd": cwd}},
            ensure_ascii=False,
        )
    ]
    for role, text in turns:
        itype = "UserMessage" if role == "user" else "AgentMessage"
        lines.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": itype, "content": [{"type": "text", "text": text}]},
                    },
                },
                ensure_ascii=False,
            )
        )
    jf.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(jf, (mtime, mtime))
    return jf


def _write_agy_jsonl(
    home: Path,
    cid: str,
    cwd: str,
    turns: list[tuple[str, str]],
    *,
    mtime: float | None = None,
    subagent: bool = False,
) -> tuple[Path, Path]:
    pdir = home / ".gemini" / "antigravity-cli" / "presence"
    pdir.mkdir(parents=True, exist_ok=True)
    lock_f = pdir / f"{cid}.lock"
    lock_f.write_text("", encoding="utf-8")
    logs = home / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    tf = logs / "transcript_full.jsonl"
    lines: list[str] = []
    if subagent:
        lines.append(
            json.dumps(
                {
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "[Message] timestamp=2026-11-19T00:00:00Z sender=parent <subagent_reminder>",
                }
            )
        )
    for idx, (role, text) in enumerate(turns):
        if role == "user":
            prefix = f"<user_information>\nCommand Working Directory: {cwd}\n</user_information>\n" if idx == 0 else ""
            lines.append(
                json.dumps(
                    {
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": f"{prefix}<USER_REQUEST>{text}</USER_REQUEST>",
                    },
                    ensure_ascii=False,
                )
            )
        else:
            lines.append(
                json.dumps(
                    {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": text},
                    ensure_ascii=False,
                )
            )
    tf.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(tf, (mtime, mtime))
    return tf, lock_f


class _CaptureAsr(BaseAsrProvider):
    provider_name = "fake_asr"

    def __init__(self, draft: str = "请检查 remote_ssh 模块的熔断器状态") -> None:
        self.draft = draft
        self.contexts: list[AsrContext] = []

    def transcribe(
        self,
        wav_bytes: bytes,
        *,
        context: AsrContext | None = None,
        is_cancelled=None,
        cancel_token=None,
    ) -> AsrResult:
        del wav_bytes, is_cancelled, cancel_token
        if context is not None:
            self.contexts.append(context)
        return AsrResult(text=self.draft, provider="fake_asr", model="fake-asr-1", latency_ms=5)


class _CaptureRefiner(BaseRefiner):
    provider_name = "fake_refiner"

    def __init__(self, tracker: SessionTracker) -> None:
        self.tracker = tracker
        self.calls: list[dict[str, object]] = []

    def refine(
        self,
        asr_input: AsrResult | str,
        *,
        session_key: str = "",
        mode: str = "agent",
        workspace_cwd: str = "",
        **kwargs: object,
    ) -> RefinerResult:
        del kwargs
        asr_text = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
        chunks, git_ctx = self.tracker.get_refiner_context(
            session_key, workspace_cwd=workspace_cwd
        )
        self.calls.append(
            {
                "session_key": session_key,
                "mode": mode,
                "chunks": list(chunks),
                "git_ctx": git_ctx,
            }
        )
        ctx_chars = sum(len(c) for c in chunks) + len(git_ctx)
        return RefinerResult(
            text=asr_text,
            provider="fake_refiner",
            model="fake-ref-1",
            latency_ms=4,
            context_chars=ctx_chars,
            context_chunks=len(chunks),
        )


class _FakeVoicePlatform:
    def __init__(self, wav_bytes: bytes, fg_win: ForegroundWindow) -> None:
        self._wav = wav_bytes
        self.fg_win = fg_win
        self.pasted: list[str] = []

    def is_allowed_terminal(self, win: ForegroundWindow) -> bool:
        return classify_window_category(win, is_terminal=lambda w: w.process == "WindowsTerminal.exe") == "terminal"

    def get_foreground_window(self) -> ForegroundWindow:
        return self.fg_win

    def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
        return hint if (hint is not None and (hint.title or hint.process)) else self.fg_win

    def start_recording(self, runtime_dir: Path, **kwargs: object) -> None:
        del runtime_dir, kwargs

    def stop_recording(self, **kwargs: object) -> tuple[bytes, str]:
        del kwargs
        return self._wav, "wasapi"

    def cancel_recording(self) -> None:
        pass

    def hud(self, state: str, **kwargs: object) -> None:
        del state, kwargs

    def beep(self, kind: str) -> None:
        del kind

    def deliver_text(self, text: str, **kwargs: object) -> PasteOutcome:
        del kwargs
        self.pasted.append(text)
        return PasteOutcome(True, True, "ok", "WindowsTerminal.exe")

    def close(self, *, deadline: float | None = None) -> None:
        pass


class SshRemoteLinuxV011Tests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, val in (
            ("agent_voice_input.session_ctx._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_registry._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_discovery.ps_proc_info_with_start", None),
        ):
            p = mock.patch(target, return_value=val)
            p.start()
            self.addCleanup(p.stop)

    def test_phase0_crosstalk_veto_ssh_clients_remote_titles_ide_and_dead_tag(self) -> None:
        with tempfile.TemporaryDirectory() as td, win_live_registry_pid_context():
            root = Path(td)
            home, proc = root / "home", root / "proc"
            rt = ensure_secure_dir(root / "rt")
            same_repo = home / "repos" / "agent-voice-input"
            (same_repo / ".git").mkdir(parents=True)
            home.mkdir(parents=True, exist_ok=True)

            # Background live local Claude session in ~/repos/agent-voice-input
            local_sid = "11112222-3333-4444-8555-666677778888"
            local_jf = _write_claude_jsonl(
                home,
                local_sid,
                str(same_repo),
                [("user", "LOCAL_BACKGROUND_SECRET_TURN")],
                mtime=1500.0,
            )
            if os.name != "nt":
                proc.mkdir(parents=True, exist_ok=True)
                pts_local = root / "pts_local"
                pts_local.write_text("", encoding="utf-8")
                os.utime(pts_local, (1500.0, 1500.0))
                _write_fake_proc(
                    proc,
                    501,
                    comm="claude",
                    cwd=str(same_repo),
                    cmdline=["claude"],
                    fds={"0": str(pts_local)},
                )
                reg_pid = 501
                reg_tty = str(pts_local)
                eff_proc: Path | None = proc
            else:
                reg_pid = os.getpid()
                reg_tty = ""
                eff_proc = None

            write_session_registry_entry(
                rt,
                cli="claude",
                session_id=local_sid,
                jsonl_path=str(local_jf),
                cwd=str(same_repo),
                tty=reg_tty,
                agent_pid=reg_pid,
            )

            # Exited historical transcript on local disk (for Bug D 8-hex collision check)
            dead_sid = "deadbeef-9999-4888-a777-000011112222"
            _write_claude_jsonl(
                home,
                dead_sid,
                str(same_repo),
                [("user", "DEAD_HISTORICAL_TURN")],
                mtime=900.0,
            )

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=eff_proc,
                env={"HOME": str(home), "HOSTNAME": "my-local-pc"},
                local_hostnames=("my-local-pc",),
            )

            # Sanity check: explicit local session resolves normally
            sanity_title = (
                f"claude · ~/repos/agent-voice-input [#{local_sid[:8]}]"
                if os.name == "nt"
                else "dev@my-local-pc: ~/repos/agent-voice-input"
            )
            m_local_ok = tracker.resolve_session(
                sanity_title,
                window_process="WindowsTerminal.exe",
            )
            assert m_local_ok is not None
            self.assertEqual(m_local_ok.session_id, local_sid)
            self.assertEqual(m_local_ok.origin, "local")

            # --- Path 1: Dedicated SSH clients (even with empty/generic title & same-name repo) ---
            for ssh_proc, ssh_bundle, ssh_title, is_mac in (
                ("putty.exe", "", "PuTTY", False),
                ("kitty.exe", "", "agent-voice-input", False),  # Windows KiTTY SSH fork
                ("MobaXterm.exe", "", "MobaXterm", False),
                ("WindTerm.exe", "", "agent-voice-input", False),
                ("SecureCRT.exe", "", "SecureCRT", False),
                ("Xshell.exe", "", "Xshell 7", False),
                ("Termius", "com.termius-dmg.mac", "Termius", True),
            ):
                w_ssh = ForegroundWindow(10, ssh_proc, ssh_title, bundle_id=ssh_bundle)
                self.assertTrue(is_dedicated_ssh_client_window(w_ssh, is_macos=is_mac), ssh_proc)
                self.assertEqual(
                    classify_window_category(w_ssh, is_terminal=lambda _w: False),
                    "terminal",
                    ssh_proc,
                )
                self.assertIsNone(
                    tracker.resolve_session(
                        ssh_title, window_process=ssh_proc, bundle_id=ssh_bundle
                    ),
                    f"dedicated SSH client {ssh_proc} leaked local session!",
                )

            # macOS Kitty GPU terminal (`net.kovidgoyal.kitty`) MUST NOT be treated as Windows KiTTY SSH!
            mac_kitty = ForegroundWindow(11, "kitty", "zsh", bundle_id="net.kovidgoyal.kitty")
            self.assertFalse(is_dedicated_ssh_client_window(mac_kitty, is_macos=True))
            self.assertEqual(resolve_windows_paste_chord("MobaXterm.exe"), "shift_insert")
            self.assertEqual(resolve_windows_paste_chord("WindTerm.exe"), "ctrl_shift_v")

            # --- Path 2: Remote SSH window titles (`user@remote:path`, `[@host]`, `ssh ...`) ---
            for rem_title in (
                "dev@devbox: ~/repos/agent-voice-input",
                "dev@devbox: ~",
                "[root@gpu-node01 /srv/app]#",
                f"claude · ~/repos/agent-voice-input [#{local_sid[:8]}] [@devbox]",
                "ssh -p 2222 ubuntu@prod.internal",
                "C:\\Windows\\System32\\OpenSSH\\ssh.exe dev@devbox",
                "ubuntu@devbox - PuTTY",
                f"claude [#{local_sid[:8]}] [@-oProxyCommand=id]",
                f"claude [#{local_sid[:8]}] [@box1] [@box2]",
            ):
                self.assertIsNone(
                    tracker.resolve_session(rem_title, window_process="WindowsTerminal.exe"),
                    f"remote title {rem_title!r} leaked local session!",
                )

            # Tightened local shell prompts (`dev@my-local-pc: ~`, unrelated folder, CMD / C:\) -> None!
            for non_agent_local_title, wproc in (
                ("dev@my-local-pc: ~", "WindowsTerminal.exe"),
                ("dev@my-local-pc: ~/Downloads", "WindowsTerminal.exe"),
                ("C:\\WINDOWS\\system32\\cmd.exe", "cmd.exe"),
                ("Command Prompt", "WindowsTerminal.exe"),
                ("PS C:\\Users\\dev>", "WindowsTerminal.exe"),
            ):
                self.assertIsNone(
                    tracker.resolve_session(non_agent_local_title, window_process=wproc),
                    f"unrelated local prompt {non_agent_local_title!r} hijacked background session!",
                )

            # --- Path 4: Remote IDE windows (`[SSH: host]` & `vscode-remote://ssh-remote+...`) ---
            for ide_win in (
                ForegroundWindow(20, "Code.exe", "daemon.py - agent-voice-input [SSH: devbox] - Visual Studio Code"),
                ForegroundWindow(
                    21,
                    "Cursor",
                    "daemon.py — agent-voice-input",
                    bundle_id="com.todesktop.230313mzl4w4u92",
                    document="vscode-remote://ssh-remote+devbox/home/dev/repos/agent-voice-input/daemon.py",
                ),
                ForegroundWindow(22, "Zed", "agent-voice-input — ssh://devbox/home/dev/repos/agent-voice-input", bundle_id="dev.zed.Zed"),
            ):
                self.assertTrue(is_remote_ide_window(ide_win), ide_win.title)
                self.assertEqual(
                    resolve_ide_workspace_cwd(
                        ide_win,
                        home=home,
                        known_cwds=[str(same_repo)],
                        wsl=False,
                        env={"HOME": str(home)},
                    ),
                    "",
                )
                self.assertIsNone(
                    tracker.resolve_session(
                        ide_win.title,
                        window_process=ide_win.process,
                        bundle_id=ide_win.bundle_id,
                        document=ide_win.document,
                    )
                )

            # --- Bug D: 8-hex collision with dead historical local transcript MUST return None ---
            self.assertIsNone(
                tracker.resolve_session(
                    f"claude · ~/remote-only [#{dead_sid[:8]}]",
                    window_process="WindowsTerminal.exe",
                )
            )

    @unittest.skipIf(
        os.name == "nt",
        "POSIX-only: /proc symlink TTY/tmux ssh veto and macOS iTerm2 AppleScript probe",
    )
    def test_phase0_posix_proc_tty_tmux_ssh_veto_and_iterm2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, proc = root / "home", root / "rt", root / "proc"
            same_repo = home / "repos" / "agent-voice-input"
            (same_repo / ".git").mkdir(parents=True)
            for d in (home, rt, proc):
                d.mkdir(parents=True, exist_ok=True)

            pts_local = root / "pts_local"
            pts_ssh = root / "pts_ssh"
            pts_tmux_0 = root / "pts_tmux0"
            pts_tmux_1 = root / "pts_tmux1"
            for p, mt in ((pts_local, 1500.0), (pts_ssh, 2500.0), (pts_tmux_0, 1800.0), (pts_tmux_1, 2200.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            local_sid = "11112222-3333-4444-8555-666677778888"
            local_jf = _write_claude_jsonl(
                home,
                local_sid,
                str(same_repo),
                [("user", "LOCAL_BACKGROUND_SECRET_TURN")],
                mtime=1500.0,
            )
            _write_fake_proc(
                proc,
                501,
                comm="claude",
                cwd=str(same_repo),
                cmdline=["claude"],
                fds={"0": str(pts_local)},
            )
            write_session_registry_entry(
                rt,
                cli="claude",
                session_id=local_sid,
                jsonl_path=str(local_jf),
                cwd=str(same_repo),
                tty=str(pts_local),
                agent_pid=501,
            )
            _write_claude_jsonl(
                home,
                "deadbeef-9999-4888-a777-000011112222",
                str(same_repo),
                [("user", "DEAD_HISTORICAL_TURN")],
                mtime=900.0,
            )
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                env={"HOME": str(home), "HOSTNAME": "my-local-pc"},
                local_hostnames=("my-local-pc",),
            )

            # --- Path 3: Fake `/proc` local terminal & local `tmux` pane running interactive `ssh` ---
            # 3a. Background `git fetch` (`ssh git@github.com git-upload-pack ...`) on local CLI's TTY MUST NOT veto!
            _write_fake_proc(
                proc,
                502,
                comm="ssh",
                ppid=501,
                cwd=str(same_repo),
                cmdline=["ssh", "git@github.com", "git-upload-pack", "org/repo.git"],
                fds={"0": str(pts_local)},
            )
            m_git_fetch = tracker.resolve_session("Ubuntu", window_tty=str(pts_local))
            assert m_git_fetch is not None
            self.assertEqual(m_git_fetch.session_id, local_sid)

            # 3b. Interactive `ssh devbox` in Tab 2 (`pts_ssh`, mtime=2500 > 1500) vetoes both scoped TTY & unscoped generic title!
            _write_fake_proc(
                proc,
                601,
                comm="ssh",
                ppid=1,
                cwd=str(home),
                cmdline=["ssh", "-p", "2222", "dev@devbox"],
                fds={"0": str(pts_ssh)},
            )
            self.assertIsNone(tracker.resolve_session("Ubuntu", window_tty=str(pts_ssh)))
            self.assertIsNone(tracker.resolve_session("Ubuntu"))
            # Explicit local CLI title in Tab 1 still resolves Tab 1!
            m_tab1_explicit = tracker.resolve_session("claude · agent-voice-input")
            assert m_tab1_explicit is not None
            self.assertEqual(m_tab1_explicit.session_id, local_sid)

            # 3c. Local `tmux` active pane `%1` running `ssh devbox` while sibling pane `%0` runs local `claude`!
            _write_fake_proc(
                proc,
                700,
                comm="claude",
                ppid=1,
                cwd=str(same_repo),
                cmdline=["claude"],
                fds={"0": str(pts_tmux_0)},
            )
            _write_fake_proc(
                proc,
                710,
                comm="ssh",
                ppid=1,
                cwd=str(home),
                cmdline=["ssh", "devbox"],
                fds={"0": str(pts_tmux_1)},
            )
            active_pane_box = ["%1"]
            tracker_tmux = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=proc,
                env={"HOME": str(home), "HOSTNAME": "my-local-pc"},
                local_hostnames=("my-local-pc",),
                tmux_probe_fn=lambda: TmuxServerSnapshot(
                    clients=(TmuxClientInfo("$0", "@0", active_pane_box[0], 9000.0, "/dev/pts/999", 699, True, "/tmp/t.sock"),),
                    panes=(
                        TmuxPaneInfo("%0", "$0", "@0", True, active_pane_box[0] == "%0", 700, str(pts_tmux_0), "/tmp/t.sock", str(same_repo), "claude"),
                        TmuxPaneInfo("%1", "$0", "@0", True, active_pane_box[0] == "%1", 710, str(pts_tmux_1), "/tmp/t.sock", str(home), "ssh"),
                    ),
                ),
            )
            self.assertIsNone(tracker_tmux.resolve_session("tmux"))
            active_pane_box[0] = "%0"
            m_pane0 = tracker_tmux.resolve_session("tmux")
            assert m_pane0 is not None
            self.assertEqual(m_pane0.cli, "claude")
            import shutil as _shutil
            _shutil.rmtree(proc / "700")
            _shutil.rmtree(proc / "710")

            # --- macOS iTerm2 AppleScript TTY lookup & `-1744` zero-popup preflight ---
            mac_plat = pmac.MacOSPlatform(Config(), env={"HOME": str(home)}, cache_dir=root / "mcache")
            with (
                mock.patch.object(pmac, "_can_automate_bundle_without_prompt", return_value=False),
                mock.patch.object(
                    mac_plat,
                    "_run_osascript",
                    side_effect=AssertionError("osascript must not run when TCC is undetermined!"),
                ),
            ):
                self.assertEqual(mac_plat._query_iterm2_terminal_ex(), ("err", None))

            with (
                mock.patch.object(pmac, "_can_automate_bundle_without_prompt", return_value=True),
                mock.patch.object(
                    mac_plat,
                    "_run_osascript",
                    return_value=subprocess.CompletedProcess(
                        ["osascript"],
                        0,
                        "it1\x1f42\x1f/dev/ttys917\x1fiTerm2\x1fclaude · ~/repo [#12345678]\n",
                        "",
                    ),
                ),
            ):
                it_verdict, it_res = mac_plat._query_iterm2_terminal_ex()
                self.assertEqual(it_verdict, "ok_unknown")
                assert it_res is not None
                it_wid, it_title, it_tty, _ = it_res
                self.assertEqual(it_wid, 42)
                self.assertEqual(it_tty, "/dev/ttys917")
                self.assertIn("claude · ~/repo [#12345678]", it_title)

    def test_osc2_red_team_injection_and_gzip_bomb_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Config TOML parser (including Python 3.10 `_parse_simple_toml` `[[remote.hosts]]`) & strict validation
            good_toml = root / "good.toml"
            good_toml.write_text(
                """
[remote]
timeout_ms = 350
ssh_bin = "ssh"

[[remote.hosts]]
name = "devbox"
ssh_target = "ubuntu@10.0.0.42"
aliases = ["gpu01", "prod-linux"]
""".lstrip(),
                encoding="utf-8",
            )
            harden_private_path(good_toml, mode=0o600, is_dir=False)
            cfg, _ = load_config(config_path=good_toml, env={"HOME": str(root)})
            self.assertTrue(cfg.remote.enabled)
            self.assertEqual(cfg.remote.timeout_ms, 350)
            h_gpu = cfg.remote.lookup_host("GPU01")
            assert h_gpu is not None
            self.assertEqual(h_gpu.name, "devbox")
            self.assertEqual(h_gpu.ssh_target, "ubuntu@10.0.0.42")

            for bad_body in (
                '[remote]\nhosts = ["-oProxyCommand=id"]\n',
                '[remote]\nhosts = ["evil host"]\n',
                '[remote]\nssh_bin = "-oProxyCommand=id"\n',
                '[[remote.hosts]]\nname = "dev"\nssh_target = "-Jevil"\n',
                '[[remote.hosts]]\nname = "dev"\nssh_target = "ok"\naliases = ["-bad"]\n',
            ):
                bad_p = root / "bad.toml"
                bad_p.write_text(bad_body, encoding="utf-8")
                harden_private_path(bad_p, mode=0o600, is_dir=False)
                with self.assertRaises(ConfigError):
                    load_config(config_path=bad_p, env={"HOME": str(root)})

            # 2. Unwhitelisted OSC 2 host -> ZERO subprocess.Popen calls!
            tracker = SessionTracker(
                home_dir=root,
                runtime_dir=root / "rt",
                proc_root=root / "empty_proc",
                env={"HOME": str(root), "HOSTNAME": "localpc"},
                remote_cfg=cfg.remote,
            )
            try:
                with mock.patch("agent_voice_input.remote_ssh.subprocess.Popen", side_effect=AssertionError("unwhitelisted SSH spawned!")):
                    for evil_title in (
                        "claude [#12345678] [@attacker.example.com]",
                        "claude [#12345678] [@-oProxyCommand=id]",
                        "root@evil.host: /root",
                    ):
                        self.assertIsNone(tracker.sync_session(window_title=evil_title))
            finally:
                tracker.close()

            # 3. Malicious OSC 2 `cwd` / `title` injection on whitelisted host: argv is static, stdin JSON is safe!
            pwn_marker = root / "pwned_marker"
            malicious_cwd = f"~/repo'; touch {pwn_marker}; $(touch {pwn_marker}); `touch {pwn_marker}`"
            malicious_title = f"claude · {malicious_cwd} [#12345678] [@gpu01]"

            with mock.patch("agent_voice_input.remote_ssh.ensure_secure_dir"):
                argv_posix = build_safe_ssh_argv("/usr/bin/ssh", h_gpu, runtime_dir=root / "rt")
            self.assertEqual(argv_posix[-4:], ["--", "ubuntu@10.0.0.42", "python3", "-"])
            self.assertIn("BatchMode=yes", argv_posix)
            self.assertIn("PermitLocalCommand=no", argv_posix)
            self.assertIn("RemoteCommand=none", argv_posix)
            self.assertIn("ClearAllForwardings=yes", argv_posix)
            for arg in argv_posix:
                self.assertNotIn("pwned_marker", arg)
                self.assertNotIn("12345678", arg)

            payload_bytes = build_probe_stdin_payload(
                {"v": 1, "token": "12345678", "title": malicious_title, "cwd_hint": malicious_cwd}
            )
            proc = subprocess.run(
                [sys.executable, "-"],
                input=payload_bytes,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={
                    **win_base_subproc_env(),
                    "HOME": str(root),
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(root / "rt"),
                    "AVI_REMOTE_PROC_ROOT": str(root / "empty_proc"),
                },
                timeout=5.0,
                check=True,
            )
            self.assertFalse(pwn_marker.exists())
            parsed_resp = decode_probe_stdout(proc.stdout)
            self.assertFalse(parsed_resp["ok"])

            # 4. Noisy `.bashrc` MOTD prefix + Windows `ssh.exe` CRLF suffix + 2 MiB gzip bomb defense!
            framed_ok = (
                b"Welcome to Ubuntu 24.04 LTS!\r\nLast login: Mon Nov 19\r\n"
                + _remote_probe.pack_probe_stdout({"ok": True, "pong": True, "python": "3.12.1", "hostname": "devbox"})
                + b"\r\n"
            )
            self.assertTrue(decode_probe_stdout(framed_ok)["pong"])

            # 6 MiB decompressed payload (~6 KB compressed) MUST be rejected by streaming 2 MiB ceiling!
            bomb_gz = gzip.compress(b'{"ok":true,"pad":"' + (b"A" * (6 * 1024 * 1024)) + b'"}', compresslevel=1)
            bomb_framed = _remote_probe.PROBE_FRAME_MAGIC + struct.pack(">I", len(bomb_gz)) + bomb_gz
            with self.assertRaisesRegex(ValueError, "exceeded 2 MiB decompression cap"):
                decode_probe_stdout(bomb_framed)

    @unittest.skipIf(
        os.name == "nt",
        "POSIX/WSL2-only: WSL2 ssh.exe fallback and POSIX ControlMaster multiplexing",
    )
    def test_wsl2_ssh_exe_and_posix_control_master_mux(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            h_gpu = RemoteHostConfig(name="devbox", ssh_target="ubuntu@10.0.0.42", aliases=("gpu01",))

            # 5. WSL2 `ssh.exe` resolution when `appendWindowsPath=false` + no POSIX `ControlMaster` on `.exe`
            fake_sys32_ssh = root / "Windows" / "System32" / "OpenSSH" / "ssh.exe"
            fake_sys32_ssh.parent.mkdir(parents=True)
            fake_sys32_ssh.write_text("", encoding="utf-8")
            with mock.patch(
                "agent_voice_input.remote_ssh.WSL_SYSTEM32_OPENSSH_Candidates",
                (str(fake_sys32_ssh),),
            ):
                resolved_exe = resolve_ssh_executable(
                    "ssh.exe",
                    env={"PATH": "/usr/bin:/bin", "WSL_DISTRO_NAME": "Ubuntu"},
                )
                self.assertEqual(resolved_exe, str(fake_sys32_ssh))
            with mock.patch("agent_voice_input.remote_ssh.ensure_secure_dir") as mock_ensure_dir:
                argv_win = build_safe_ssh_argv(str(fake_sys32_ssh), h_gpu, runtime_dir=Path("/mnt/c/Users/dev/rt"))
                self.assertTrue(all(not a.startswith("ControlMaster=") for a in argv_win))
                argv_wsl_mnt = build_safe_ssh_argv("/usr/bin/ssh", h_gpu, runtime_dir=Path("/mnt/c/Users/dev/rt"))
            ctl_opts = [a for a in argv_wsl_mnt if a.startswith("ControlPath=")]
            self.assertEqual(len(ctl_opts), 1)
            self.assertFalse(ctl_opts[0].split("=", 1)[1].startswith("/mnt/"))
            mock_ensure_dir.assert_called_once()

            argv_no_mux = build_safe_ssh_argv(
                "/usr/bin/ssh",
                h_gpu,
                runtime_dir=root / "rt",
                enable_multiplexing=False,
            )
            self.assertIn("ControlMaster=no", argv_no_mux)
            self.assertIn("ControlPath=none", argv_no_mux)
            self.assertEqual(argv_no_mux[argv_no_mux.index("ControlMaster=no") - 1], "-o")
            self.assertEqual(argv_no_mux[argv_no_mux.index("ControlPath=none") - 1], "-o")
            self.assertTrue(all(not a.startswith("ControlPersist=") for a in argv_no_mux))

    @unittest.skipIf(
        os.name == "nt",
        "POSIX-only: remote Linux _remote_probe /proc symlinks and pty OSC 2 hook",
    )
    def test_remote_probe_tier1_tier2_non_git_privacy_and_etag_short_circuit(self) -> None:
        import pty
        # Static AST check: `_remote_probe.py` MUST have zero intra-package imports!
        probe_ast = ast.parse((SRC_ROOT / "agent_voice_input" / "_remote_probe.py").read_text(encoding="utf-8"))
        for node in ast.walk(probe_ast):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "_remote_probe.py must not use relative imports!")
                self.assertNotEqual(node.module, "agent_voice_input")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("agent_voice_input"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rhome = root / "remote_home"
            rproc = root / "remote_proc"
            rrt = root / "remote_rt"
            proj_a = rhome / "repos" / "svc-alpha"
            proj_b = rhome / "repos" / "svc-beta"
            non_git_dir = rhome / "notes" / "arch-folder"
            for d in (rhome, rproc, rrt, proj_a, proj_b, non_git_dir, non_git_dir / "sub"):
                d.mkdir(parents=True, exist_ok=True)
            os.chmod(rrt, 0o700)

            # Populate non-Git folder with code/doc files + ignored noise
            (non_git_dir / "protocol_v2.py").write_text("x = 1\n", encoding="utf-8")
            (non_git_dir / "sub" / "design_notes.md").write_text("# Notes\n", encoding="utf-8")
            (non_git_dir / ".secret_env").write_text("NO\n", encoding="utf-8")

            # Tier 1 sessions + subagent traps
            cl_old_a = "aaaa1111-0000-4000-8000-000000000001"
            cl_new_a = "aaaa2222-0000-4000-8000-000000000002"
            cl_sub_a = "aaaa2222-9999-4000-8000-999999999999"  # Same 8-hex prefix, but sidechain!
            cl_newer_b = "bbbb3333-0000-4000-8000-000000000003"
            cx_sid = "0196cafe-1234-7000-8000-abcdef012345"
            agy_cid = "cccc4444-5555-4666-8777-888899990000"
            agy_sub = "cccc4444-dead-4666-8777-ffffffffffff"

            _write_claude_jsonl(rhome, cl_old_a, str(proj_a), [("user", "alpha old turn")], mtime=1000.0)
            f_new_a = _write_claude_jsonl(
                rhome,
                cl_new_a,
                str(proj_a),
                [("user", "alpha latest turn"), ("assistant", "updated RemoteSshManager")],
                mtime=2000.0,
            )
            _write_claude_jsonl(
                rhome, cl_sub_a, str(proj_a), [("user", "SIDECHAIN_NOISE")], mtime=9999.0, is_sidechain=True
            )
            _write_claude_jsonl(
                rhome, cl_newer_b, str(proj_b), [("user", "BETA_OTHER_REPO_NOISE")], mtime=5000.0
            )
            _write_codex_jsonl(rhome, cx_sid, str(non_git_dir), [("user", "codex in non-git folder")], mtime=3000.0)
            _, agy_lock = _write_agy_jsonl(
                rhome, agy_cid, str(proj_a), [("user", "agy root turn")], mtime=2500.0
            )
            _write_agy_jsonl(rhome, agy_sub, str(proj_a), [("user", "AGY_SUBAGENT_NOISE")], mtime=9999.0, subagent=True)
            _write_fake_proc(rproc, 901, comm="agy", cwd=str(proj_a), cmdline=["agy"], fds={"7": str(agy_lock)})

            probe_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("XDG_RUNTIME_DIR", "XDG_CACHE_HOME", "AGENT_VOICE_INPUT_RUNTIME_DIR")
            }
            probe_env.update(
                {
                    "HOME": str(rhome),
                    "AVI_REMOTE_PROC_ROOT": str(rproc),
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rrt),
                    "AVI_DISABLE_TMUX_PROBE": "1",
                }
            )

            def _exec_probe_subproc(req: dict[str, object]) -> dict[str, object]:
                p = subprocess.run(
                    [sys.executable, "-"],
                    input=build_probe_stdin_payload(req),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=probe_env,
                    timeout=5.0,
                    check=True,
                )
                sub_out = decode_probe_stdout(p.stdout)
                inproc_out = decode_probe_stdout(
                    _remote_probe.pack_probe_stdout(
                        _remote_probe.run_probe(
                            req, env=probe_env, home_dir=rhome, proc_root=rproc
                        )
                    )
                )
                self.assertEqual(inproc_out, sub_out)
                return sub_out

            # 1. Tier 1 `[#id8]` & `[§id8]` & UUID hit (filtering out sidechain & subagent!)
            r_t1_cl = _exec_probe_subproc({"v": 1, "title": f"claude [#{cl_new_a[:8]}]"})
            self.assertTrue(r_t1_cl["ok"])
            self.assertEqual(r_t1_cl["session_id"], cl_new_a)
            self.assertEqual(r_t1_cl["turns"], [("user", "alpha latest turn"), ("assistant", "updated RemoteSshManager")])

            r_t1_sec = _exec_probe_subproc({"v": 1, "title": f"agy [§{agy_cid[:8]}]"})
            self.assertTrue(r_t1_sec["ok"])
            self.assertEqual((r_t1_sec["cli"], r_t1_sec["session_id"]), ("agy", agy_cid))

            # 2. Positive-evidence guard: without any live CLI proc in `svc-alpha` or `arch-folder`,
            #    Tier 2a MUST NOT bind historical transcripts (returns workspace `remote_cwd_only`).
            for f in (rproc / "901" / "fd").iterdir():
                f.unlink()
            (rproc / "901" / "comm").unlink()
            r_no_proc_ws = _exec_probe_subproc(
                {"v": 1, "title": "claude", "cwd_hint": "~/repos/svc-alpha"}
            )
            self.assertTrue(r_no_proc_ws["ok"])
            self.assertEqual(r_no_proc_ws["cli"], "workspace")
            self.assertEqual(r_no_proc_ws["matched_by"], "remote_cwd_only")

            # With a live `claude` process in `svc-alpha`, Tier 2a picks latest `mtime` in `svc-alpha`
            # (`cl_new_a`), NEVER `svc-beta` (`cl_newer_b`)!
            _write_fake_proc(rproc, 902, comm="claude", cwd=str(proj_a), cmdline=["claude"])
            r_t2_same_cwd = _exec_probe_subproc(
                {"v": 1, "title": "claude", "cwd_hint": "~/repos/svc-alpha"}
            )
            self.assertTrue(r_t2_same_cwd["ok"])
            self.assertEqual(r_t2_same_cwd["session_id"], cl_new_a)
            self.assertNotEqual(r_t2_same_cwd["session_id"], cl_newer_b)

            # 3. Non-Git shallow file extraction (`arch-folder`) + CLI `remote-ctx --raw-json`
            #    (no live CLI proc -> workspace fallback still extracts non-Git shallow_files)
            p_cli = subprocess.run(
                [sys.executable, "-m", "agent_voice_input.cli", "remote-ctx", "--raw-json"],
                input=json.dumps({"v": 1, "cwd_hint": "~/notes/arch-folder"}).encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**probe_env, "PYTHONPATH": str(SRC_ROOT)},
                timeout=5.0,
                check=True,
            )
            r_nongit = json.loads(p_cli.stdout.decode("utf-8"))
            self.assertTrue(r_nongit["ok"])
            self.assertEqual(r_nongit["cli"], "workspace")
            self.assertEqual(r_nongit["matched_by"], "remote_cwd_only")
            self.assertIn("protocol_v2.py", r_nongit["shallow_files"])
            self.assertIn("design_notes.md", r_nongit["shallow_files"])
            self.assertNotIn(".secret_env", r_nongit["shallow_files"])

            # 4. Remote broad privacy roots (`~`, `/`, `/tmp`, `/home`) strictly refused!
            for broad_p in ("~", "/", "/tmp", "/home", str(rhome)):
                r_broad = _exec_probe_subproc({"v": 1, "cwd_hint": broad_p})
                self.assertFalse(r_broad["ok"], broad_p)
                self.assertEqual(r_broad["reason"], "broad_cwd")

            # 5. ETag `not_modified` short-circuit (`0.1ms` zero JSONL re-parse)
            etag_1 = str(r_t2_same_cwd["etag"])
            self.assertTrue(etag_1)
            r_etag_hit = _exec_probe_subproc(
                {
                    "v": 1,
                    "title": f"claude [#{cl_new_a[:8]}]",
                    "etag": etag_1,
                    "session_key_hint": f"claude:{cl_new_a}",
                }
            )
            self.assertTrue(r_etag_hit["ok"])
            self.assertTrue(r_etag_hit["not_modified"])
            self.assertEqual(r_etag_hit["turns"], [])
            # Appending to JSONL invalidates ETag and returns fresh turns!
            with open(f_new_a, "a", encoding="utf-8") as fa:
                fa.write(
                    json.dumps(
                        {
                            "sessionId": cl_new_a,
                            "cwd": str(proj_a),
                            "isSidechain": False,
                            "type": "user",
                            "message": {"role": "user", "content": "third turn appended"},
                        }
                    )
                    + "\n"
                )
            r_etag_miss = _exec_probe_subproc(
                {
                    "v": 1,
                    "title": f"claude [#{cl_new_a[:8]}]",
                    "etag": etag_1,
                    "session_key_hint": f"claude:{cl_new_a}",
                }
            )
            self.assertFalse(r_etag_miss["not_modified"])
            self.assertEqual(len(r_etag_miss["turns"]), 3)

            # 6. `session_title.py` SSH `[@host]` auto-tag & standalone `remote-title-hook.sh` on real PTY
            master_fd, slave_fd = pty.openpty()
            try:
                slave_tty = os.ttyname(slave_fd)
                slave_rdev = os.stat(slave_fd).st_rdev
                _write_fake_proc(
                    rproc,
                    1200,
                    comm="claude",
                    ppid=500,
                    psid=1200,
                    tty_nr=slave_rdev,
                    cwd=str(proj_a),
                    cmdline=["claude"],
                    fds={"0": slave_tty},
                )
                ok_ssh_hook = VST.update_claude_session(
                    {"session_id": cl_new_a, "cwd": str(proj_a), "transcript_path": str(f_new_a)},
                    home=rhome,
                    proc_root=rproc,
                    runtime_dir=rrt,
                    start_pid=1200,
                    env={"HOME": str(rhome), "SSH_CONNECTION": "10.0.0.1 55111 10.0.0.2 22", "HOSTNAME": "gpu-box.corp.internal"},
                )
                self.assertTrue(ok_ssh_hook)
                os.set_blocking(master_fd, False)
                rlist, _, _ = select.select([master_fd], [], [], 0.2)
                self.assertTrue(rlist)
                osc_bytes = os.read(master_fd, 4096).decode("utf-8")
                self.assertEqual(osc_bytes, f"\033]2;claude [#{cl_new_a[:8]}] · svc-alpha [@gpu-box]\007")
            finally:
                os.close(master_fd)
                os.close(slave_fd)

    def test_165_step_long_session_chunk_equivalence_and_namespace_isolation(self) -> None:
        rng = random.Random(20261119)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rhome = root / "rhome"
            proj = rhome / "repos" / "long-bench"
            proj.mkdir(parents=True)
            sid = "99998888-7777-4666-8555-444433332222"
            jf = _write_claude_jsonl(rhome, sid, str(proj), [])

            full_turns: list[tuple[str, str]] = []
            prev_sealed: list[str] = []
            prev_evicted = 0
            saw_eviction = False

            # 165-step continuous growth (0 -> ~380,000 chars across multiple 50K chunk evictions + mid-session compaction)
            for step in range(1, 166):
                if step == 45:
                    # Simulate Claude mid-session compaction boundary + summary reset!
                    summary_txt = "Compacted architecture summary: " + ("S" * 1800)
                    with open(jf, "a", encoding="utf-8") as f:
                        f.write(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
                        f.write(
                            json.dumps(
                                {
                                    "sessionId": sid,
                                    "cwd": str(proj),
                                    "type": "user",
                                    "isCompactSummary": True,
                                    "message": {"role": "user", "content": summary_txt},
                                }
                            )
                            + "\n"
                        )
                    full_turns, _, _ = _remote_probe.apply_compaction(
                        full_turns, 0, 0, [("assistant", summary_txt)]
                    )
                    prev_sealed = []
                    prev_evicted = 0
                else:
                    role = "user" if (step % 2 == 1) else "assistant"
                    body_len = rng.randint(1400, 3800)
                    msg = f"step={step:03d} ident_{step} " + ("x" * body_len)
                    with open(jf, "a", encoding="utf-8") as f:
                        f.write(
                            json.dumps(
                                {
                                    "sessionId": sid,
                                    "cwd": str(proj),
                                    "isSidechain": False,
                                    "type": role,
                                    "message": {"role": role, "content": msg},
                                }
                            )
                            + "\n"
                        )
                    full_turns.append((role, msg))

                probe_resp = _remote_probe.run_probe(
                    {"v": 1, "token": sid[:8], "cli": "claude", "include_git": False},
                    env={
                        "HOME": str(rhome),
                        "AGENT_VOICE_INPUT_RUNTIME_DIR": str(root / "rt"),
                        "AVI_REMOTE_PROC_ROOT": str(root / "no_proc"),
                        "AVI_DISABLE_TMUX_PROBE": "1",
                    },
                    home_dir=rhome,
                    proc_root=root / "no_proc",
                )
                self.assertTrue(probe_resp["ok"])
                probe_turns = [(r, t) for r, t in probe_resp["turns"]]
                evicted_now = int(probe_resp["evicted_chunks"])
                if evicted_now > 0:
                    saw_eviction = True

                expected_chunks = chunk_turns_for_refiner(full_turns)
                actual_chunks = chunk_turns_for_refiner(probe_turns)
                self.assertEqual(
                    actual_chunks,
                    expected_chunks,
                    f"50K chunk mismatch at step {step} (evicted={evicted_now})",
                )

                sealed_now = actual_chunks[:-2] if len(actual_chunks) > 2 else []
                if step != 45 and evicted_now == prev_evicted and prev_sealed:
                    # Without chunk eviction, previously sealed 50K prefix blocks MUST never drift!
                    self.assertEqual(
                        sealed_now[: len(prev_sealed)],
                        prev_sealed,
                        f"sealed prefix block drifted at step {step}!",
                    )
                prev_sealed = sealed_now
                prev_evicted = evicted_now

            self.assertTrue(saw_eviction, "165-step session must exceed 200K chars and trigger whole-chunk eviction")
            # Also verify oversize single-turn truncation alignment
            giant_turn = [("user", "G" * 260000)]
            trimmed_giant, _ = trim_turns_chunk_aligned(giant_turn)
            self.assertEqual(chunk_turns_for_refiner(trimmed_giant), chunk_turns_for_refiner(giant_turn))

            # Cross-machine same-path isolation redline: remote cwd MUST NOT enter active_session_cwds()
            # or trigger ANY local git / scandir / filesystem inspection!
            same_local_dir = root / "shared_path" / "repo"
            (same_local_dir / ".git").mkdir(parents=True)
            (same_local_dir / "LOCAL_ONLY_SECRET.py").write_text("secret = 1\n", encoding="utf-8")

            rem_cfg = RemoteConfig(hosts=(RemoteHostConfig(name="devbox", ssh_target="devbox"),))
            tracker = SessionTracker(
                home_dir=root / "lhome",
                runtime_dir=root / "lrt",
                proc_root=root / "no_proc",
                env={"HOME": str(root / "lhome"), "HOSTNAME": "localpc"},
                remote_cfg=rem_cfg,
            )
            try:
                tracker._apply_remote_probe_response(
                    rem_cfg.hosts[0],
                    {
                        "ok": True,
                        "not_modified": False,
                        "etag": "1:2:3:4",
                        "cli": "claude",
                        "session_id": sid,
                        "matched_by": "remote_registry",
                        "cwd": str(same_local_dir),
                        "git_status": " M src/remote_only_engine.rs",
                        "git_hotwords": ["remote_only_engine.rs", "remote_only_engine"],
                        "repo_files": [],
                        "shallow_files": [],
                        "turns": [("user", "check remote_only_engine.rs")],
                        "evicted_chunks": 0,
                        "compaction_count": 0,
                    },
                )
                self.assertEqual(tracker.active_session_cwds(), [])
                skey = f"remote:devbox:claude:{sid}"
                with (
                    mock.patch("agent_voice_input.session_ctx.read_git_status_summary", side_effect=AssertionError("local git touched!")),
                    mock.patch("agent_voice_input.session_ctx.read_repo_structure", side_effect=AssertionError("local repo_structure touched!")),
                    mock.patch("agent_voice_input.session_ctx.read_workspace_skill_names", side_effect=AssertionError("local skills touched!")),
                    mock.patch("agent_voice_input.session_ctx.read_workspace_shallow_files", side_effect=AssertionError("local scandir touched!")),
                ):
                    d_chunks, g_ctx = tracker.get_refiner_context(skey)
                self.assertIn("remote_only_engine.rs", g_ctx)
                self.assertNotIn("LOCAL_ONLY_SECRET", g_ctx)
                self.assertEqual(len(d_chunks), 1)
            finally:
                tracker.close()

    @unittest.skipIf(
        os.name == "nt",
        "POSIX-only: shebang fake_ssh script, os.kill(pid, 0) orphan check, and WSL2 doctor",
    )
    @mock.patch("agent_voice_input.remote_ssh.ensure_secure_dir")
    def test_daemon_async_prefetch_400ms_timeout_breaker_cancel_and_doctor(
        self, _mock_ensure_dir: Any
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lhome, lrt = root / "lhome", root / "lrt"
            rhome, rproc = root / "rhome", root / "rproc"
            rproj = rhome / "repos" / "cloud-engine"
            bin_dir = root / "bin"
            for d in (lhome, lrt, rhome, rproc, rproj, bin_dir):
                d.mkdir(parents=True, exist_ok=True)

            rem_sid = "12345678-aaaa-4bbb-8ccc-ddddeeeeffff"
            _write_claude_jsonl(
                rhome,
                rem_sid,
                str(rproj),
                [
                    ("user", "我们在重构 RemoteSshManager 的预取和熔断器"),
                    ("assistant", "好的，请告诉我需要检查哪个函数。"),
                ],
                mtime=3000.0,
            )

            # Build hermetic executable `fake_ssh` script validating safe ssh flags & recording child PIDs
            ctl_file = root / "fake_ssh_ctl.json"
            invocations_log = root / "fake_ssh_calls.jsonl"
            ctl_file.write_text(json.dumps({"sleep_sec": 0.1, "mode": "ok"}), encoding="utf-8")

            fake_ssh = bin_dir / "fake_ssh"
            fake_ssh.write_text(
                f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys, time

argv = sys.argv[1:]
assert "BatchMode=yes" in argv, f"missing BatchMode=yes: {{argv}}"
assert "--" in argv, f"missing -- separator: {{argv}}"
sep = argv.index("--")
tail = argv[sep + 1:]
assert len(tail) == 3 and tail[1:] == ["python3", "-"], f"unsafe ssh tail: {{tail}}"

ctl = json.loads(open({str(ctl_file)!r}, encoding="utf-8").read())
with open({str(invocations_log)!r}, "a", encoding="utf-8") as lf:
    lf.write(json.dumps({{"pid": os.getpid(), "target": tail[0], "ts": time.time()}}) + "\\n")

delay = float(ctl.get("sleep_sec") or 0.0)
gate_file = str(ctl.get("gate_file") or "")
if gate_file:
    gate_path = pathlib.Path(gate_file)
    dl_gate = time.monotonic() + max(delay, 0.0)
    while time.monotonic() < dl_gate and not gate_path.exists():
        time.sleep(0.01)
elif delay > 0:
    time.sleep(delay)

mode = ctl.get("mode", "ok")
if mode == "auth_fail":
    sys.stderr.write("ubuntu@devbox: Permission denied (publickey).\\n")
    sys.exit(255)
if mode == "conn_fail":
    sys.stderr.write("ssh: connect to host devbox port 22: Connection timed out\\n")
    sys.exit(255)

env = dict(os.environ)
env["HOME"] = {str(rhome)!r}
env["AVI_REMOTE_PROC_ROOT"] = {str(rproc)!r}
env["AVI_DISABLE_TMUX_PROBE"] = "1"
p = subprocess.run([{sys.executable!r}, "-"], stdin=sys.stdin.buffer, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
sys.stdout.buffer.write(p.stdout)
sys.stderr.buffer.write(p.stderr)
sys.exit(p.returncode)
""",
                encoding="utf-8",
            )
            os.chmod(fake_ssh, 0o755)

            wav_bytes = _make_voiced_wav(0.6)
            fg_win = ForegroundWindow(
                101,
                "WindowsTerminal.exe",
                f"⠋ claude · ~/repos/cloud-engine [#{rem_sid[:8]}] [@devbox]",
            )
            plat = _FakeVoicePlatform(wav_bytes, fg_win)
            cap_asr = _CaptureAsr()

            cfg = Config(
                refiner=RefinerConfig(provider="deepseek"),
                remote=RemoteConfig(
                    hosts=(RemoteHostConfig(name="devbox", ssh_target="ubuntu@devbox"),),
                    timeout_ms=2500,
                    ssh_bin=str(fake_ssh),
                ),
            )
            env = {
                "HOME": str(lhome),
                "HOSTNAME": "local-workstation",
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "DEEPSEEK_API_KEY": "sk-fake-deepseek-test",
                "DASHSCOPE_API_KEY": "sk-fake-dashscope-test",
            }
            fake_clock = [1000.0]
            rem_mgr = RemoteSshManager(
                cfg.remote,
                env=env,
                runtime_dir=lrt,
                clock_fn=lambda: fake_clock[0],
                hard_timeout_sec=10.0,
                enable_multiplexing=False,
            )
            tracker = SessionTracker(
                home_dir=lhome,
                runtime_dir=lrt,
                proc_root=root / "empty_proc",
                env=env,
                remote_cfg=cfg.remote,
                remote_manager=rem_mgr,
            )
            cap_ref = _CaptureRefiner(tracker)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=lrt,
                platform=plat,
                tracker=tracker,
                asr_provider=cap_asr,
                refiner=cap_ref,
                clock_fn=lambda: fake_clock[0],
            )
            try:
                # 1. Start recording -> triggers async prefetch; spinner changes before stop -> 0ms prefetch hit!
                r_start = daemon.handle_trigger("ptt_start", fg_win)
                self.assertTrue(r_start["ok"])
                pf_deadline = time.monotonic() + 8.0
                while time.monotonic() < pf_deadline and (
                    "devbox" not in rem_mgr.breaker_snapshot() or bool(rem_mgr._inflight)
                ):
                    time.sleep(0.02)
                self.assertIn("devbox", rem_mgr.breaker_snapshot(), "start_recording must trigger async prefetch!")
                self.assertFalse(bool(rem_mgr._inflight), "prefetch job did not complete before ptt_stop")
                calls_after_prefetch = len(invocations_log.read_text(encoding="utf-8").splitlines())
                fake_clock[0] += 2.0
                plat.fg_win = ForegroundWindow(
                    101,
                    "WindowsTerminal.exe",
                    f"⠸ claude · ~/repos/cloud-engine [#{rem_sid[:8]}] [@devbox]",
                )
                r_stop = daemon.handle_trigger("ptt_stop", plat.fg_win)
                self.assertTrue(r_stop["ok"])

                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline and not daemon.last_result:
                    time.sleep(0.02)
                self.assertEqual(len(plat.pasted), 1, f"last_result={daemon.last_result!r}, r_stop={r_stop!r}")
                self.assertEqual(len(cap_ref.calls), 1)
                self.assertEqual(cap_ref.calls[0]["session_key"], f"remote:devbox:claude:{rem_sid}")
                self.assertIn("RemoteSshManager", str(cap_ref.calls[0]["chunks"]))
                # Prefetch hit must reuse cached result without spawning a new ssh call!
                calls_after_stop = len(invocations_log.read_text(encoding="utf-8").splitlines())
                self.assertEqual(
                    calls_after_stop,
                    calls_after_prefetch,
                    "prefetch hit must not spawn a second ssh process on stop",
                )

                # 2. Cold `<= timeout_ms` (220ms) graceful fallback + background ETag cache warm-up!
                other_sid = "87654321-bbbb-4ccc-8ddd-eeeeffff0000"
                _write_claude_jsonl(
                    rhome,
                    other_sid,
                    str(rproj),
                    [("user", "COLD_WARMUP_TURN_CONTENT")],
                    mtime=4000.0,
                )
                cold_gate = root / "cold_gate.go"
                ctl_file.write_text(
                    json.dumps({"sleep_sec": 8.0, "gate_file": str(cold_gate), "mode": "ok"}),
                    encoding="utf-8",
                )
                orig_remote_cfg = tracker.remote_cfg
                tracker.remote_cfg = replace(orig_remote_cfg, timeout_ms=220)
                try:
                    try:
                        t_cold0 = time.monotonic()
                        snap_timeout = tracker.sync_session(
                            window_title=f"claude [#{other_sid[:8]}] [@devbox]"
                        )
                        elapsed_cold_ms = (time.monotonic() - t_cold0) * 1000.0
                    finally:
                        tracker.remote_cfg = orig_remote_cfg
                    self.assertIsNone(snap_timeout)  # Timed out cleanly at ~220ms without blocking!
                    self.assertFalse(cold_gate.exists())
                    self.assertLess(elapsed_cold_ms, 4000.0)
                    self.assertTrue(
                        bool(rem_mgr._inflight),
                        "cold timeout must return while the gated background SSH probe is still in-flight",
                    )
                finally:
                    # Release the gated background SSH worker even if assertions above fail.
                    if not cold_gate.exists():
                        cold_gate.write_text("go", encoding="utf-8")

                warm_deadline = time.monotonic() + 8.0
                while time.monotonic() < warm_deadline and (
                    bool(rem_mgr._inflight) or "devbox" not in rem_mgr._completed
                ):
                    time.sleep(0.02)
                self.assertFalse(bool(rem_mgr._inflight), "background warm-up SSH did not finish")
                self.assertIn("devbox", rem_mgr._completed, "background warm-up SSH did not populate cache")
                calls_before_warmed = len(invocations_log.read_text(encoding="utf-8").splitlines())
                ctl_file.write_text(json.dumps({"sleep_sec": 0.01, "mode": "ok"}), encoding="utf-8")
                snap_warmed = tracker.sync_session(
                    window_title=f"claude [#{other_sid[:8]}] [@devbox]"
                )
                assert snap_warmed is not None
                self.assertEqual(snap_warmed.clean_turns, (("user", "COLD_WARMUP_TURN_CONTENT"),))
                calls_after_warmed = len(invocations_log.read_text(encoding="utf-8").splitlines())
                self.assertEqual(
                    calls_after_warmed,
                    calls_before_warmed,
                    "warmed cache hit must not spawn a new ssh process",
                )

                # 3. Host Circuit Breaker: 2 connection failures -> 60s open cooldown -> 0ms skip -> half-open recovery on prefetch!
                ctl_file.write_text(json.dumps({"sleep_sec": 0.0, "mode": "conn_fail"}), encoding="utf-8")
                self.assertIsNone(tracker.sync_session(window_title=f"claude [#{rem_sid[:8]}] [@devbox]"))
                self.assertFalse(rem_mgr.breaker_snapshot()["devbox"]["open"])
                self.assertIsNone(tracker.sync_session(window_title=f"claude [#{rem_sid[:8]}] [@devbox]"))
                self.assertTrue(rem_mgr.breaker_snapshot()["devbox"]["open"])

                calls_before_open = len(invocations_log.read_text(encoding="utf-8").splitlines())
                t_skip0 = time.monotonic()
                self.assertIsNone(tracker.sync_session(window_title=f"claude [#{rem_sid[:8]}] [@devbox]"))
                self.assertLess((time.monotonic() - t_skip0) * 1000.0, 2500.0)
                calls_after_open = len(invocations_log.read_text(encoding="utf-8").splitlines())
                self.assertEqual(calls_after_open, calls_before_open, "open breaker must spawn 0 ssh processes!")

                # Advance past 60s cooldown: half-open probes ONLY on start_recording prefetch, then closes on success!
                fake_clock[0] += 65.0
                ctl_file.write_text(json.dumps({"sleep_sec": 0.01, "mode": "ok"}), encoding="utf-8")
                self.assertTrue(
                    tracker.prefetch_remote_session(
                        f"claude [#{rem_sid[:8]}] [@devbox]", seq_id=1
                    )
                )
                ho_deadline = time.monotonic() + 8.0
                while time.monotonic() < ho_deadline and (
                    rem_mgr.breaker_snapshot()["devbox"]["tripped"] or bool(rem_mgr._inflight)
                ):
                    time.sleep(0.02)
                self.assertFalse(rem_mgr.breaker_snapshot()["devbox"]["tripped"])
                # Consume the half-open prefetched snapshot (0ms!)
                snap_half_open = tracker.sync_session(window_title=f"claude [#{rem_sid[:8]}] [@devbox]")
                self.assertIsNotNone(snap_half_open)

                # Auth failure immediately trips 300s cooldown on first error!
                ctl_file.write_text(json.dumps({"sleep_sec": 0.0, "mode": "auth_fail"}), encoding="utf-8")
                self.assertIsNone(tracker.sync_session(window_title=f"claude [#{rem_sid[:8]}] [@devbox]"))
                bs_auth = rem_mgr.breaker_snapshot()["devbox"]
                self.assertTrue(bs_auth["open"])
                self.assertGreaterEqual(bs_auth["cooldown_remaining_sec"], 290.0)

                # Reset cooldown and verify mid-recording `handle_cancel` kills slow `fake_ssh` with zero orphans!
                fake_clock[0] += 310.0
                ctl_file.write_text(json.dumps({"sleep_sec": 10.0, "mode": "ok"}), encoding="utf-8")
                prev_lines = len(invocations_log.read_text(encoding="utf-8").splitlines())
                r_st_slow = daemon.handle_trigger("ptt_start", fg_win)
                self.assertTrue(r_st_slow["ok"])
                from tests._jsonl_poll import read_jsonl_polling

                cur_recs: list[dict] = []
                deadline_sp = time.monotonic() + 8.0
                while time.monotonic() < deadline_sp:
                    cur_recs = read_jsonl_polling(invocations_log)
                    if len(cur_recs) > prev_lines:
                        break
                    time.sleep(0.02)
                self.assertGreater(
                    len(cur_recs),
                    prev_lines,
                    "slow SSH prefetch did not record a new invocation before cancel",
                )
                slow_pid = int(cur_recs[prev_lines:][-1]["pid"])
                r_can = daemon.handle_cancel()
                self.assertTrue(r_can["ok"])

                dead_deadline = time.monotonic() + 8.0
                while time.monotonic() < dead_deadline:
                    try:
                        os.kill(slow_pid, 0)
                        time.sleep(0.03)
                    except ProcessLookupError:
                        break
                with self.assertRaises(ProcessLookupError):
                    os.kill(slow_pid, 0)

                # 4. `doctor` offline (zero SSH calls) vs `doctor --remote --json`!
                ctl_file.write_text(json.dumps({"sleep_sec": 0.01, "mode": "ok"}), encoding="utf-8")
                calls_pre_doc = len(invocations_log.read_text(encoding="utf-8").splitlines())
                doc_out_off = io.StringIO()
                with (
                    mock.patch("sys.platform", "linux"),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                    mock.patch(
                        "agent_voice_input.platform_wsl.probe_wsl_host",
                        return_value={
                            "powershell_ok": True,
                            "ps_version": "5.1",
                            "wasapi_ok": True,
                            "pulse_rdp_ok": True,
                            "winmm_devs": 1,
                            "fg_process": "WindowsTerminal.exe",
                            "fg_title": f"claude [#{rem_sid[:8]}] [@devbox]",
                        },
                    ),
                    mock.patch("sys.stdout", doc_out_off),
                ):
                    rc_off = cli_doctor_mod._cmd_doctor(cfg, env, ping=False, remote_ping=False, as_json=True)
                self.assertEqual(rc_off, 0)
                self.assertEqual(
                    len(invocations_log.read_text(encoding="utf-8").splitlines()),
                    calls_pre_doc,
                    "offline doctor must never spawn ssh!",
                )
                rep_off = json.loads(doc_out_off.getvalue())
                self.assertTrue(rep_off["remote"]["enabled"])
                self.assertTrue(rep_off["remote"]["ssh_bin_ok"])
                self.assertTrue(rep_off["session"]["session_key"].startswith("remote:devbox:"))

                doc_out_rem = io.StringIO()
                with (
                    mock.patch("sys.platform", "linux"),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                    mock.patch(
                        "agent_voice_input.platform_wsl.probe_wsl_host",
                        return_value={
                            "powershell_ok": True,
                            "ps_version": "5.1",
                            "wasapi_ok": True,
                            "pulse_rdp_ok": True,
                            "winmm_devs": 1,
                            "fg_process": "WindowsTerminal.exe",
                            "fg_title": "Ubuntu",
                        },
                    ),
                    mock.patch("sys.stdout", doc_out_rem),
                ):
                    rc_rem = cli_doctor_mod._cmd_doctor(cfg, env, ping=False, remote_ping=True, as_json=True)
                self.assertEqual(rc_rem, 0)
                rep_rem = json.loads(doc_out_rem.getvalue())
                self.assertEqual(rep_rem["ping"]["remote"]["devbox"]["status"], "OK")
            finally:
                daemon.close()

        # 5. Native non-WSL2 headless Linux clear error boundary on `create_platform()`
        with mock.patch("sys.platform", "linux"), mock.patch(
            "agent_voice_input.daemon.is_wsl", return_value=False
        ):
            with self.assertRaisesRegex(RuntimeError, "No Linux graphical desktop session detected"):
                create_platform(Config(), env={})

    @unittest.skipIf(
        os.name == "nt",
        "POSIX-only: remote-title-hook.sh pty, unprivileged symlinks, /proc, and shebang fake_ssh2",
    )
    @mock.patch("agent_voice_input.remote_ssh.ensure_secure_dir")
    def test_codex_cold_review_regressions(self, _mock_ensure_dir: Any) -> None:
        import pty
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rhome = root / "rhome"
            rproc = root / "rproc"
            lhome = root / "lhome"
            lproc = root / "lproc"
            lrt = root / "lrt"
            proj_a = rhome / "repos" / "svc-alpha"
            proj_b = rhome / "repos" / "svc-beta"
            notes_dir = rhome / "notes" / "arch-folder"
            for d in (rhome, rproc, lhome, lproc, lrt, proj_a, proj_b, notes_dir):
                d.mkdir(parents=True, exist_ok=True)

            # 1. Standalone `integrations/remote/remote-title-hook.sh` reads hook JSON from stdin & writes OSC 2 to PTY!
            hook_sh = REPO_ROOT / "integrations" / "remote" / "remote-title-hook.sh"
            master_fd, slave_fd = pty.openpty()
            try:
                slave_tty = os.ttyname(slave_fd)
                os.set_blocking(master_fd, False)
                cl_sid = "12345678-1111-4222-8333-444455556666"
                p_cl = subprocess.run(
                    ["bash", str(hook_sh), "claude"],
                    input=json.dumps({"session_id": cl_sid, "cwd": str(proj_a)}).encode("utf-8"),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={
                        **os.environ,
                        "AVI_TEST_TTY_PATH": slave_tty,
                        "AGENT_VOICE_INPUT_HOST_TAG": "gpu-box",
                        "TMUX_PANE": "",
                    },
                    timeout=5.0,
                    check=True,
                )
                self.assertEqual(p_cl.stdout, b"")
                rlist, _, _ = select.select([master_fd], [], [], 0.3)
                self.assertTrue(rlist, "standalone remote-title-hook.sh must write OSC 2 to PTY!")
                osc_cl = os.read(master_fd, 4096).decode("utf-8")
                self.assertEqual(osc_cl, "\033]2;claude [#12345678] · svc-alpha [@gpu-box]\007")

                agy_cid = "abcdef12-1111-4222-8333-444455556666"
                p_agy = subprocess.run(
                    ["bash", str(hook_sh), "agy"],
                    input=json.dumps({"conversationId": agy_cid, "workspacePaths": [str(proj_b)]}).encode("utf-8"),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={
                        **os.environ,
                        "AVI_TEST_TTY_PATH": slave_tty,
                        "AGENT_VOICE_INPUT_HOST_TAG": "gpu-box",
                        "TMUX_PANE": "",
                    },
                    timeout=5.0,
                    check=True,
                )
                self.assertEqual(json.loads(p_agy.stdout.decode("utf-8")), {})
                rlist2, _, _ = select.select([master_fd], [], [], 0.3)
                self.assertTrue(rlist2)
                osc_agy = os.read(master_fd, 4096).decode("utf-8")
                self.assertEqual(osc_agy, "\033]2;agy [#abcdef12] · svc-beta [@gpu-box]\007")
            finally:
                os.close(master_fd)
                os.close(slave_fd)

            # 2. Truncated gzip stream missing CRC32/ISIZE trailer MUST be rejected!
            valid_gz = gzip.compress(b'{"ok":true,"pong":true}', compresslevel=1)
            trunc_gz = valid_gz[:-4]
            trunc_framed = _remote_probe.PROBE_FRAME_MAGIC + struct.pack(">I", len(trunc_gz)) + trunc_gz
            with self.assertRaisesRegex(ValueError, "truncated gzip"):
                decode_probe_stdout(trunc_framed)

            # 3. Symlink-to-$HOME (`~/sym_home`), `$HOME/.git` dotfiles repo, and symlinked `.jsonl` outside `.claude/projects`!
            sym_home = rhome / "sym_home"
            os.symlink(str(rhome), sym_home)
            (rhome / ".git").mkdir(exist_ok=True)
            (notes_dir / "clean_doc.md").write_text("# Doc\n", encoding="utf-8")
            outside_secret = rhome / "outside_secret.jsonl"
            outside_secret.write_text(
                json.dumps(
                    {
                        "sessionId": "eeeeeeee-0000-4000-8000-000000000000",
                        "cwd": str(proj_a),
                        "isSidechain": False,
                        "type": "user",
                        "message": {"role": "user", "content": "OUTSIDE_SYMLINK_LEAK"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            enc_a = encode_claude_project_dir(str(proj_a))[0]
            cl_pdir = rhome / ".claude" / "projects" / enc_a
            cl_pdir.mkdir(parents=True, exist_ok=True)
            os.symlink(str(outside_secret), cl_pdir / "eeeeeeee-0000-4000-8000-000000000000.jsonl")

            r_sym = _remote_probe.run_probe(
                {"v": 1, "cwd_hint": "~/sym_home"},
                env={"HOME": str(rhome), "AVI_REMOTE_PROC_ROOT": str(rproc), "AVI_DISABLE_TMUX_PROBE": "1"},
                home_dir=rhome,
                proc_root=rproc,
            )
            self.assertFalse(r_sym["ok"])
            self.assertEqual(r_sym["reason"], "broad_cwd")

            r_evil_lnk = _remote_probe.run_probe(
                {"v": 1, "token": "eeeeeeee", "cli": "claude"},
                env={"HOME": str(rhome), "AVI_REMOTE_PROC_ROOT": str(rproc), "AVI_DISABLE_TMUX_PROBE": "1"},
                home_dir=rhome,
                proc_root=rproc,
            )
            self.assertFalse(r_evil_lnk["ok"])

            with mock.patch.object(
                _remote_probe,
                "_read_remote_git_status",
                side_effect=AssertionError("$HOME/.git dotfiles repo must never trigger git status!"),
            ):
                r_dotfiles = _remote_probe.run_probe(
                    {"v": 1, "cwd_hint": "~/notes/arch-folder"},
                    env={"HOME": str(rhome), "AVI_REMOTE_PROC_ROOT": str(rproc), "AVI_DISABLE_TMUX_PROBE": "1"},
                    home_dir=rhome,
                    proc_root=rproc,
                )
            self.assertTrue(r_dotfiles["ok"])
            self.assertIn("clean_doc.md", r_dotfiles["shallow_files"])

            # 4. Unscoped non-generic task title (`ssh.exe` invisible to WSL) blocks BOTH single local Agent & single attached `tmux`!
            #    Plus foreground `ssh` on `window_tty` beats colliding 8-hex `[#tag]` & suspended `T`-state CLI,
            #    while unscoped background `ssh` NEVER triggers outbound SSH from an untitled local shell!
            pts_l1 = root / "pts_l1"
            pts_l2 = root / "pts_l2"
            for p, mt in ((pts_l1, 1000.0), (pts_l2, 3000.0)):
                p.write_text("", encoding="utf-8")
                os.utime(p, (mt, mt))

            l_sid = "aaaa1111-2222-4333-8444-555566667777"
            l_repo = lhome / "repos" / "local-svc"
            l_repo.mkdir(parents=True)
            _write_claude_jsonl(lhome, l_sid, str(l_repo), [("user", "local secret")], mtime=1000.0)
            _write_fake_proc(lproc, 301, comm="claude", cwd=str(l_repo), cmdline=["claude"], fds={"0": str(pts_l1)})

            # Suspended (`T`) claude + foreground `ssh` (`pgrp == tpgid == 402`) on `pts_l2`
            pdir_susp = _write_fake_proc(
                lproc, 401, comm="claude", cwd=str(l_repo), cmdline=["claude"], fds={"0": str(pts_l2)}
            )
            (pdir_susp / "stat").write_text("401 (claude) T 1 401 401 0 402 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            pdir_fg_ssh = _write_fake_proc(
                lproc, 402, comm="ssh", cwd=str(lhome), cmdline=["ssh", "devbox"], fds={"0": str(pts_l2)}
            )
            (pdir_fg_ssh / "stat").write_text("402 (ssh) S 1 402 402 0 402 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")

            rem_cfg = RemoteConfig(hosts=(RemoteHostConfig(name="devbox", ssh_target="ubuntu@devbox"),))
            tr_local = SessionTracker(
                home_dir=lhome,
                runtime_dir=lrt,
                proc_root=lproc,
                env={"HOME": str(lhome), "HOSTNAME": "mypc"},
                local_hostnames=("mypc",),
                remote_cfg=rem_cfg,
                tmux_probe_fn=lambda: TmuxServerSnapshot(
                    clients=(TmuxClientInfo("$0", "@0", "%0", 2000.0, "/dev/pts/988", 299, True, "/tmp/m.sock"),),
                    panes=(TmuxPaneInfo("%0", "$0", "@0", True, True, 301, str(pts_l1), "/tmp/m.sock", str(l_repo), "zsh"),),
                ),
            )
            try:
                # Non-generic unrelated task title in native `ssh.exe` tab -> returns None despite single attached `tmux`!
                self.assertIsNone(tr_local.resolve_session("Fix remote billing service", window_process="WindowsTerminal.exe"))
                self.assertIsNone(tr_local.resolve_session("Windows PowerShell", window_process="powershell.exe"))

                # Without tmux, non-generic unrelated title STILL returns None despite single background local Agent!
                tr_no_tmux = SessionTracker(
                    home_dir=lhome,
                    runtime_dir=lrt,
                    proc_root=lproc,
                    env={"HOME": str(lhome), "HOSTNAME": "mypc"},
                    local_hostnames=("mypc",),
                    remote_cfg=rem_cfg,
                    tmux_probe_fn=lambda: TmuxServerSnapshot(),
                )
                try:
                    self.assertIsNone(tr_no_tmux.resolve_session("Fix remote billing service", window_process="WindowsTerminal.exe"))
                    # Unscoped `"Ubuntu"` with newer background `ssh` on `pts_l2` vetoes local crosstalk (`None`),
                    # and NEVER authorizes an outbound `remote` match to `devbox`!
                    self.assertIsNone(tr_no_tmux.resolve_session("Ubuntu", window_process="WindowsTerminal.exe"))
                    # Known `window_tty=pts_l2` running foreground `ssh` beats colliding `[#aaaa1111]` AND suspended `claude`!
                    m_tty_ssh = tr_no_tmux.resolve_session(
                        f"claude [#{l_sid[:8]}]", window_tty=str(pts_l2)
                    )
                    assert m_tty_ssh is not None
                    self.assertEqual((m_tty_ssh.origin, m_tty_ssh.host_name), ("remote", "devbox"))
                finally:
                    tr_no_tmux.close()
            finally:
                tr_local.close()

            # 5. Same-host session switch (`A` -> `B`), non-default `context_max_chars = 100_000` chunk parity,
            #    empty `files_included=True` cache eviction, and `run_pipeline_once` (`once`) remote support!
            sid_a = "1111aaaa-0000-4000-8000-000000000001"
            sid_b = "2222bbbb-0000-4000-8000-000000000002"
            turns_b = [
                ("user" if i % 2 == 0 else "assistant", f"turn_b_{i:03d} " + ("z" * 2400))
                for i in range(70)
            ]
            _write_claude_jsonl(rhome, sid_a, str(proj_a), [("user", "SESSION_A_ONLY")], mtime=1000.0)
            jf_b = _write_claude_jsonl(rhome, sid_b, str(proj_b), turns_b, mtime=5000.0)
            _write_fake_proc(rproc, 777, comm="claude", cwd=str(proj_b), cmdline=["claude", "--session-id", sid_b])

            fake_ssh2 = root / "fake_ssh2"
            fake_ssh2.write_text(
                f"""#!{sys.executable}
import os, subprocess, sys
env = dict(os.environ)
env["HOME"] = {str(rhome)!r}
env["AVI_REMOTE_PROC_ROOT"] = {str(rproc)!r}
env["AVI_DISABLE_TMUX_PROBE"] = "1"
p = subprocess.run([{sys.executable!r}, "-"], stdin=sys.stdin.buffer, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
sys.stdout.buffer.write(p.stdout)
sys.exit(p.returncode)
""",
                encoding="utf-8",
            )
            os.chmod(fake_ssh2, 0o755)

            cfg_100k = Config(
                refiner=RefinerConfig(provider="off", context_max_chars=100_000),
                remote=RemoteConfig(
                    hosts=(RemoteHostConfig(name="devbox", ssh_target="ubuntu@devbox"),),
                    timeout_ms=1500,
                    ssh_bin=str(fake_ssh2),
                ),
            )
            tr_sw = SessionTracker(
                home_dir=lhome,
                runtime_dir=lrt,
                proc_root=root / "empty_proc",
                env={"HOME": str(lhome), "HOSTNAME": "mypc"},
                remote_cfg=cfg_100k.remote,
                context_max_chars=100_000,
            )
            try:
                # Cache session A first via its explicit title token + cwd
                snap_a = tr_sw.sync_session(
                    window_title=f"dev@devbox: ~/repos/svc-alpha [#{sid_a[:8]}]"
                )
                assert snap_a is not None
                self.assertEqual(snap_a.match.session_id, sid_a)

                # Switch to another window on the SAME host with only `[@devbox]` (no cwd_hint):
                # MUST NOT send A's `~/repos/svc-alpha` as `cwd_hint`; MUST resolve live session B!
                snap_b = tr_sw.sync_session(window_title="claude [@devbox]")
                assert snap_b is not None
                self.assertEqual(snap_b.match.session_id, sid_b)

                # Verify 100% byte-identical chunks at non-default `max_chars=100_000`!
                got_chunks, _ = tr_sw.get_refiner_context(snap_b.session_key, max_chars=100_000)
                exp_chunks = chunk_turns_for_refiner(turns_b, max_chars=100_000)
                self.assertEqual(got_chunks, exp_chunks)

                # Verify `files_included=True` with empty lists clears stale cached filenames
                tr_sw._apply_remote_probe_response(
                    cfg_100k.remote.hosts[0],
                    {
                        "ok": True,
                        "not_modified": True,
                        "etag": tr_sw._states[snap_b.session_key].remote_etag,
                        "cli": "claude",
                        "session_id": sid_b,
                        "cwd": str(proj_b),
                        "repo_files": ["old_cached_file.py"],
                        "shallow_files": [],
                        "files_included": True,
                    },
                )
                self.assertEqual(tr_sw._states[snap_b.session_key].remote_repo_files, ["old_cached_file.py"])
                tr_sw._apply_remote_probe_response(
                    cfg_100k.remote.hosts[0],
                    {
                        "ok": True,
                        "not_modified": True,
                        "etag": tr_sw._states[snap_b.session_key].remote_etag,
                        "cli": "claude",
                        "session_id": sid_b,
                        "cwd": str(proj_b),
                        "repo_files": [],
                        "shallow_files": [],
                        "files_included": True,
                    },
                )
                self.assertEqual(tr_sw._states[snap_b.session_key].remote_repo_files, [])
            finally:
                tr_sw.close()

            # Verify `run_pipeline_once` (`once` default tracker=None) inherits `cfg.remote`!
            cap_asr_once = _CaptureAsr("测试 once 远端路由")
            res_once = run_pipeline_once(
                _make_voiced_wav(0.5),
                cfg=cfg_100k,
                asr_provider=cap_asr_once,
                window_title_override=f"claude [#{sid_b[:8]}] [@devbox]",
                dry_run=True,
                runtime_dir=lrt,
                env={"HOME": str(lhome), "HOSTNAME": "mypc", "DASHSCOPE_API_KEY": "sk-fake"},
            )
            self.assertTrue(res_once.ok)
            assert res_once.session is not None
            self.assertEqual(res_once.session.session_key, f"remote:devbox:claude:{sid_b}")
            _ = jf_b

    @unittest.skipIf(
        os.name == "nt",
        "POSIX/WSL2-only: unprivileged symlinks, /mnt/ slow-mount guards, and 0700/0755 dir mode checks",
    )
    def test_unified_five_semantic_forks_and_wsl_slow_mount_guard(self) -> None:
        # 1. Fork #1: open-source `gemini` / `@google/gemini-cli` is NOT misclassified as `agy`,
        # while `session-hook --cli gemini` hook mode compatibility remains intact.
        self.assertIs(_match_cli_process, _remote_probe._match_cli_process)
        self.assertEqual(_match_cli_process("gemini", ["gemini"])[0], None)
        self.assertEqual(_match_cli_process("gemini-cli", ["gemini-cli"])[0], None)
        self.assertEqual(
            _match_cli_process(
                "node",
                ["node", "/usr/local/lib/node_modules/@google/gemini-cli/dist/index.js"],
            )[0],
            None,
        )
        self.assertEqual(_match_cli_process("agy", ["agy"])[0], "agy")
        self.assertEqual(_match_cli_process("antigravity", ["antigravity"])[0], "agy")
        self.assertIsNone(parse_window_title_hint("[gemini:01234567]"))
        self.assertEqual(
            _remote_probe._parse_title_hint("[gemini:01234567]"),
            ("", False, None, False),
        )
        h_hash = parse_window_title_hint("Gemini [#abcdef12]")
        assert h_hash is not None
        self.assertIsNone(h_hash.cli)
        self.assertEqual(
            _remote_probe._parse_title_hint("Gemini [#abcdef12]"),
            ("abcdef12", False, None, False),
        )
        buf_hook = io.StringIO()
        with mock.patch("sys.stdout", buf_hook):
            rc_hook = VST.run_session_hook("gemini", stdin_text="{}", env={"HOME": "/nonexistent"})
        self.assertEqual(rc_hook, 0)
        self.assertEqual(buf_hook.getvalue(), "{}\n")

        # 2. Fork #2: `_normalize_cwd` strips `file://` URIs AND blocks raw or percent-encoded NUL bytes.
        self.assertIs(_normalize_cwd, _remote_probe._normalize_cwd)
        self.assertEqual(
            _normalize_cwd("file://macbook.local/Users/dev/my%20repo/"),
            "/Users/dev/my repo",
        )
        self.assertEqual(_normalize_cwd("file:///tmp/work/"), "/tmp/work")
        self.assertEqual(_normalize_cwd("/tmp/bad\x00path"), "")
        self.assertEqual(_normalize_cwd("file:///tmp/bad%00path"), "")
        self.assertEqual(_normalize_cwd("file://[broken/path"), "")
        with tempfile.TemporaryDirectory() as td_probe:
            probe_home = Path(td_probe) / "home"
            probe_home.mkdir()
            probe_proc = Path(td_probe) / "proc"
            probe_proc.mkdir()
            self.assertEqual(
                _remote_probe.run_probe(
                    {"v": 1, "cwd_hint": "file://[broken/path"},
                    env={"HOME": str(probe_home), "AVI_DISABLE_TMUX_PROBE": "1"},
                    home_dir=probe_home,
                    proc_root=probe_proc,
                )["ok"],
                False,
            )

        # Exact max_bytes + 1 newline boundary parity in _read_bounded_line
        buf_exact = io.BytesIO(b"a" * 16 + b"\nnext_line\n")
        raw_16, exc_16 = _remote_probe._read_bounded_line(buf_exact, max_bytes=16)
        self.assertTrue(exc_16)
        self.assertEqual(raw_16, b"a" * 16)
        self.assertEqual(_remote_probe._read_bounded_line(buf_exact, max_bytes=16), (b"next_line\n", False))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_home = root / "real_home"
            real_home.mkdir()
            link_home = root / "link_home"
            os.symlink(real_home, link_home)
            real_proj = real_home / "repos" / "alpha"
            (real_proj / "sub").mkdir(parents=True)
            link_to_home = root / "alias_to_home"
            os.symlink(real_home, link_to_home)
            win_link = real_home / "repos" / "win_mount_link"
            os.symlink("/mnt/d/sleeping_hdd/proj", win_link)

            # 3. Fork #3: `_is_broad_or_unsafe_workspace_dir` handles symlinked $HOME, relative '.', and WSL zero-lstat.
            self.assertIs(
                _is_broad_or_unsafe_workspace_dir,
                _remote_probe._is_broad_or_unsafe_workspace_dir,
            )
            for bad_dir in (
                "",
                ".",
                "relative/sub",
                "/",
                "/tmp",
                "/etc",
                "/opt",
                "/mnt",
                "/home/alice",
                "/Users/alice",
                str(real_home),
                str(link_home),
                str(link_to_home),
            ):
                self.assertTrue(
                    _is_broad_or_unsafe_workspace_dir(bad_dir, link_home),
                    f"Expected {bad_dir!r} to be rejected as broad/unsafe",
                )
            self.assertFalse(_is_broad_or_unsafe_workspace_dir(str(real_proj), link_home))

            orig_stat = os.stat
            orig_lstat = os.lstat
            orig_realpath = os.path.realpath

            def _forbid_mnt_stat(p: object, *a: object, **kw: object):
                if isinstance(p, (str, bytes, os.PathLike)):
                    s = os.fsdecode(p)
                    if s == "/mnt" or s.startswith("/mnt/"):
                        raise AssertionError(f"Forbidden stat on WSL /mnt path: {s}")
                    if kw.get("follow_symlinks", True):
                        try:
                            lst = orig_lstat(s)
                            if stat.S_ISLNK(lst.st_mode):
                                target = os.readlink(s)
                                if target == "/mnt" or target.startswith("/mnt/"):
                                    raise AssertionError(
                                        f"Forbidden stat following symlink {s} -> {target}"
                                    )
                        except OSError:
                            pass
                return orig_stat(p, *a, **kw)  # type: ignore[arg-type]

            def _forbid_mnt_lstat(p: object, *a: object, **kw: object):
                s = os.fsdecode(p)  # type: ignore[arg-type]
                if s == "/mnt" or s.startswith("/mnt/"):
                    raise AssertionError(f"Forbidden lstat on WSL /mnt path: {s}")
                return orig_lstat(p, *a, **kw)  # type: ignore[arg-type]

            def _forbid_mnt_realpath(p: object, *a: object, **kw: object):
                s = os.fsdecode(p)  # type: ignore[arg-type]
                if s == "/mnt" or s.startswith("/mnt/"):
                    raise AssertionError(f"Forbidden realpath on WSL /mnt path: {s}")
                return orig_realpath(p, *a, **kw)  # type: ignore[arg-type]

            with mock.patch("os.stat", side_effect=_forbid_mnt_stat), mock.patch(
                "os.lstat", side_effect=_forbid_mnt_lstat
            ), mock.patch(
                "os.path.realpath", side_effect=_forbid_mnt_realpath
            ), mock.patch("agent_voice_input.workspace_ctx._HOST_IS_WSL", True):
                self.assertTrue(
                    _is_broad_or_unsafe_workspace_dir("/mnt/d/sleeping_hdd/proj", link_home, wsl=True)
                )
                self.assertTrue(
                    _is_broad_or_unsafe_workspace_dir(str(win_link), link_home, wsl=True)
                )
                self.assertFalse(
                    _is_broad_or_unsafe_workspace_dir(str(real_proj), link_home, wsl=True)
                )
                # `missing/../win_link` must NOT collapse onto unchecked `win_link` -> `/mnt/d/...`
                tricky_rel_link = f"{real_home}/repos/missing_dir/../win_mount_link"
                self.assertEqual(_resolve_safe_local_dir(tricky_rel_link, wsl=True), "")
                # `file://server/share/repo` UNC must be rejected in WSL `_cwd_variants` / `_disambiguate_candidates`
                self.assertEqual(_remote_probe._cwd_variants("file://server/share/repo", wsl=True), set())
                c1 = SessionMatch(cli="claude", session_id="s1", jsonl_path="/tmp/a.jsonl", cwd="/share/repo", pts_mtime=10.0)
                c2 = SessionMatch(cli="claude", session_id="s2", jsonl_path="/tmp/b.jsonl", cwd=str(real_proj), pts_mtime=20.0)
                picked_unc = _disambiguate_candidates([c1, c2], "claude", "file://server/share/repo", link_home)
                assert picked_unc is not None
                self.assertEqual(picked_unc.session_id, "s2")
                # Local candidate disambiguation and proc scan on `/mnt/d/...` must never invoke raw `realpath` on `/mnt/`
                c_mnt = SessionMatch(cli="codex", session_id="s3", jsonl_path="/tmp/c.jsonl", cwd="/mnt/d/demo", pts_mtime=5.0)
                picked_mnt = _disambiguate_candidates([c_mnt, c2], "claude", "/mnt/d/demo", link_home)
                assert picked_mnt is not None
                self.assertEqual(encode_claude_project_dir("/mnt/d/demo", wsl=True), [])
                # Create `real_home/.codex/sessions` BEFORE `_query_pid_codex_rollout_paths` so fd scan runs!
                (real_home / ".codex" / "sessions").mkdir(parents=True, exist_ok=True)
                fake_proc = root / "wsl_proc"
                _write_fake_proc(
                    fake_proc,
                    777,
                    comm="codex",
                    cwd=str(real_proj),
                    cmdline=["codex"],
                    fds={"4": "/mnt/d/rollout-test.jsonl"},
                )
                # Local HOME + slow-mount `/mnt/d/rollout-test.jsonl` open fd: zero `/mnt/` realpath or stat!
                self.assertEqual(_query_pid_codex_rollout_paths(777, real_home, fake_proc), [])
                self.assertEqual(scan_proc_root_sessions(real_home, fake_proc), [])

                # Slow-mount HOME (direct `/mnt/c/...` AND symlink `/tmp/.../wsl_home_link -> /mnt/c/...`) + local cwd:
                wsl_home_link = root / "wsl_home_link"
                os.symlink("/mnt/c/Users/demo", wsl_home_link)
                for slow_h in (Path("/mnt/c/Users/demo"), wsl_home_link):
                    self.assertEqual(scan_proc_root_sessions(slow_h, fake_proc), [])
                    self.assertEqual(
                        _lookup_by_short_prefix(
                            TitleHint("abcd1234", False, "agy", True),
                            slow_h,
                            fake_proc,
                            [],
                        ),
                        (None, EMPTY_REGISTRY_VERDICT),
                    )
                    self.assertEqual(
                        _scan_nonproc_fallback_sessions(slow_h, [], check_pid_alive=False),
                        [],
                    )
                    self.assertEqual(
                        _find_storage_session_for_cli(
                            "agy",
                            home=slow_h,
                            proc_root=fake_proc,
                            eff_cwd=str(real_proj),
                            window_title="agy",
                        ),
                        None,
                    )
                    self.assertEqual(
                        _collect_codex_storage_matches(
                            slow_h, matched_by="test", eff_cwd=str(real_proj)
                        ),
                        [],
                    )
                    self.assertEqual(
                        _collect_claude_storage_matches(
                            slow_h, matched_by="test", eff_cwd=str(real_proj), filter_cwd=True
                        ),
                        [],
                    )

                # Symlinked subdir/file inside local HOME pointing to `/mnt/d/...` must NEVER trigger `/mnt/` I/O
                os.symlink("/mnt/d/sessions_2027", real_home / ".codex" / "sessions" / "2027")
                os.symlink("/mnt/d/idx.jsonl", real_home / ".codex" / "session_index.jsonl")
                self.assertEqual(_remote_probe._load_codex_thread_names(real_home, wsl=True), {})
                claude_proj_dir = real_home / ".claude" / "projects" / "-share-repo"
                claude_proj_dir.mkdir(parents=True, exist_ok=True)
                os.symlink("/mnt/d/bad.jsonl", claude_proj_dir / "bad-session.jsonl")
                self.assertEqual(
                    _collect_claude_storage_matches(
                        real_home, matched_by="test", eff_cwd="/share/repo", filter_cwd=True
                    ),
                    [],
                )

                # Agy symlinked presence `<cid>.lock -> /mnt/d/...` and symlinked `transcript_full.jsonl -> /mnt/d/...`
                agy_cid = "deadbeef-1111-4222-8333-444455556666"
                agy_pres_dir = real_home / ".gemini" / "antigravity-cli" / "presence"
                agy_pres_dir.mkdir(parents=True, exist_ok=True)
                os.symlink("/mnt/d/bad-agy.lock", agy_pres_dir / f"{agy_cid}.lock")
                self.assertFalse(_resolve_valid_agy_root_meta(agy_cid, real_home, None)[0])

                agy_cid2 = "feedface-1111-4222-8333-444455556666"
                agy_logs2 = (
                    real_home
                    / ".gemini"
                    / "antigravity-cli"
                    / "brain"
                    / agy_cid2
                    / ".system_generated"
                    / "logs"
                )
                agy_logs2.mkdir(parents=True, exist_ok=True)
                comp_tp2 = agy_logs2 / "transcript.jsonl"
                comp_tp2.write_text(
                    json.dumps(
                        {
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>hello local transcript</USER_REQUEST>",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                os.symlink("/mnt/d/slow_full.jsonl", agy_logs2 / "transcript_full.jsonl")
                self.assertEqual(
                    _remote_probe._resolve_agy_transcript_path(real_home, agy_cid2, wsl=True),
                    comp_tp2,
                )
                self.assertEqual(_upgrade_agy_transcript_path(str(comp_tp2)), str(comp_tp2))
                tracker_agy = SessionTracker(home_dir=real_home)
                snap_agy = tracker_agy.sync_session(
                    SessionMatch(
                        cli="agy",
                        session_id=agy_cid2,
                        jsonl_path=str(comp_tp2),
                        cwd=str(real_proj),
                    )
                )
                self.assertEqual(tracker_agy._states[f"agy:{agy_cid2}"].jsonl_path, str(comp_tp2))
                self.assertEqual(len(snap_agy.clean_turns), 1)

                # Hidden subdir `.backup` under `.codex/sessions` must stay skipped in WSL just like `glob("*/*/*/...")`
                bak_sid = "01967777-8888-7777-8666-555544443333"
                bak_dir = real_home / ".codex" / "sessions" / ".backup" / "11" / "19"
                bak_dir.mkdir(parents=True, exist_ok=True)
                (bak_dir / f"rollout-2026-11-19-{bak_sid}.jsonl").write_text(
                    json.dumps(
                        {
                            "type": "session_meta",
                            "payload": {"id": bak_sid, "source": "cli", "cwd": str(real_proj)},
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                self.assertEqual(
                    _collect_codex_storage_matches(
                        real_home, matched_by="test", eff_cwd=str(real_proj)
                    ),
                    [],
                )

                # Candidate Codex `session_meta` carrying UNC `file://server/share/repo` must NEVER match or strip to `/share/repo` on WSL
                unc_sid = "01969999-8888-7777-8666-555544443333"
                unc_dir = real_home / ".codex" / "sessions" / "2026" / "11" / "19"
                unc_dir.mkdir(parents=True, exist_ok=True)
                unc_file = unc_dir / f"rollout-2026-11-19-{unc_sid}.jsonl"
                unc_file.write_text(
                    json.dumps(
                        {
                            "type": "session_meta",
                            "payload": {
                                "id": unc_sid,
                                "source": "cli",
                                "cwd": "file://server/share/repo",
                            },
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                self.assertEqual(
                    _collect_codex_storage_matches(
                        real_home, matched_by="test", eff_cwd="/share/repo"
                    ),
                    [],
                )
                fake_proc_unc = root / "wsl_proc_unc"
                _write_fake_proc(
                    fake_proc_unc,
                    778,
                    comm="codex",
                    cwd="",
                    cmdline=["codex"],
                    fds={"4": str(unc_file)},
                )
                unc_pid_hit = _find_storage_session_for_cli(
                    "codex",
                    home=real_home,
                    proc_root=fake_proc_unc,
                    eff_cwd="",
                    window_title="codex",
                    agent_pid=778,
                )
                assert unc_pid_hit is not None
                self.assertEqual(unc_pid_hit.cwd, "")

                tracker_wsl = SessionTracker(home_dir=real_home)
                st_wsl = SessionState(
                    session_key=f"codex:{unc_sid}",
                    cli="codex",
                    session_id=unc_sid,
                    jsonl_path=str(unc_file),
                )
                tracker_wsl._consume_parsed_record(
                    st_wsl,
                    {
                        "type": "session_meta",
                        "payload": {"id": unc_sid, "cwd": "file://server/share/repo"},
                    },
                )
                self.assertEqual(st_wsl.cwd, "")

            # 4. Fork #4: `_cwd_match_rank` rejects broad system dirs (`/opt`, `/etc`, symlinked `$HOME`).
            self.assertIs(_cwd_match_rank, _remote_probe._cwd_match_rank)
            self.assertEqual(_cwd_match_rank(str(real_proj), str(real_proj), link_home), 2)
            self.assertEqual(
                _cwd_match_rank(str(real_proj / "sub"), str(real_proj), link_home), 1
            )
            self.assertEqual(_cwd_match_rank("/opt/service-a", "/opt", link_home), 0)
            self.assertEqual(_cwd_match_rank("/etc/nginx", "/etc", link_home), 0)
            self.assertEqual(_cwd_match_rank(str(real_proj), str(real_home), link_home), 0)

            # 5. Fork #5: `_read_trusted_registry_json` enforces parent `0700`/non-symlink + loop read on short reads.
            self.assertIs(_read_trusted_registry_json, _remote_probe._read_trusted_registry_json)
            rt_dir = root / "rt"
            s_dir = rt_dir / "sessions"
            s_dir.mkdir(parents=True)
            os.chmod(rt_dir, 0o700)
            os.chmod(s_dir, 0o700)
            reg_path = s_dir / "claude-12345678.json"
            payload_obj = {
                "cli": "claude",
                "session_id": "12345678-1111-4222-8333-444455556666",
                "cwd": str(real_proj),
                "pad": "x" * 256,
            }
            reg_bytes = json.dumps(payload_obj).encode("utf-8")
            fd_w = os.open(str(reg_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd_w, reg_bytes)
            finally:
                os.close(fd_w)

            orig_os_read = os.read

            def _short_chunk_read(fd: int, n: int) -> bytes:
                return orig_os_read(fd, min(n, 7))

            with mock.patch("os.read", side_effect=_short_chunk_read):
                self.assertEqual(_read_trusted_registry_json(reg_path), payload_obj)

            # Loosening parent runtime dir to 0755 or 0500 must immediately reject direct reads
            os.chmod(rt_dir, 0o755)
            self.assertIsNone(_read_trusted_registry_json(reg_path))
            os.chmod(rt_dir, 0o500)
            try:
                self.assertIsNone(_read_trusted_registry_json(reg_path))
            finally:
                os.chmod(rt_dir, 0o700)
            self.assertEqual(_read_trusted_registry_json(reg_path), payload_obj)

    @unittest.skipIf(
        os.name == "nt",
        "POSIX-only: /proc symlink fixtures and remote Linux _remote_probe subprocess differential",
    )
    def test_local_session_tracker_and_subprocess_remote_probe_differential_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            proc_root = root / "proc"
            rt_dir = root / "rt"
            real_ws = root / "real_workspaces" / "voice-engine"
            link_ws = home / "repos" / "voice-engine"
            for d in (home, proc_root, rt_dir, real_ws, link_ws.parent):
                d.mkdir(parents=True, exist_ok=True)
            os.chmod(rt_dir, 0o700)
            os.symlink(real_ws, link_ws)

            # 1. Complex Claude Code transcript: pre-compaction, compact_boundary + summary,
            # sidechain/subagent noise, <system-reminder> vs backticked `<system-reminder>`,
            # >2KB progress line, multi-chunk eviction, and incomplete trailing half-line.
            cl_sid = "11112222-3333-4444-8555-666677778888"
            cl_dir = home / ".claude" / "projects" / encode_claude_project_dir(str(link_ws))[0]
            cl_dir.mkdir(parents=True, exist_ok=True)
            cl_file = cl_dir / f"{cl_sid}.jsonl"
            cl_records = [
                {
                    "type": "user",
                    "sessionId": cl_sid,
                    "cwd": link_ws.as_uri(),
                    "isSidechain": False,
                    "message": {"role": "user", "content": "obsolete pre-compaction turn"},
                },
                {"type": "system", "subtype": "compact_boundary"},
                {
                    "type": "user",
                    "isCompactSummary": True,
                    "message": {
                        "role": "user",
                        "content": "Compacted Claude context summary\n<system-reminder>strip me</system-reminder>",
                    },
                },
                {
                    "type": "progress",
                    "data": "P" * 2400,
                },
                {
                    "type": "user",
                    "isSidechain": True,
                    "message": {"role": "user", "content": "SUBAGENT_SIDECHAIN_LEAK"},
                },
                {
                    "type": "assistant",
                    "agentId": "sub-99",
                    "message": {"role": "assistant", "content": "AGENT_ID_LEAK"},
                },
                {
                    "type": "user",
                    "isSidechain": False,
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "Keep literal `<system-reminder>` tag in code span "
                                    "<system-reminder>HIDDEN_REMINDER</system-reminder> "
                                    "<task-notification>HIDDEN_TASK</task-notification> "
                                    + ("alpha " * 320)
                                ),
                            },
                            {"type": "tool_result", "content": "TOOL_RESULT_NOISE"},
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "isSidechain": False,
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "SECRET_THINKING_CHAIN"},
                            {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
                            {"type": "text", "text": "Refactored _remote_probe " + ("beta " * 380)},
                        ],
                    },
                },
                {
                    "type": "user",
                    "isSidechain": False,
                    "message": {"role": "user", "content": "Final turn after chunk boundary " + ("gamma " * 320)},
                },
                {
                    "type": "assistant",
                    "isSidechain": False,
                    "message": {"role": "assistant", "content": "All 5 forks unified cleanly."},
                },
            ]
            cl_bytes = b"".join((json.dumps(r) + "\n").encode("utf-8") for r in cl_records)
            cl_bytes += b'{"type": "assistant", "message": {"role": "assistant", "content": "UNFINISHED_HALF_LINE'
            cl_file.write_bytes(cl_bytes)

            # 2. Complex Codex rollout: session_meta, response_item boilerplate stripping,
            # compacted (out-of-order retained_context + replacement_history + summary),
            # item_completed dedup transition, >2KB function_call_output noise, multi-chunk eviction.
            cx_sid = "0196abcd-ef01-7234-8567-89abcdef0123"
            cx_dir = home / ".codex" / "sessions" / "2026" / "11" / "19"
            cx_dir.mkdir(parents=True, exist_ok=True)
            cx_file = cx_dir / f"rollout-2026-11-19-{cx_sid}.jsonl"
            cx_records = [
                {
                    "type": "session_meta",
                    "payload": {"id": cx_sid, "source": "cli", "cwd": str(link_ws)},
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "# AGENTS.md instructions for repo\n..."}],
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": (
                                    "<environment_context>cwd</environment_context>\n"
                                    "<permissions instructions>perm</permissions instructions>\n"
                                    "<recommended_plugins>plug</recommended_plugins>\n"
                                    "early turn before compaction"
                                ),
                            }
                        ],
                    },
                },
                {
                    "type": "compacted",
                    "payload": {
                        "message": "Codex compaction checkpoint summary",
                        "retained_context": {
                            "assistant_messages": [{"order": 2, "text": "retained assistant #2 " + ("delta " * 320)}],
                            "user_messages": [{"order": 1, "text": "retained user #1 " + ("epsilon " * 320)}],
                        },
                        "replacement_history": [
                            {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "retained user #1 " + ("epsilon " * 320)}],
                            },
                            {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "post-compact user prompt " + ("zeta " * 340)}],
                            },
                        ],
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "output": "X" * 2600,
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "type": "UserMessage",
                            "content": [{"type": "text", "text": "post-compact user prompt " + ("zeta " * 340)}],
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {
                            "type": "AgentMessage",
                            "content": [{"type": "text", "text": "Codex final answer on SessionTracker parity."}],
                        },
                    },
                },
            ]
            cx_file.write_bytes(
                b"".join((json.dumps(r) + "\n").encode("utf-8") for r in cx_records)
            )

            # 3. Complex Antigravity (agy) transcript: USER_INPUT + metadata tail, VIEW_FILE >2KB noise,
            # CHECKPOINT compaction with preamble/tail stripping, and multi-chunk eviction.
            agy_cid = "fedcba98-7654-4321-89ab-cdef01234567"
            agy_pres = home / ".gemini" / "antigravity-cli" / "presence"
            agy_logs = home / ".gemini" / "antigravity-cli" / "brain" / agy_cid / ".system_generated" / "logs"
            agy_pres.mkdir(parents=True, exist_ok=True)
            agy_logs.mkdir(parents=True, exist_ok=True)
            agy_lock = agy_pres / f"{agy_cid}.lock"
            agy_lock.write_text("", encoding="utf-8")
            agy_file = agy_logs / "transcript_full.jsonl"
            agy_records = [
                {
                    "source": "SYSTEM",
                    "type": "SYSTEM_PROMPT",
                    "content": f"Active Workspaces:\n- {link_ws}\nCommand Working Directory: {link_ws}\n",
                },
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>old agy request</USER_REQUEST>\n<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>",
                },
                {
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "content": (
                        "# Resuming from a compaction\nHere is the progress summary below:\n"
                        "Summary of Step 1 and Step 2 governance work " + ("eta " * 480)
                        + "\n# Subagents\nsubagent log tail\n# Conversation Logs\nraw path"
                    ),
                },
                {
                    "source": "MODEL",
                    "type": "VIEW_FILE",
                    "content": "V" * 2500,
                },
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": (
                        "<USER_REQUEST>Verify differential parity "
                        + ("theta " * 460)
                        + "</USER_REQUEST>\n<SKILL>voice-eval</SKILL>"
                    ),
                },
                {
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "content": "Both local SessionTracker and subprocess _remote_probe match byte-for-byte.",
                    "thinking": "INTERNAL_THINKING_IGNORED",
                },
            ]
            agy_file.write_bytes(
                b"".join((json.dumps(r) + "\n").encode("utf-8") for r in agy_records)
            )
            _write_fake_proc(
                proc_root,
                910,
                comm="agy",
                cwd=str(link_ws),
                cmdline=["agy"],
                fds={"8": str(agy_lock)},
            )

            probe_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("XDG_RUNTIME_DIR", "XDG_CACHE_HOME", "AGENT_VOICE_INPUT_RUNTIME_DIR")
            }
            probe_env.update(
                {
                    "HOME": str(home),
                    "AVI_REMOTE_PROC_ROOT": str(proc_root),
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
                    "AVI_DISABLE_TMUX_PROBE": "1",
                }
            )
            max_chars = 4096
            chunk_chars = 1024

            local_tracker = SessionTracker(
                home_dir=home,
                proc_root=proc_root,
                runtime_dir=rt_dir,
                env=probe_env,
            )
            remote_tracker = SessionTracker(
                home_dir=root / "client_home",
                proc_root=root / "empty_proc",
                runtime_dir=root / "client_rt",
                env={"HOME": str(root / "client_home")},
            )
            host_cfg = RemoteHostConfig(name="paritybox", ssh_target="paritybox")
            try:
                cases = [
                    ("claude", cl_sid, cl_file, f"[claude:{cl_sid[:8]}]"),
                    ("codex", cx_sid, cx_file, f"[codex:{cx_sid[:8]}]"),
                    ("agy", agy_cid, agy_file, f"[agy:{agy_cid[:8]}]"),
                ]
                for cli_name, sid, jf_path, title_tag in cases:
                    _ = jf_path
                    local_match = local_tracker.resolve_session(window_title=title_tag)
                    assert local_match is not None, f"local resolve_session failed for {cli_name}"
                    local_snap = local_tracker.sync_session(local_match)
                    assert local_snap is not None, f"local sync failed for {cli_name}"
                    local_chunks, _ = local_tracker.get_refiner_context(
                        local_snap.session_key,
                        max_chars=max_chars,
                        chunk_chars=chunk_chars,
                        include_git_status=False,
                    )
                    self.assertGreaterEqual(
                        len(local_chunks),
                        2,
                        f"Expected multi-chunk context for {cli_name}",
                    )

                    req_diff = {
                        "v": 1,
                        "title": title_tag,
                        "max_chars": max_chars,
                        "chunk_chars": chunk_chars,
                        "include_git": False,
                    }
                    proc = subprocess.run(
                        [sys.executable, "-"],
                        input=build_probe_stdin_payload(req_diff),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=probe_env,
                        timeout=5.0,
                        check=True,
                    )
                    probe_resp = decode_probe_stdout(proc.stdout)
                    inproc_diff = decode_probe_stdout(
                        _remote_probe.pack_probe_stdout(
                            _remote_probe.run_probe(
                                req_diff, env=probe_env, home_dir=home, proc_root=proc_root
                            )
                        )
                    )
                    self.assertEqual(inproc_diff, probe_resp)
                    self.assertTrue(probe_resp["ok"], f"probe failed for {cli_name}: {probe_resp}")
                    self.assertEqual(probe_resp["cli"], cli_name)
                    self.assertEqual(probe_resp["session_id"], sid)

                    probe_turns = [(r, t) for r, t in probe_resp["turns"]]
                    expected_trimmed, exp_evicted = trim_turns_chunk_aligned(
                        local_snap.clean_turns,
                        max_chars=max_chars,
                        chunk_chars=chunk_chars,
                    )
                    self.assertGreater(
                        exp_evicted,
                        0,
                        f"Expected forward-anchored chunk eviction to trigger for {cli_name}",
                    )
                    self.assertEqual(probe_turns, expected_trimmed)
                    self.assertEqual(probe_resp["evicted_chunks"], exp_evicted)
                    self.assertEqual(
                        chunk_turns_for_refiner(
                            probe_turns, max_chars=max_chars, chunk_chars=chunk_chars
                        ),
                        local_chunks,
                    )

                    remote_state = remote_tracker._apply_remote_probe_response(host_cfg, probe_resp)
                    assert remote_state is not None
                    remote_chunks, _ = remote_tracker.get_refiner_context(
                        remote_state.session_key,
                        max_chars=max_chars,
                        chunk_chars=chunk_chars,
                        include_git_status=False,
                    )
                    self.assertEqual(remote_chunks, local_chunks)
                    self.assertEqual(remote_state.cwd, local_snap.match.cwd)
            finally:
                local_tracker.close()
                remote_tracker.close()

    def test_ssh_et_title_argv_parsing_and_half_open_probe_preservation(self) -> None:
        from agent_voice_input.remote_foreground import (
            _parse_title_remote_hints,
            extract_ssh_target_from_argv,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(
                _parse_title_remote_hints(r"C:\Program Files\OpenSSH\ssh.exe _svc@dev_box", set()),
                (True, "dev_box", ""),
            )
            self.assertEqual(
                _parse_title_remote_hints(r'"C:\Program Files\OpenSSH\ssh.exe" -p 2222 alice+ops@192.168.1.10', set()),
                (True, "192.168.1.10", ""),
            )
            # Eternal Terminal (`et`) & general SSH client title + argv recognition
            self.assertEqual(_parse_title_remote_hints("et user@devbox", set()), (True, "devbox", ""))
            self.assertEqual(_parse_title_remote_hints("et -p 2022 prod", set()), (True, "prod", ""))
            self.assertEqual(_parse_title_remote_hints("et -u alice devbox", set()), (True, "devbox", ""))
            self.assertEqual(_parse_title_remote_hints("et -t prod", set()), (True, "prod", ""))
            self.assertEqual(_parse_title_remote_hints("et -L 8080:8080 prod", set()), (True, "prod", ""))
            self.assertEqual(_parse_title_remote_hints("et --name work prod", set()), (True, "prod", ""))
            self.assertEqual(_parse_title_remote_hints("et --ssh-config none prod", set()), (True, "prod", ""))
            self.assertEqual(_parse_title_remote_hints("et --attach work", set()), (True, "", ""))
            self.assertEqual(_parse_title_remote_hints("et --attach=work", set()), (True, "", ""))
            self.assertEqual(_parse_title_remote_hints("et --port 2022 prod", set()), (True, "prod", ""))
            self.assertEqual(_parse_title_remote_hints("et --port=2022 --username=alice prod", set()), (True, "prod", ""))
            self.assertEqual(_parse_title_remote_hints("et user@devbox:2022", set()), (True, "devbox", ""))
            self.assertEqual(_parse_title_remote_hints("/opt/homebrew/bin/et user@devbox", set()), (True, "devbox", ""))
            self.assertEqual(_parse_title_remote_hints("/usr/bin/ssh devbox", set()), (True, "devbox", ""))
            self.assertEqual(_parse_title_remote_hints("et", set()), (True, "", ""))
            self.assertEqual(_parse_title_remote_hints("ssh", set()), (True, "", ""))
            self.assertEqual(_parse_title_remote_hints("et localhost", {"localhost"}), (False, "", ""))
            self.assertEqual(_parse_title_remote_hints("et --list", set()), (False, "", ""))
            self.assertEqual(_parse_title_remote_hints("et --kill", set()), (False, "", ""))
            self.assertEqual(_parse_title_remote_hints("et --help", set()), (False, "", ""))
            self.assertEqual(_parse_title_remote_hints("et --version", set()), (False, "", ""))
            self.assertEqual(_parse_title_remote_hints("et prod git-upload-pack repo", set()), (False, "", ""))
            for non_et_title in (
                "etc/hosts",
                "/etc/hosts",
                "etiquette",
                "git fetch",
                "rocket prod",
                "et-tool devbox",
                "~/repos/et",
                "/home/user/et",
                "/home/user/ssh",
                "~/repos/mosh",
                "/srv/autossh",
                "~/work/slogin",
            ):
                self.assertEqual(
                    _parse_title_remote_hints(non_et_title, set()),
                    (False, "", ""),
                    f"unexpected remote match for {non_et_title!r}",
                )
            for et_argv, expected_et in (
                (["et", "-u", "alice", "devbox"], ("devbox", True)),
                (["et", "-t", "prod"], ("prod", True)),
                (["et", "-L", "8080:8080", "prod"], ("prod", True)),
                (["et", "--name", "work", "prod"], ("prod", True)),
                (["et", "--name=work", "prod"], ("prod", True)),
                (["et", "--ssh-config", "none", "prod"], ("prod", True)),
                (["et", "--attach", "work"], ("", True)),
                (["et", "--attach=work"], ("", True)),
                (["et", "--port", "2022", "prod"], ("prod", True)),
                (["et", "--port=2022", "--username=alice", "prod"], ("prod", True)),
                (["et", "user@devbox:2022"], ("devbox", True)),
                (["et", "-c", "tmux", "--initial-dir", "/srv/app", "--tunnel", "8080:8080", "-r", "9090:9090", "--jumphost", "bastion", "--jport", "2022", "-l", "/tmp", "--serverfifo", "/tmp/f", "prod"], ("prod", True)),
                (["et", "--host", "devbox", "--port", "2022"], ("devbox", True)),
                (["et", "--host=devbox:2022"], ("devbox", True)),
                (["et", "-v", "--", "devbox"], ("devbox", True)),
                (["et", "-p2022", "-ualice", "devbox"], ("devbox", True)),
                (["et", "prod", "tmux", "attach"], ("prod", True)),
                (["et", "prod", "git-upload-pack", "repo"], ("", False)),
                (["et", "--", "prod", "git-upload-pack", "repo"], ("", False)),
                (["et", "prod", "python3", "-"], ("", False)),
                (["et", "--list"], ("", False)),
                (["et", "--kill"], ("", False)),
                (["et", "--kill=work"], ("", False)),
                (["et", "--help"], ("", False)),
                (["et", "-h"], ("", False)),
                (["et", "--version"], ("", False)),
                (["et", "-N", "-L", "8080:8080", "prod"], ("", False)),
                (["et", "--no-terminal", "prod"], ("", False)),
                (["et", "-o", "BatchMode=yes", "prod"], ("", False)),
                (["et", "-oBatchMode=yes", "prod"], ("", False)),
                (["et", "--ssh-option", "BatchMode=yes", "prod"], ("", False)),
                (["et", "--ssh-option=BatchMode=yes", "prod"], ("", False)),
                (["et", "-v"], ("", True)),
            ):
                self.assertEqual(extract_ssh_target_from_argv(et_argv), expected_et, f"argv={et_argv!r}")
            h_corp = RemoteHostConfig(name="_dev_box", ssh_target="alice+ops@192.168.1.10")
            self.assertEqual(h_corp.name, "_dev_box")

            # `_is_broad_or_unsafe_workspace_dir` blocks `/opt`, `/srv` roots only, never real repos
            fake_home = root / "home" / "alice"
            (fake_home / "work").mkdir(parents=True)
            self.assertTrue(_is_broad_or_unsafe_workspace_dir("/srv", fake_home))
            self.assertTrue(_is_broad_or_unsafe_workspace_dir("/opt", fake_home))
            self.assertFalse(_is_broad_or_unsafe_workspace_dir("/srv/web-app", fake_home))
            self.assertFalse(_is_broad_or_unsafe_workspace_dir("/opt/my-company-repo", fake_home))

            # In-flight half-open recovery probe is NOT aborted when `fetch_with_budget(allow_half_open=False)` misses cache_key
            fake_clock = [1000.0]
            rem_cfg = RemoteConfig(hosts=(RemoteHostConfig(name="devbox", ssh_target="devbox"),))
            mgr = RemoteSshManager(rem_cfg, runtime_dir=root / "rt", clock_fn=lambda: fake_clock[0])
            probe_started = threading.Event()
            release_probe = threading.Event()
            try:
                def _controlled_probe(
                    _hcfg: RemoteHostConfig,
                    req: Any,
                    *,
                    abort_evt: threading.Event | None = None,
                    timeout_sec: float | None = None,
                ) -> tuple[dict[str, Any] | None, str, bool, bool]:
                    del timeout_sec
                    if req.get("fail"):
                        return None, "conn_refused", False, False
                    probe_started.set()
                    release_probe.wait(timeout=8.0)
                    if abort_evt is not None and abort_evt.is_set():
                        return None, "aborted", False, True
                    return {"ok": True, "cli": "claude", "session_id": "11111111-2222-3333-4444-555555555555", "turns": []}, "", False, False

                mgr._run_ssh_probe_once = _controlled_probe  # type: ignore[method-assign]
                h0 = rem_cfg.hosts[0]
                mgr.fetch_with_budget(h0, {"fail": True}, cache_key=("k0",), budget_ms=2000)
                mgr.fetch_with_budget(h0, {"fail": True}, cache_key=("k0b",), budget_ms=2000)
                self.assertTrue(mgr.breaker_snapshot()["devbox"]["open"])

                fake_clock[0] += 65.0
                self.assertTrue(mgr.start_prefetch(h0, {"fail": False}, cache_key=("k1",), seq_id=1))
                self.assertTrue(probe_started.wait(timeout=5.0))
                # Shifted cache_key with allow_half_open=False returns None WITHOUT killing k1 recovery probe!
                self.assertIsNone(
                    mgr.fetch_with_budget(h0, {"fail": False}, cache_key=("k2",), budget_ms=500, allow_half_open=False)
                )
                release_probe.set()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and mgr.breaker_snapshot()["devbox"]["tripped"]:
                    time.sleep(0.02)
                self.assertFalse(mgr.breaker_snapshot()["devbox"]["tripped"])
            finally:
                release_probe.set()
                mgr.close()

    @unittest.skipIf(
        os.name == "nt",
        "POSIX/WSL2-only: WSL /mnt/c ssh_bin translation, os.getuid() setgid check, and symlink workspace",
    )
    def test_win_ssh_path_spaces_runtime_setgid_and_symlink_workspace(self) -> None:
        from agent_voice_input._remote_probe import _is_trusted_runtime_dir

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Windows drive path with spaces in `ssh_bin` on WSL2
            fake_pf_ssh = root / "Program Files" / "OpenSSH" / "ssh.exe"
            fake_pf_ssh.parent.mkdir(parents=True)
            fake_pf_ssh.write_text("", encoding="utf-8")
            orig_is_file = Path.is_file

            def _map_mnt_c(p_self: Path) -> bool:
                s = str(p_self)
                if s == "/mnt/c/Program Files/OpenSSH/ssh.exe":
                    return orig_is_file(fake_pf_ssh)
                return orig_is_file(p_self)

            with mock.patch.object(Path, "is_file", _map_mnt_c):
                self.assertEqual(
                    resolve_ssh_executable(r"C:\Program Files\OpenSSH\ssh.exe", env={"PATH": "/usr/bin"}),
                    "/mnt/c/Program Files/OpenSSH/ssh.exe",
                )
                self.assertEqual(
                    resolve_ssh_executable(r'"C:\Program Files\OpenSSH\ssh.exe"', env={"PATH": "/usr/bin"}),
                    "/mnt/c/Program Files/OpenSSH/ssh.exe",
                )

            # Copied daemon env dict (matching host HOME, PATH='/opt/homebrew/bin') falls back to /usr/bin/ssh
            with mock.patch.dict(os.environ, {"HOME": str(root), "PATH": "/opt/homebrew/bin"}, clear=False), mock.patch(
                "agent_voice_input.remote_ssh.os.path.isfile",
                side_effect=lambda p: str(p) == "/usr/bin/ssh",
            ), mock.patch(
                "agent_voice_input.remote_ssh.os.access",
                side_effect=lambda p, _m: str(p) == "/usr/bin/ssh",
            ):
                self.assertEqual(
                    resolve_ssh_executable("ssh", env={"HOME": str(root), "PATH": "/opt/homebrew/bin"}),
                    "/usr/bin/ssh",
                )

            # 2. `_is_trusted_runtime_dir` tolerates setgid/sticky (`02700`/`01700`) while rejecting group/other bits
            rt_sgid = root / "rt_sgid"
            rt_sgid.mkdir(mode=0o700)
            with mock.patch(
                "agent_voice_input._remote_probe.os.lstat",
                return_value=os.stat_result((stat.S_IFDIR | 0o2700, 1, 1, 2, os.getuid(), os.getgid(), 0, 0, 0, 0)),
            ):
                self.assertTrue(_is_trusted_runtime_dir(rt_sgid))
            with mock.patch(
                "agent_voice_input._remote_probe.os.lstat",
                return_value=os.stat_result((stat.S_IFDIR | 0o1700, 1, 1, 2, os.getuid(), os.getgid(), 0, 0, 0, 0)),
            ):
                self.assertTrue(_is_trusted_runtime_dir(rt_sgid))
            with mock.patch(
                "agent_voice_input._remote_probe.os.lstat",
                return_value=os.stat_result((stat.S_IFDIR | 0o0750, 1, 1, 2, os.getuid(), os.getgid(), 0, 0, 0, 0)),
            ):
                self.assertFalse(_is_trusted_runtime_dir(rt_sgid))

            # 3. Data-disk symlink workspace
            fake_home = root / "home" / "alice"
            data_repo = root / "data" / "my-repo"
            (fake_home / "work").mkdir(parents=True)
            data_repo.mkdir(parents=True)
            sym_repo = fake_home / "work" / "my-repo"
            sym_repo.symlink_to(data_repo)
            self.assertFalse(_is_broad_or_unsafe_workspace_dir(str(sym_repo), fake_home))

    def test_validate_probe_response_schema_rejects_oversized_session_id_without_truncation(self) -> None:
        from agent_voice_input.remote_ssh import _validate_probe_response_schema

        valid_uuid = "12345678-1234-5678-1234-567812345678"
        ok_resp = _validate_probe_response_schema(
            {"ok": True, "cli": "claude", "session_id": valid_uuid, "turns": []}
        )
        self.assertEqual(ok_resp["session_id"], valid_uuid)

        for bad_sid in ("a" * 129, "a" * 200, valid_uuid + "x" * 100, "", "   ", None, 42, "bad\nsid", "bad\x7fsid"):
            with self.subTest(bad_sid=bad_sid):
                with self.assertRaisesRegex(ValueError, "invalid remote session_id"):
                    _validate_probe_response_schema(
                        {"ok": True, "cli": "claude", "session_id": bad_sid, "turns": []}
                    )

    def test_short_tag_remote_cache_ambiguity_skips_prior_prefetch_but_keeps_same_turn_prefetch(self) -> None:
        """When a 6/7-char short tag collides across multiple cached remote sessions on the same host,
        sync_session MUST NOT reuse a stale/prior completed prefetch, while a fresh same-turn
        prefetch_remote_session + sync_session pair still consumes its own prefetched result."""
        from agent_voice_input.session_model import SessionState

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, empty_proc = root / "home", root / "rt", root / "empty_proc"
            for d in (home, rt, empty_proc):
                d.mkdir(parents=True)

            sid_a = "0196abc1-1111-4111-8111-111111111111"
            sid_b = "0196abc2-2222-4222-8222-222222222222"
            rem_cfg = RemoteConfig(
                timeout_ms=1500,
                hosts=(RemoteHostConfig(name="devbox", ssh_target="devbox"),),
            )
            fake_clock = [1000.0]
            mgr = RemoteSshManager(rem_cfg, runtime_dir=rt, clock_fn=lambda: fake_clock[0])
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=empty_proc,
                remote_cfg=rem_cfg,
                remote_manager=mgr,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )

            probe_calls: list[dict[str, Any]] = []
            probe_responses: list[dict[str, Any]] = []
            done_evts: list[threading.Event] = []

            def _fake_probe(
                _hcfg: RemoteHostConfig,
                req: Any,
                *,
                abort_evt: threading.Event | None = None,
                timeout_sec: float | None = None,
            ) -> tuple[dict[str, Any] | None, str, bool, bool]:
                del abort_evt, timeout_sec
                probe_calls.append(dict(req))
                resp = probe_responses.pop(0)
                if done_evts:
                    done_evts.pop(0).set()
                return resp, "", False, False

            mgr._run_ssh_probe_once = _fake_probe  # type: ignore[method-assign]
            win_title = "codex [#0196ab] [@devbox]"

            def _wait_prefetch_idle() -> None:
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with mgr._lock:
                        if "devbox" not in mgr._inflight:
                            return
                    time.sleep(0.01)
                self.fail("prefetch thread did not settle in time")

            try:
                # Seed single cached remote session sid_a (unambiguous initially)
                st_a = SessionState(
                    session_key=f"remote:devbox:codex:{sid_a}",
                    cli="codex",
                    session_id=sid_a,
                    jsonl_path="",
                    cwd="/srv/repo_a",
                    is_remote=True,
                    host_name="devbox",
                    remote_etag="etag-a",
                )
                tracker._states[st_a.session_key] = st_a

                # Case 0: Pre-ambiguity -> post-prefetch ambiguity transition on a 6-char short tag:
                #         At prefetch start only sid_a is cached (unambiguous); prefetch returns sid_b
                #         and inserts it into local cache (now ambiguous). Stable `short-seq:1` key
                #         prevents cache_key drift so same-turn sync_session still consumes its own prefetch!
                probe_responses.append(
                    {
                        "ok": True,
                        "cli": "codex",
                        "session_id": sid_b,
                        "cwd": "/srv/repo_b",
                        "etag": "etag-b0",
                        "turns": [["user", "transition turn B"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(win_title, seq_id=1))
                _wait_prefetch_idle()
                self.assertEqual(len(probe_calls), 1)
                self.assertIn(f"remote:devbox:codex:{sid_b}", tracker._states)
                snap0 = tracker.sync_session(window_title=win_title, seq_id=1)
                self.assertIsNotNone(snap0)
                assert snap0 is not None
                self.assertEqual(snap0.match.session_id, sid_b)
                self.assertEqual(len(probe_calls), 1)

                # Turn 2: Prefetch completes and remains unconsumed in _completed["devbox"]
                probe_responses.append(
                    {
                        "ok": True,
                        "cli": "codex",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-a",
                        "turns": [["user", "old turn A"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(win_title, seq_id=2))
                _wait_prefetch_idle()
                self.assertEqual(len(probe_calls), 2)
                self.assertIn("devbox", mgr._completed)

                # Case 1: Direct sync_session without seq_id MUST skip Turn 2's completed prefetch
                #         and issue a fresh SSH probe (remote now reports not_found -> returns None).
                probe_responses.append({"ok": False, "error": "not_found"})
                snap1 = tracker.sync_session(window_title=win_title)
                self.assertIsNone(snap1)
                self.assertEqual(len(probe_calls), 3)
                self.assertEqual(probe_calls[-1]["etag"], "")
                self.assertEqual(probe_calls[-1]["session_key_hint"], "")

                # Case 2: Same-turn prefetch + sync_session (matching seq_id=3) under ambiguity drops prior
                #         completed entry, runs one fresh probe, and sync_session consumes its own prefetch!
                probe_responses.append(
                    {
                        "ok": True,
                        "cli": "codex",
                        "session_id": sid_b,
                        "cwd": "/srv/repo_b",
                        "etag": "etag-b3",
                        "turns": [["user", "fresh turn B"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(win_title, seq_id=3))
                _wait_prefetch_idle()
                self.assertEqual(len(probe_calls), 4)
                snap2 = tracker.sync_session(window_title=win_title, seq_id=3)
                self.assertIsNotNone(snap2)
                assert snap2 is not None
                self.assertEqual(snap2.match.session_id, sid_b)
                # Consumed same-turn prefetch without launching another SSH probe!
                self.assertEqual(len(probe_calls), 4)

                # Case 3: Cancelled ambiguous prefetch (seq_id=4) must NOT be reused by a subsequent sync_session!
                probe_responses.append(
                    {
                        "ok": True,
                        "cli": "codex",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-a4",
                        "turns": [["user", "cancelled turn A"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(win_title, seq_id=4))
                _wait_prefetch_idle()
                self.assertEqual(len(probe_calls), 5)
                tracker.cancel_remote_prefetch(seq_id=4)
                probe_responses.append({"ok": False, "error": "not_found"})
                snap3 = tracker.sync_session(window_title=win_title, seq_id=5)
                self.assertIsNone(snap3)
                self.assertEqual(len(probe_calls), 6)

                # Case 4: Interleaved utterances under 6-char short tag:
                #         Utterance A (seq_id=10) prefetches -> Utterance B (seq_id=11) prefetches (evicting A) ->
                #         Utterance A (seq_id=10) syncs MUST safely degrade to None WITHOUT re-probing
                #         (so A cannot get B's active remote session or evict B's completed prefetch),
                #         while Utterance B (seq_id=11) still consumes its own prefetched sid_b in 0ms!
                probe_responses.append(
                    {
                        "ok": True,
                        "cli": "codex",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-a10",
                        "turns": [["user", "interleaved prefetch A"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(win_title, seq_id=10))
                _wait_prefetch_idle()
                self.assertEqual(len(probe_calls), 7)

                probe_responses.append(
                    {
                        "ok": True,
                        "cli": "codex",
                        "session_id": sid_b,
                        "cwd": "/srv/repo_b",
                        "etag": "etag-b11",
                        "turns": [["user", "interleaved prefetch B"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(win_title, seq_id=11))
                _wait_prefetch_idle()
                self.assertEqual(len(probe_calls), 8)

                # Queue a trap response returning sid_b (simulating remote now focused on B);
                # superseded A (seq_id=10) MUST NOT launch a re-probe or consume B!
                probe_responses.append(
                    {
                        "ok": True,
                        "cli": "codex",
                        "session_id": sid_b,
                        "cwd": "/srv/repo_b",
                        "etag": "etag-b11-trap",
                        "turns": [["user", "wrong B context leaked to A"]],
                    }
                )
                snap_a = tracker.sync_session(window_title=win_title, seq_id=10)
                self.assertIsNone(snap_a)
                self.assertEqual(len(probe_calls), 8)
                self.assertEqual(len(probe_responses), 1)

                # Utterance B (seq_id=11) still consumes its intact prefetched sid_b in 0ms!
                snap_b = tracker.sync_session(window_title=win_title, seq_id=11)
                self.assertIsNotNone(snap_b)
                assert snap_b is not None
                self.assertEqual(snap_b.match.session_id, sid_b)
                self.assertEqual(len(probe_calls), 8)
                self.assertEqual(len(probe_responses), 1)
                probe_responses.clear()

                # Case 5: cancel_remote_prefetch() MUST NOT acquire/wait on SessionTracker._lock
                lock_held = threading.Event()
                release_lock = threading.Event()
                released_explicitly = [False]

                def _hold_tracker_lock() -> None:
                    with tracker._lock:
                        lock_held.set()
                        released_explicitly[0] = release_lock.wait(timeout=10.0)

                holder = threading.Thread(target=_hold_tracker_lock, daemon=True)
                holder.start()
                self.assertTrue(lock_held.wait(timeout=3.0))
                try:
                    cancel_done = threading.Event()

                    def _do_cancel() -> None:
                        tracker.cancel_remote_prefetch(seq_id=11)
                        tracker.cancel_remote_prefetch(seq_id=None)
                        cancel_done.set()

                    canceller = threading.Thread(target=_do_cancel, daemon=True)
                    canceller.start()
                    self.assertTrue(
                        cancel_done.wait(timeout=3.0),
                        "cancel_remote_prefetch must not block on SessionTracker._lock",
                    )
                    canceller.join(timeout=3.0)
                    self.assertFalse(canceller.is_alive())
                finally:
                    release_lock.set()
                    holder.join(timeout=3.0)
                self.assertFalse(holder.is_alive())
                self.assertTrue(
                    released_explicitly[0],
                    "lock holder timed out naturally instead of being released by release_lock.set()",
                )
            finally:
                tracker.close()

    def test_out_of_order_stale_prefetch_rejected_without_disrupting_newer_seq(self) -> None:
        """If utterance B (seq_id=11) enters RemoteSshManager before late utterance A (seq_id=10),
        A's prefetch_remote_session / start_prefetch MUST be rejected without launching a probe,
        clearing B's completed entry, or aborting/mutating B's in-flight job; A's sync_session
        safely degrades to None while B still consumes its own prefetch in 0ms."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, empty_proc = root / "home", root / "rt", root / "empty_proc"
            for d in (home, rt, empty_proc):
                d.mkdir(parents=True)

            sid_b = "0196abc2-2222-4222-8222-222222222222"
            hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
            rem_cfg = RemoteConfig(timeout_ms=1500, hosts=(hcfg,))
            win_title = "codex [#0196ab] [@devbox]"

            def _make_stack() -> tuple[
                RemoteSshManager,
                SessionTracker,
                list[dict[str, Any]],
                list[dict[str, Any]],
                threading.Event,
                threading.Event,
            ]:
                mgr = RemoteSshManager(rem_cfg, runtime_dir=rt, clock_fn=lambda: 1000.0)
                tracker = SessionTracker(
                    home_dir=home,
                    runtime_dir=rt,
                    proc_root=empty_proc,
                    remote_cfg=rem_cfg,
                    remote_manager=mgr,
                    tmux_probe_fn=lambda: TmuxServerSnapshot(),
                )
                calls: list[dict[str, Any]] = []
                resps: list[dict[str, Any]] = []
                entered = threading.Event()
                release = threading.Event()
                release.set()

                def _fake_probe(
                    _hcfg: RemoteHostConfig,
                    req: Any,
                    *,
                    abort_evt: threading.Event | None = None,
                    timeout_sec: float | None = None,
                ) -> tuple[dict[str, Any] | None, str, bool, bool]:
                    del timeout_sec
                    calls.append(dict(req))
                    entered.set()
                    release.wait(timeout=3.0)
                    if abort_evt is not None and abort_evt.is_set():
                        return None, "aborted", False, True
                    return resps.pop(0), "", False, False

                mgr._run_ssh_probe_once = _fake_probe  # type: ignore[method-assign]
                return mgr, tracker, calls, resps, entered, release

            def _wait_idle(mgr: RemoteSshManager) -> None:
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with mgr._lock:
                        if "devbox" not in mgr._inflight:
                            return
                    time.sleep(0.01)
                self.fail("prefetch thread did not settle in time")

            b_resp = {
                "ok": True,
                "cli": "codex",
                "session_id": sid_b,
                "cwd": "/srv/repo_b",
                "etag": "etag-b11",
                "turns": [["user", "newer utterance B"]],
            }
            trap_resp = {
                "ok": True,
                "cli": "codex",
                "session_id": sid_b,
                "cwd": "/srv/repo_b",
                "etag": "etag-b11-trap",
                "turns": [["user", "trap probe must never run"]],
            }

            # --- Sub-case 1: B (seq_id=11) already completed when late A (seq_id=10) arrives ---
            mgr1, tracker1, calls1, resps1, _, _ = _make_stack()
            try:
                resps1.append(dict(b_resp))
                self.assertTrue(tracker1.prefetch_remote_session(win_title, seq_id=11))
                _wait_idle(mgr1)
                self.assertEqual(len(calls1), 1)
                with mgr1._lock:
                    comp_b = mgr1._completed.get("devbox")
                self.assertIsNotNone(comp_b)
                assert comp_b is not None
                self.assertEqual(comp_b.seq_id, 11)

                resps1.append(dict(trap_resp))
                # Late A via both tracker.prefetch_remote_session and direct mgr.start_prefetch is rejected
                self.assertFalse(tracker1.prefetch_remote_session(win_title, seq_id=10))
                self.assertFalse(
                    mgr1.start_prefetch(
                        hcfg,
                        {"v": 1, "token": "0196ab"},
                        cache_key=("devbox", "stale-a", 10),
                        seq_id=10,
                    )
                )
                self.assertEqual(len(calls1), 1)
                self.assertEqual(len(resps1), 1)
                with mgr1._lock:
                    self.assertIs(mgr1._completed.get("devbox"), comp_b)

                # Late A sync_session(seq_id=10) safely degrades to None without re-probing or reading B
                self.assertIsNone(tracker1.sync_session(window_title=win_title, seq_id=10))
                self.assertEqual(len(calls1), 1)
                self.assertEqual(len(resps1), 1)

                # B sync_session(seq_id=11) still consumes its completed prefetch in 0ms
                snap_b1 = tracker1.sync_session(window_title=win_title, seq_id=11)
                self.assertIsNotNone(snap_b1)
                assert snap_b1 is not None
                self.assertEqual(snap_b1.match.session_id, sid_b)
                self.assertEqual(len(calls1), 1)
                self.assertEqual(len(resps1), 1)
            finally:
                tracker1.close()

            # --- Sub-case 2: B (seq_id=11) still in-flight when late A (seq_id=10) arrives ---
            mgr2, tracker2, calls2, resps2, entered2, release2 = _make_stack()
            try:
                release2.clear()
                resps2.append(dict(b_resp))
                self.assertTrue(tracker2.prefetch_remote_session(win_title, seq_id=11))
                self.assertTrue(entered2.wait(timeout=2.0))
                with mgr2._lock:
                    job_b = mgr2._inflight.get("devbox")
                self.assertIsNotNone(job_b)
                assert job_b is not None
                self.assertEqual(job_b.seq_id, 11)

                resps2.append(dict(trap_resp))
                # Late A arrives with different cache_key (via tracker) AND same cache_key (direct)
                self.assertFalse(tracker2.prefetch_remote_session(win_title, seq_id=10))
                self.assertFalse(
                    mgr2.start_prefetch(
                        hcfg,
                        {"v": 1, "token": "0196ab"},
                        cache_key=job_b.cache_key,
                        seq_id=10,
                    )
                )
                with mgr2._lock:
                    self.assertIs(mgr2._inflight.get("devbox"), job_b)
                    self.assertFalse(job_b.abort_evt.is_set())
                    self.assertEqual(job_b.seq_id, 11)
                self.assertEqual(len(calls2), 1)

                # Late A sync_session(seq_id=10) degrades to None without touching in-flight B
                self.assertIsNone(tracker2.sync_session(window_title=win_title, seq_id=10))
                with mgr2._lock:
                    self.assertIs(mgr2._inflight.get("devbox"), job_b)
                    self.assertFalse(job_b.abort_evt.is_set())
                self.assertEqual(len(calls2), 1)

                # Let B finish and verify B consumes its intact prefetch in 0ms
                release2.set()
                _wait_idle(mgr2)
                self.assertFalse(job_b.abort_evt.is_set())
                snap_b2 = tracker2.sync_session(window_title=win_title, seq_id=11)
                self.assertIsNotNone(snap_b2)
                assert snap_b2 is not None
                self.assertEqual(snap_b2.match.session_id, sid_b)
                self.assertEqual(len(calls2), 1)
                self.assertEqual(len(resps2), 1)

                # --- Sub-case 3: Unsequenced (None / 0), same-seq (11), and newer-seq (12) still work ---
                resps2.clear()
                for seq_arg, key_tag in ((None, "unseq-none"), (0, "unseq-zero"), (11, "same-seq"), (12, "newer-seq")):
                    resps2.append(dict(b_resp))
                    self.assertTrue(
                        mgr2.start_prefetch(
                            hcfg,
                            {"v": 1, "token": "0196ab"},
                            cache_key=("devbox", key_tag),
                            seq_id=seq_arg,
                        ),
                        f"start_prefetch unexpectedly rejected seq_id={seq_arg!r}",
                    )
                    _wait_idle(mgr2)
                self.assertEqual(len(calls2), 5)
            finally:
                release2.set()
                tracker2.close()

    def test_prior_scan_status_ssot_wire_roundtrip_and_unknown_degradation(self) -> None:
        base_payload = {
            "ok": True,
            "v": _remote_probe.PROBE_PROTOCOL_VERSION,
            "cli": "claude",
            "session_id": "11111111-2222-4333-8444-555555555555",
            "cwd": "/srv/repo",
            "turns": [["user", "hello"]],
        }
        self.assertEqual(
            _remote_probe.VALID_PRIOR_SCAN_STATUSES,
            frozenset({"not_requested", "complete", "scan_incomplete", "transient_error", "skipped"}),
        )
        for status in sorted(_remote_probe.VALID_PRIOR_SCAN_STATUSES):
            decoded = decode_probe_stdout(
                _remote_probe.pack_probe_stdout({**base_payload, "prior_scan_status": status})
            )
            self.assertIsNotNone(decoded, status)
            assert decoded is not None
            self.assertEqual(decoded["prior_scan_status"], status)
        for raw_val in ("unknown_future_status", "", None):
            payload = dict(base_payload)
            if raw_val is not None:
                payload["prior_scan_status"] = raw_val
            decoded = decode_probe_stdout(_remote_probe.pack_probe_stdout(payload))
            self.assertIsNotNone(decoded, raw_val)
            assert decoded is not None
            self.assertEqual(decoded["prior_scan_status"], "not_requested")

    def test_v0306_remote_probe_host_runtime_dir_isolation(self) -> None:
        """_candidate_runtime_dirs excludes /run/user/<uid> under isolated proc_root or opt-out flags while keeping production default."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            fake_proc = Path(td) / "fake_proc"
            fake_proc.mkdir()
            host_run_dir = Path("/run/user/1000/agent-voice-input")

            with mock.patch.object(_remote_probe, "_current_posix_uid", return_value=1000):
                # Production default: includes /run/user/<uid>/agent-voice-input
                default_dirs = _remote_probe._candidate_runtime_dirs(home, {"HOME": str(home)})
                self.assertIn(host_run_dir, default_dirs)

                # AVI_REMOTE_PROC_ROOT set -> excludes host /run/user/<uid>
                iso_proc_dirs = _remote_probe._candidate_runtime_dirs(
                    home, {"HOME": str(home), "AVI_REMOTE_PROC_ROOT": str(fake_proc)}
                )
                self.assertNotIn(host_run_dir, iso_proc_dirs)

                # AVI_DISABLE_HOST_RUNTIME_DIRS=1 -> excludes host /run/user/<uid>
                disabled_dirs = _remote_probe._candidate_runtime_dirs(
                    home, {"HOME": str(home), "AVI_DISABLE_HOST_RUNTIME_DIRS": "1"}
                )
                self.assertNotIn(host_run_dir, disabled_dirs)

                # Explicit allow_host_runtime_dir=False -> excludes host /run/user/<uid>
                no_host_dirs = _remote_probe._candidate_runtime_dirs(
                    home, {"HOME": str(home)}, allow_host_runtime_dir=False
                )
                self.assertNotIn(host_run_dir, no_host_dirs)

                # Inherited/explicit standard XDG_RUNTIME_DIR=/run/user/<uid> or matching AGENT_VOICE_INPUT_RUNTIME_DIR
                # is also excluded when host runtime dirs are disabled, while isolated temp dirs are preserved.
                xdg_disabled = _remote_probe._candidate_runtime_dirs(
                    home,
                    {
                        "HOME": str(home),
                        "XDG_RUNTIME_DIR": "/run/user/1000",
                        "AVI_DISABLE_HOST_RUNTIME_DIRS": "1",
                    },
                )
                self.assertNotIn(host_run_dir, xdg_disabled)

                xdg_proc_root = _remote_probe._candidate_runtime_dirs(
                    home,
                    {
                        "HOME": str(home),
                        "XDG_RUNTIME_DIR": "/run/user/1000/",
                        "AVI_REMOTE_PROC_ROOT": str(fake_proc),
                    },
                )
                self.assertNotIn(host_run_dir, xdg_proc_root)

                explicit_host_disabled = _remote_probe._candidate_runtime_dirs(
                    home,
                    {
                        "HOME": str(home),
                        "AGENT_VOICE_INPUT_RUNTIME_DIR": "/run/user/1000/agent-voice-input",
                        "AVI_DISABLE_HOST_RUNTIME_DIRS": "1",
                    },
                )
                self.assertNotIn(host_run_dir, explicit_host_disabled)

                iso_xdg = Path(td) / "iso_xdg"
                iso_rt = Path(td) / "iso_rt"
                iso_preserved = _remote_probe._candidate_runtime_dirs(
                    home,
                    {
                        "HOME": str(home),
                        "XDG_RUNTIME_DIR": str(iso_xdg),
                        "AGENT_VOICE_INPUT_RUNTIME_DIR": str(iso_rt),
                        "AVI_DISABLE_HOST_RUNTIME_DIRS": "1",
                    },
                    allow_host_runtime_dir=False,
                )
                self.assertIn(iso_rt, iso_preserved)
                self.assertIn(iso_xdg / "agent-voice-input", iso_preserved)
                self.assertNotIn(host_run_dir, iso_preserved)

                # run_probe(..., proc_root=<non-/proc>) automatically passes allow_host_runtime_dir=False
                # and filters inherited XDG_RUNTIME_DIR=/run/user/<uid> from os.environ
                captured_rt_dirs: list[list[Path]] = []
                orig_cand_dirs = _remote_probe._candidate_runtime_dirs

                def _spy_cand_dirs(h: Path, e: dict[str, str], **kw: object) -> list[Path]:
                    res = orig_cand_dirs(h, e, **kw)
                    captured_rt_dirs.append(list(res))
                    return res

                with (
                    mock.patch.object(_remote_probe, "_candidate_runtime_dirs", side_effect=_spy_cand_dirs),
                    mock.patch.dict(
                        os.environ,
                        {
                            "AGENT_VOICE_INPUT_RUNTIME_DIR": str(iso_rt),
                            "XDG_RUNTIME_DIR": "/run/user/1000",
                            "XDG_CACHE_HOME": str(home / ".cache"),
                            "AVI_DISABLE_TMUX_PROBE": "1",
                            "AVI_REMOTE_PROC_ROOT": "",
                            "AVI_DISABLE_HOST_RUNTIME_DIRS": "",
                        },
                        clear=False,
                    ),
                ):
                    _remote_probe.run_probe(
                        {"v": 2, "token": "deadbeef", "include_git": False},
                        home_dir=home,
                        proc_root=fake_proc,
                    )
                self.assertEqual(len(captured_rt_dirs), 1)
                self.assertEqual(
                    captured_rt_dirs[0],
                    [iso_rt, home / ".cache" / "agent-voice-input"],
                )
                self.assertNotIn(host_run_dir, captured_rt_dirs[0])

    def test_untagged_ssh_cancel_and_turn_isolation_prevent_stale_prefetch_reuse(self) -> None:
        """Untagged SSH titles (e.g. ``claude [@devbox]``) must isolate prefetch/in-flight reuse
        across turns and drop completed prefetch entries when cancelled by ``seq_id``, while
        preserving same-turn prefetch hits and explicit-token ETag reuse."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, empty_proc = root / "home", root / "rt", root / "empty_proc"
            for d in (home, rt, empty_proc):
                d.mkdir(parents=True)

            sid_a = "11111111-aaaa-4111-8111-111111111111"
            sid_b = "22222222-bbbb-4222-8222-222222222222"
            hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
            rem_cfg = RemoteConfig(timeout_ms=1500, hosts=(hcfg,))
            fake_clock = [1000.0]
            mgr = RemoteSshManager(rem_cfg, runtime_dir=rt, clock_fn=lambda: fake_clock[0])
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=empty_proc,
                remote_cfg=rem_cfg,
                remote_manager=mgr,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            calls: list[dict[str, Any]] = []
            resps: list[dict[str, Any]] = []
            entered = threading.Event()
            release = threading.Event()
            release.set()

            def _fake_probe(
                _hcfg: RemoteHostConfig,
                req: Any,
                *,
                abort_evt: threading.Event | None = None,
                timeout_sec: float | None = None,
            ) -> tuple[dict[str, Any] | None, str, bool, bool]:
                del timeout_sec
                calls.append(dict(req))
                entered.set()
                release.wait(timeout=3.0)
                if abort_evt is not None and abort_evt.is_set():
                    return None, "aborted", False, True
                return resps.pop(0), "", False, False

            mgr._run_ssh_probe_once = _fake_probe  # type: ignore[method-assign]

            def _wait_idle() -> None:
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with mgr._lock:
                        if "devbox" not in mgr._inflight:
                            return
                    time.sleep(0.01)
                self.fail("prefetch thread did not settle in time")

            untagged_title = "claude [@devbox]"
            try:
                # 1. Turn A (seq_id=10) prefetches -> completes -> cancelled by seq_id ->
                #    within 15s TTL, Turn B (seq_id=11) sync_session MUST NOT consume Turn A!
                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-a10",
                        "turns": [["user", "TURN_A_STALE_CONTEXT"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(untagged_title, seq_id=10))
                _wait_idle()
                self.assertEqual(len(calls), 1)
                self.assertIn("devbox", mgr._completed)

                tracker.cancel_remote_prefetch(seq_id=10)
                self.assertNotIn("devbox", mgr._completed)

                fake_clock[0] += 2.0
                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_b,
                        "cwd": "/srv/repo_b",
                        "etag": "etag-b11",
                        "turns": [["user", "TURN_B_FRESH_CONTEXT"]],
                    }
                )
                snap_b = tracker.sync_session(window_title=untagged_title, seq_id=11)
                self.assertIsNotNone(snap_b)
                assert snap_b is not None
                self.assertEqual(snap_b.match.session_id, sid_b)
                self.assertEqual(snap_b.clean_turns, (("user", "TURN_B_FRESH_CONTEXT"),))
                self.assertEqual(len(calls), 2)

                # 2a. Even without cancel, completed untagged Turn C (seq_id=12) MUST NOT be
                #     consumed by adjacent Turn D (seq_id=13).
                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-a12",
                        "turns": [["user", "TURN_C_CONTEXT"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(untagged_title, seq_id=12))
                _wait_idle()
                self.assertEqual(len(calls), 3)
                self.assertIn("devbox", mgr._completed)

                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_b,
                        "cwd": "/srv/repo_b",
                        "etag": "etag-b13",
                        "turns": [["user", "TURN_D_CONTEXT"]],
                    }
                )
                snap_d = tracker.sync_session(window_title=untagged_title, seq_id=13)
                self.assertIsNotNone(snap_d)
                assert snap_d is not None
                self.assertEqual(snap_d.match.session_id, sid_b)
                self.assertEqual(snap_d.clean_turns, (("user", "TURN_D_CONTEXT"),))
                self.assertEqual(len(calls), 4)

                # 2b. Independently verify unsequenced (anonymous key) sync_session MUST NOT
                #     consume a fresh completed untagged prefetch (seq_id=14).
                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-a14",
                        "turns": [["user", "TURN_PRE_ANON_CONTEXT"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(untagged_title, seq_id=14))
                _wait_idle()
                self.assertEqual(len(calls), 5)
                self.assertIn("devbox", mgr._completed)

                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_b,
                        "cwd": "/srv/repo_b",
                        "etag": "etag-b-anon",
                        "turns": [["user", "TURN_ANON_CONTEXT"]],
                    }
                )
                snap_anon = tracker.sync_session(window_title=untagged_title)
                self.assertIsNotNone(snap_anon)
                assert snap_anon is not None
                self.assertEqual(snap_anon.match.session_id, sid_b)
                self.assertEqual(snap_anon.clean_turns, (("user", "TURN_ANON_CONTEXT"),))
                self.assertEqual(len(calls), 6)

                # 2c. Same-turn untagged prefetch + sync (seq_id=15) still hits cache in 0ms.
                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_b,
                        "cwd": "/srv/repo_b",
                        "etag": "etag-b15",
                        "turns": [["user", "TURN_E_SAME_TURN"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(untagged_title, seq_id=15))
                _wait_idle()
                self.assertEqual(len(calls), 7)
                snap_e = tracker.sync_session(window_title=untagged_title, seq_id=15)
                self.assertIsNotNone(snap_e)
                assert snap_e is not None
                self.assertEqual(snap_e.clean_turns, (("user", "TURN_E_SAME_TURN"),))
                self.assertEqual(len(calls), 7)

                # 3. Explicit 8-char session tag retains cross-turn ETag reuse!
                tagged_title = f"claude [#{sid_a[:8]}] [@devbox]"
                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-explicit-1",
                        "turns": [["user", "TAGGED_TURN_1"]],
                    }
                )
                snap_t1 = tracker.sync_session(window_title=tagged_title, seq_id=20)
                self.assertIsNotNone(snap_t1)
                self.assertEqual(len(calls), 8)

                resps.append(
                    {
                        "ok": True,
                        "not_modified": True,
                        "cli": "claude",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-explicit-1",
                    }
                )
                snap_t2 = tracker.sync_session(window_title=tagged_title, seq_id=21)
                self.assertIsNotNone(snap_t2)
                self.assertEqual(len(calls), 9)
                self.assertEqual(calls[-1]["etag"], "etag-explicit-1")
            finally:
                release.set()
                tracker.close()

    def test_regular_8char_tag_out_of_order_stale_sync_does_not_disrupt_newer_prefetch(self) -> None:
        """Under regular 8-char session tags, a late sync_session from an older seq_id (10)
        for a different session MUST NOT start a probe or abort/evict a newer seq_id (11)
        in-flight or completed prefetch."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, empty_proc = root / "home", root / "rt", root / "empty_proc"
            for d in (home, rt, empty_proc):
                d.mkdir(parents=True)

            sid_a = "aaaaaaaa-1111-4111-8111-111111111111"
            sid_b = "bbbbbbbb-2222-4222-8222-222222222222"
            title_a = f"claude [#{sid_a[:8]}] [@devbox]"
            title_b = f"claude [#{sid_b[:8]}] [@devbox]"
            hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
            rem_cfg = RemoteConfig(timeout_ms=1500, hosts=(hcfg,))
            mgr = RemoteSshManager(rem_cfg, runtime_dir=rt, clock_fn=lambda: 1000.0)
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=empty_proc,
                remote_cfg=rem_cfg,
                remote_manager=mgr,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            calls: list[dict[str, Any]] = []
            resps: list[dict[str, Any]] = []
            entered = threading.Event()
            release = threading.Event()

            def _fake_probe(
                _hcfg: RemoteHostConfig,
                req: Any,
                *,
                abort_evt: threading.Event | None = None,
                timeout_sec: float | None = None,
            ) -> tuple[dict[str, Any] | None, str, bool, bool]:
                del timeout_sec
                calls.append(dict(req))
                entered.set()
                release.wait(timeout=3.0)
                if abort_evt is not None and abort_evt.is_set():
                    return None, "aborted", False, True
                return resps.pop(0), "", False, False

            mgr._run_ssh_probe_once = _fake_probe  # type: ignore[method-assign]

            def _wait_idle() -> None:
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with mgr._lock:
                        if "devbox" not in mgr._inflight:
                            return
                    time.sleep(0.01)
                self.fail("prefetch thread did not settle in time")

            try:
                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_b,
                        "cwd": "/srv/repo_b",
                        "etag": "etag-b11",
                        "turns": [["user", "NEWER_B_CONTEXT"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(title_b, seq_id=11))
                self.assertTrue(entered.wait(timeout=2.0))
                with mgr._lock:
                    job_b = mgr._inflight.get("devbox")
                self.assertIsNotNone(job_b)
                assert job_b is not None

                # Late A (seq_id=10) arrives while B (seq_id=11) is in-flight: must return None
                # without spawning a probe or aborting B!
                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-a-trap",
                        "turns": [["user", "TRAP_MUST_NOT_RUN"]],
                    }
                )
                self.assertIsNone(tracker.sync_session(window_title=title_a, seq_id=10))
                with mgr._lock:
                    self.assertIs(mgr._inflight.get("devbox"), job_b)
                    self.assertFalse(job_b.abort_evt.is_set())
                self.assertEqual(len(calls), 1)

                # Let B finish; late A (seq_id=10) again must not evict B's completed entry
                release.set()
                _wait_idle()
                self.assertIsNone(tracker.sync_session(window_title=title_a, seq_id=10))
                self.assertEqual(len(calls), 1)

                # B (seq_id=11) consumes its intact prefetch in 0ms
                snap_b = tracker.sync_session(window_title=title_b, seq_id=11)
                self.assertIsNotNone(snap_b)
                assert snap_b is not None
                self.assertEqual(snap_b.match.session_id, sid_b)
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(resps), 1)
            finally:
                release.set()
                tracker.close()

    def test_empty_title_tty_ssh_does_not_fabricate_explicit_tag_from_remote_cache(self) -> None:
        """Empty-title TTY SSH sync MUST NOT turn a prior ``remote_cache`` match into an explicit
        ``[cli:#UUID]`` probe when the next turn is ambiguous on the remote host."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, empty_proc = root / "home", root / "rt", root / "empty_proc"
            for d in (home, rt, empty_proc):
                d.mkdir(parents=True)

            sid_a = "aaaaaaaa-1111-4111-8111-111111111111"
            hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
            rem_cfg = RemoteConfig(timeout_ms=1500, hosts=(hcfg,))
            mgr = RemoteSshManager(rem_cfg, runtime_dir=rt, clock_fn=lambda: 1000.0)
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=empty_proc,
                remote_cfg=rem_cfg,
                remote_manager=mgr,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            calls: list[dict[str, Any]] = []
            remote_state = {"ambiguous": False}

            def _fake_probe(
                _hcfg: RemoteHostConfig,
                req: Any,
                *,
                abort_evt: threading.Event | None = None,
                timeout_sec: float | None = None,
            ) -> tuple[dict[str, Any] | None, str, bool, bool]:
                del abort_evt, timeout_sec
                calls.append(dict(req))
                tok = str(req.get("token") or "")
                if tok:
                    # Explicit token would bypass untagged ambiguity and return A!
                    return (
                        {
                            "ok": True,
                            "cli": "claude",
                            "session_id": sid_a,
                            "cwd": "/srv/repo_a",
                            "etag": "etag-explicit-a",
                            "turns": [["user", "STALE_A_SHOULD_NOT_WIN"]],
                        },
                        "",
                        False,
                        False,
                    )
                if remote_state["ambiguous"]:
                    return {"ok": False, "error": "ambiguous"}, "", False, False
                return (
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-a10",
                        "turns": [["user", "TURN_10_A"]],
                    },
                    "",
                    False,
                    False,
                )

            mgr._run_ssh_probe_once = _fake_probe  # type: ignore[method-assign]

            def _wait_idle() -> None:
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with mgr._lock:
                        if "devbox" not in mgr._inflight:
                            return
                    time.sleep(0.01)
                self.fail("prefetch thread did not settle in time")

            try:
                with (
                    mock.patch.object(sctx_mod._os_compat, "is_wsl_or_posix_host", return_value=True),
                    mock.patch.object(tracker, "_find_tty_ssh_target", return_value="devbox"),
                ):
                    # Turn 10: single session A prefetched via empty title + TTY SSH, then cancelled.
                    self.assertTrue(
                        tracker.prefetch_remote_session("", window_tty="/dev/ttys001", seq_id=10)
                    )
                    _wait_idle()
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(calls[0]["token"], "")
                    tracker.cancel_remote_prefetch(seq_id=10)

                    # Confirm resolve_session now sees remote_cache hit for A with empty remote_title.
                    m11 = tracker.resolve_session("", window_tty="/dev/ttys001")
                    self.assertIsNotNone(m11)
                    assert m11 is not None
                    self.assertEqual(m11.matched_by, "remote_cache")
                    self.assertEqual(m11.session_id, sid_a)
                    self.assertEqual(m11.remote_title, "")

                    # Turn 11: remote host now has two sessions (A and B) -> untagged probe is ambiguous.
                    remote_state["ambiguous"] = True
                    self.assertTrue(
                        tracker.prefetch_remote_session("", window_tty="/dev/ttys001", seq_id=11)
                    )
                    _wait_idle()
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[1]["token"], "")
                    # ETag + session_key_hint optimization is preserved on untagged requests.
                    self.assertEqual(calls[1]["etag"], "etag-a10")
                    self.assertEqual(calls[1]["session_key_hint"], f"claude:{sid_a}")

                    # Sync for Turn 11 MUST return None (never fabricate `[claude:#sid_a]`) and
                    # MUST NOT issue an extra explicit-SID probe.
                    snap11 = tracker.sync_session(
                        window_title="", window_tty="/dev/ttys001", seq_id=11
                    )
                    self.assertIsNone(snap11)
                    self.assertEqual(len(calls), 2)
                    self.assertTrue(all(c["token"] == "" for c in calls))

                    # Explicit caller-supplied SessionMatch (not remote_cache) still retains explicit token.
                    explicit_match = SessionMatch(
                        cli="claude",
                        session_id=sid_a,
                        jsonl_path="",
                        cwd="",
                        matched_by="remote",
                        origin="remote",
                        host_name="devbox",
                    )
                    snap_exp = tracker.sync_session(match=explicit_match, seq_id=12)
                    self.assertIsNotNone(snap_exp)
                    self.assertEqual(len(calls), 3)
                    self.assertEqual(calls[2]["token"], sid_a)
            finally:
                tracker.close()

    def test_same_8char_tag_stale_seq_does_not_pop_or_abort_newer_prefetch(self) -> None:
        """Under the *same* explicit 8-char session tag:
        1) A late seq_id=10 sync MUST NOT pop seq_id=11's completed prefetch;
        2) When seq_id=10 is waiting on an in-flight job and seq_id=11 takes over that job,
           cancelling seq_id=10 MUST NOT abort seq_id=11's shared job or pop its completion."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, empty_proc = root / "home", root / "rt", root / "empty_proc"
            for d in (home, rt, empty_proc):
                d.mkdir(parents=True)

            sid_a = "aaaaaaaa-1111-4111-8111-111111111111"
            title_a = f"claude [#{sid_a[:8]}] [@devbox]"
            hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
            rem_cfg = RemoteConfig(timeout_ms=1500, hosts=(hcfg,))
            mgr = RemoteSshManager(rem_cfg, runtime_dir=rt, clock_fn=lambda: 1000.0)
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=empty_proc,
                remote_cfg=rem_cfg,
                remote_manager=mgr,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            calls: list[dict[str, Any]] = []
            resps: list[dict[str, Any]] = []
            entered = threading.Event()
            release = threading.Event()

            def _fake_probe(
                _hcfg: RemoteHostConfig,
                req: Any,
                *,
                abort_evt: threading.Event | None = None,
                timeout_sec: float | None = None,
            ) -> tuple[dict[str, Any] | None, str, bool, bool]:
                del timeout_sec
                calls.append(dict(req))
                entered.set()
                release.wait(timeout=3.0)
                if abort_evt is not None and abort_evt.is_set():
                    return None, "aborted", False, True
                return resps.pop(0), "", False, False

            mgr._run_ssh_probe_once = _fake_probe  # type: ignore[method-assign]

            def _wait_idle() -> None:
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with mgr._lock:
                        if "devbox" not in mgr._inflight:
                            return
                    time.sleep(0.01)
                self.fail("prefetch thread did not settle in time")

            try:
                # 1) Turn 11 prefetches & completes -> late Turn 10 sync MUST NOT pop Turn 11's _completed
                release.set()
                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-a11",
                        "turns": [["user", "TURN_11_COMPLETED"]],
                    }
                )
                self.assertTrue(tracker.prefetch_remote_session(title_a, seq_id=11))
                _wait_idle()
                self.assertEqual(len(calls), 1)
                self.assertIn("devbox", mgr._completed)

                self.assertIsNone(tracker.sync_session(window_title=title_a, seq_id=10))
                self.assertIn("devbox", mgr._completed)
                self.assertEqual(len(calls), 1)

                snap_11 = tracker.sync_session(window_title=title_a, seq_id=11)
                self.assertIsNotNone(snap_11)
                assert snap_11 is not None
                self.assertEqual(snap_11.clean_turns, (("user", "TURN_11_COMPLETED"),))
                self.assertEqual(len(calls), 1)

                # 2) Turn 20 is waiting in-flight -> Turn 21 takes over the same job -> cancelling Turn 20
                #    MUST NOT set job.abort_evt or pop Turn 21's completed result!
                entered.clear()
                release.clear()
                resps.append(
                    {
                        "ok": True,
                        "cli": "claude",
                        "session_id": sid_a,
                        "cwd": "/srv/repo_a",
                        "etag": "etag-a21",
                        "turns": [["user", "TURN_21_HANDOVER"]],
                    }
                )
                cancel_20 = threading.Event()
                res_20: list[Any] = []
                done_20 = threading.Event()

                def _run_sync_20() -> None:
                    try:
                        res_20.append(
                            tracker.sync_session(
                                window_title=title_a,
                                seq_id=20,
                                cancel_token=cancel_20,
                            )
                        )
                    finally:
                        done_20.set()

                t20 = threading.Thread(target=_run_sync_20, daemon=True)
                t20.start()
                self.assertTrue(entered.wait(timeout=2.0))
                with mgr._lock:
                    shared_job = mgr._inflight.get("devbox")
                self.assertIsNotNone(shared_job)
                assert shared_job is not None
                self.assertEqual(shared_job.seq_id, 20)

                # Turn 21 takes over the exact same in-flight job
                self.assertTrue(tracker.prefetch_remote_session(title_a, seq_id=21))
                with mgr._lock:
                    self.assertIs(mgr._inflight.get("devbox"), shared_job)
                    self.assertEqual(shared_job.seq_id, 21)

                # Cancel Turn 20 via both cancel_token and cancel_remote_prefetch
                cancel_20.set()
                tracker.cancel_remote_prefetch(seq_id=20)
                self.assertTrue(done_20.wait(timeout=2.0))
                t20.join(timeout=2.0)
                self.assertEqual(res_20, [None])
                self.assertFalse(shared_job.abort_evt.is_set())

                # Release SSH probe: Turn 21 completes intact and consumes in 0ms
                release.set()
                _wait_idle()
                self.assertIn("devbox", mgr._completed)
                snap_21 = tracker.sync_session(window_title=title_a, seq_id=21)
                self.assertIsNotNone(snap_21)
                assert snap_21 is not None
                self.assertEqual(snap_21.clean_turns, (("user", "TURN_21_HANDOVER"),))
                self.assertEqual(len(calls), 2)
            finally:
                release.set()
                tracker.close()

    def test_untagged_ssh_title_structured_prefix_beats_body_cli_word(self) -> None:
        """Untagged SSH title ``✦claude·fix agy bug [@devbox]`` must prefer the structured
        ``claude`` prefix over body word ``agy`` in both local request construction and remote
        candidate ranking (unscoped and same-cwd)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rt, empty_proc = root / "home", root / "rt", root / "empty_proc"
            for d in (home, rt, empty_proc):
                d.mkdir(parents=True)

            hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
            rem_cfg = RemoteConfig(timeout_ms=1500, hosts=(hcfg,))
            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt,
                proc_root=empty_proc,
                remote_cfg=rem_cfg,
                tmux_probe_fn=lambda: TmuxServerSnapshot(),
            )
            try:
                raw_title = "✦claude·fix agy bug [@devbox]"
                req_dict, _ = tracker._build_remote_req_and_key(
                    hcfg,
                    effective_title=raw_title,
                    cwd_hint="",
                    include_git_info=False,
                    seq_id=1,
                )
                self.assertEqual(req_dict["cli"], "claude")
                self.assertEqual(req_dict["token"], "")

                cand_claude = {
                    "cli": "claude",
                    "session_id": "11111111-aaaa-4111-8111-111111111111",
                    "jsonl_path": "/srv/claude.jsonl",
                    "cwd": "/srv/alpha",
                    "matched_by": "proc",
                    "pts_mtime": 100.0,
                    "jsonl_mtime": 100.0,
                    "thread_name": "",
                }
                cand_agy = {
                    "cli": "agy",
                    "session_id": "22222222-bbbb-4222-8222-222222222222",
                    "jsonl_path": "/srv/agy.jsonl",
                    "cwd": "/srv/beta",
                    "matched_by": "proc",
                    "pts_mtime": 200.0,
                    "jsonl_mtime": 200.0,
                    "thread_name": "",
                }

                # 1. Unscoped remote disambiguation selects claude over agy
                picked_unscoped, err_unscoped = _remote_probe._disambiguate_unscoped_cands(
                    [cand_claude, cand_agy], req_dict["title"]
                )
                self.assertEqual(err_unscoped, "")
                self.assertIsNotNone(picked_unscoped)
                assert picked_unscoped is not None
                self.assertEqual(picked_unscoped["cli"], "claude")

                # 2. Same-cwd remote ranking selects claude over newer agy
                cand_agy_same = {**cand_agy, "cwd": "/srv/alpha"}
                picked_cwd = _remote_probe._pick_best_for_same_cwd(
                    [cand_claude, cand_agy_same], "/srv/alpha", req_dict["title"], home
                )
                self.assertIsNotNone(picked_cwd)
                assert picked_cwd is not None
                self.assertEqual(picked_cwd["cli"], "claude")

                # 3. Full _resolve_remote_session end-to-end with dual active candidates selects claude
                with (
                    mock.patch.object(_remote_probe, "_probe_remote_tmux_active_pane", return_value=None),
                    mock.patch.object(
                        _remote_probe,
                        "_scan_proc_candidates",
                        return_value=[cand_claude, cand_agy],
                    ),
                ):
                    resolved, err_res = _remote_probe._resolve_remote_session(
                        req_dict,
                        home,
                        empty_proc,
                        {"HOME": str(home), "AVI_DISABLE_TMUX_PROBE": "1"},
                        allow_host_runtime_dir=False,
                    )
                self.assertEqual(err_res, "")
                self.assertIsNotNone(resolved)
                assert resolved is not None
                self.assertEqual(resolved["cli"], "claude")
                self.assertEqual(resolved["session_id"], cand_claude["session_id"])
            finally:
                tracker.close()


if __name__ == "__main__":
    unittest.main()
