"""Offline unit tests for Agent Session cold-start fallback (Layer 0, Layer 1, Layer 2, SSH remote, local diag)."""
from __future__ import annotations

import contextlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
for _p in (str(SRC_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent_voice_input import _remote_probe as rp_mod  # noqa: E402
from agent_voice_input import session_ctx as sctx_mod  # noqa: E402
from agent_voice_input import prompts as prompts_mod  # noqa: E402
from agent_voice_input.asr_base import BaseAsrProvider  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    Config,
    ConfigError,
    RefinerConfig,
    RemoteConfig,
    RemoteHostConfig,
    load_config,
)
from agent_voice_input.daemon import (  # noqa: E402
    build_pipeline_summary,
    run_pipeline_once,
)
from agent_voice_input.diagnose import (  # noqa: E402
    _sanitize_diag_record,
    collect_live_diagnostics,
)
from agent_voice_input.http_transport import HttpResponse  # noqa: E402
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.platform_common import ForegroundWindow  # noqa: E402
from agent_voice_input.refiner import OpenAICompatibleRefiner  # noqa: E402
from agent_voice_input.refiner_core import (  # noqa: E402
    BaseRefiner,
    RefinerResult,
    attach_single_hop_context,
    build_refiner_context_chunks,
    build_refiner_request_blocks,
)
from agent_voice_input.remote_ssh import (  # noqa: E402
    _validate_probe_response_schema,
    build_probe_stdin_payload,
    decode_probe_stdout,
)
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.workspace_ctx import BUILTIN_AGENT_HOTWORDS, SessionMatch  # noqa: E402
from agent_voice_input._remote_probe import extract_prior_sessions_hotwords  # noqa: E402
from agent_voice_input.workspace_agy import discover_antigravity_ide_prior_sessions  # noqa: E402
from tests._win_test_helpers import (  # noqa: E402
    isolated_git_env as _isolated_git_env,
    isolated_git_os_environ as _isolated_git_os_environ,
    win_base_subproc_env as _win_base_subproc_env,
)


def _expected_norm_path(path: str | Path, *, resolve: bool = True) -> str:
    """Independent stdlib path expectation (POSIX unchanged; Windows uppercase drive + forward slashes)."""
    raw = os.path.realpath(str(path)) if resolve else str(path)
    if os.name != "nt":
        return raw
    s = raw.replace("\\", "/")
    if len(s) >= 2 and s[0].isalpha() and s[1] == ":":
        s = s[0].upper() + s[1:]
    if len(s) > 3 and s.endswith("/"):
        s = s.rstrip("/")
    return s


def _posix_host_patch() -> contextlib.AbstractContextManager[object]:
    """Patch is_wsl_or_posix_host=True ONLY on native Windows; POSIX runs the native unpatched path."""
    if os.name != "nt":
        return contextlib.nullcontext()
    return patch.object(sctx_mod._os_compat, "is_wsl_or_posix_host", return_value=True)


def _make_voiced_wav(duration_sec: float = 0.6, freq_hz: float = 440.0) -> bytes:
    sr = 16000
    n = int(sr * duration_sec)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n):
            v = int(12000 * math.sin(2.0 * math.pi * freq_hz * i / sr))
            frames.extend(struct.pack("<h", v))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _write_claude_jsonl(
    home: Path,
    cwd: str,
    sid: str,
    turns: list[tuple[str, str]],
    *,
    mtime: float | None = None,
    branch: str = "",
    sidechain: bool = False,
    filename: str | None = None,
) -> Path:
    enc = rp_mod.encode_claude_project_dir(cwd)[0]
    pdir = home / ".claude" / "projects" / enc
    pdir.mkdir(parents=True, exist_ok=True)
    path = pdir / (filename or f"{sid}.jsonl")
    lines: list[str] = []
    if not turns:
        rec = {
            "type": "summary",
            "sessionId": sid,
            "cwd": cwd,
            "isSidechain": sidechain,
        }
        if branch:
            rec["gitBranch"] = branch
        lines.append(json.dumps(rec, ensure_ascii=False))
    else:
        for role, text in turns:
            rec = {
                "type": role,
                "sessionId": sid,
                "cwd": cwd,
                "isSidechain": sidechain,
                "message": {"role": role, "content": text},
            }
            if branch:
                rec["gitBranch"] = branch
            lines.append(json.dumps(rec, ensure_ascii=False))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _write_codex_jsonl(
    home: Path,
    cwd: str,
    sid: str,
    turns: list[tuple[str, str]],
    *,
    date_path: str = "2026/11/19",
    mtime: float | None = None,
    source: str = "cli",
    branch: str = "",
) -> Path:
    sdir = home / ".codex" / "sessions" / date_path
    sdir.mkdir(parents=True, exist_ok=True)
    path = sdir / f"rollout-{date_path.replace('/', '-')}T10-00-00-{sid}.jsonl"
    meta_payload: dict[str, object] = {"id": sid, "cwd": cwd, "source": source}
    if branch:
        meta_payload["git"] = {"branch": branch}
    lines = [json.dumps({"type": "session_meta", "payload": meta_payload}, ensure_ascii=False)]
    for role, text in turns:
        item_type = "UserMessage" if role == "user" else "AgentMessage"
        lines.append(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": item_type, "content": [{"type": "text", "text": text}]},
                    },
                },
                ensure_ascii=False,
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _write_agy_jsonl(
    home: Path,
    cwd: str,
    cid: str,
    turns: list[tuple[str, str]],
    *,
    ide: bool = False,
    mtime: float | None = None,
    subagent: bool = False,
) -> Path:
    base_dir = (
        home / ".gemini" / "antigravity" / "brain"
        if ide
        else home / ".gemini" / "antigravity-cli" / "brain"
    )
    logs_dir = base_dir / cid / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    path = logs_dir / "transcript_full.jsonl"
    lines: list[str] = []
    if subagent:
        lines.append(
            json.dumps(
                {
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "[Message] timestamp=2026-11-19T10:00:00Z sender=parent-id <subagent_reminder>",
                },
                ensure_ascii=False,
            )
        )
    else:
        lines.append(
            json.dumps(
                {
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "cwd": cwd,
                    "content": f"Active Workspaces:\n- {cwd}\nCommand Working Directory: {cwd}",
                },
                ensure_ascii=False,
            )
        )
    for role, text in turns:
        if role == "user":
            lines.append(
                json.dumps(
                    {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": text},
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
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _make_rich_turns(tag: str, *, pairs: int = 2, pad_chars: int = 900) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    filler = "x" * max(0, pad_chars - 80)
    for i in range(pairs):
        out.append(("user", f"Let us inspect {tag}Controller and {tag}_helper.py step {i}. {filler}"))
        out.append(("assistant", f"Updated {tag}Manager with --{tag.lower()}-flag for step {i}. {filler}"))
    return out


class _CaptureAsr(BaseAsrProvider):
    provider_name = "capture-asr"

    def __init__(self, *, text: str = "hello draft", single_hop: bool = False) -> None:
        self.text = text
        self.single_hop = single_hop
        self.seen_contexts: list[AsrContext] = []

    def transcribe(
        self,
        wav_bytes: bytes,
        *,
        context: AsrContext | None = None,
        is_cancelled=None,
        cancel_token=None,
    ) -> AsrResult:
        ctx = context if isinstance(context, AsrContext) else AsrContext()
        self.seen_contexts.append(ctx)
        return AsrResult(
            text=self.text,
            provider=self.provider_name,
            model="capture-m",
            latency_ms=10,
            is_single_hop_refined=self.single_hop,
            context_chars=sum(len(b) for b in ctx.context_blocks),
            context_chunks=len(ctx.context_blocks),
        )


class _CaptureRefiner(BaseRefiner):
    provider_name = "capture-ref"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.seen_calls: list[tuple[list[str], str, str, str]] = []

    def refine(
        self,
        asr_input: AsrResult | str,
        *,
        session_key: str = "",
        tracker: SessionTracker | None = None,
        fallback_context: str = "",
        is_cancelled=None,
        cancel_token=None,
        mode: str = "agent",
        workspace_cwd: str = "",
        vocabulary_hints: str = "",
        unbound_prior_chunk: str = "",
        tail_vocabulary: str = "",
    ) -> RefinerResult:
        draft = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
        blocks, final_blk = build_refiner_request_blocks(
            self.cfg,
            draft,
            session_key=session_key,
            tracker=tracker,
            fallback_context=fallback_context,
            mode=mode,
            workspace_cwd=workspace_cwd,
            vocabulary_hints=vocabulary_hints,
            unbound_prior_chunk=unbound_prior_chunk,
            tail_vocabulary=tail_vocabulary,
        )
        self.seen_calls.append((blocks, final_blk, session_key, workspace_cwd))
        used_prior = any(b.startswith("<prior_session_reference") for b in blocks)
        return RefinerResult(
            text=draft + "!",
            provider=self.provider_name,
            model="cap-ref",
            latency_ms=12,
            context_chars=sum(len(b) for b in blocks),
            context_chunks=len(blocks),
            used_prior_session=used_prior,
        )


class TestColdStartConfigAndPrompts(unittest.TestCase):
    def test_config_cold_start_fallback_values_and_validation(self) -> None:
        self.assertEqual(Config().refiner.cold_start_fallback, "auto")
        with tempfile.TemporaryDirectory() as td:
            iso_env = {"HOME": td, "USERPROFILE": td}
            for raw, expected in (("auto", "auto"), ("HOTWORDS", "hotwords"), ("Off", "off")):
                p = Path(td) / f"cfg_{expected}.toml"
                p.write_text(f'[refiner]\ncold_start_fallback = "{raw}"\n', encoding="utf-8")
                cfg, _ = load_config(config_path=p, env=iso_env)
                self.assertEqual(cfg.refiner.cold_start_fallback, expected)

            p_bad = Path(td) / "bad.toml"
            p_bad.write_text('[refiner]\ncold_start_fallback = "always"\n', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path=p_bad, env=iso_env)

            p_type = Path(td) / "bad_type.toml"
            p_type.write_text("[refiner]\ncold_start_fallback = 123\n", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path=p_type, env=iso_env)

        with self.assertRaises(ConfigError):
            from agent_voice_input.config import _validate_refiner_config

            _validate_refiner_config(Config(refiner=RefinerConfig(cold_start_fallback=True)))  # type: ignore[arg-type]

    def test_prompts_isolate_prior_session_reference(self) -> None:
        self.assertIn("<prior_session_reference>", prompts_mod.REFINER_SYSTEM_PROMPT)
        self.assertIn("always prioritize the current session and workspace", prompts_mod.REFINER_SYSTEM_PROMPT)
        self.assertIn("<prior_session_reference>", prompts_mod.SINGLE_HOP_SYSTEM_PROMPT)
        self.assertIn("<prior_session_reference>", prompts_mod.REFINER_TASK_REMINDER)
        self.assertNotIn("prioritize the current session", prompts_mod.REFINER_GENERAL_SYSTEM_PROMPT)


class TestColdStartDiscoverySelectionAndGuards(unittest.TestCase):
    def test_exact_cwd_no_age_limit_no_branch_bias_and_subagent_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "alpha"
            parent = home / "repos"
            child = repo / "subpkg"
            sibling = home / "repos" / "alpha-wt"
            for d in (repo, child, sibling):
                d.mkdir(parents=True, exist_ok=True)
            now = time.time()

            # 180-day-old session in EXACT repo (no age limit!)
            _write_claude_jsonl(
                home,
                str(repo),
                "old-exact-180d",
                _make_rich_turns("LegacyAlpha", pairs=2, pad_chars=900),
                mtime=now - 180 * 86400,
                branch="main",
            )
            # Parent dir, child dir, sibling worktree, broad dir: ALL must be rejected!
            _write_claude_jsonl(home, str(parent), "parent-sess", _make_rich_turns("ParentLeak"), mtime=now - 10)
            _write_claude_jsonl(home, str(child), "child-sess", _make_rich_turns("ChildLeak"), mtime=now - 10)
            _write_claude_jsonl(home, str(sibling), "sib-sess", _make_rich_turns("SibLeak"), mtime=now - 10)
            _write_claude_jsonl(home, str(home), "home-sess", _make_rich_turns("HomeLeak"), mtime=now - 10)
            # Subagents in exact repo: ALL must be rejected!
            _write_claude_jsonl(
                home, str(repo), "cl-sub", _make_rich_turns("ClSub"), mtime=now - 5, sidechain=True
            )
            _write_claude_jsonl(
                home, str(repo), "cl-agent-file", _make_rich_turns("ClAgent"), mtime=now - 5, filename="agent-abc.jsonl"
            )
            _write_codex_jsonl(
                home, str(repo), "cx-sub", _make_rich_turns("CxSub"), mtime=now - 5, source="exec"
            )
            _write_agy_jsonl(
                home, str(repo), "agy-sub", _make_rich_turns("AgySub"), mtime=now - 5, subagent=True
            )

            cands = rp_mod.discover_cli_prior_sessions(str(repo), home=home, wsl=False)
            self.assertEqual([c["session_id"] for c in cands], ["old-exact-180d"])

            # Broad directories always return empty
            self.assertEqual(rp_mod.discover_cli_prior_sessions(str(home), home=home, wsl=False), [])
            self.assertEqual(rp_mod.discover_cli_prior_sessions("/tmp", home=home, wsl=False), [])

            # Branch is NOT filtered or weighted: newer session on feature-x beats older session on main
            _write_claude_jsonl(
                home,
                str(repo),
                "newer-other-branch",
                _make_rich_turns("FeatureBranch", pairs=2, pad_chars=900),
                mtime=now - 60,
                branch="feat/unrelated",
            )
            cands2 = rp_mod.discover_cli_prior_sessions(str(repo), home=home, wsl=False)
            best, _ = rp_mod.select_cold_start_prior_candidate(cands2, preferred_cli="claude")
            self.assertIsNotNone(best)
            self.assertEqual(best["session_id"], "newer-other-branch")

    def test_sweet_spot_same_cli_priority_cross_cli_and_fallback_tier(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "beta"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()

            # 1) Newest is thin (< 3000 chars, only 2 msgs); 2nd is rich cross-CLI (agy, NO presence lock!);
            # 3rd is rich same-CLI (codex, slightly older within Top-5)
            _write_codex_jsonl(
                home, str(repo), "cx-thin", [("user", "a" * 600), ("assistant", "b" * 600)],
                date_path="2026/11/20", mtime=now - 10,
            )
            _write_agy_jsonl(
                home, str(repo), "agy-rich-newest", _make_rich_turns("AgyRich", pairs=2, pad_chars=900),
                mtime=now - 20,
            )
            _write_codex_jsonl(
                home, str(repo), "cx-rich-older", _make_rich_turns("CodexRich", pairs=2, pad_chars=900),
                date_path="2026/11/19", mtime=now - 30,
            )
            _write_claude_jsonl(
                home, str(repo), "cl-stub-tiny", [("user", "hi"), ("assistant", "ok")],
                mtime=now - 5,
            )

            cands = rp_mod.discover_cli_prior_sessions(str(repo), home=home, wsl=False)
            # Stub < 1000 chars excluded; agy without presence lock IS included!
            sids = {c["session_id"] for c in cands}
            self.assertEqual(sids, {"cx-thin", "agy-rich-newest", "cx-rich-older"})

            # Preferred CLI is no longer a primary tier: among same 1K richness bucket, newest mtime wins
            best_cx, top5 = rp_mod.select_cold_start_prior_candidate(
                cands, preferred_cli="codex", exclude_session_id="current-new"
            )
            self.assertIsNotNone(best_cx)
            self.assertEqual(best_cx["session_id"], "agy-rich-newest")
            self.assertEqual(len(top5), 3)

            # Preferred CLI = claude -> newest richest candidate (agy) wins
            best_cl, _ = rp_mod.select_cold_start_prior_candidate(
                cands, preferred_cli="claude", exclude_session_id="current-new"
            )
            self.assertIsNotNone(best_cl)
            self.assertEqual(best_cl["session_id"], "agy-rich-newest")

            # Excluding current session_id
            best_excl, _ = rp_mod.select_cold_start_prior_candidate(
                cands, preferred_cli="codex", exclude_session_id="agy-rich-newest"
            )
            self.assertIsNotNone(best_excl)
            self.assertEqual(best_excl["session_id"], "cx-rich-older")

        # Fallback tier: when NO Top-5 hits 3000 chars, pick max chars among >= 1000 chars
        fb_cands = [
            {"cli": "claude", "session_id": "s1", "jsonl_mtime": 300.0, "turns": (("user", "a" * 1200),), "total_chars": 1200},
            {"cli": "codex", "session_id": "s2", "jsonl_mtime": 200.0, "turns": (("user", "b" * 2400),), "total_chars": 2400},
            {"cli": "agy", "session_id": "s3", "jsonl_mtime": 100.0, "turns": (("user", "c" * 1800),), "total_chars": 1800},
        ]
        best_fb, _ = rp_mod.select_cold_start_prior_candidate(fb_cands, preferred_cli="claude")
        self.assertIsNotNone(best_fb)
        self.assertEqual(best_fb["session_id"], "s2")

    def test_agy_ide_prior_isolation_from_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "gamma"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()

            # CLI prior session in ~/.gemini/antigravity-cli/brain
            _write_agy_jsonl(home, str(repo), "cli-only-cid", _make_rich_turns("CliOnly"), ide=False, mtime=now - 10)
            # IDE prior session in ~/.gemini/antigravity/brain (older than 6h — still eligible!)
            _write_agy_jsonl(
                home, str(repo), "ide-old-cid", _make_rich_turns("IdeOnly"), ide=True, mtime=now - 30 * 86400
            )
            # IDE subagent — must be excluded
            _write_agy_jsonl(home, str(repo), "ide-sub-cid", _make_rich_turns("IdeSub"), ide=True, mtime=now - 5, subagent=True)

            cli_cands = rp_mod.discover_cli_prior_sessions(str(repo), home=home, wsl=False)
            ide_cands = discover_antigravity_ide_prior_sessions(str(repo), home=home, wsl=False)

            self.assertEqual([c["session_id"] for c in cli_cands], ["cli-only-cid"])
            self.assertEqual([c["session_id"] for c in ide_cands], ["ide-old-cid"])

    def test_agy20_db_prior_discovery_and_cold_start_sync_ide_db_title(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "agy20-repo"
            other_repo = home / "repos" / "other-repo"
            sub_dir = repo / "subpkg"
            for d in (repo, other_repo, sub_dir):
                d.mkdir(parents=True, exist_ok=True)
            now = time.time()

            ide_root = home / ".gemini" / "antigravity"
            ide_brain = ide_root / "brain"

            def _write_plain_agy20_tp(cid: str, turns: list[tuple[str, str]], mtime: float) -> Path:
                logs_dir = ide_brain / cid / ".system_generated" / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                tp = logs_dir / "transcript_full.jsonl"
                lines = [
                    json.dumps(
                        {
                            "source": "USER_EXPLICIT" if r == "user" else "MODEL",
                            "type": "USER_INPUT" if r == "user" else "PLANNER_RESPONSE",
                            "content": t,
                        },
                        ensure_ascii=False,
                    )
                    for r, t in turns
                ]
                tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.utime(tp, (mtime, mtime))
                return tp

            # AGY 2.0 transcripts have NO SYSTEM/subagents L1 evidence; workspace link lives in DB!
            _write_plain_agy20_tp("agy20-prior-rich", _make_rich_turns("PrismIndexer", pairs=2, pad_chars=900), now - 3600)
            _write_plain_agy20_tp("agy20-other-repo", _make_rich_turns("OtherRepoLeak", pairs=2, pad_chars=900), now - 100)
            _write_plain_agy20_tp("agy20-sub-dir", _make_rich_turns("SubDirLeak", pairs=2, pad_chars=900), now - 90)
            cur_tp = _write_plain_agy20_tp("agy20-cur-cold", [("user", "Start new task")], now - 10)
            # P1 #2: DB-vetoed sessions that STILL contain local SYSTEM cwd=repo in transcript MUST NOT be resurrected!
            _write_agy_jsonl(home, str(repo), "agy20-remote-veto", _make_rich_turns("RemoteVetoLeak", pairs=2, pad_chars=900), ide=True, mtime=now - 15)
            _write_agy_jsonl(home, str(repo), "agy20-parent-veto", _make_rich_turns("ParentVetoLeak", pairs=2, pad_chars=900), ide=True, mtime=now - 14)
            _write_agy_jsonl(home, str(repo), "agy20-refiner-veto", _make_rich_turns("RefinerVetoLeak", pairs=2, pad_chars=900), ide=True, mtime=now - 13)
            _write_agy_jsonl(home, str(repo), "agy20-other-veto", _make_rich_turns("OtherWsVetoLeak", pairs=2, pad_chars=900), ide=True, mtime=now - 12)
            # CLI session in exact repo stays isolated from low-level IDE discovery,
            # but merges bidirectionally at the SessionTracker aggregation layer.
            _write_agy_jsonl(home, str(repo), "cli-exact-cid", _make_rich_turns("CliShared", pairs=2, pad_chars=900), ide=False, mtime=now - 5)

            db_path = ide_root / "conversation_summaries.db"
            db_rows: list[tuple[object, ...]] = [
                ("agy20-prior-rich", "Prior Rich Task", json.dumps(["file://[invalid/path", repo.as_uri()]), "2025-01-01T10:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("agy20-other-repo", "Other Repo Task", json.dumps([other_repo.as_uri()]), "2026-11-23T08:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("agy20-sub-dir", "Sub Dir Task", json.dumps([sub_dir.as_uri()]), "2026-11-23T08:05:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("agy20-cur-cold", "Current Cold Task", json.dumps([repo.as_uri()]), "2026-11-23T09:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("agy20-remote-veto", "Remote SSH Session", json.dumps(["ssh://prod/srv/app"]), "2026-11-23T09:01:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("agy20-parent-veto", "Subagent Row", json.dumps([repo.as_uri()]), "2026-11-23T09:02:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "agy20-cur-cold", 0, ""),
                ("agy20-refiner-veto", "Refiner Row", json.dumps([repo.as_uri()]), "2026-11-23T09:03:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, "avi-refiner"),
                ("agy20-other-veto", "Rebound To Other Repo", json.dumps([other_repo.as_uri()]), "2026-11-23T09:04:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("agy20-bad-uri-only", "Malformed Unrelated Row", json.dumps(["file://[invalid/path"]), "2026-11-23T09:05:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
            ]
            # Insert >210 newer unrelated rows so older repo prior is not truncated by a 200-row cap
            for i in range(215):
                db_rows.append((
                    f"agy20-noise-{i:03d}",
                    f"Noise {i:03d}",
                    json.dumps([other_repo.as_uri()]),
                    f"2026-11-23T11:{i // 60:02d}:{i % 60:02d}Z",
                    "CORTEX_TRAJECTORY_SOURCE_CASCADE",
                    "",
                    0,
                    "",
                ))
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
                conn.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    db_rows,
                )
                conn.commit()

            cands = discover_antigravity_ide_prior_sessions(
                str(repo), home=home, wsl=False, exclude_session_id="agy20-cur-cold"
            )
            self.assertEqual([c["session_id"] for c in cands], ["agy20-prior-rich"])

            # Verify sync_ide_session with matched_by="ide_db_title" aggregates same-cwd IDE + CLI priors
            # while still blocking cross-repo, sub-dir, and DB-vetoed rows!
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            cfg = Config(refiner=RefinerConfig(provider="auto", cold_start_fallback="auto"))
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                snap = tracker.sync_ide_session(
                    SessionMatch(
                        cli="agy",
                        session_id="agy20-cur-cold",
                        jsonl_path=str(cur_tp),
                        cwd=str(repo),
                        matched_by="ide_db_title",
                    ),
                    include_git_info=False,
                )
                self.assertTrue(snap.prior_hotwords_used)
                self.assertIn("PrismIndexerController", snap.hotwords)
                self.assertIn("CliSharedController", snap.hotwords)
                for forbidden in (
                    "OtherRepoLeakController",
                    "SubDirLeakController",
                    "RemoteVetoLeakController",
                    "ParentVetoLeakController",
                    "RefinerVetoLeakController",
                    "OtherWsVetoLeakController",
                ):
                    self.assertNotIn(forbidden, snap.hotwords)
                blocks, _ = build_refiner_context_chunks(cfg, session_key=snap.session_key, tracker=tracker)
                self.assertTrue(blocks and blocks[0].startswith("<prior_session_reference"))
                # Both priors share the same 1K richness bucket; newer cli-exact-cid wins Layer 2.
                self.assertIn("CliSharedController", blocks[0])
            finally:
                tracker.close()

    def test_codex_reverse_date_bounded_scan_and_wsl_mnt_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "delta"
            repo.mkdir(parents=True, exist_ok=True)
            # Create files across multiple months; newer date dir is scanned first
            _write_codex_jsonl(home, str(repo), "old-month", _make_rich_turns("OldMonth"), date_path="2025/01/05", mtime=100.0)
            _write_codex_jsonl(home, str(repo), "new-month", _make_rich_turns("NewMonth"), date_path="2026/11/19", mtime=200.0)

            files = rp_mod._iter_codex_rollout_files_desc(home, max_files=1, wsl=False)
            self.assertEqual(len(files), 1)
            self.assertIn("new-month", files[0])

            # WSL /mnt/ slow mount path rejected with zero I/O
            self.assertEqual(rp_mod.discover_cli_prior_sessions("/mnt/c/Users/x/repo", home=home, wsl=True), [])


class TestColdStartLayer0Layer1Layer2AndEviction(unittest.TestCase):
    def test_layer0_terminal_no_snap_uses_win_cwd_and_respects_remote_veto_and_broad_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "l0proj"
            repo.mkdir(parents=True, exist_ok=True)
            (repo / "alpha_service.py").write_text("print('hi')\n", encoding="utf-8")
            _write_claude_jsonl(
                home, str(repo), "prior-l0", _make_rich_turns("QuantumRouter", pairs=2, pad_chars=900)
            )

            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env)
            cfg = Config(refiner=RefinerConfig(provider="auto", cold_start_fallback="auto"))
            asr = _CaptureAsr(text="check alpha service")
            ref = _CaptureRefiner(cfg)
            wav = _make_voiced_wav()

            # 1) Terminal with sync_session returning None (e.g. brand-new Codex / OpenCode / empty shell)
            #    but valid win.cwd -> Layer 0 sets workspace_cwd (shallow_files + Layer 1 prior hotwords)
            with patch.object(tracker, "resolve_session", return_value=None):
                res = run_pipeline_once(
                    wav,
                    cfg=cfg,
                    tracker=tracker,
                    asr_provider=asr,
                    refiner=ref,
                    origin_window=ForegroundWindow(1, "Ghostty", "opencode", cwd=str(repo), bundle_id="com.mitchellh.ghostty"),
                    env=env,
                    dry_run=True,
                )
            self.assertTrue(res.ok)
            self.assertEqual(res.ctx_fallback, "prior_hotwords")
            self.assertIn("QuantumRouterController", asr.seen_contexts[0].hotwords)
            self.assertIn("alpha_service", asr.seen_contexts[0].hotwords)
            # Layer 0 has no active Agent session -> Stage 2 gets workspace files, NOT <prior_session_reference>
            blocks, final_blk, _, ws_cwd = ref.seen_calls[0]
            self.assertEqual(ws_cwd, _expected_norm_path(repo))
            self.assertEqual(blocks, [])
            self.assertIn("alpha_service.py", final_blk)

            # 2) Broad dir win.cwd (~) MUST NOT trigger Layer 0
            asr2 = _CaptureAsr()
            ref2 = _CaptureRefiner(cfg)
            with patch.object(tracker, "resolve_session", return_value=None):
                res_broad = run_pipeline_once(
                    wav,
                    cfg=cfg,
                    tracker=tracker,
                    asr_provider=asr2,
                    refiner=ref2,
                    origin_window=ForegroundWindow(2, "Ghostty", "zsh", cwd=str(home), bundle_id="com.mitchellh.ghostty"),
                    env=env,
                    dry_run=True,
                )
            self.assertEqual(res_broad.ctx_fallback, "")
            self.assertEqual(ref2.seen_calls[0][3], "")

            # 3) Remote-vetoed SSH terminal (unwhitelisted host) MUST NOT leak local win.cwd!
            asr3 = _CaptureAsr()
            ref3 = _CaptureRefiner(cfg)
            res_ssh = run_pipeline_once(
                wav,
                cfg=cfg,
                tracker=tracker,
                asr_provider=asr3,
                refiner=ref3,
                origin_window=ForegroundWindow(
                    3, "Ghostty", "user@unlisted-box: ~/app [@unlisted-box]",
                    cwd=str(repo), bundle_id="com.mitchellh.ghostty",
                ),
                env=env,
                dry_run=True,
            )
            self.assertEqual(res_ssh.ctx_fallback, "")
            self.assertNotIn("QuantumRouterController", asr3.seen_contexts[0].hotwords)
            self.assertEqual(ref3.seen_calls[0][3], "")
            tracker.close()

    def test_ordinary_ide_gets_layer1_hotwords_only_never_layer2_prose(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "ideproj"
            repo.mkdir(parents=True, exist_ok=True)
            (repo / "editor_core.py").write_text("x = 1\n", encoding="utf-8")
            _write_claude_jsonl(
                home, str(repo), "cli-prior-ide", _make_rich_turns("VoxelEngine", pairs=2, pad_chars=900)
            )
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env)
            cfg = Config(refiner=RefinerConfig(provider="auto", cold_start_fallback="auto"))
            asr = _CaptureAsr()
            ref = _CaptureRefiner(cfg)
            win = ForegroundWindow(
                10, "Cursor", "editor_core.py — ideproj — Cursor", bundle_id="com.todesktop.230313mzl4w4u92"
            )
            res = run_pipeline_once(
                _make_voiced_wav(),
                cfg=cfg,
                tracker=tracker,
                asr_provider=asr,
                refiner=ref,
                origin_window=win,
                env=env,
                dry_run=True,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.ctx_fallback, "prior_hotwords")
            hw = asr.seen_contexts[0].hotwords
            self.assertIn("VoxelEngineController", hw)
            # Hotword priority: workspace stems/git BEFORE prior hotwords BEFORE BUILTIN_AGENT_HOTWORDS
            self.assertLess(hw.index("editor_core"), hw.index("VoxelEngineController"))
            self.assertLess(hw.index("VoxelEngineController"), hw.index(BUILTIN_AGENT_HOTWORDS[0]))
            # Ordinary IDE MUST NOT receive <prior_session_reference> prose
            self.assertEqual(ref.seen_calls[0][0], [])
            tracker.close()

    def test_layer2_freeze_immutability_prefix_stability_and_natural_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "freezeproj"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()

            # Rich prior session (> 25K chars so tail slice is exercised!)
            prior_turns = _make_rich_turns("PriorFrozen", pairs=20, pad_chars=1200)
            prior_path = _write_claude_jsonl(
                home, str(repo), "prior-rich-1", prior_turns, mtime=now - 120
            )
            # Brand-new empty current session (0 turns)
            cur_path = _write_claude_jsonl(home, str(repo), "new-cold-1", [], mtime=now - 10)

            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            # Use context_max_chars=40000 to verify natural eviction cleanly without huge files
            cfg = Config(refiner=RefinerConfig(provider="auto", context_max_chars=40000, cold_start_fallback="auto"))
            tracker = SessionTracker(
                home_dir=home,
                proc_root=None,
                env=env,
                context_max_chars=cfg.refiner.context_max_chars,
                cold_start_fallback="auto",
            )
            match_cur = SessionMatch(
                cli="claude", session_id="new-cold-1", jsonl_path=str(cur_path), cwd=str(repo), matched_by="registry"
            )

            # Step 1: 0 turns in new session -> freezes prior chunk (<= 25K) and never pollutes clean_turns
            snap0 = tracker.sync_session(match_cur, include_git_info=False)
            self.assertIsNotNone(snap0)
            self.assertEqual(snap0.clean_turns, ())
            self.assertTrue(snap0.prior_hotwords_used)
            self.assertIn("PriorFrozenController", snap0.hotwords)

            blocks0, _ = build_refiner_context_chunks(cfg, session_key=snap0.session_key, tracker=tracker)
            self.assertEqual(len(blocks0), 1)
            self.assertTrue(blocks0[0].startswith('<prior_session_reference read_only="true" scope="same_workspace_previous_session">'))
            self.assertIn("PriorFrozenController", blocks0[0])
            st_obj = tracker.get_state(snap0.session_key)
            self.assertIsNotNone(st_obj)
            self.assertLessEqual(len(st_obj.cold_start_prior_chunk), rp_mod.COLD_START_PRIOR_MAX_CHARS)
            self.assertEqual(st_obj.clean_turns, [])
            frozen_block0_bytes = blocks0[0]

            # Step 2: Mutate the ORIGINAL prior JSONL file on disk (simulate concurrent session in sibling tab)
            with open(prior_path, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "type": "user",
                            "sessionId": "prior-rich-1",
                            "cwd": str(repo),
                            "isSidechain": False,
                            "message": {"role": "user", "content": "MUTATED_AFTER_FREEZE_SHOULD_NEVER_APPEAR"},
                        }
                    )
                    + "\n"
                )

            # Append 4 turns (~5,000 chars) to NEW session -> NO early retirement at 2 rounds / 4K chars!
            new_turns_4 = [
                ("user", "NewTaskAlpha " + ("a" * 1200)),
                ("assistant", "NewReplyAlpha " + ("b" * 1200)),
                ("user", "NewTaskBeta " + ("c" * 1200)),
                ("assistant", "NewReplyBeta " + ("d" * 1200)),
            ]
            with open(cur_path, "a", encoding="utf-8") as f:
                for r, t in new_turns_4:
                    f.write(
                        json.dumps(
                            {
                                "type": r,
                                "sessionId": "new-cold-1",
                                "cwd": str(repo),
                                "isSidechain": False,
                                "message": {"role": r, "content": t},
                            }
                        )
                        + "\n"
                    )

            snap1 = tracker.sync_session(match_cur, include_git_info=False)
            self.assertIsNotNone(snap1)
            self.assertEqual(len(snap1.clean_turns), 4)
            # Same-cwd cross-session prior hotwords stay active past 4 turns, strictly ranked after current turn_hw
            self.assertTrue(snap1.prior_hotwords_used)
            self.assertIn("PriorFrozenController", snap1.hotwords)
            self.assertIn("NewTaskAlpha", snap1.hotwords)
            self.assertLess(snap1.hotwords.index("NewTaskAlpha"), snap1.hotwords.index("PriorFrozenController"))

            blocks1, _ = build_refiner_context_chunks(cfg, session_key=snap1.session_key, tracker=tracker)
            self.assertGreaterEqual(len(blocks1), 2)
            # Block 0 MUST be 100% byte-identical (zero prefix cache churn, immune to prior file mutation!)
            self.assertEqual(blocks1[0], frozen_block0_bytes)
            self.assertNotIn("MUTATED_AFTER_FREEZE_SHOULD_NEVER_APPEAR", blocks1[0])
            self.assertTrue(blocks1[1].startswith('<session_reference_log read_only="true">'))
            self.assertIn("NewTaskAlpha", blocks1[1])

            # Single-Hop shares exact same frozen block 0!
            sh_ctx = attach_single_hop_context(
                cfg, AsrContext(), tracker=tracker, session_key=snap1.session_key, mode="agent"
            )
            self.assertEqual(sh_ctx.context_blocks[0], frozen_block0_bytes)
            self.assertEqual(sh_ctx.context_blocks[1], blocks1[1])

            # Step 3: Grow new session past total window (40,000 chars) -> NATURAL EVICTION!
            with open(cur_path, "a", encoding="utf-8") as f:
                for i in range(6):
                    f.write(
                        json.dumps(
                            {
                                "type": "user" if i % 2 == 0 else "assistant",
                                "sessionId": "new-cold-1",
                                "cwd": str(repo),
                                "isSidechain": False,
                                "message": {"role": "user" if i % 2 == 0 else "assistant", "content": f"GrowTurn{i} " + ("z" * 4000)},
                            }
                        )
                        + "\n"
                    )
            snap2 = tracker.sync_session(match_cur, include_git_info=False)
            self.assertIsNotNone(snap2)
            blocks2, _ = build_refiner_context_chunks(cfg, session_key=snap2.session_key, tracker=tracker)
            self.assertTrue(blocks2)
            self.assertFalse(any(b.startswith("<prior_session_reference") for b in blocks2))
            self.assertTrue(tracker.get_state(snap2.session_key).cold_start_prior_retired)

            # Step 4: Even after rich compaction shrinks clean_turns to 1 summary, prior is NEVER re-attached!
            with open(cur_path, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {
                            "type": "system",
                            "subtype": "compact_boundary",
                            "sessionId": "new-cold-1",
                            "cwd": str(repo),
                            "isSidechain": False,
                        }
                    )
                    + "\n"
                )
                f.write(
                    json.dumps(
                        {
                            "type": "user",
                            "isCompactSummary": True,
                            "sessionId": "new-cold-1",
                            "cwd": str(repo),
                            "isSidechain": False,
                            "message": {"role": "user", "content": "Compact summary of new session. " + ("S" * 6000)},
                        }
                    )
                    + "\n"
                )
            snap3 = tracker.sync_session(match_cur, include_git_info=False)
            self.assertEqual(len(snap3.clean_turns), 1)
            blocks3, _ = build_refiner_context_chunks(cfg, session_key=snap3.session_key, tracker=tracker)
            self.assertFalse(any(b.startswith("<prior_session_reference") for b in blocks3))
            tracker.close()

    def test_modes_auto_hotwords_off_and_prompt_cache_key_binds_current_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "modeproj"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            _write_claude_jsonl(home, str(repo), "prior-mode-src", _make_rich_turns("NebulaCache"), mtime=now - 100)
            cur_path = _write_claude_jsonl(home, str(repo), "cur-mode-dst", [], mtime=now - 5)
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            match_cur = SessionMatch(
                cli="claude", session_id="cur-mode-dst", jsonl_path=str(cur_path), cwd=str(repo), matched_by="registry"
            )
            wav = _make_voiced_wav()

            for fb_mode, expect_hw, expect_prior_blk, expect_enum in (
                ("auto", True, True, "prior_session"),
                ("hotwords", True, False, "prior_hotwords"),
                ("off", False, False, ""),
            ):
                cfg = Config(refiner=RefinerConfig(provider="auto", cold_start_fallback=fb_mode))
                tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback=fb_mode)
                asr = _CaptureAsr()
                ref = _CaptureRefiner(cfg)
                with patch.object(tracker, "resolve_session", return_value=match_cur):
                    res = run_pipeline_once(
                        wav,
                        cfg=cfg,
                        tracker=tracker,
                        asr_provider=asr,
                        refiner=ref,
                        origin_window=ForegroundWindow(1, "Ghostty", "claude", cwd=str(repo), bundle_id="com.mitchellh.ghostty"),
                        env=env,
                        dry_run=True,
                    )
                self.assertEqual(res.ctx_fallback, expect_enum, fb_mode)
                self.assertEqual("NebulaCacheController" in asr.seen_contexts[0].hotwords, expect_hw, fb_mode)
                has_prior_blk = any(b.startswith("<prior_session_reference") for b in ref.seen_calls[0][0])
                self.assertEqual(has_prior_blk, expect_prior_blk, fb_mode)
                # session_key passed to refiner is ALWAYS current session, never borrowed prior ID!
                self.assertEqual(ref.seen_calls[0][2], "claude:cur-mode-dst")
                self.assertNotIn("prior-mode-src", ref.seen_calls[0][2])
                tracker.close()

    def test_warm_session_on_first_sync_skips_prior_scan_and_cache_reuses_within_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "warmproj"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            _write_claude_jsonl(home, str(repo), "prior-w", _make_rich_turns("WarmPrior"), mtime=now - 100)
            warm_path = _write_claude_jsonl(home, str(repo), "already-warm", _make_rich_turns("CurrentWarm"), mtime=now - 5)
            cold_path = _write_claude_jsonl(home, str(repo), "cold-cache-1", [], mtime=now - 2)
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, prior_cache_ttl_sec=60.0)

            # Warm session (>= 4 turns) retires Layer 2 <prior_session_reference> on first sync,
            # while still discovering same-cwd Layer 1 prior hotwords once (shared via 60s cache!).
            with patch(
                "agent_voice_input.session_ctx.discover_cli_prior_sessions",
                wraps=rp_mod.discover_cli_prior_sessions,
            ) as m_disc_warm:
                snap_w = tracker.sync_session(
                    SessionMatch(cli="claude", session_id="already-warm", jsonl_path=str(warm_path), cwd=str(repo)),
                    include_git_info=False,
                )
                self.assertEqual(m_disc_warm.call_count, 1)
                self.assertTrue(snap_w.prior_hotwords_used)
                self.assertIn("WarmPriorController", snap_w.hotwords)
                self.assertIn("CurrentWarmController", snap_w.hotwords)
                self.assertLess(
                    snap_w.hotwords.index("CurrentWarmController"),
                    snap_w.hotwords.index("WarmPriorController"),
                )
                # Cold session + workspace hotwords reuse the 60s cache (still only 1 scan total!)
                tracker.sync_session(
                    SessionMatch(cli="claude", session_id="cold-cache-1", jsonl_path=str(cold_path), cwd=str(repo)),
                    include_git_info=False,
                )
                hw = tracker.get_workspace_prior_hotwords(str(repo))
                self.assertIn("WarmPriorController", hw)
                self.assertEqual(m_disc_warm.call_count, 1)
            st_w = tracker.get_state(snap_w.session_key)
            self.assertTrue(st_w.cold_start_prior_retired)
            self.assertEqual(st_w.cold_start_prior_chunk, "")

            # cold_start_fallback="off" still performs 0 calls to discover_cli_prior_sessions
            tracker_off = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="off")
            with patch("agent_voice_input.session_ctx.discover_cli_prior_sessions") as m_disc_off:
                snap_off = tracker_off.sync_session(
                    SessionMatch(cli="claude", session_id="already-warm", jsonl_path=str(warm_path), cwd=str(repo)),
                    include_git_info=False,
                )
                m_disc_off.assert_not_called()
            self.assertFalse(snap_off.prior_hotwords_used)
            self.assertNotIn("WarmPriorController", snap_off.hotwords)
            tracker_off.close()
            tracker.close()

    def test_single_hop_sets_prior_session_ctx_fallback_and_openai_compat_refiner_wires_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "shproj"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            _write_claude_jsonl(home, str(repo), "prior-sh", _make_rich_turns("OmniPrior"), mtime=now - 60)
            cur_path = _write_claude_jsonl(home, str(repo), "cur-sh", [], mtime=now - 5)
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": "", "DEEPSEEK_API_KEY": "sk-test-1234"}
            match_cur = SessionMatch(cli="claude", session_id="cur-sh", jsonl_path=str(cur_path), cwd=str(repo))

            # 1) Single-hop ASR path
            cfg_sh = Config(refiner=RefinerConfig(provider="off", cold_start_fallback="auto"))
            tracker_sh = SessionTracker(home_dir=home, proc_root=None, env=env)
            asr_sh = _CaptureAsr(text="omni clean", single_hop=True)
            with patch.object(tracker_sh, "resolve_session", return_value=match_cur):
                res_sh = run_pipeline_once(
                    _make_voiced_wav(),
                    cfg=cfg_sh,
                    tracker=tracker_sh,
                    asr_provider=asr_sh,
                    origin_window=ForegroundWindow(1, "Ghostty", "claude", cwd=str(repo), bundle_id="com.mitchellh.ghostty"),
                    env=env,
                    dry_run=True,
                )
            self.assertTrue(res_sh.ok)
            self.assertEqual(res_sh.ctx_fallback, "prior_session")
            self.assertTrue(asr_sh.seen_contexts[0].context_blocks[0].startswith("<prior_session_reference"))
            tracker_sh.close()

            # 2) OpenAICompatibleRefiner sets used_prior_session=True on RefinerResult
            cfg_oai = Config(refiner=RefinerConfig(provider="deepseek", model="deepseek-flash", cold_start_fallback="auto"))
            tracker_oai = SessionTracker(home_dir=home, proc_root=None, env=env)
            snap = tracker_oai.sync_session(match_cur, include_git_info=False)
            seen_payloads: list[dict] = []

            def _fake_transport(req):
                seen_payloads.append(json.loads(req.body.decode("utf-8")))
                return HttpResponse(
                    status=200,
                    headers={},
                    body=json.dumps({"choices": [{"message": {"content": "clean output"}}]}).encode("utf-8"),
                )

            ref_oai = OpenAICompatibleRefiner(cfg_oai, env=env, transport=_fake_transport)
            r_res = ref_oai.refine("raw draft", session_key=snap.session_key, tracker=tracker_oai)
            self.assertTrue(r_res.used_prior_session)
            self.assertIn("<prior_session_reference", seen_payloads[0]["messages"][1]["content"])

            # 3) Antigravity IDE cold-start session aggregates same-cwd IDE brain + CLI priors
            #    (use a fresh tracker so the unified 60s cache primed by step 2 before ide-prior-1 existed doesn't hide it)
            _write_agy_jsonl(home, str(repo), "ide-prior-1", _make_rich_turns("IdeBrainOnly"), ide=True, mtime=now - 500)
            cur_ide_tp = _write_agy_jsonl(home, str(repo), "ide-new-cold", [], ide=True, mtime=now - 2)
            ide_match = SessionMatch(
                cli="agy", session_id="ide-new-cold", jsonl_path=str(cur_ide_tp), cwd=str(repo), matched_by="ide_brain"
            )
            tracker_ide = SessionTracker(home_dir=home, proc_root=None, env=env)
            try:
                snap_ide = tracker_ide.sync_ide_session(ide_match, include_git_info=False)
                self.assertTrue(snap_ide.prior_hotwords_used)
                self.assertIn("IdeBrainOnlyController", snap_ide.hotwords)
                self.assertIn("OmniPriorController", snap_ide.hotwords)
                ide_blocks, _ = build_refiner_context_chunks(cfg_oai, session_key=snap_ide.session_key, tracker=tracker_ide)
                self.assertEqual(len(ide_blocks), 1)
                self.assertIn("OmniPriorController", ide_blocks[0])
            finally:
                tracker_ide.close()
            tracker_oai.close()

            # 4) Pipeline summary records ctx_fallback enum cleanly
            summary_sh = build_pipeline_summary(1, res_sh)
            self.assertEqual(summary_sh["ctx_fallback"], "prior_session")


class TestColdStartSshRemoteAndDiagnose(unittest.TestCase):
    def test_remote_probe_subprocess_single_rtt_prior_turns_and_tracker_integration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "rhome"
            repo = home / "repos" / "rproj"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()

            # Rich historical session on remote host (90 days old, different CLI)
            _write_codex_jsonl(
                home, str(repo), "rem-prior-cx", _make_rich_turns("RemoteKernel", pairs=2, pad_chars=900),
                date_path="2026/08/10", mtime=now - 90 * 86400,
            )
            # Current empty remote Claude session targeted by title token
            cur_sid = "11111111-2222-3333-4444-555555555555"
            _write_claude_jsonl(home, str(repo), cur_sid, [], mtime=now - 5)

            # End-to-end standalone subprocess execution of _remote_probe.py (exact SSH stdin/stdout wire format!)
            req = {
                "v": 1,
                "token": cur_sid,
                "cli": "claude",
                "explicit_cli": True,
                "title": f"claude [{cur_sid}]",
                "cwd_hint": str(repo),
                "etag": "",
                "max_chars": 200000,
                "include_git": False,
                "include_repo_files": False,
                "cold_start_fallback": "auto",
            }
            probe_stdin = build_probe_stdin_payload(req)
            sub_env = {
                **_win_base_subproc_env(),
                "HOME": str(home),
                "USERPROFILE": str(home),
                "AVI_REMOTE_PROC_ROOT": str(Path(td) / "no_proc"),
            }
            proc = subprocess.run(
                [sys.executable, "-"],
                input=probe_stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=sub_env,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
            decoded = decode_probe_stdout(proc.stdout)
            self.assertTrue(decoded["ok"])
            self.assertEqual(decoded["turns"], [])
            self.assertGreaterEqual(len(decoded["prior_turns"]), 4)
            self.assertTrue(any("RemoteKernelController" in t for _, t in decoded["prior_turns"]))

            # When cold_start_fallback="off", remote probe returns NO prior_turns
            req_off = {**req, "cold_start_fallback": "off"}
            resp_off = rp_mod.run_probe(req_off, env={"HOME": str(home)}, home_dir=home, proc_root=Path(td) / "no_proc")
            self.assertTrue(resp_off["ok"])
            self.assertNotIn("prior_turns", resp_off)

            # Schema validation rejects oversized (>40K+5K) / malformed prior_turns
            with self.assertRaises(ValueError):
                _validate_probe_response_schema(
                    {"ok": True, "cli": "claude", "session_id": cur_sid, "turns": [], "prior_turns": [["user", "x" * 46000]]}
                )
            with self.assertRaises(ValueError):
                _validate_probe_response_schema(
                    {"ok": True, "cli": "claude", "session_id": cur_sid, "turns": [], "prior_turns": [["badrole", "hi"]]}
                )

            # Local SessionTracker consumes remote prior_turns, freezes block 0, and sends cold_start_fallback="off" next time
            hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
            tracker = SessionTracker(
                home_dir=home,
                proc_root=None,
                env={"HOME": str(home)},
                remote_cfg=RemoteConfig(hosts=(hcfg,)),
                cold_start_fallback="auto",
            )
            st = tracker._apply_remote_probe_response(hcfg, decoded, req_max_chars=200000)
            self.assertIsNotNone(st)
            self.assertTrue(st.cold_start_prior_checked)
            self.assertIn("RemoteKernelController", st.cold_start_prior_chunk)
            self.assertIn("RemoteKernelController", st.cold_start_prior_hotwords)

            # Next probe request for same session keeps cold_start_fallback="auto" and passes prior_checked_session_id
            next_req, _ = tracker._build_remote_req_and_key(
                hcfg, effective_title=f"claude [#{cur_sid[:8]}]", cwd_hint=str(repo), include_git_info=False
            )
            self.assertEqual(next_req["cold_start_fallback"], "auto")
            self.assertEqual(next_req["prior_checked_session_id"], cur_sid)

            # Remote probe skips prior discovery for the already-checked session_id (0ms overhead)...
            resp_same_checked = rp_mod.run_probe(
                {**req, "prior_checked_session_id": cur_sid},
                env={"HOME": str(home)},
                home_dir=home,
                proc_root=Path(td) / "no_proc",
            )
            self.assertTrue(resp_same_checked["ok"])
            self.assertNotIn("prior_turns", resp_same_checked)
            self.assertNotIn("prior_hotwords", resp_same_checked)

            # ...but when a NEW session B opens in the same directory, prior_checked_session_id (A) does NOT skip B!
            new_sid_b = "66666666-7777-8888-9999-aaaaaaaaaaaa"
            _write_claude_jsonl(home, str(repo), new_sid_b, [], mtime=now - 1)
            resp_new_b = rp_mod.run_probe(
                {
                    **req,
                    "token": new_sid_b,
                    "title": f"claude [{new_sid_b}]",
                    "prior_checked_session_id": cur_sid,
                },
                env={"HOME": str(home)},
                home_dir=home,
                proc_root=Path(td) / "no_proc",
            )
            self.assertTrue(resp_new_b["ok"])
            self.assertEqual(resp_new_b["session_id"], new_sid_b)
            self.assertIn("prior_turns", resp_new_b)
            self.assertIn("RemoteKernelController", resp_new_b.get("prior_hotwords", []))

            # Remote eviction naturally retires frozen prior chunk
            evict_resp = {
                **decoded,
                "etag": "new-etag",
                "turns": [("user", "turn 1"), ("assistant", "reply 1")],
                "evicted_chunks": 1,
                "prior_turns": [],
            }
            tracker._apply_remote_probe_response(hcfg, evict_resp, req_max_chars=200000)
            prior_after, _, _ = tracker.get_refiner_context_with_prior(st.session_key, max_chars=200000)
            self.assertEqual(prior_after, "")
            self.assertTrue(st.cold_start_prior_retired)
            tracker.close()

    def test_diagnose_exposes_ctx_fallback_enum_and_blocks_prose_or_path_leakage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt_dir = Path(td) / "rt"
            rt_dir.mkdir(parents=True, exist_ok=True)
            cfg = Config(refiner=RefinerConfig(provider="off"))
            env = {"HOME": td, "USERPROFILE": td}

            # Verify build_pipeline_summary + _sanitize_diag_record allowlist
            clean_ok = _sanitize_diag_record(
                {"ok": True, "ctx_fallback": "prior_session", "secret_prior_text": "SENSITIVE_PROSE"},
                lambda s: s,
            )
            self.assertEqual(clean_ok["ctx_fallback"], "prior_session")
            self.assertNotIn("secret_prior_text", clean_ok)

            # Non-enum / path / prose stuffed into ctx_fallback MUST be sanitized to ""
            clean_bad = _sanitize_diag_record(
                {"ok": True, "ctx_fallback": "/home/secret/repo/private.jsonl"},
                lambda s: s,
            )
            self.assertEqual(clean_bad["ctx_fallback"], "")

            # End-to-end diag.jsonl -> collect_live_diagnostics
            tel_path = rt_dir / "diag.jsonl"
            rec_line = json.dumps(
                {
                    "ts": time.time(),
                    "seq_id": 1,
                    "ok": True,
                    "mode": "agent",
                    "session_key": "claude:abc12345",
                    "ctx_fallback": "prior_hotwords",
                    "prior_prose": "NEVER_LEAK_THIS_TEXT",
                }
            )
            tel_path.write_text(rec_line + "\n", encoding="utf-8")
            diag = collect_live_diagnostics(cfg, env, runtime_dir=rt_dir, last=5)
            self.assertEqual(diag["recent_results"][0]["ctx_fallback"], "prior_hotwords")
            self.assertNotIn("NEVER_LEAK_THIS_TEXT", json.dumps(diag))

    def test_extract_prior_sessions_hotwords_frequency_ranking(self) -> None:
        s1 = [("user", "Check AlphaBus and UniqueOne in main.py")]
        s2 = [("assistant", "AlphaBus handles BetaQueue and AlphaBus retries")]
        s3 = [("user", "AlphaBus plus GammaWorker")]
        hw = extract_prior_sessions_hotwords([s1, s2, s3], max_words=5)
        self.assertEqual(hw[0], "AlphaBus")
        self.assertIn("BetaQueue", hw)
        self.assertEqual(extract_prior_sessions_hotwords([], max_words=5), [])
        self.assertEqual(rp_mod.slice_prior_turns_tail([("user", "a" * 500)], max_chars=100), [("user", "a" * 90)])


class TestColdStartAstraReviewFixes(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, val in (
            ("agent_voice_input.session_ctx._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_registry._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_discovery.ps_proc_info_with_start", None),
        ):
            p = patch(target, return_value=val)
            p.start()
            self.addCleanup(p.stop)
    def test_p1_explicit_exact_cwd_evidence_for_agy_ide_and_claude_dir_collision(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            proj = home / "repos" / "proj"
            child = proj / "child"
            proj.mkdir(parents=True, exist_ok=True)
            child.mkdir(parents=True, exist_ok=True)

            # 1) Antigravity IDE brain with ONLY L2/L3 paths inside /proj/child (no workspaceUris / sys_cwds)
            #    MUST NOT be borrowed as prior for /proj!
            logs_dir = home / ".gemini" / "antigravity" / "brain" / "ide-l3-only" / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            tp = logs_dir / "transcript_full.jsonl"
            child_file = str(child / "worker.py")
            l3_lines = [
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"Check {child_file} " + ("u" * 1200)}),
                json.dumps(
                    {
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "content": "Done editing " + ("a" * 1200),
                        "tool_calls": [
                            {"args": {"path": child_file}},
                            {"args": {"targetfile": str(child / "helper.py")}},
                        ],
                    }
                ),
            ]
            tp.write_text("\n".join(l3_lines) + "\n", encoding="utf-8")
            self.assertEqual(discover_antigravity_ide_prior_sessions(str(proj), home=home, wsl=False), [])

            # 2) Claude Code encoded dir collision (/a-b vs /a/b both encode to -a-b):
            #    JSONL missing explicit cwd MUST NOT be borrowed when exact_only=True!
            dir_dash = home / "a-b"
            dir_slash = home / "a" / "b"
            dir_dash.mkdir(parents=True, exist_ok=True)
            dir_slash.mkdir(parents=True, exist_ok=True)
            enc = rp_mod.encode_claude_project_dir(str(dir_dash))[0]
            self.assertEqual(enc, rp_mod.encode_claude_project_dir(str(dir_slash))[0])
            pdir = home / ".claude" / "projects" / enc
            pdir.mkdir(parents=True, exist_ok=True)
            no_cwd_file = pdir / "nocwd-session.jsonl"
            no_cwd_lines = [
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": "nocwd-session",
                        "isSidechain": False,
                        "message": {"role": "user", "content": "CollisionSecretToken " + ("x" * 1500)},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "sessionId": "nocwd-session",
                        "isSidechain": False,
                        "message": {"role": "assistant", "content": "Reply " + ("y" * 1500)},
                    }
                ),
            ]
            no_cwd_file.write_text("\n".join(no_cwd_lines) + "\n", encoding="utf-8")
            self.assertEqual(rp_mod.discover_cli_prior_sessions(str(dir_slash), home=home, wsl=False), [])

    def test_p1_unknown_title_hint_checks_window_descendant_ssh_before_returning_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "localproj"
            repo.mkdir(parents=True, exist_ok=True)
            (repo / "local_secret.py").write_text("x = 1\n", encoding="utf-8")
            _write_claude_jsonl(home, str(repo), "local-prior", _make_rich_turns("LocalSecretToken"))

            # Build fake /proc with window PID 5000 -> descendant interactive `ssh unlisted-host` PID 5001
            proc_root = Path(td) / "proc"
            p5000 = proc_root / "5000"
            p5001 = proc_root / "5001"
            p5000.mkdir(parents=True, exist_ok=True)
            p5001.mkdir(parents=True, exist_ok=True)
            (p5000 / "comm").write_text("ghostty\n", encoding="utf-8")
            (p5000 / "cmdline").write_bytes(b"ghostty\x00")
            (p5000 / "stat").write_text("5000 (ghostty) S 1 5000 5000 0 5000\n", encoding="utf-8")
            (p5001 / "comm").write_text("ssh\n", encoding="utf-8")
            (p5001 / "cmdline").write_bytes(b"ssh\x00unlisted-host\x00")
            (p5001 / "stat").write_text("5001 (ssh) S 5000 5001 5000 0 5001\n", encoding="utf-8")

            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            cfg = Config(refiner=RefinerConfig(provider="auto", cold_start_fallback="auto"))
            tracker = SessionTracker(home_dir=home, proc_root=proc_root, env=env)
            asr = _CaptureAsr()
            ref = _CaptureRefiner(cfg)

            # Title has unknown session tag [#deadbeef] (no [@host]), no tty, has window_pid=5000 + local win.cwd
            win_ssh = ForegroundWindow(
                1, "Ghostty", "claude [#deadbeef]", cwd=str(repo), pid=5000, bundle_id="com.mitchellh.ghostty"
            )
            with _posix_host_patch():
                res_ssh = run_pipeline_once(
                    _make_voiced_wav(),
                    cfg=cfg,
                    tracker=tracker,
                    asr_provider=asr,
                    refiner=ref,
                    origin_window=win_ssh,
                    env=env,
                    dry_run=True,
                )
            self.assertTrue(tracker.last_sync_remote_vetoed)
            self.assertEqual(res_ssh.ctx_fallback, "")
            self.assertEqual(ref.seen_calls[0][3], "")
            self.assertNotIn("LocalSecretTokenController", asr.seen_contexts[0].hotwords)

            # Without ssh child (PID 6000 is just a local shell), unknown tag still allows Layer 0!
            p6000 = proc_root / "6000"
            p6000.mkdir(parents=True, exist_ok=True)
            (p6000 / "comm").write_text("zsh\n", encoding="utf-8")
            (p6000 / "cmdline").write_bytes(b"zsh\x00")
            (p6000 / "stat").write_text("6000 (zsh) S 1 6000 6000 0 6000\n", encoding="utf-8")
            asr_loc = _CaptureAsr()
            ref_loc = _CaptureRefiner(cfg)
            win_loc = ForegroundWindow(
                2, "Ghostty", "claude [#deadbeef]", cwd=str(repo), pid=6000, bundle_id="com.mitchellh.ghostty"
            )
            with _posix_host_patch():
                res_loc = run_pipeline_once(
                    _make_voiced_wav(),
                    cfg=cfg,
                    tracker=tracker,
                    asr_provider=asr_loc,
                    refiner=ref_loc,
                    origin_window=win_loc,
                    env=env,
                    dry_run=True,
                )
            self.assertFalse(tracker.last_sync_remote_vetoed)
            self.assertEqual(res_loc.ctx_fallback, "prior_hotwords")
            self.assertEqual(ref_loc.seen_calls[0][3], _expected_norm_path(repo))
            self.assertIn("LocalSecretTokenController", asr_loc.seen_contexts[0].hotwords)
            tracker.close()

    def test_p1_remote_hotwords_mode_and_workspace_cli_never_return_prior_turns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "rhome"
            repo = home / "repos" / "rboundary"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            # Two historical sessions so Top-5 aggregation across multiple sessions is verified
            _write_claude_jsonl(home, str(repo), "hist-1", _make_rich_turns("AlphaBus"), mtime=now - 100)
            _write_codex_jsonl(home, str(repo), "hist-2", _make_rich_turns("BetaQueue"), mtime=now - 50)
            cur_sid = "22222222-3333-4444-5555-666666666666"
            _write_claude_jsonl(home, str(repo), cur_sid, [], mtime=now - 5)

            # 1) hotwords mode on real Agent session -> returns prior_hotwords from Top-5, NEVER prior_turns!
            resp_hw = rp_mod.run_probe(
                {
                    "v": 1,
                    "token": cur_sid,
                    "cli": "claude",
                    "explicit_cli": True,
                    "cwd_hint": str(repo),
                    "cold_start_fallback": "hotwords",
                    "include_git": False,
                    "include_repo_files": False,
                },
                env={"HOME": str(home)},
                home_dir=home,
                proc_root=Path(td) / "no_proc",
            )
            self.assertTrue(resp_hw["ok"])
            self.assertNotIn("prior_turns", resp_hw)
            self.assertIn("AlphaBusController", resp_hw.get("prior_hotwords", []))
            self.assertIn("BetaQueueController", resp_hw.get("prior_hotwords", []))
            validated_hw = _validate_probe_response_schema(resp_hw)
            self.assertEqual(validated_hw["prior_turns"], [])
            self.assertIn("AlphaBusController", validated_hw["prior_hotwords"])

            # 2) auto mode hitting cli == "workspace" (pure directory fallback) -> NEVER returns prior_turns!
            #    Simulate workspace-only resolution via a clean directory + mocked _resolve_remote_session returning workspace
            ws_hit = {
                "cli": "workspace",
                "session_id": "cwd-deadbeef1234",
                "jsonl_path": "",
                "cwd": str(repo),
                "matched_by": "remote_cwd_only",
                "pts_mtime": 0.0,
                "jsonl_mtime": 0.0,
                "thread_name": "",
            }
            with patch.object(rp_mod, "_resolve_remote_session", return_value=(ws_hit, "")):
                resp_ws = rp_mod.run_probe(
                    {
                        "v": 1,
                        "cwd_hint": str(repo),
                        "cold_start_fallback": "auto",
                        "include_git": False,
                        "include_repo_files": False,
                    },
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
            self.assertTrue(resp_ws["ok"])
            self.assertEqual(resp_ws["cli"], "workspace")
            self.assertNotIn("prior_turns", resp_ws)
            self.assertIn("AlphaBusController", resp_ws.get("prior_hotwords", []))

            # Even if a spoofed/legacy workspace response carried prior_turns, local SessionTracker ignores Layer 2!
            hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
            tracker = SessionTracker(home_dir=home, proc_root=None, env={"HOME": str(home)}, cold_start_fallback="auto")
            ws_st = tracker._apply_remote_probe_response(
                hcfg,
                {**validated_hw, "cli": "workspace", "session_id": "cwd-deadbeef1234", "prior_turns": [("user", "secret")]},
                req_max_chars=200000,
            )
            self.assertIsNotNone(ws_st)
            self.assertEqual(ws_st.cold_start_prior_chunk, "")
            self.assertIn("AlphaBusController", ws_st.cold_start_prior_hotwords)
            tracker.close()

    def test_p1_xml_wrapper_overhead_exact_boundaries_for_prior_only_and_prior_plus_current(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "wrapproj"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            _write_claude_jsonl(home, str(repo), "prior-wrap", _make_rich_turns("WrapBound", pairs=3, pad_chars=1200), mtime=now - 100)
            cur_path = _write_claude_jsonl(home, str(repo), "cur-wrap", [], mtime=now - 5)
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}

            # 1) Prior-only boundary: context_max_chars = 3000 -> wrapped <prior_session_reference> MUST be <= 3000!
            cfg_tight = Config(refiner=RefinerConfig(provider="auto", context_max_chars=3000, cold_start_fallback="auto"))
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, context_max_chars=3000)
            match_cur = SessionMatch(cli="claude", session_id="cur-wrap", jsonl_path=str(cur_path), cwd=str(repo))
            snap = tracker.sync_session(match_cur, include_git_info=False)
            blocks, _ = build_refiner_context_chunks(cfg_tight, session_key=snap.session_key, tracker=tracker)
            self.assertEqual(len(blocks), 1)
            wrapped_prior_len = len(blocks[0])
            self.assertLessEqual(wrapped_prior_len, 3000)

            # Exact max_chars == wrapped_prior_len keeps prior; max_chars == wrapped_prior_len - 1 retires prior!
            cfg_exact = Config(refiner=RefinerConfig(provider="auto", context_max_chars=wrapped_prior_len, cold_start_fallback="auto"))
            blocks_exact, _ = build_refiner_context_chunks(cfg_exact, session_key=snap.session_key, tracker=tracker)
            self.assertEqual(len(blocks_exact), 1)
            self.assertEqual(len(blocks_exact[0]), wrapped_prior_len)

            cfg_minus1 = Config(refiner=RefinerConfig(provider="auto", context_max_chars=wrapped_prior_len - 1, cold_start_fallback="auto"))
            blocks_over, _ = build_refiner_context_chunks(cfg_minus1, session_key=snap.session_key, tracker=tracker)
            self.assertEqual(blocks_over, [])
            self.assertTrue(tracker.get_state(snap.session_key).cold_start_prior_retired)

            # 2) Prior + current block exact boundary: sum(len(b)) <= max_chars kept, +1 char retires prior!
            tracker2 = SessionTracker(home_dir=home, proc_root=None, env=env, context_max_chars=3000)
            cur_path2 = _write_claude_jsonl(home, str(repo), "cur-wrap-2", [("user", "HelloCurrentTurn")], mtime=now - 2)
            match_cur2 = SessionMatch(cli="claude", session_id="cur-wrap-2", jsonl_path=str(cur_path2), cwd=str(repo))
            snap2 = tracker2.sync_session(match_cur2, include_git_info=False)
            st2 = tracker2.get_state(snap2.session_key)
            cur_body_len = len("[Speaker]\nHelloCurrentTurn")
            exact_both = (
                len(st2.cold_start_prior_chunk)
                + rp_mod.PRIOR_SESSION_WRAPPER_OVERHEAD_CHARS
                + cur_body_len
                + rp_mod.SESSION_REF_WRAPPER_OVERHEAD_CHARS
                + 2  # "\n\n" separator between wrapped blocks
            )
            cfg_both_ok = Config(refiner=RefinerConfig(provider="auto", context_max_chars=exact_both, cold_start_fallback="auto"))
            blocks_both, _ = build_refiner_context_chunks(cfg_both_ok, session_key=snap2.session_key, tracker=tracker2)
            self.assertEqual(len(blocks_both), 2)
            self.assertEqual(len("\n\n".join(blocks_both)), exact_both)

            cfg_both_over = Config(refiner=RefinerConfig(provider="auto", context_max_chars=exact_both - 1, cold_start_fallback="auto"))
            blocks_evict, _ = build_refiner_context_chunks(cfg_both_over, session_key=snap2.session_key, tracker=tracker2)
            self.assertEqual(len(blocks_evict), 1)
            self.assertFalse(blocks_evict[0].startswith("<prior_session_reference"))
            self.assertTrue(st2.cold_start_prior_retired)
            tracker.close()
            tracker2.close()

    def test_round2_p1_unrelated_tmux_client_never_misbinds_or_blocks_window_ssh_check(self) -> None:
        from agent_voice_input._tmux import TmuxClientInfo, TmuxPaneInfo, TmuxServerSnapshot

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "winproj"
            repo.mkdir(parents=True, exist_ok=True)
            (repo / "win_mod.py").write_text("x = 1\n", encoding="utf-8")
            _write_claude_jsonl(home, str(repo), "prior-win", _make_rich_turns("WinScopeToken"))

            # Fake /proc:
            # - PID 7000: unrelated tmux client (pane running ssh other-box!)
            # - PID 8000: focused local Ghostty window (just zsh, NO ssh!)
            # - PID 9000: another focused Ghostty window running its OWN descendant ssh secret-box!
            proc_root = Path(td) / "proc"
            for pid, ppid, comm, cmdline in (
                (7000, 1, "tmux", b"tmux\x00attach\x00"),
                (7001, 7000, "ssh", b"ssh\x00other-remote\x00"),
                (8000, 1, "ghostty", b"ghostty\x00"),
                (8001, 8000, "zsh", b"zsh\x00"),
                (9000, 1, "ghostty", b"ghostty\x00"),
                (9001, 9000, "ssh", b"ssh\x00secret-remote\x00"),
            ):
                pdir = proc_root / str(pid)
                pdir.mkdir(parents=True, exist_ok=True)
                (pdir / "comm").write_text(comm + "\n", encoding="utf-8")
                (pdir / "cmdline").write_bytes(cmdline)
                (pdir / "stat").write_text(f"{pid} ({comm}) S {ppid} {pid} {ppid} 0 {pid}\n", encoding="utf-8")

            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            cfg = Config(refiner=RefinerConfig(provider="auto", cold_start_fallback="auto"))

            # Case A: Sole attached tmux client (PID 7000) is running SSH, but focused window is PID 8000 (local zsh)!
            snap_rem_tmux = TmuxServerSnapshot(
                clients=(
                    TmuxClientInfo(
                        socket_path="/tmp/t.sock", client_tty="/dev/pts/999", client_pid=7000,
                        session_id="$0", window_id="@0", pane_id="%0", activity=100,
                    ),
                ),
                panes=(
                    TmuxPaneInfo(
                        socket_path="/tmp/t.sock", session_id="$0", window_id="@0", pane_id="%0",
                        pane_pid=7001, pane_tty="/dev/pts/998", pane_title="other [@other-remote]",
                        current_path=str(repo), pane_active=True, window_active=True,
                    ),
                ),
            )
            tr_a = SessionTracker(
                home_dir=home, proc_root=proc_root, env=env, tmux_probe_fn=lambda: snap_rem_tmux
            )
            asr_a = _CaptureAsr()
            ref_a = _CaptureRefiner(cfg)
            with _posix_host_patch():
                res_a = run_pipeline_once(
                    _make_voiced_wav(),
                    cfg=cfg,
                    tracker=tr_a,
                    asr_provider=asr_a,
                    refiner=ref_a,
                    origin_window=ForegroundWindow(
                        1, "Ghostty", "claude [#deadbeef]", cwd=str(repo), pid=8000, bundle_id="com.mitchellh.ghostty"
                    ),
                    env=env,
                    dry_run=True,
                )
            # Unrelated tmux SSH client MUST NOT veto focused local window 8000!
            self.assertFalse(tr_a.last_sync_remote_vetoed)
            self.assertEqual(res_a.ctx_fallback, "prior_hotwords")
            self.assertEqual(ref_a.seen_calls[0][3], _expected_norm_path(repo))
            tr_a.close()

            # Case B: Sole attached tmux client (PID 7000) is LOCAL, while focused window PID 9000 runs its OWN ssh!
            snap_loc_tmux = TmuxServerSnapshot(
                clients=(
                    TmuxClientInfo(
                        socket_path="/tmp/t.sock", client_tty="/dev/pts/999", client_pid=7000,
                        session_id="$0", window_id="@0", pane_id="%0", activity=100,
                    ),
                ),
                panes=(
                    TmuxPaneInfo(
                        socket_path="/tmp/t.sock", session_id="$0", window_id="@0", pane_id="%0",
                        pane_pid=8001, pane_tty="/dev/pts/998", pane_title="local-shell",
                        current_path=str(repo), pane_active=True, window_active=True,
                    ),
                ),
            )
            tr_b = SessionTracker(
                home_dir=home, proc_root=proc_root, env=env, tmux_probe_fn=lambda: snap_loc_tmux
            )
            asr_b = _CaptureAsr()
            ref_b = _CaptureRefiner(cfg)
            with _posix_host_patch():
                res_b = run_pipeline_once(
                    _make_voiced_wav(),
                    cfg=cfg,
                    tracker=tr_b,
                    asr_provider=asr_b,
                    refiner=ref_b,
                    origin_window=ForegroundWindow(
                        2, "Ghostty", "claude [#deadbeef]", cwd=str(repo), pid=9000, bundle_id="com.mitchellh.ghostty"
                    ),
                    env=env,
                    dry_run=True,
                )
            # Unrelated local tmux client MUST NOT skip window 9000's descendant SSH check!
            self.assertTrue(tr_b.last_sync_remote_vetoed)
            self.assertEqual(res_b.ctx_fallback, "")
            self.assertEqual(ref_b.seen_calls[0][3], "")
            self.assertNotIn("WinScopeTokenController", asr_b.seen_contexts[0].hotwords)
            tr_b.close()

    def test_round2_p1_session_state_cwd_change_retires_old_dir_prior_and_hotwords(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            proj = home / "repos" / "proj"
            child = proj / "child"
            proj.mkdir(parents=True, exist_ok=True)
            child.mkdir(parents=True, exist_ok=True)
            now = time.time()

            _write_agy_jsonl(home, str(proj), "ide-prior-root", _make_rich_turns("RootPriorSym"), ide=True, mtime=now - 200)
            cur_tp = _write_agy_jsonl(home, str(proj), "ide-same-cid", [], ide=True, mtime=now - 5)

            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            cfg = Config(refiner=RefinerConfig(provider="auto", cold_start_fallback="auto"))
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env)

            # First sync in /proj -> freezes prior chunk & hotwords bound to /proj
            m_root = SessionMatch(
                cli="agy", session_id="ide-same-cid", jsonl_path=str(cur_tp), cwd=str(proj), matched_by="ide_brain"
            )
            snap1 = tracker.sync_ide_session(m_root, include_git_info=False)
            self.assertTrue(snap1.prior_hotwords_used)
            self.assertIn("RootPriorSymController", snap1.hotwords)
            blocks1, _ = build_refiner_context_chunks(cfg, session_key=snap1.session_key, tracker=tracker)
            self.assertEqual(len(blocks1), 1)
            self.assertIn("RootPriorSymController", blocks1[0])

            # Same IDE cid switches to /proj/child -> MUST retire old /proj frozen chunk & hotwords immediately!
            m_child = SessionMatch(
                cli="agy", session_id="ide-same-cid", jsonl_path=str(cur_tp), cwd=str(child), matched_by="ide_brain"
            )
            snap2 = tracker.sync_ide_session(m_child, include_git_info=False)
            self.assertFalse(snap2.prior_hotwords_used)
            self.assertNotIn("RootPriorSymController", snap2.hotwords)
            blocks2, _ = build_refiner_context_chunks(cfg, session_key=snap2.session_key, tracker=tracker)
            self.assertEqual(blocks2, [])
            st = tracker.get_state(snap2.session_key)
            self.assertTrue(st.cold_start_prior_retired)
            self.assertEqual(st.cold_start_prior_chunk, "")
            self.assertEqual(st.cold_start_prior_hotwords, ())
            tracker.close()

    def test_round2_p1_agy_cli_prior_never_infers_cwd_from_user_explicit_prose(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "target"
            repo.mkdir(parents=True, exist_ok=True)

            # Craft an agy CLI transcript with NO cwd field and NO SYSTEM workspace header,
            # only a USER_EXPLICIT message pasting "Active Workspaces:\n- /.../target" from another repo's log!
            logs_dir = home / ".gemini" / "antigravity-cli" / "brain" / "pasted-log-cid" / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            tp = logs_dir / "transcript_full.jsonl"
            lines = [
                json.dumps(
                    {
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": f"Look at this pasted log:\nActive Workspaces:\n- {repo}\nPastedSecretSym " + ("u" * 1600),
                    }
                ),
                json.dumps(
                    {
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "content": "Analyzed pasted log " + ("a" * 1600),
                    }
                ),
            ]
            tp.write_text("\n".join(lines) + "\n", encoding="utf-8")

            # Strict system-only extraction returns "" and discover_cli_prior_sessions rejects it!
            self.assertEqual(rp_mod._extract_agy_cwd(tp, strict_system_only=True), "")
            self.assertEqual(rp_mod.discover_cli_prior_sessions(str(repo), home=home, wsl=False), [])

    def test_p2_shared_max_turns_limit_slim_cache_and_bounded_dir_eviction(self) -> None:
        # 1) slice_prior_turns_tail obeys COLD_START_PRIOR_MAX_TURNS (500) matching _validate_probe_response_schema
        many_turns = [("user" if i % 2 == 0 else "assistant", f"t{i}") for i in range(600)]
        sliced = rp_mod.slice_prior_turns_tail(many_turns, max_chars=25000)
        self.assertEqual(len(sliced), rp_mod.COLD_START_PRIOR_MAX_TURNS)
        validated = _validate_probe_response_schema(
            {"ok": True, "cli": "claude", "session_id": "abc12345", "turns": [], "prior_turns": [[r, t] for r, t in sliced]}
        )
        self.assertEqual(len(validated["prior_turns"]), rp_mod.COLD_START_PRIOR_MAX_TURNS)
        with self.assertRaises(ValueError):
            _validate_probe_response_schema(
                {
                    "ok": True,
                    "cli": "claude",
                    "session_id": "abc12345",
                    "turns": [],
                    "prior_turns": [["user", "a"]] * (rp_mod.COLD_START_PRIOR_MAX_TURNS + 1),
                }
            )

        # 2) Slimmed cache entries (no raw full "turns") and bounded 16-dir capacity in SessionTracker
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, prior_cache_ttl_sec=60.0)
            for idx in range(20):
                d = home / "repos" / f"proj_{idx:02d}"
                d.mkdir(parents=True, exist_ok=True)
                if idx == 0:
                    _write_claude_jsonl(home, str(d), "big-sess", _make_rich_turns("BigCache", pairs=25, pad_chars=1200))
                tracker._get_prior_candidates_cached(str(d), scope="cli")
            self.assertLessEqual(len(tracker._prior_cache), 16)

            cands = rp_mod.discover_cli_prior_sessions(str(home / "repos" / "proj_00"), home=home, wsl=False)
            self.assertEqual(len(cands), 1)
            self.assertNotIn("turns", cands[0])
            self.assertEqual(cands[0]["turn_count"], 50)
            self.assertLessEqual(len(cands[0]["hotword_counts"]), rp_mod.COLD_START_PRIOR_MAX_HOTWORDS)
            self.assertLessEqual(
                len(rp_mod.format_prior_turns_body(cands[0]["tail_turns"])),
                rp_mod.COLD_START_PRIOR_MAX_CHARS,
            )
            tracker.close()

    @unittest.skipIf(os.name == "nt", "POSIX symlink / WSL /mnt guard only")
    def test_p2_agy_ide_evidence_respects_wsl_mnt_symlink_guard(self) -> None:
        from agent_voice_input import workspace_agy as ws_mod

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            cid_dir = home / ".gemini" / "antigravity" / "brain" / "cid-wsl-guard"
            sys_gen = cid_dir / ".system_generated"
            logs_dir = sys_gen / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            tp = logs_dir / "transcript_full.jsonl"
            tp.write_text(
                json.dumps({"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "cwd": str(home / "repos" / "ok")}) + "\n",
                encoding="utf-8",
            )
            # Symlink subagents -> /mnt/c/slow_mount_trap
            os.symlink("/mnt/c/slow_mount_trap", sys_gen / "subagents")

            real_stat = os.stat
            touched_mnt: list[str] = []

            def _guard_stat(path, *args, **kwargs):
                if "/mnt/" in str(path):
                    touched_mnt.append(str(path))
                return real_stat(path, *args, **kwargs)

            st_tp = tp.stat()
            with patch("os.stat", side_effect=_guard_stat):
                ev = ws_mod._load_agy_ide_evidence(cid_dir, tp, st_tp, home, wsl=True)
            self.assertEqual(touched_mnt, [])
            self.assertEqual(ev.ws_uris, ())
            self.assertEqual(ev.sys_cwds, (str(home / "repos" / "ok"),))

    @unittest.skipIf(os.name == "nt", "POSIX symlink alias resolution only")
    def test_symlink_workspace_prior_discovery_across_realpath_and_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            real_root = base / "data_vol"
            real_ws = real_root / "symproj"
            sub_ws = real_ws / "subpkg"
            other_ws = real_root / "otherproj"
            for d in (home / "repos", real_ws, sub_ws, other_ws):
                d.mkdir(parents=True, exist_ok=True)
            (real_ws / "sym_core.py").write_text("x = 1\n", encoding="utf-8")

            link_ws = home / "repos" / "symproj"
            link_ws2 = home / "work_alias"
            broad_link = home / "broad_home_link"
            os.symlink(real_ws, link_ws)
            os.symlink(real_ws, link_ws2)
            os.symlink(home, broad_link)

            now = time.time()
            # Prior Claude session recorded under logical symlink path `link_ws`
            # (exact mirror of macOS /var/folders -> /private/var/folders & user symlink workspaces)
            _write_claude_jsonl(
                home,
                str(link_ws),
                "prior-sym-claude",
                _make_rich_turns("SymPrior", pairs=2, pad_chars=900),
                mtime=now - 120,
            )
            # Decoy sessions in parent, child, sibling, and broad home: MUST NEVER match!
            _write_claude_jsonl(home, str(real_root), "decoy-parent", _make_rich_turns("ParentDecoy"), mtime=now - 10)
            _write_claude_jsonl(home, str(sub_ws), "decoy-child", _make_rich_turns("ChildDecoy"), mtime=now - 10)
            _write_claude_jsonl(home, str(other_ws), "decoy-other", _make_rich_turns("OtherDecoy"), mtime=now - 10)
            _write_claude_jsonl(home, str(home), "decoy-home", _make_rich_turns("HomeDecoy"), mtime=now - 10)

            # 1) Direct discovery succeeds from realpath, original symlink, AND second symlink alias
            for probe_cwd in (str(real_ws), str(link_ws), str(link_ws2)):
                cands = rp_mod.discover_cli_prior_sessions(probe_cwd, home=home, wsl=False)
                self.assertEqual([c["session_id"] for c in cands], ["prior-sym-claude"], probe_cwd)

            # Cross-directory & broad symlink isolation strictly preserved
            empty_other = real_root / "clean_other"
            empty_other.mkdir(parents=True, exist_ok=True)
            self.assertEqual(
                [c["session_id"] for c in rp_mod.discover_cli_prior_sessions(str(other_ws), home=home, wsl=False)],
                ["decoy-other"],
            )
            self.assertEqual(
                [c["session_id"] for c in rp_mod.discover_cli_prior_sessions(str(sub_ws), home=home, wsl=False)],
                ["decoy-child"],
            )
            self.assertEqual(
                [c["session_id"] for c in rp_mod.discover_cli_prior_sessions(str(real_root), home=home, wsl=False)],
                ["decoy-parent"],
            )
            self.assertEqual(rp_mod.discover_cli_prior_sessions(str(empty_other), home=home, wsl=False), [])
            self.assertEqual(rp_mod.discover_cli_prior_sessions(str(broad_link), home=home, wsl=False), [])

            # 2) Brand-new empty Claude session stored under REALPATH still finds prior stored under SYMLINK,
            #    and SessionTracker shares canonical cache across realpath & symlink queries (only 1 scan!)
            cur_real = _write_claude_jsonl(home, str(real_ws), "cur-real-cold", [], mtime=now - 2)
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            cfg = Config(refiner=RefinerConfig(provider="auto", cold_start_fallback="auto"))
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, prior_cache_ttl_sec=60.0)
            with patch(
                "agent_voice_input.session_ctx.discover_cli_prior_sessions",
                wraps=rp_mod.discover_cli_prior_sessions,
            ) as m_disc:
                snap = tracker.sync_session(
                    SessionMatch(
                        cli="claude", session_id="cur-real-cold", jsonl_path=str(cur_real), cwd=str(real_ws)
                    ),
                    include_git_info=False,
                )
                self.assertIsNotNone(snap)
                self.assertTrue(snap.prior_hotwords_used)
                self.assertIn("SymPriorController", snap.hotwords)
                self.assertNotIn("OtherDecoyController", snap.hotwords)
                blocks, _ = build_refiner_context_chunks(cfg, session_key=snap.session_key, tracker=tracker)
                self.assertEqual(len(blocks), 1)
                self.assertIn("SymPriorController", blocks[0])
                # Canonical cache hit across symlink & second alias (0 extra scans!)
                self.assertIn("SymPriorController", tracker.get_workspace_prior_hotwords(str(link_ws)))
                self.assertIn("SymPriorController", tracker.get_workspace_prior_hotwords(str(link_ws2)))
                self.assertEqual(m_disc.call_count, 1)

            # 3) Layer 0 terminal fallback (daemon resolves win.cwd -> realpath) finds symlink-stored prior
            asr_l0 = _CaptureAsr()
            ref_l0 = _CaptureRefiner(cfg)
            with patch.object(tracker, "resolve_session", return_value=None):
                res_l0 = run_pipeline_once(
                    _make_voiced_wav(),
                    cfg=cfg,
                    tracker=tracker,
                    asr_provider=asr_l0,
                    refiner=ref_l0,
                    origin_window=ForegroundWindow(
                        1, "Ghostty", "zsh", cwd=str(link_ws), bundle_id="com.mitchellh.ghostty"
                    ),
                    env=env,
                    dry_run=True,
                )
            self.assertEqual(res_l0.ctx_fallback, "prior_hotwords")
            self.assertIn("SymPriorController", asr_l0.seen_contexts[0].hotwords)
            self.assertEqual(ref_l0.seen_calls[0][3], str(real_ws.resolve()))

            # 4) Ordinary IDE (resolve_ide_workspace_cwd returns realpath) gets Layer 1 hotwords only
            asr_ide = _CaptureAsr()
            ref_ide = _CaptureRefiner(cfg)
            res_ide = run_pipeline_once(
                _make_voiced_wav(),
                cfg=cfg,
                tracker=tracker,
                asr_provider=asr_ide,
                refiner=ref_ide,
                origin_window=ForegroundWindow(
                    2, "Cursor", "sym_core.py — symproj — Cursor", bundle_id="com.todesktop.230313mzl4w4u92"
                ),
                env=env,
                dry_run=True,
            )
            self.assertEqual(res_ide.ctx_fallback, "prior_hotwords")
            self.assertIn("SymPriorController", asr_ide.seen_contexts[0].hotwords)
            self.assertEqual(ref_ide.seen_calls[0][0], [])
            tracker.close()

            # 5) Antigravity IDE prior stored under symlink is found symmetrically via realpath & alias
            _write_agy_jsonl(home, str(link_ws), "ide-sym-prior", _make_rich_turns("IdeSymPrior"), ide=True, mtime=now - 50)
            for probe_cwd in (str(real_ws), str(link_ws), str(link_ws2)):
                ide_cands = discover_antigravity_ide_prior_sessions(probe_cwd, home=home, wsl=False)
                self.assertEqual([c["session_id"] for c in ide_cands], ["ide-sym-prior"], probe_cwd)
            self.assertEqual(discover_antigravity_ide_prior_sessions(str(other_ws), home=home, wsl=False), [])

    def test_encode_claude_project_dir_macos_private_prefix_and_wsl_mnt_project_scan_guard(self) -> None:
        # 1) Deterministic macOS /private/(var|tmp|etc) reverse symlink encoding (runs on Linux too!)
        def _fake_macos_realpath(p: str, *, wsl: bool = False) -> str:
            if p in ("/var/folders/xx/repo", "/private/var/folders/xx/repo"):
                return "/private/var/folders/xx/repo"
            return p

        with patch.object(rp_mod, "_safe_realpath", side_effect=_fake_macos_realpath):
            encs_real = rp_mod.encode_claude_project_dir("/private/var/folders/xx/repo", wsl=False)
            self.assertEqual(encs_real, ["-private-var-folders-xx-repo", "-var-folders-xx-repo"])
            encs_link = rp_mod.encode_claude_project_dir("/var/folders/xx/repo", wsl=False)
            self.assertEqual(encs_link, ["-var-folders-xx-repo", "-private-var-folders-xx-repo"])

        # Non-macOS / distinct /private/var path MUST NOT fabricate an unrelated /var alias
        with patch.object(rp_mod, "_safe_realpath", side_effect=lambda p, *, wsl=False: p):
            self.assertEqual(
                rp_mod.encode_claude_project_dir("/private/var/folders/xx/repo", wsl=False),
                ["-private-var-folders-xx-repo"],
            )

        if os.name == "nt":
            return

        # 2) WSL2 zero-I/O /mnt/ guard during Claude project-dir alias scan
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            real_ws = base / "real_wsl_proj"
            link_ws = home / "repos" / "wsl_link"
            real_ws.mkdir(parents=True, exist_ok=True)
            link_ws.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(real_ws, link_ws)

            _write_claude_jsonl(home, str(link_ws), "wsl-sym-ok", _make_rich_turns("WslSafeSym"), mtime=time.time() - 30)
            # Poison ~/.claude/projects with /mnt/ dir symlink, /mnt/ file symlink, and /mnt/ cwd JSONL
            projects_dir = home / ".claude" / "projects"
            os.symlink("/mnt/c/slow_mount_trap", projects_dir / "-mnt-trap-dir")
            other_pdir = projects_dir / "-other-proj"
            other_pdir.mkdir(parents=True, exist_ok=True)
            os.symlink("/mnt/c/slow_mount_trap/trap.jsonl", other_pdir / "trap.jsonl")
            (other_pdir / "mnt_cwd.jsonl").write_text(
                json.dumps(
                    {
                        "type": "user",
                        "sessionId": "mnt-cwd-sess",
                        "cwd": "/mnt/c/Users/alice/repo",
                        "isSidechain": False,
                        "message": {"role": "user", "content": "x" * 1500},
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            real_stat = os.stat
            real_lstat = os.lstat
            touched_mnt: list[str] = []

            def _guard_stat(path, *args, **kwargs):
                if "/mnt/" in str(path):
                    touched_mnt.append(f"stat:{path}")
                return real_stat(path, *args, **kwargs)

            def _guard_lstat(path, *args, **kwargs):
                if "/mnt/" in str(path):
                    touched_mnt.append(f"lstat:{path}")
                return real_lstat(path, *args, **kwargs)

            with patch("os.stat", side_effect=_guard_stat), patch("os.lstat", side_effect=_guard_lstat):
                cands = rp_mod.discover_cli_prior_sessions(str(real_ws), home=home, wsl=True)
            self.assertEqual(touched_mnt, [])
            self.assertEqual([c["session_id"] for c in cands], ["wsl-sym-ok"])

    @unittest.skipIf(shutil.which("git") is None, "git executable not available")
    def test_stage1_slot_purification_and_remote_warm_prior_hotwords(self) -> None:
        with tempfile.TemporaryDirectory() as td, _isolated_git_os_environ():
            base = Path(td)
            home = base / "home"
            repo = home / "repos" / "slotproj"
            repo.mkdir(parents=True, exist_ok=True)
            git_env = _isolated_git_env(home)
            subprocess.run(["git", "init", "-q"], cwd=str(repo), env=git_env, check=True)
            (repo / "base_init.py").write_text("x = 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "base_init.py"], cwd=str(repo), env=git_env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), env=git_env, check=True)

            # Create 15 dirty files so Stage 1 cap (10) vs Stage 2 full file list (<=30) is verified
            for idx in range(15):
                (repo / f"dirty_mod_{idx:02d}.py").write_text(f"v = {idx}\n", encoding="utf-8")

            now = time.time()
            _write_claude_jsonl(home, str(repo), "prior-slot-1", _make_rich_turns("PriorSlot"), mtime=now - 120)
            warm_turns = _make_rich_turns("ActiveTopic", pairs=3, pad_chars=500)
            cur_sid = "33333333-4444-5555-6666-777777777777"
            cur_path = _write_claude_jsonl(home, str(repo), cur_sid, warm_turns, mtime=now - 5)

            env = {
                **_win_base_subproc_env(),
                "HOME": str(home),
                "USERPROFILE": str(home),
                "PATH": git_env["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_ATTR_NOSYSTEM": "1",
                "WSL_DISTRO_NAME": "",
                "WSL_INTEROP": "",
            }
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, git_cache_ttl_sec=0.0)
            try:
                # 1) Local warm session: turn_hw BEFORE git_hw[:10] (no bare stem dupes) BEFORE prior_hw
                snap = tracker.sync_session(
                    SessionMatch(cli="claude", session_id=cur_sid, jsonl_path=str(cur_path), cwd=str(repo)),
                    include_git_info=True,
                )
                self.assertIsNotNone(snap)
                self.assertTrue(snap.prior_hotwords_used)
                self.assertIn("ActiveTopicController", snap.hotwords)
                self.assertIn("PriorSlotController", snap.hotwords)
                self.assertIn("dirty_mod_00.py", snap.hotwords)
                self.assertNotIn("dirty_mod_00", snap.hotwords)
                self.assertIn("dirty_mod_09.py", snap.hotwords)
                self.assertNotIn("dirty_mod_10.py", snap.hotwords)
                self.assertLess(snap.hotwords.index("ActiveTopicController"), snap.hotwords.index("dirty_mod_00.py"))
                self.assertLess(snap.hotwords.index("dirty_mod_00.py"), snap.hotwords.index("PriorSlotController"))

                # build_workspace_hotwords also compacts duplicates and caps to 10
                ws_hw = tracker.build_workspace_hotwords(str(repo))
                self.assertEqual(len(ws_hw), 10)
                self.assertIn("dirty_mod_00.py", ws_hw)
                self.assertNotIn("dirty_mod_00", ws_hw)
                self.assertNotIn("dirty_mod_10.py", ws_hw)

                # Stage 2 preserves full git_status & changed_files (>10) untouched!
                prior_blk, _, git_ctx = tracker.get_refiner_context_with_prior(snap.session_key, include_git_status=True)
                self.assertEqual(prior_blk, "")
                self.assertIn("dirty_mod_14.py", git_ctx)

                # 2) Remote probe on warm session (>= 4 turns): returns prior_hotwords (NOT prior_turns),
                #    and _read_remote_git_status emits basenames without bare stem duplicates!
                resp_rem = rp_mod.run_probe(
                    {
                        "v": 1,
                        "token": cur_sid,
                        "cli": "claude",
                        "explicit_cli": True,
                        "cwd_hint": str(repo),
                        "include_git": True,
                        "include_repo_files": False,
                        "cold_start_fallback": "auto",
                    },
                    env=env,
                    home_dir=home,
                    proc_root=base / "no_proc",
                )
                self.assertTrue(resp_rem["ok"])
                self.assertGreaterEqual(len(resp_rem["turns"]), 6)
                self.assertNotIn("prior_turns", resp_rem)
                self.assertIn("PriorSlotController", resp_rem.get("prior_hotwords", []))
                self.assertNotIn("ActiveTopicController", resp_rem.get("prior_hotwords", []))
                self.assertIn("dirty_mod_00.py", resp_rem["git_hotwords"])
                self.assertNotIn("dirty_mod_00", resp_rem["git_hotwords"])
                self.assertIn("dirty_mod_14.py", resp_rem["git_hotwords"])

                # Remote tracker consumes warm prior_hotwords, keeps them active >= 4 turns,
                # orders turn_hw > git_hw[:10] > prior_hw, and keeps full Stage 2 git_ctx!
                hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
                rem_tracker = SessionTracker(
                    home_dir=home,
                    proc_root=None,
                    env=env,
                    remote_cfg=RemoteConfig(hosts=(hcfg,)),
                    cold_start_fallback="auto",
                )
                try:
                    with patch.object(rem_tracker.remote_manager, "fetch_with_budget", return_value=resp_rem):
                        rem_snap = rem_tracker._sync_remote_match(
                            SessionMatch(
                                cli="claude",
                                session_id=cur_sid,
                                jsonl_path="",
                                cwd=str(repo),
                                origin="remote",
                                host_name="devbox",
                            ),
                            window_title=f"claude [#{cur_sid[:8]}]",
                            include_git_info=True,
                        )
                    self.assertIsNotNone(rem_snap)
                    self.assertTrue(rem_snap.prior_hotwords_used)
                    self.assertIn("ActiveTopicController", rem_snap.hotwords)
                    self.assertIn("PriorSlotController", rem_snap.hotwords)
                    self.assertIn("dirty_mod_00.py", rem_snap.hotwords)
                    self.assertNotIn("dirty_mod_00", rem_snap.hotwords)
                    self.assertNotIn("dirty_mod_10.py", rem_snap.hotwords)
                    self.assertLess(
                        rem_snap.hotwords.index("ActiveTopicController"),
                        rem_snap.hotwords.index("dirty_mod_00.py"),
                    )
                    self.assertLess(
                        rem_snap.hotwords.index("dirty_mod_00.py"),
                        rem_snap.hotwords.index("PriorSlotController"),
                    )
                    rem_prior_blk, _, rem_git_ctx = rem_tracker.get_refiner_context_with_prior(
                        rem_snap.session_key, include_git_status=True
                    )
                    self.assertEqual(rem_prior_blk, "")
                    self.assertIn("dirty_mod_14.py", rem_git_ctx)
                finally:
                    rem_tracker.close()
            finally:
                tracker.close()


class TestColdStartUpgradeCommit1(unittest.TestCase):
    def test_40k_half_window_budget_no_silent_halving_and_w0_decoupling(self) -> None:
        self.assertEqual(rp_mod.COLD_START_PRIOR_MAX_CHARS, 40_000)
        self.assertEqual(rp_mod.prior_total_cap(0), 0)
        self.assertEqual(rp_mod.prior_total_cap(1), 0)
        self.assertEqual(rp_mod.prior_total_cap(30_000), 15_000)
        self.assertEqual(rp_mod.prior_total_cap(80_000), 40_000)
        self.assertEqual(rp_mod.prior_total_cap(200_000), 40_000)
        self.assertEqual(rp_mod.prior_chunk_body_budget(0), 0)
        self.assertEqual(
            rp_mod.prior_chunk_body_budget(30_000),
            15_000 - rp_mod.PRIOR_SESSION_WRAPPER_OVERHEAD_CHARS,
        )
        self.assertEqual(
            rp_mod.prior_chunk_body_budget(200_000),
            40_000 - rp_mod.PRIOR_SESSION_WRAPPER_OVERHEAD_CHARS,
        )

        # build_slim_prior_candidate must NOT halve 40K -> 20K on default W=200K!
        turns_38k = [("assistant", "AlphaCoreEngine " + ("z" * 37_500)), ("user", "next step")]
        slim_default = rp_mod.build_slim_prior_candidate(
            cli="codex",
            session_id="s-38k",
            jsonl_path="/tmp/s.jsonl",
            cwd="/repo",
            jsonl_mtime=100.0,
            turns=turns_38k,
        )
        self.assertIsNotNone(slim_default)
        body_default = rp_mod.format_prior_turns_body(
            slim_default["tail_turns"], max_chars=rp_mod.prior_chunk_body_budget(200_000)
        )
        self.assertGreater(len(body_default), 35_000)
        self.assertLessEqual(
            len(body_default) + rp_mod.PRIOR_SESSION_WRAPPER_OVERHEAD_CHARS, 40_000
        )

        # Small window W=30_000 caps prior to <= 15_000 wrapped
        slim_30k = rp_mod.build_slim_prior_candidate(
            cli="codex",
            session_id="s-30k",
            jsonl_path="/tmp/s.jsonl",
            cwd="/repo",
            jsonl_mtime=100.0,
            turns=turns_38k,
            max_chars=30_000,
        )
        self.assertIsNotNone(slim_30k)
        body_30k = rp_mod.format_prior_turns_body(
            slim_30k["tail_turns"], max_chars=rp_mod.prior_chunk_body_budget(30_000)
        )
        self.assertGreater(len(body_30k), 14_000)
        self.assertLessEqual(
            len(body_30k) + rp_mod.PRIOR_SESSION_WRAPPER_OVERHEAD_CHARS, 15_000
        )

        # W=0 keeps hotwords/counts for Layer 1 while emitting empty tail_turns
        slim_0 = rp_mod.build_slim_prior_candidate(
            cli="codex",
            session_id="s-zero",
            jsonl_path="/tmp/s.jsonl",
            cwd="/repo",
            jsonl_mtime=100.0,
            turns=turns_38k,
            max_chars=0,
        )
        self.assertIsNotNone(slim_0)
        self.assertEqual(slim_0["tail_turns"], ())
        self.assertTrue(any(w == "AlphaCoreEngine" for w, _ in slim_0["hotword_counts"]))

        # SessionTracker with context_max_chars=0 must NOT lift to 1000,
        # must suppress Layer 2 prior, and must preserve ASR recent dialog & Layer 1 hotwords (local & remote).
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "w0-repo"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            _write_claude_jsonl(
                home, str(repo), "prior-w0", _make_rich_turns("PriorW0Token", pairs=3, pad_chars=1000), mtime=now - 60
            )
            cur_sid = "11111111-2222-3333-4444-555555555555"
            cur_path = _write_claude_jsonl(
                home, str(repo), cur_sid, [("user", "Check ActiveW0Widget in app.py")], mtime=now - 5
            )
            tracker = SessionTracker(
                home_dir=home,
                proc_root=None,
                env={"HOME": str(home)},
                context_max_chars=0,
                cold_start_fallback="auto",
            )
            try:
                self.assertEqual(tracker.context_max_chars, 0)
                snap = tracker.sync_session(
                    SessionMatch(cli="claude", session_id=cur_sid, jsonl_path=str(cur_path), cwd=str(repo))
                )
                self.assertIsNotNone(snap)
                # ASR recent dialog + current/prior Layer 1 hotwords remain intact!
                self.assertIn("ActiveW0Widget", snap.format_dialog(max_chars=16000))
                self.assertIn("ActiveW0Widget", snap.hotwords)
                self.assertIn("PriorW0TokenController", snap.hotwords)
                # Refiner prior & dialog chunks strictly empty under W=0
                prior_blk, dialog_chunks, _ = tracker.get_refiner_context_with_prior(
                    snap.session_key, max_chars=0, include_git_status=False
                )
                self.assertEqual(prior_blk, "")
                self.assertEqual(dialog_chunks, [])

                # Remote probe with max_chars=0 also preserves ASR turns & prior_hotwords, omits prior_turns
                resp_w0 = rp_mod.run_probe(
                    {
                        "v": 2,
                        "token": cur_sid,
                        "cli": "claude",
                        "explicit_cli": True,
                        "max_chars": 0,
                        "include_git": False,
                        "cold_start_fallback": "auto",
                    },
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
                self.assertTrue(resp_w0["ok"])
                self.assertEqual(resp_w0["v"], 2)
                self.assertNotIn("prior_turns", resp_w0)
                self.assertTrue(any("ActiveW0Widget" in t for _, t in resp_w0["turns"]))
                self.assertIn("PriorW0TokenController", resp_w0.get("prior_hotwords") or [])
            finally:
                tracker.close()

    def test_slice_prior_turns_tail_boundary_truncation_remaining_zero_and_tag_escape(self) -> None:
        # 1) Long 37K summary before a short follow-up is tail-truncated and retained, not dropped whole!
        summary_37k = "HEAD_MARK_" + ("S" * 36_980) + "_TAIL_MARK"
        turns = [("assistant", summary_37k), ("user", "Follow up question")]
        cap = rp_mod.prior_chunk_body_budget(200_000)  # 39_616
        sliced_fit = rp_mod.slice_prior_turns_tail(turns, max_chars=cap)
        self.assertEqual(len(sliced_fit), 2)
        self.assertEqual(sliced_fit[0][1], summary_37k)

        turns_over = [("assistant", summary_37k), ("user", "U" * 5_000)]
        sliced_trunc = rp_mod.slice_prior_turns_tail(turns_over, max_chars=cap)
        self.assertEqual(len(sliced_trunc), 2)
        self.assertTrue(sliced_trunc[0][1].endswith("_TAIL_MARK"))
        self.assertGreater(len(sliced_trunc[0][1]), 30_000)
        body_trunc = rp_mod.format_prior_turns_body(turns_over, max_chars=cap)
        self.assertLessEqual(len(body_trunc), cap)

        # 2) Exact remaining == 0 and remaining < 200 must NEVER trigger Python text[-0:] returning full text!
        # Latest turn uses 10 + 976 = 986; sep=2, assistant prefix=12 -> remaining == 0!
        turns_rem0 = [("assistant", "OLDER_FULL_SHOULD_NOT_LEAK_" + ("X" * 2000)), ("user", "A" * 976)]
        sliced_rem0 = rp_mod.slice_prior_turns_tail(turns_rem0, max_chars=1000)
        self.assertEqual(sliced_rem0, [("user", "A" * 976)])

        # remaining == 150 (< 200 min threshold) drops boundary turn cleanly
        turns_rem150 = [("assistant", "Y" * 2000), ("user", "A" * 826)]
        sliced_rem150 = rp_mod.slice_prior_turns_tail(turns_rem150, max_chars=1000)
        self.assertEqual(sliced_rem150, [("user", "A" * 826)])

        # Single turn where max_chars == prefix_len (rem == 0) returns [] (never text[-0:])
        self.assertEqual(rp_mod.slice_prior_turns_tail([("user", "HELLO_WORLD")], max_chars=10), [])
        # Single turn where max_chars == prefix_len + 1 returns 1 char
        self.assertEqual(rp_mod.slice_prior_turns_tail([("user", "HELLO_WORLD")], max_chars=11), [("user", "D")])

        # 3) Reserved boundary tag neutralization expansion accounted for on raw char boundaries
        from agent_voice_input.refiner_core import format_prior_session_reference_chunk

        tag_heavy = "<session_reference_log>alpha</session_reference_log>" * 400
        w_small = 10_000
        eff_cap = rp_mod.prior_total_cap(w_small)  # 5_000
        body_cap = rp_mod.prior_chunk_body_budget(w_small)
        body_esc = rp_mod.format_prior_turns_body([("assistant", tag_heavy), ("user", "ok")], max_chars=body_cap)
        wrapped_blk = format_prior_session_reference_chunk(body_esc)
        self.assertLessEqual(len(wrapped_blk), eff_cap)
        self.assertNotIn("<session_reference_log>", wrapped_blk[len(rp_mod.PRIOR_SESSION_PREFIX) :])
        self.assertNotIn("lt;session_reference_log>", wrapped_blk.replace("&lt;", ""))

    def test_top5_1k_bucket_richness_selection_and_compacted_summary_survival(self) -> None:
        # 1) Single-turn 32K compacted summary (turn_count=1 < 4) beats 4-turn 5K session
        cands = [
            {
                "cli": "agy",
                "session_id": "compacted-rich-1turn",
                "jsonl_mtime": 200.0,
                "turn_count": 1,
                "total_chars": 32_000,
                "tail_turns": (("assistant", "S" * 32_000),),
            },
            {
                "cli": "codex",
                "session_id": "multi-turn-5k",
                "jsonl_mtime": 250.0,
                "turn_count": 6,
                "total_chars": 5_000,
                "tail_turns": (("user", "u" * 2500), ("assistant", "a" * 2500)),
            },
        ]
        best, top5 = rp_mod.select_cold_start_prior_candidate(
            cands, max_chars=200_000, preferred_cli="codex"
        )
        self.assertIsNotNone(best)
        self.assertEqual(best["session_id"], "compacted-rich-1turn")
        self.assertEqual(len(top5), 2)

        # 2) Saturated candidates (>= 40K) tie in bucket 40 and break tie by newest mtime
        cands_sat = [
            {
                "cli": "claude",
                "session_id": "older-90k",
                "jsonl_mtime": 100.0,
                "turn_count": 20,
                "total_chars": 90_000,
                "tail_turns": (("assistant", "o" * 39_000),),
            },
            {
                "cli": "agy",
                "session_id": "newer-42k",
                "jsonl_mtime": 300.0,
                "turn_count": 5,
                "total_chars": 42_000,
                "tail_turns": (("assistant", "n" * 39_000),),
            },
        ]
        best_sat, _ = rp_mod.select_cold_start_prior_candidate(
            cands_sat, max_chars=200_000, preferred_cli="claude"
        )
        self.assertEqual(best_sat["session_id"], "newer-42k")

        # 3) Near-saturated same 1K bucket (39_400 vs 39_900) picks newer mtime
        cands_bucket = [
            {
                "cli": "codex",
                "session_id": "older-39900",
                "jsonl_mtime": 100.0,
                "turn_count": 4,
                "total_chars": 39_900,
                "tail_turns": (("assistant", "a" * 39_000),),
            },
            {
                "cli": "claude",
                "session_id": "newer-39400",
                "jsonl_mtime": 200.0,
                "turn_count": 4,
                "total_chars": 39_400,
                "tail_turns": (("assistant", "b" * 39_000),),
            },
        ]
        best_b, _ = rp_mod.select_cold_start_prior_candidate(cands_bucket, max_chars=200_000)
        self.assertEqual(best_b["session_id"], "newer-39400")

        # 4) Small window W=30_000 (eff_cap=15_000): 16K newer ties 35K older in bucket 15 -> newer wins
        cands_small_w = [
            {"cli": "codex", "session_id": "old-35k", "jsonl_mtime": 100.0, "turn_count": 4, "total_chars": 35_000, "tail_turns": (("user", "a" * 10000),)},
            {"cli": "agy", "session_id": "new-16k", "jsonl_mtime": 200.0, "turn_count": 4, "total_chars": 16_000, "tail_turns": (("user", "b" * 10000),)},
        ]
        best_sw, _ = rp_mod.select_cold_start_prior_candidate(cands_small_w, max_chars=30_000)
        self.assertEqual(best_sw["session_id"], "new-16k")

        # 5) W=0 returns (None, top5) for Layer 1 hotwords without Layer 2 selection
        best_zero, top5_zero = rp_mod.select_cold_start_prior_candidate(cands_small_w, max_chars=0)
        self.assertIsNone(best_zero)
        self.assertEqual(len(top5_zero), 2)

    def test_agy_cli_sqlite_wal_multi_ws_subagent_double_check_and_lock_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = home / "repos" / "repo-a"
            repo_b = home / "repos" / "repo-b"
            repo_a.mkdir(parents=True, exist_ok=True)
            repo_b.mkdir(parents=True, exist_ok=True)
            cli_root = home / ".gemini" / "antigravity-cli"
            cli_root.mkdir(parents=True, exist_ok=True)
            db_path = cli_root / "conversation_summaries.db"
            now = time.time()

            # Write transcripts under antigravity-cli/brain/
            _write_agy_jsonl(home, str(repo_a), "cid-root-wal", _make_rich_turns("WalRootAlpha", pairs=2, pad_chars=1200), mtime=now - 20)
            _write_agy_jsonl(home, str(repo_a), "cid-sub-no-parent", _make_rich_turns("FakeRootSub", pairs=2, pad_chars=1200), subagent=True, mtime=now - 5)
            _write_agy_jsonl(home, str(repo_a), "cid-db-child", _make_rich_turns("DbChild", pairs=2, pad_chars=1200), mtime=now - 10)
            _write_agy_jsonl(home, str(repo_a), "cid-remote-first", _make_rich_turns("RemoteFirst", pairs=2, pad_chars=1200), mtime=now - 15)
            # Also create an IDE DB entry under ~/.gemini/antigravity to verify strict CLI/IDE isolation
            _write_agy_jsonl(home, str(repo_a), "cid-ide-only", _make_rich_turns("IdeOnlyLeak", pairs=2, pad_chars=1200), ide=True, mtime=now - 2)

            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE conversation_summaries ("
                "conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, '', 0, '', '')",
                ("cid-sub-no-parent", json.dumps([repo_a.as_uri()])),
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, 'parent-1', 1, '', '')",
                ("cid-db-child", json.dumps([repo_a.as_uri()])),
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, '', 0, '', '')",
                ("cid-remote-first", json.dumps([f"ssh-remote://box{repo_a}", repo_a.as_uri()])),
            )
            conn.commit()
            # Keep an uncheckpointed WAL commit for multi-workspace [repo_a, repo_b]
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, '', 0, '', '')",
                ("cid-root-wal", json.dumps([repo_a.as_uri(), repo_b.as_uri()])),
            )
            conn.commit()

            try:
                # 1) WAL-visible root found for repo_a; subagent double-checked out; remote-first rejected; IDE isolated
                res_a = rp_mod.discover_cli_prior_sessions_with_status(str(repo_a), home=home, wsl=False)
                self.assertEqual(res_a.status, "complete")
                self.assertEqual([c["session_id"] for c in res_a.candidates], ["cid-root-wal"])

                # 2) Multi-workspace takes FIRST workspace_uris only: repo_b must NOT match cid-root-wal!
                res_b = rp_mod.discover_cli_prior_sessions_with_status(str(repo_b), home=home, wsl=False)
                self.assertEqual(res_b.status, "complete")
                self.assertEqual(res_b.candidates, [])
            finally:
                conn.close()

            # 3) Missing optional columns in conversation_summaries still works cleanly
            db_path.unlink()
            for suffix in ("-wal", "-shm"):
                p_extra = Path(str(db_path) + suffix)
                if p_extra.exists():
                    p_extra.unlink()
            conn_min = sqlite3.connect(str(db_path))
            conn_min.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT)")
            conn_min.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?)",
                ("cid-root-wal", json.dumps([repo_a.as_uri()])),
            )
            conn_min.commit()
            conn_min.close()
            res_min = rp_mod.discover_cli_prior_sessions_with_status(str(repo_a), home=home, wsl=False)
            self.assertEqual(res_min.status, "complete")
            self.assertIn("cid-root-wal", [c["session_id"] for c in res_min.candidates])

            # 4) SQLite busy/locked -> transient_error: does NOT poison 60s cache, retries after cooldown,
            #    and on SSH remote omits etag once on retry without tripping breaker!
            cur_sid = "aaaa1111-bbbb-2222-cccc-333333333333"
            cur_path = _write_claude_jsonl(home, str(repo_a), cur_sid, [("user", "hi")], mtime=now - 1)
            tracker = SessionTracker(
                home_dir=home, proc_root=None, env={"HOME": str(home)}, cold_start_fallback="auto"
            )
            tracker.prior_retry_cooldown_sec = 0.0
            try:
                # 4a) Single-side SQLite lock -> status is transient_error, 60s cache stays empty (0 entries),
                #     healthy IDE-side candidates are still returned for temporary Layer 1 use.
                with patch("sqlite3.connect", side_effect=sqlite3.OperationalError("database is locked")):
                    status_out: list[str] = []
                    locked_cands = tracker._get_prior_candidates_cached(str(repo_a), scope="cli", status_out=status_out)
                    self.assertEqual(status_out, ["transient_error"])
                    self.assertEqual(len(tracker._prior_cache), 0)
                    self.assertIn("cid-ide-only", [c["session_id"] for c in locked_cands])

                # 4b) CLI side transient_error during local sync -> healthy IDE Layer 1 hotwords surface,
                #     but Layer 2 is NOT frozen, 60s cache stays empty, and retry is scheduled.
                with patch(
                    "agent_voice_input.session_ctx.discover_cli_prior_sessions",
                    side_effect=lambda *a, **kw: (kw["status_out"].append("transient_error") if kw.get("status_out") is not None else None) or [],
                ):
                    snap_transient = tracker.sync_session(
                        SessionMatch(cli="claude", session_id=cur_sid, jsonl_path=str(cur_path), cwd=str(repo_a))
                    )
                    self.assertIn("IdeOnlyLeakController", snap_transient.hotwords)
                    st_local = tracker.get_state(f"claude:{cur_sid}")
                    self.assertIsNotNone(st_local)
                    self.assertFalse(st_local.cold_start_prior_checked)
                    self.assertEqual(st_local.cold_start_prior_chunk, "")
                    self.assertFalse(st_local.cold_start_prior_hotwords_checked)
                    self.assertTrue(st_local.cold_start_prior_needs_retry)
                    self.assertEqual(len(tracker._prior_cache), 0)

                # 4c) Once lock clears, next sync retries cleanly, merges CLI + IDE priors, populates
                #     the unified 60s cache, and freezes the winning same-cwd candidate!
                snap_recovered = tracker.sync_session(
                    SessionMatch(cli="claude", session_id=cur_sid, jsonl_path=str(cur_path), cwd=str(repo_a))
                )
                st_local2 = tracker.get_state(f"claude:{cur_sid}")
                self.assertTrue(st_local2.cold_start_prior_checked)
                self.assertTrue(st_local2.cold_start_prior_hotwords_checked)
                self.assertFalse(st_local2.cold_start_prior_needs_retry)
                self.assertEqual(len(tracker._prior_cache), 1)
                self.assertIn("IdeOnlyLeakController", snap_recovered.hotwords)
                self.assertIn("WalRootAlphaController", snap_recovered.hotwords)
                self.assertIn("IdeOnlyLeak", st_local2.cold_start_prior_chunk)

                # SSH remote v2 retry: transient_error returns ok=True (no breaker trip) and omits etag once on retry!
                hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
                rem_tracker = SessionTracker(
                    home_dir=home,
                    proc_root=None,
                    env={"HOME": str(home)},
                    remote_cfg=RemoteConfig(hosts=(hcfg,)),
                    cold_start_fallback="auto",
                )
                rem_tracker.prior_retry_cooldown_sec = 0.0
                try:
                    resp_busy = {
                        "ok": True,
                        "v": 2,
                        "not_modified": False,
                        "etag": "etag-1",
                        "cli": "claude",
                        "session_id": cur_sid,
                        "cwd": str(repo_a),
                        "turns": [["user", "hi"]],
                        "prior_turns": [],
                        "prior_hotwords": [],
                        "prior_scan_status": "transient_error",
                        "evicted_chunks": 0,
                        "compaction_count": 0,
                    }
                    rem_st = rem_tracker._apply_remote_probe_response(hcfg, resp_busy, req_max_chars=200_000)
                    self.assertIsNotNone(rem_st)
                    self.assertTrue(rem_st.cold_start_prior_needs_retry)
                    self.assertFalse(rem_st.cold_start_prior_checked)

                    # Next remote request omits etag & prior_checked_session_id so remote re-runs discovery!
                    req_retry, _ = rem_tracker._build_remote_req_and_key(
                        hcfg, effective_title=f"claude [#{cur_sid[:8]}]", cwd_hint=str(repo_a), include_git_info=False
                    )
                    self.assertEqual(req_retry["v"], 2)
                    self.assertEqual(req_retry["etag"], "")
                    self.assertEqual(req_retry["prior_checked_session_id"], "")

                    # After retry succeeds with complete status, etag resumes normally!
                    resp_ok = {
                        **resp_busy,
                        "prior_turns": [["assistant", "WalRootAlpha recovered context"]],
                        "prior_hotwords": ["WalRootAlpha"],
                        "prior_scan_status": "complete",
                    }
                    rem_st2 = rem_tracker._apply_remote_probe_response(hcfg, resp_ok, req_max_chars=200_000)
                    self.assertFalse(rem_st2.cold_start_prior_needs_retry)
                    self.assertTrue(rem_st2.cold_start_prior_checked)
                    self.assertIn("WalRootAlpha", rem_st2.cold_start_prior_chunk)

                    req_after, _ = rem_tracker._build_remote_req_and_key(
                        hcfg, effective_title=f"claude [#{cur_sid[:8]}]", cwd_hint=str(repo_a), include_git_info=False
                    )
                    self.assertEqual(req_after["etag"], "etag-1")
                    self.assertEqual(req_after["prior_checked_session_id"], cur_sid)
                finally:
                    rem_tracker.close()
            finally:
                tracker.close()

    def test_subagent_flood_breaks_old_48_100_caps_fingerprint_cache_and_scan_limits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "flood-repo"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()

            # 1) 115 newest non-CLI Codex rollouts + 1 older real CLI root -> breaks old 100 cap!
            _write_codex_jsonl(
                home, str(repo), "codex-real-116", _make_rich_turns("CodexReal116", pairs=2, pad_chars=1000),
                date_path="2026/11/10", mtime=now - 5000, source="cli"
            )
            for i in range(115):
                _write_codex_jsonl(
                    home, str(repo), f"codex-exec-{i:03d}", [("user", "exec")],
                    date_path="2026/11/20", mtime=now - 10 - i, source="exec"
                )

            # 2) 60 newest AGY subagents (no DB, fallback brain/ scan) + 1 older real AGY root -> breaks old 48 cap!
            _write_agy_jsonl(
                home, str(repo), "agy-real-61", _make_rich_turns("AgyReal61", pairs=2, pad_chars=1000),
                mtime=now - 4000, subagent=False
            )
            for i in range(60):
                _write_agy_jsonl(
                    home, str(repo), f"agy-sub-{i:03d}", [("user", "sub")],
                    mtime=now - 10 - i, subagent=True
                )

            res = rp_mod.discover_cli_prior_sessions_with_status(str(repo), home=home, wsl=False)
            self.assertEqual(res.status, "complete")
            found_sids = {c["session_id"] for c in res.candidates}
            self.assertEqual(found_sids, {"codex-real-116", "agy-real-61"})

            # 3) Entry cap & meta byte cap trigger scan_incomplete cleanly
            res_entries = rp_mod.discover_cli_prior_sessions_with_status(
                str(repo), home=home, wsl=False, max_entries_per_source=10
            )
            self.assertEqual(res_entries.status, "scan_incomplete")

            res_bytes = rp_mod.discover_cli_prior_sessions_with_status(
                str(repo), home=home, wsl=False, max_meta_bytes=128
            )
            self.assertEqual(res_bytes.status, "scan_incomplete")

            # 4) Single-file fingerprint cache (max 64 entries) caches negative & positive results and invalidates on change
            from agent_voice_input.session_ctx import _PriorFileFingerprintCache

            fcache = _PriorFileFingerprintCache(max_entries=64)
            with patch.object(rp_mod, "_clean_jsonl_file", wraps=rp_mod._clean_jsonl_file) as spy_clean:
                r1 = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, wsl=False, file_cache=fcache
                )
                self.assertEqual(r1.status, "complete")
                self.assertEqual(spy_clean.call_count, 2)
                self.assertLessEqual(len(fcache), 64)

                # Second discovery with unchanged files reuses cached slim candidates (0 extra _clean_jsonl_file calls)
                r2 = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, wsl=False, file_cache=fcache
                )
                self.assertEqual(r2.status, "complete")
                self.assertEqual({c["session_id"] for c in r2.candidates}, {"codex-real-116", "agy-real-61"})
                self.assertEqual(spy_clean.call_count, 2)

                # Mutating a cached file's content/size invalidates its fingerprint and triggers re-clean
                agy_p = home / ".gemini" / "antigravity-cli" / "brain" / "agy-real-61" / ".system_generated" / "logs" / "transcript_full.jsonl"
                with open(agy_p, "a", encoding="utf-8") as af:
                    af.write(json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "NewTokenAfterEdit"}) + "\n")
                r3 = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, wsl=False, file_cache=fcache
                )
                self.assertEqual(spy_clean.call_count, 3)
                agy_cand = [c for c in r3.candidates if c["session_id"] == "agy-real-61"][0]
                self.assertTrue(any("NewTokenAfterEdit" in t for _, t in agy_cand["tail_turns"]))


class TestCompactionMCUpgradeCommit2(unittest.TestCase):
    def test_apply_compaction_thresholds_dedup_window_and_consecutive_empty_no_nesting(self) -> None:
        pre = [
            ("user", "继续"),
            ("assistant", "First real reply AlphaStep1 " + ("a" * 3000)),
            ("user", "Refactor parser BetaStep2 " + ("b" * 3000)),
            ("assistant", "Done refactoring GammaStep3 " + ("c" * 3000)),
            ("user", "继续"),
        ]

        # 1) c == 6000 (rich threshold) -> NO rescue, mc_rescue_len == 0
        rich_seed = [("assistant", "S" * 6000)]
        t_rich, r_rich, s_rich = rp_mod.apply_compaction(pre, 0, 0, rich_seed)
        self.assertEqual((r_rich, s_rich), (0, 1))
        self.assertEqual(t_rich, rich_seed)

        # 2) c == 5999 (thin threshold) -> rescues real tail ahead of seed
        thin_seed = [("assistant", "S" * 5999)]
        t_thin, r_thin, s_thin = rp_mod.apply_compaction(pre, 0, 0, thin_seed)
        self.assertEqual(s_thin, 1)
        self.assertEqual(r_thin, len(pre))
        self.assertEqual(t_thin[-1], thin_seed[0])
        self.assertEqual(t_thin[:-1], pre)

        # 3) Bounded tail-window 1:1 dedup: keeps earlier "继续" while dropping boundary-replayed "继续"
        dedup_seed = [("assistant", "Short summary"), ("user", "继续")]
        t_dedup, r_dedup, s_dedup = rp_mod.apply_compaction(pre, 0, 0, dedup_seed)
        self.assertEqual(s_dedup, 2)
        self.assertEqual(t_dedup[0], ("user", "继续"))  # earlier real "继续" preserved!
        self.assertEqual(t_dedup[-2:], dedup_seed)
        self.assertEqual(sum(1 for t in t_dedup if t == ("user", "继续")), 2)

        # 4) Rich summary -> new turn -> empty compaction: old rich summary is excluded (no summary nesting!)
        after_rich = t_rich + [("user", "RealPostRichTurn")]
        t_no_nest, r_nn, s_nn = rp_mod.apply_compaction(after_rich, r_rich, s_rich, [])
        self.assertEqual((r_nn, s_nn), (1, 0))
        self.assertEqual(t_no_nest, [("user", "RealPostRichTurn")])

        # 5) Thin summary -> new turn -> second empty compaction: old thin summary stripped, real tail + new turn kept
        after_thin = t_thin + [("user", "RealPostThinTurn")]
        t_thin2, r_t2, s_t2 = rp_mod.apply_compaction(after_thin, r_thin, s_thin, [])
        self.assertEqual(s_t2, 0)
        self.assertFalse(any(t[1] == "S" * 5999 for t in t_thin2))
        self.assertEqual(t_thin2[-1], ("user", "RealPostThinTurn"))
        self.assertIn(("user", "继续"), t_thin2)

        # 6) Consecutive empty compactions with >40K history: 2nd empty with 0 new turns is byte-identical!
        big_hist = [("user" if i % 2 == 0 else "assistant", f"turn-{i:02d} " + ("x" * 4000)) for i in range(20)]
        e1_turns, e1_r, e1_s = rp_mod.apply_compaction(big_hist, 0, 0, [])
        self.assertEqual(e1_s, 0)
        self.assertGreater(e1_r, 0)
        self.assertLessEqual(len(rp_mod.format_prior_turns_body(e1_turns, max_chars=50_000)), 40_000)

        e2_turns, e2_r, e2_s = rp_mod.apply_compaction(e1_turns, e1_r, e1_s, [])
        self.assertEqual((e2_turns, e2_r, e2_s), (e1_turns, e1_r, e1_s))

        # 7) Single >40K real turn is tail-truncated to 40K instead of dropped empty
        huge_single = [("assistant", "HEAD_" + ("M" * 55_000) + "_END")]
        hs_turns, hs_r, hs_s = rp_mod.apply_compaction(huge_single, 0, 0, [])
        self.assertEqual((hs_r, hs_s), (1, 0))
        self.assertTrue(hs_turns[0][1].endswith("_END"))
        self.assertEqual(len(hs_turns[0][1]), 40_000 - 12)

    def test_agy_compaction_rich_no_rescue_vs_empty_checkpoint_40k_rescue_and_double_empty(self) -> None:
        # Strict distinction between "" (empty CHECKPOINT) and None (normal record)
        self.assertIsNone(
            rp_mod._extract_agy_compaction_summary({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "hi"})
        )
        self.assertEqual(
            rp_mod._extract_agy_compaction_summary(
                {
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "content": "# Resuming from a compaction\nprogress summary below:\n\n# Subagents\nnoise",
                }
            ),
            "",
        )

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "agy-mc"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            # Prior session so we can also confirm prior retires on empty compaction
            _write_claude_jsonl(home, str(repo), "prior-agy-mc", _make_rich_turns("PriorAgyMc"), mtime=now - 200)

            cid = "12345678-aaaa-4bbb-8ccc-111122223333"
            logs = home / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            jf = logs / "transcript_full.jsonl"

            # Start with 2 real turns (cold-start attaches prior)
            initial_lines = [
                json.dumps({"source": "SYSTEM", "type": "SYSTEM_PROMPT", "content": f"Command Working Directory: {repo}"}),
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>RealAgyTurn1 " + ("a" * 2000) + "</USER_REQUEST>"}),
                json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "RealAgyReply1 " + ("b" * 2000)}),
            ]
            jf.write_text("\n".join(initial_lines) + "\n", encoding="utf-8")

            tracker = SessionTracker(home_dir=home, proc_root=None, env={"HOME": str(home)}, cold_start_fallback="auto")
            try:
                match = SessionMatch(cli="agy", session_id=cid, jsonl_path=str(jf), cwd=str(repo))
                snap1 = tracker.sync_session(match, include_git_info=False)
                self.assertIsNotNone(snap1)
                st = tracker.get_state(snap1.session_key)
                self.assertTrue(st.cold_start_prior_chunk)

                # Append empty CHECKPOINT (content becomes "" after stripping preamble + # Subagents)
                empty_cp = json.dumps(
                    {
                        "source": "SYSTEM",
                        "type": "CHECKPOINT",
                        "content": "# Resuming from a compaction\nprogress summary below:\n\n# Subagents\nonly noise",
                    }
                )
                with open(jf, "a", encoding="utf-8") as f:
                    f.write(empty_cp + "\n")
                snap2 = tracker.sync_session(match, include_git_info=False)
                self.assertTrue(st.cold_start_prior_retired)
                self.assertEqual(st.cold_start_prior_chunk, "")
                self.assertEqual(st.mc_rescue_len, 2)
                self.assertEqual(st.mc_seed_len, 0)
                self.assertEqual(len(snap2.clean_turns), 2)
                self.assertTrue(any("RealAgyTurn1" in t for _, t in snap2.clean_turns))

                # Second empty CHECKPOINT with no new turns -> byte-identical, no growth
                with open(jf, "a", encoding="utf-8") as f:
                    f.write(empty_cp + "\n")
                snap3 = tracker.sync_session(match, include_git_info=False)
                self.assertEqual(snap3.clean_turns, snap2.clean_turns)

                # Rich CHECKPOINT (>= 6000 chars) -> no rescue, old turns cleared
                rich_cp = json.dumps(
                    {
                        "source": "SYSTEM",
                        "type": "CHECKPOINT",
                        "content": "# Resuming from a compaction\nprogress summary below:\n" + ("R" * 6200),
                    }
                )
                with open(jf, "a", encoding="utf-8") as f:
                    f.write(rich_cp + "\n")
                snap4 = tracker.sync_session(match, include_git_info=False)
                self.assertEqual(st.mc_rescue_len, 0)
                self.assertEqual(st.mc_seed_len, 1)
                self.assertEqual(len(snap4.clean_turns), 1)
                self.assertEqual(snap4.clean_turns[0], ("assistant", "R" * 6200))
            finally:
                tracker.close()

    def test_codex_compaction_encrypted_zero_thin_2900_same_batch_and_stream_switch_pop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "codex-mc"
            repo.mkdir(parents=True, exist_ok=True)
            cx_sid = "0196cccc-1111-7000-8000-000000000077"
            cx_dir = home / ".codex" / "sessions" / "2026" / "11" / "20"
            cx_dir.mkdir(parents=True, exist_ok=True)
            jf = cx_dir / f"rollout-2026-11-20-{cx_sid}.jsonl"

            # Batch 1: session_meta + real item_completed turns + encrypted-only compaction + post-compact turn in ONE batch!
            # Verifies pre-compaction pool comes from active stream and batch-end does NOT overwrite rescued tail!
            batch1 = [
                {"type": "session_meta", "payload": {"id": cx_sid, "source": "cli", "cwd": str(repo)}},
                {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "继续"}]}}},
                {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "content": [{"type": "text", "text": "CodexWorkA " + ("w" * 2000)}]}}},
                {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "继续"}]}}},
                {
                    "type": "compacted",
                    "payload": {
                        "message": "",
                        "replacement_history": [
                            {"type": "compaction", "encrypted_content": "ENC_BLOB_1"},
                            {"type": "compaction", "encrypted_content": "ENC_BLOB_2"},
                        ],
                    },
                },
                {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "content": [{"type": "text", "text": "AfterEncryptedCompact"}]}}},
            ]
            jf.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in batch1) + "\n", encoding="utf-8")

            tracker = SessionTracker(home_dir=home, proc_root=None, env={"HOME": str(home)})
            try:
                match = SessionMatch(cli="codex", session_id=cx_sid, jsonl_path=str(jf), cwd=str(repo))
                snap1 = tracker.sync_session(match, include_git_info=False)
                st = tracker.get_state(snap1.session_key)
                self.assertEqual(st.mc_rescue_len, 3)
                self.assertEqual(st.mc_seed_len, 0)
                self.assertEqual(
                    list(snap1.clean_turns),
                    [
                        ("user", "继续"),
                        ("assistant", "CodexWorkA " + ("w" * 2000)),
                        ("user", "继续"),
                        ("assistant", "AfterEncryptedCompact"),
                    ],
                )

                # Batch 2: 2.9K thin compaction whose retained_context replays "继续" + new summary,
                # followed by stream-switch item_completed duplicating the last seed turn (tests mc_seed_len pop maintenance!).
                thin_summary = "Thin2900Summary " + ("t" * 2880)
                batch2 = [
                    {
                        "type": "compacted",
                        "payload": {
                            "message": thin_summary,
                            "retained_context": {
                                "user_messages": [{"order": 1, "text": "继续"}],
                            },
                            "replacement_history": [],
                        },
                    },
                    # First item_completed matches the last seed item ("user", "继续") -> pops it & decrements mc_seed_len!
                    {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "继续"}]}}},
                    {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "content": [{"type": "text", "text": "AfterThinReply"}]}}},
                ]
                with open(jf, "a", encoding="utf-8") as f:
                    f.write("\n".join(json.dumps(r, ensure_ascii=False) for r in batch2) + "\n")
                snap2 = tracker.sync_session(match, include_git_info=False)
                # Earlier "继续" preserved, boundary "继续" deduped, seed ("assistant", thin_summary) retained,
                # and popped ("user", "继续") moved from seed to real post-compact turns so mc_seed_len == 1!
                self.assertEqual(st.mc_seed_len, 1)
                self.assertEqual(snap2.clean_turns[0], ("user", "继续"))
                self.assertEqual(snap2.clean_turns[-2:], (("user", "继续"), ("assistant", "AfterThinReply")))

                # Batch 3: another empty compaction strips thin_summary cleanly (proving mc_seed_len was maintained!)
                with open(jf, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "compacted", "payload": {"message": "", "replacement_history": []}}) + "\n")
                snap3 = tracker.sync_session(match, include_git_info=False)
                self.assertFalse(any("Thin2900Summary" in t for _, t in snap3.clean_turns))
                self.assertEqual(snap3.clean_turns[-2:], (("user", "继续"), ("assistant", "AfterThinReply")))
            finally:
                tracker.close()

    def test_claude_compaction_same_batch_cross_eof_unpaired_boundary_and_double_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "claude-mc"
            repo.mkdir(parents=True, exist_ok=True)
            cl_sid = "22334455-6666-4777-8888-9999aaaabbbb"
            pdir = home / ".claude" / "projects" / rp_mod.encode_claude_project_dir(str(repo))[0]
            pdir.mkdir(parents=True, exist_ok=True)
            jf = pdir / f"{cl_sid}.jsonl"

            # 1) Cross-EOF split between compact_boundary and rich isCompactSummary (with progress/sidechain in between)
            jf.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "user", "sessionId": cl_sid, "cwd": str(repo), "isSidechain": False, "message": {"role": "user", "content": "PreTurn1"}}),
                        json.dumps({"type": "assistant", "sessionId": cl_sid, "cwd": str(repo), "isSidechain": False, "message": {"role": "assistant", "content": "PreReply1"}}),
                        json.dumps({"type": "system", "subtype": "compact_boundary", "isSidechain": False}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            tracker = SessionTracker(home_dir=home, proc_root=None, env={"HOME": str(home)})
            try:
                match = SessionMatch(cli="claude", session_id=cl_sid, jsonl_path=str(jf), cwd=str(repo))
                snap_mid = tracker.sync_session(match, include_git_info=False)
                st = tracker.get_state(snap_mid.session_key)
                self.assertTrue(st.claude_just_compacted)
                self.assertTrue(st.cold_start_prior_retired)
                # Pending boundary holds pre-compaction turns without prematurely clearing
                self.assertEqual(list(snap_mid.clean_turns), [("user", "PreTurn1"), ("assistant", "PreReply1")])

                # Append noise (progress + sidechain) then thin isCompactSummary in next sync
                with open(jf, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "progress", "data": "tick"}) + "\n")
                    f.write(json.dumps({"type": "user", "isSidechain": True, "message": {"role": "user", "content": "sidechain noise"}}) + "\n")
                    f.write(
                        json.dumps(
                            {
                                "type": "user",
                                "isCompactSummary": True,
                                "isSidechain": False,
                                "message": {"role": "user", "content": "ThinClaudeSummary"},
                            }
                        )
                        + "\n"
                    )
                snap_thin = tracker.sync_session(match, include_git_info=False)
                self.assertFalse(st.claude_just_compacted)
                self.assertEqual(st.mc_rescue_len, 2)
                self.assertEqual(st.mc_seed_len, 1)
                self.assertEqual(
                    list(snap_thin.clean_turns),
                    [("user", "PreTurn1"), ("assistant", "PreReply1"), ("assistant", "ThinClaudeSummary")],
                )

                # 2) Unpaired compact_boundary followed across EOF by a real user message -> settles as seed=[] (strips old ThinClaudeSummary!)
                with open(jf, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "system", "subtype": "compact_boundary", "isSidechain": False}) + "\n")
                tracker.sync_session(match, include_git_info=False)
                self.assertTrue(st.claude_just_compacted)

                with open(jf, "a", encoding="utf-8") as f:
                    f.write(
                        json.dumps(
                            {
                                "type": "user",
                                "sessionId": cl_sid,
                                "cwd": str(repo),
                                "isSidechain": False,
                                "message": {"role": "user", "content": "DirectPostBoundaryTurn"},
                            }
                        )
                        + "\n"
                    )
                snap_unpaired = tracker.sync_session(match, include_git_info=False)
                self.assertFalse(st.claude_just_compacted)
                self.assertEqual(
                    list(snap_unpaired.clean_turns),
                    [("user", "PreTurn1"), ("assistant", "PreReply1"), ("user", "DirectPostBoundaryTurn")],
                )

                # 3) Double compact_boundary followed by rich (>=6K) summary
                rich_sum = "RichClaudeSummary " + ("R" * 6000)
                with open(jf, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "system", "subtype": "compact_boundary", "isSidechain": False}) + "\n")
                    f.write(json.dumps({"type": "system", "subtype": "compact_boundary", "isSidechain": False}) + "\n")
                    f.write(
                        json.dumps(
                            {
                                "type": "user",
                                "isCompactSummary": True,
                                "isSidechain": False,
                                "message": {"role": "user", "content": rich_sum},
                            }
                        )
                        + "\n"
                    )
                snap_rich = tracker.sync_session(match, include_git_info=False)
                self.assertFalse(st.claude_just_compacted)
                self.assertEqual(st.mc_rescue_len, 0)
                self.assertEqual(st.mc_seed_len, 1)
                self.assertEqual(list(snap_rich.clean_turns), [("assistant", rich_sum)])
            finally:
                tracker.close()

    def test_three_path_byte_identical_parity_incremental_reread_and_remote_probe(self) -> None:
        from agent_voice_input.session_model import chunk_turns_for_refiner

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "parity-mc"
            repo.mkdir(parents=True, exist_ok=True)
            no_proc = Path(td) / "no_proc"
            no_proc.mkdir(parents=True, exist_ok=True)
            rt_dir = Path(td) / "rt"
            iso_env = {"HOME": str(home), "USERPROFILE": str(home)}

            # Build realistic multi-compaction sequences (AGY requires POSIX fcntl.flock; Claude & Codex run everywhere)
            agy_lock_fd: int | None = None
            cases: list[tuple[str, str, Path, list[str]]] = []
            if os.name != "nt":
                import fcntl

                agy_sid = "aaaa1111-0000-4000-8000-111111111111"
                agy_pres = home / ".gemini" / "antigravity-cli" / "presence"
                agy_pres.mkdir(parents=True, exist_ok=True)
                agy_lock_path = agy_pres / f"{agy_sid}.lock"
                agy_lock_fd = os.open(str(agy_lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(agy_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                agy_logs = home / ".gemini" / "antigravity-cli" / "brain" / agy_sid / ".system_generated" / "logs"
                agy_logs.mkdir(parents=True, exist_ok=True)
                agy_jf = agy_logs / "transcript_full.jsonl"
                agy_lines = [
                    json.dumps({"source": "SYSTEM", "type": "SYSTEM_PROMPT", "content": f"Command Working Directory: {repo}"}),
                    *[
                        json.dumps(
                            {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"<USER_REQUEST>AgyU{i} " + ("u" * 6000) + "</USER_REQUEST>"}
                            if i % 2 == 0
                            else {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"AgyA{i} " + ("a" * 6000)}
                        )
                        for i in range(10)
                    ],
                    json.dumps({"source": "SYSTEM", "type": "CHECKPOINT", "content": "# Resuming from a compaction\nprogress summary below:\n\n# Subagents\nnoise"}),
                    json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>AgyAfterEmpty1</USER_REQUEST>"}),
                    json.dumps({"source": "SYSTEM", "type": "CHECKPOINT", "content": "# Resuming from a compaction\nprogress summary below:\nShortAgySummary"}),
                    json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "AgyFinalAnswer"}),
                ]
                cases.append(("agy", agy_sid, agy_jf, agy_lines))

            cl_sid = "bbbb2222-0000-4000-8000-222222222222"
            cl_dir = home / ".claude" / "projects" / rp_mod.encode_claude_project_dir(str(repo))[0]
            cl_dir.mkdir(parents=True, exist_ok=True)
            cl_jf = cl_dir / f"{cl_sid}.jsonl"
            cl_lines = [
                json.dumps({"type": "user", "sessionId": cl_sid, "cwd": str(repo), "isSidechain": False, "message": {"role": "user", "content": "ClU0 " + ("c" * 3000)}}),
                json.dumps({"type": "assistant", "sessionId": cl_sid, "cwd": str(repo), "isSidechain": False, "message": {"role": "assistant", "content": "ClA0 " + ("d" * 3000)}}),
                json.dumps({"type": "system", "subtype": "compact_boundary", "isSidechain": False}),
                json.dumps({"type": "progress", "data": "ignored"}),
                json.dumps({"type": "user", "isCompactSummary": True, "isSidechain": False, "message": {"role": "user", "content": "ClThinSummary1"}}),
                json.dumps({"type": "user", "sessionId": cl_sid, "cwd": str(repo), "isSidechain": False, "message": {"role": "user", "content": "ClU1"}}),
                json.dumps({"type": "system", "subtype": "compact_boundary", "isSidechain": False}),
                json.dumps({"type": "user", "sessionId": cl_sid, "cwd": str(repo), "isSidechain": False, "message": {"role": "user", "content": "ClU2AfterUnpaired"}}),
            ]

            cx_sid = "cccc3333-0000-4000-8000-333333333333"
            cx_dir = home / ".codex" / "sessions" / "2026" / "11" / "21"
            cx_dir.mkdir(parents=True, exist_ok=True)
            cx_jf = cx_dir / f"rollout-2026-11-21-{cx_sid}.jsonl"
            cx_lines = [
                json.dumps({"type": "session_meta", "payload": {"id": cx_sid, "source": "cli", "cwd": str(repo)}}),
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "继续"}]}}),
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "CxResp1 " + ("r" * 4000)}]}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "继续"}]}}}),
                json.dumps({"type": "compacted", "payload": {"message": "CxThinSummary", "retained_context": {"user_messages": [{"order": 1, "text": "继续"}]}, "replacement_history": []}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "继续"}]}}}),
                json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "content": [{"type": "text", "text": "CxFinal"}]}}}),
            ]

            cases.extend(
                [
                    ("claude", cl_sid, cl_jf, cl_lines),
                    ("codex", cx_sid, cx_jf, cx_lines),
                ]
            )

            try:
                for cli, sid, jf, lines in cases:
                    inc_tracker = SessionTracker(home_dir=home, runtime_dir=rt_dir, proc_root=None, env=iso_env)
                    full_tracker = SessionTracker(home_dir=home, runtime_dir=rt_dir, proc_root=None, env=iso_env)
                    try:
                        match = SessionMatch(cli=cli, session_id=sid, jsonl_path=str(jf), cwd=str(repo))
                        # Path 1: Local incremental line-by-line ingestion (crosses every possible EOF boundary!)
                        jf.write_text("", encoding="utf-8")
                        snap_inc = None
                        for ln in lines:
                            with open(jf, "a", encoding="utf-8") as f:
                                f.write(ln + "\n")
                            snap_inc = inc_tracker.sync_session(match, include_git_info=False)
                        assert snap_inc is not None

                        # Path 2: Fresh tracker full reread (simulates daemon restart)
                        snap_full = full_tracker.sync_session(match, include_git_info=False)
                        assert snap_full is not None

                        # Path 3: Remote probe stateless _clean_jsonl_file & run_probe
                        probe_turns, _, _ = rp_mod._clean_jsonl_file(cli, str(jf), home=home)
                        probe_resp = rp_mod.run_probe(
                            {
                                "v": 2,
                                "token": sid,
                                "cli": cli,
                                "explicit_cli": True,
                                "include_git": False,
                                "cold_start_fallback": "off",
                            },
                            env=iso_env,
                            home_dir=home,
                            proc_root=no_proc,
                        )
                        self.assertTrue(probe_resp["ok"], f"{cli} run_probe failed: {probe_resp}")
                        run_probe_turns = [(r, t) for r, t in probe_resp["turns"]]

                        inc_turns = list(snap_inc.clean_turns)
                        full_turns = list(snap_full.clean_turns)
                        self.assertEqual(inc_turns, full_turns, f"{cli}: incremental vs reread mismatch")
                        self.assertEqual(inc_turns, probe_turns, f"{cli}: incremental vs _clean_jsonl_file mismatch")
                        self.assertEqual(inc_turns, run_probe_turns, f"{cli}: incremental vs run_probe mismatch")
                        self.assertEqual(
                            chunk_turns_for_refiner(inc_turns),
                            chunk_turns_for_refiner(run_probe_turns),
                            f"{cli}: refiner chunks mismatch",
                        )
                    finally:
                        inc_tracker.close()
                        full_tracker.close()
            finally:
                if agy_lock_fd is not None:
                    os.close(agy_lock_fd)


class TestCommit3PositiveEvidenceAndZeroTurnHandoff(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, val in (
            ("agent_voice_input.session_ctx._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_registry._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_discovery.ps_proc_info_with_start", None),
        ):
            p = patch(target, return_value=val)
            p.start()
            self.addCleanup(p.stop)
    """Commit 3: positive-evidence anti-misbind, tmux pane cwd priority, empty ACP key, and 0th->1st handoff."""

    @staticmethod
    def _write_fake_linux_proc(
        proc_root: Path,
        pid: int,
        *,
        comm: str,
        cwd: str,
        cmdline: list[str],
        btime: int = 1_700_000_000,
        start_offset_sec: int = 1000,
        ppid: int = 1,
        fds: dict[str, str] | None = None,
        create_cwd_symlink: bool = True,
    ) -> Path:
        proc_root.mkdir(parents=True, exist_ok=True)
        (proc_root / "stat").write_text(f"cpu 0 0 0 0\nbtime {btime}\n", encoding="utf-8")
        pdir = proc_root / str(pid)
        (pdir / "fd").mkdir(parents=True, exist_ok=True)
        (pdir / "comm").write_text(comm + "\n", encoding="utf-8")
        (pdir / "cmdline").write_bytes(b"\x00".join(s.encode("utf-8") for s in cmdline) + b"\x00")
        clk = 100
        try:
            clk = int(os.sysconf("SC_CLK_TCK"))
        except (AttributeError, OSError, ValueError):
            clk = 100
        start_ticks = int(start_offset_sec * clk)
        # Fields after '(comm)': state(0), ppid(1), ..., starttime(19)
        after = ["S", str(ppid)] + ["0"] * 17 + [str(start_ticks), "0"]
        (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(after) + "\n", encoding="utf-8")
        if create_cwd_symlink:
            os.symlink(cwd, pdir / "cwd")
        for fd_name, target in (fds or {}).items():
            os.symlink(target, pdir / "fd" / fd_name)
        return pdir

    def test_ps_etime_parsing_and_proc_start_time(self) -> None:
        from agent_voice_input import session_discovery as sdisc

        self.assertEqual(sdisc._parse_ps_etime_seconds("05:12"), 312.0)
        self.assertEqual(sdisc._parse_ps_etime_seconds("01:02:03"), 3723.0)
        self.assertEqual(sdisc._parse_ps_etime_seconds("2-03:04:05"), 2 * 86400 + 3 * 3600 + 245.0)
        self.assertIsNone(sdisc._parse_ps_etime_seconds("not-etime"))

        rows, starts = sdisc._parse_ps_table_with_start(
            " 101 1 S+ ttys001 00:30 codex\n"
            " 102 1 S+ ttys002 /usr/local/bin/claude\n",
            now=2000.0,
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][4], ["codex"])
        self.assertAlmostEqual(starts[101], 1970.0)
        # Legacy 5-column ps output without etime still parses cleanly
        self.assertEqual(rows[1][4], ["/usr/local/bin/claude"])
        self.assertNotIn(102, starts)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            proc_root = root / "proc"
            pdir = self._write_fake_linux_proc(
                proc_root, 501, comm="claude", cwd=str(repo), cmdline=["claude"],
                btime=1_700_000_000, start_offset_sec=500,
                create_cwd_symlink=(os.name != "nt"),
            )
            self.assertAlmostEqual(
                rp_mod._read_proc_start_time(pdir, proc_root), 1_700_000_500.0, delta=0.5
            )
            # Missing btime gracefully returns 0.0
            (proc_root / "stat").write_text("cpu 0 0 0 0\n", encoding="utf-8")
            self.assertEqual(rp_mod._read_proc_start_time(pdir, proc_root), 0.0)

    def test_codex_observed_fds_without_rollout_is_zero_turn_and_never_binds_stale(self) -> None:
        from agent_voice_input import session_ctx as sc
        from agent_voice_input import session_discovery as sdisc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            repo = root / "repo"
            home.mkdir()
            repo.mkdir()
            old_ts = 1_700_000_100.0
            new_ts = 1_700_001_000.0
            old_rollout = _write_codex_jsonl(
                home, str(repo), "old-cx-sid", [("user", "old codex turn")], mtime=old_ts
            )

            # 1) lsof/fd observed for live Codex PID, NO rollout open -> MUST return None (0th turn)
            with patch.object(
                sdisc, "_query_pids_codex_rollout_paths_status", return_value=([], True)
            ):
                hit = sdisc._find_storage_session_for_cli(
                    "codex",
                    home=home,
                    proc_root=None,
                    eff_cwd=str(repo),
                    window_title="codex",
                    agent_pid=4242,
                    proc_start_ts=new_ts,
                )
            self.assertIsNone(hit)

            # 2) If fds cannot be observed, proc_start_ts - 2s still rejects stale rollout
            with patch.object(
                sdisc, "_query_pids_codex_rollout_paths_status", return_value=([], False)
            ):
                hit_stale = sdisc._find_storage_session_for_cli(
                    "codex",
                    home=home,
                    proc_root=None,
                    eff_cwd=str(repo),
                    window_title="codex",
                    agent_pid=4242,
                    proc_start_ts=new_ts,
                )
            self.assertIsNone(hit_stale)

            # Fresh rollout within [proc_start - 2s, ...) IS accepted when fds unavailable
            fresh_rollout = _write_codex_jsonl(
                home, str(repo), "fresh-cx-sid", [("user", "new codex turn")], mtime=new_ts - 1.5
            )
            with patch.object(
                sdisc, "_query_pids_codex_rollout_paths_status", return_value=([], False)
            ):
                hit_fresh = sdisc._find_storage_session_for_cli(
                    "codex",
                    home=home,
                    proc_root=None,
                    eff_cwd=str(repo),
                    window_title="codex",
                    agent_pid=4242,
                    proc_start_ts=new_ts,
                )
            self.assertIsNotNone(hit_fresh)
            assert hit_fresh is not None
            self.assertEqual(hit_fresh.session_id, "fresh-cx-sid")

            # 3) _darwin_check_unhooked_session_liveness rejects stale Codex when lsof observed without rollout
            tr = SessionTracker(home_dir=home, proc_root=None, env={"HOME": str(home)})
            try:
                old_cand = SessionMatch(
                    cli="codex",
                    session_id="old-cx-sid",
                    jsonl_path=str(old_rollout),
                    cwd=str(repo),
                    jsonl_mtime=old_ts,
                )
                fake_tty_res = (
                    {4242},
                    [(4242, "codex")],
                    False,
                    {4242: new_ts},
                    {4242: ["codex"]},
                    [(4242, 1, "codex", new_ts, ["codex"])],
                )
                with (
                    patch.object(sc, "_list_tty_processes_detailed", return_value=fake_tty_res),
                    patch.object(sc, "_query_pids_codex_rollout_paths_status", return_value=([], True)),
                ):
                    self.assertEqual(
                        tr._darwin_check_unhooked_session_liveness(
                            old_cand, sc.TmuxServerSnapshot(), norm_tty="/dev/ttys905"
                        ),
                        "dead",
                    )
                # When rollout IS open, it returns "live"
                with (
                    patch.object(sc, "_list_tty_processes_detailed", return_value=fake_tty_res),
                    patch.object(
                        sc,
                        "_query_pids_codex_rollout_paths_status",
                        return_value=([_expected_norm_path(fresh_rollout)], True),
                    ),
                ):
                    fresh_cand = SessionMatch(
                        cli="codex",
                        session_id="fresh-cx-sid",
                        jsonl_path=str(fresh_rollout),
                        cwd=str(repo),
                        jsonl_mtime=new_ts,
                    )
                    self.assertEqual(
                        tr._darwin_check_unhooked_session_liveness(
                            fresh_cand, sc.TmuxServerSnapshot(), norm_tty="/dev/ttys905"
                        ),
                        "live",
                    )
            finally:
                tr.close()

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_unhooked_claude_and_remote_positive_evidence_never_bind_stale(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            repo = root / "repo"
            proc_root = root / "proc"
            home.mkdir()
            repo.mkdir()

            btime = 1_700_000_000
            proc_start_ts = float(btime + 1000)
            old_sid = "11111111-1111-4111-8111-111111111111"
            new_sid = "22222222-2222-4222-8222-222222222222"
            old_jf = _write_claude_jsonl(
                home, str(repo), old_sid, [("user", "old claude")], mtime=proc_start_ts - 60.0
            )

            # 1) Local Linux /proc: unhooked live Claude started AFTER old_jf -> MUST NOT bind old_jf
            self._write_fake_linux_proc(
                proc_root, 701, comm="claude", cwd=str(repo), cmdline=["claude"],
                btime=btime, start_offset_sec=1000,
            )
            cands_before = sc.scan_proc_root_sessions(home, proc_root)
            self.assertEqual(cands_before, [])

            # Remote probe with same live Claude + stale file -> returns workspace (remote_cwd_only), NEVER old_sid
            rem_stale = rp_mod.run_probe(
                {"v": 2, "cwd_hint": str(repo), "include_git": False, "cold_start_fallback": "off"},
                env={"HOME": str(home), "AVI_DISABLE_TMUX_PROBE": "1"},
                home_dir=home,
                proc_root=proc_root,
            )
            self.assertTrue(rem_stale["ok"])
            self.assertEqual(rem_stale["cli"], "workspace")
            self.assertEqual(rem_stale["matched_by"], "remote_cwd_only")

            # 2) Explicit --resume <old_sid> IS positive evidence and binds old_sid
            self._write_fake_linux_proc(
                proc_root, 702, comm="claude", cwd=str(repo),
                cmdline=["claude", "--resume", old_sid],
                btime=btime, start_offset_sec=1000,
            )
            cands_resumed = sc.scan_proc_root_sessions(home, proc_root, allowed_pids={702})
            self.assertEqual([c.session_id for c in cands_resumed], [old_sid])

            # 3) Local _scan_nonproc_fallback_sessions & _darwin_check_unhooked_session_liveness honor proc_start_ts - 2s
            fb_filtered = sc._scan_nonproc_fallback_sessions(
                home, (), window_cwd=str(repo), check_pid_alive=False,
                min_mtime_by_cli={"claude": proc_start_ts},
            )
            self.assertEqual(fb_filtered, [])

            tr = SessionTracker(home_dir=home, proc_root=None, env={"HOME": str(home)})
            try:
                old_cl_cand = SessionMatch(
                    cli="claude", session_id=old_sid, jsonl_path=str(old_jf),
                    cwd=str(repo), jsonl_mtime=proc_start_ts - 60.0,
                )
                tr._tls.darwin_ps_starts = {801: proc_start_ts}
                with patch.object(
                    sc, "_query_pids_open_files_and_cwds", return_value=({}, {801: str(repo)})
                ):
                    self.assertEqual(
                        tr._darwin_check_unhooked_session_liveness(
                            old_cl_cand,
                            sc.TmuxServerSnapshot(),
                            rows=[(801, 1, "S+", "/dev/ttys909", ["claude"])],
                        ),
                        "dead",
                    )
            finally:
                tr.close()

            # 4) Once new_jf is written at >= proc_start_ts - 2s, both local & remote bind new_sid!
            _write_claude_jsonl(
                home, str(repo), new_sid, [("user", "brand new claude")], mtime=proc_start_ts - 1.0
            )
            cands_after = sc.scan_proc_root_sessions(home, proc_root, allowed_pids={701})
            self.assertEqual([c.session_id for c in cands_after], [new_sid])

            rem_fresh = rp_mod.run_probe(
                {"v": 2, "cwd_hint": str(repo), "include_git": False, "cold_start_fallback": "off"},
                env={"HOME": str(home), "AVI_DISABLE_TMUX_PROBE": "1"},
                home_dir=home,
                proc_root=proc_root,
            )
            self.assertTrue(rem_fresh["ok"])
            self.assertEqual(rem_fresh["cli"], "claude")
            self.assertEqual(rem_fresh["session_id"], new_sid)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_tmux_pane_current_path_overrides_stale_ghostty_window_cwd(self) -> None:
        from agent_voice_input import daemon_pipeline as dp
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            repo_old = root / "repo_old"
            repo_live = root / "repo_live"
            proc_root = root / "proc"
            home.mkdir()
            repo_old.mkdir()
            repo_live.mkdir()
            (repo_live / "live_service_router.py").write_text("x = 1\n", encoding="utf-8")
            self._write_fake_linux_proc(
                proc_root, 3001, comm="zsh", cwd=str(repo_live), cmdline=["-zsh"],
                btime=1_700_000_000, start_offset_sec=500,
            )

            tmux_snap = sc.TmuxServerSnapshot(
                clients=(
                    sc.TmuxClientInfo(
                        session_id="$0",
                        window_id="@0",
                        pane_id="%5",
                        activity=2000.0,
                        client_tty="/dev/ttys912",
                        client_pid=3000,
                        focused=True,
                        socket_path="/tmp/avi_test.sock",
                    ),
                ),
                panes=(
                    sc.TmuxPaneInfo(
                        pane_id="%5",
                        session_id="$0",
                        window_id="@0",
                        window_active=True,
                        pane_active=True,
                        pane_pid=3001,
                        pane_tty="/dev/ttys913",
                        pane_title="zsh",
                        current_path=str(repo_live),
                        socket_path="/tmp/avi_test.sock",
                    ),
                ),
            )
            tr = SessionTracker(
                home_dir=home,
                proc_root=proc_root,
                env={"HOME": str(home)},
                tmux_probe_fn=lambda: tmux_snap,
            )
            try:
                win = ForegroundWindow(
                    hwnd=10,
                    process="ghostty",
                    bundle_id="com.mitchellh.ghostty",
                    title="tmux",
                    tty="/dev/ttys912",
                    cwd=str(repo_old),  # Stale outer Ghostty CWD!
                    tmux_socket="/tmp/avi_test.sock",
                    tmux_pane="%5",
                )
                st = dp._Stage1State(t_total0=time.monotonic(), win=win)
                dp._resolve_stage1_context(
                    st,
                    cfg=Config(),
                    env={"HOME": str(home)},
                    tracker=tr,
                    platform=None,
                    origin_window=win,
                    window_title_override=None,
                    audio_source="live",
                    explicit_mode="auto",
                    cancel_check=None,
                )
                self.assertIsNone(st.snap)
                self.assertEqual(
                    os.path.realpath(st.workspace_cwd), os.path.realpath(str(repo_live))
                )
                # Plain shell inside tmux pane MUST NOT open 0th-turn Layer 2
                self.assertEqual(st.unbound_prior_chunk, "")
            finally:
                tr.close()

    def test_remote_workspace_pseudo_session_passes_empty_acp_session_key(self) -> None:
        from agent_voice_input import daemon_pipeline as dp

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
            tr = SessionTracker(
                home_dir=home,
                proc_root=None,
                env={"HOME": str(home)},
                remote_cfg=RemoteConfig(hosts=(hcfg,)),
            )
            try:
                ws_st = tr._apply_remote_probe_response(
                    hcfg,
                    {
                        "ok": True,
                        "cli": "workspace",
                        "session_id": "cwd-aabbccddeeff",
                        "cwd": "/srv/work/repo",
                        "matched_by": "remote_cwd_only",
                        "turns": [],
                        "git_status": " M src/gateway.py",
                        "git_hotwords": ["src/gateway.py"],
                        "repo_files": [],
                        "shallow_files": [],
                        "files_included": True,
                        "etag": "e1",
                    },
                )
                from agent_voice_input.session_model import SessionSnapshot

                ws_snap = SessionSnapshot(
                    match=SessionMatch(
                        cli=ws_st.cli,
                        session_id=ws_st.session_id,
                        jsonl_path="",
                        cwd=ws_st.cwd,
                        matched_by="remote_cwd_only",
                        origin="remote",
                        host_name=hcfg.name,
                    ),
                    clean_turns=(),
                    generation=ws_st.generation,
                    git_status=ws_st.remote_git_status,
                    hotwords=tuple(ws_st.remote_git_hotwords),
                    byte_offset=0,
                )

                seen_prep_keys: list[str] = []
                seen_refine_keys: list[str] = []
                seen_git_ctxs: list[str] = []

                class _CaptureRefiner(BaseRefiner):
                    provider_name = "agy"

                    def prepare_session(self, session_key: str = "") -> None:
                        seen_prep_keys.append(session_key)

                    def refine(
                        self,
                        asr_input,
                        *,
                        session_key: str = "",
                        tracker=None,
                        fallback_context: str = "",
                        is_cancelled=None,
                        cancel_token=None,
                        mode: str = "agent",
                        workspace_cwd: str = "",
                        vocabulary_hints: str = "",
                        unbound_prior_chunk: str = "",
                        tail_vocabulary: str = "",
                    ) -> RefinerResult:
                        del vocabulary_hints, unbound_prior_chunk, tail_vocabulary
                        seen_refine_keys.append(session_key)
                        _, git_ctx = build_refiner_context_chunks(
                            Config(),
                            session_key=session_key,
                            tracker=tracker,
                            workspace_cwd=workspace_cwd,
                        )
                        seen_git_ctxs.append(git_ctx)
                        return RefinerResult("update gateway.py", "agy", "m", 1)

                win = ForegroundWindow(process="Terminal", title="dev@devbox: /srv/work/repo")
                with patch.object(tr, "sync_session", return_value=ws_snap):
                    res = run_pipeline_once(
                        _make_voiced_wav(),
                        cfg=Config(refiner=RefinerConfig(provider="agy")),
                        env={"HOME": str(home)},
                        tracker=tr,
                        asr_provider=_CaptureAsr(text="update gateway"),
                        refiner=_CaptureRefiner(),
                        origin_window=win,
                        dry_run=True,
                    )
                self.assertTrue(res.ok)
                self.assertEqual(seen_prep_keys, [""])
                self.assertEqual(seen_refine_keys, [""])
                # Even with empty ACP session_key, remote workspace git_status is still delivered!
                self.assertTrue(any("src/gateway.py" in g for g in seen_git_ctxs))
            finally:
                tr.close()

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_zero_turn_local_cli_layer2_gating_and_byte_identical_handoff_to_turn1(self) -> None:
        from agent_voice_input import daemon_pipeline as dp
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            repo = root / "repo"
            proc_root = root / "proc"
            home.mkdir()
            repo.mkdir()

            btime = 1_700_000_000
            proc_start_ts = float(btime + 2000)

            # Historical prior session in same repo (old mtime < proc_start - 2s)
            prior_sid = "aaaa0000-1111-4222-8333-444444444444"
            _write_claude_jsonl(
                home,
                str(repo),
                prior_sid,
                _make_rich_turns("ZeroTurnPriorKernel", pairs=3, pad_chars=500),
                mtime=proc_start_ts - 600.0,
            )

            # Live tmux pane running a brand-new interactive Claude process (no transcript yet)
            self._write_fake_linux_proc(
                proc_root, 4001, comm="zsh", cwd=str(repo), cmdline=["-zsh"],
                btime=btime, start_offset_sec=1900, ppid=1,
            )
            self._write_fake_linux_proc(
                proc_root, 4002, comm="claude", cwd=str(repo), cmdline=["claude"],
                btime=btime, start_offset_sec=2000, ppid=4001,
            )

            tmux_snap = sc.TmuxServerSnapshot(
                clients=(
                    sc.TmuxClientInfo(
                        session_id="$0",
                        window_id="@0",
                        pane_id="%9",
                        activity=2100.0,
                        client_tty="/dev/ttys920",
                        client_pid=4000,
                        focused=True,
                        socket_path="/tmp/avi_zt.sock",
                    ),
                ),
                panes=(
                    sc.TmuxPaneInfo(
                        pane_id="%9",
                        session_id="$0",
                        window_id="@0",
                        window_active=True,
                        pane_active=True,
                        pane_pid=4001,
                        pane_tty="/dev/ttys921",
                        pane_title="claude",
                        current_path=str(repo),
                        socket_path="/tmp/avi_zt.sock",
                    ),
                ),
            )
            tr = SessionTracker(
                home_dir=home,
                proc_root=proc_root,
                env={"HOME": str(home)},
                tmux_probe_fn=lambda: tmux_snap,
                cold_start_fallback="auto",
            )
            try:
                cfg = Config(refiner=RefinerConfig(provider="agy", cold_start_fallback="auto"))
                win = ForegroundWindow(
                    hwnd=20,
                    process="ghostty",
                    bundle_id="com.mitchellh.ghostty",
                    title="tmux",
                    tty="/dev/ttys920",
                    cwd=str(repo),
                    tmux_socket="/tmp/avi_zt.sock",
                    tmux_pane="%9",
                )

                # 0a) probe_route MUST NOT record pending prior into live tracker handoff cache
                st_probe = dp._Stage1State(t_total0=time.monotonic(), win=win)
                dp._resolve_stage1_context(
                    st_probe,
                    cfg=cfg,
                    env={"HOME": str(home)},
                    tracker=tr,
                    platform=None,
                    origin_window=win,
                    window_title_override=None,
                    audio_source="probe_route",
                    explicit_mode="auto",
                    cancel_check=None,
                )
                self.assertTrue(st_probe.unbound_prior_chunk)
                self.assertEqual(len(tr._pending_priors), 0)

                # 0b) Real 0th utterance: snap=None, session_key="", gets frozen Layer 2 prior block!
                seen_calls: list[tuple[str, list[str]]] = []

                class _BlockCapturingRefiner(BaseRefiner):
                    provider_name = "agy"

                    def refine(
                        self,
                        asr_input,
                        *,
                        session_key: str = "",
                        tracker=None,
                        fallback_context: str = "",
                        is_cancelled=None,
                        cancel_token=None,
                        mode: str = "agent",
                        workspace_cwd: str = "",
                        vocabulary_hints: str = "",
                        unbound_prior_chunk: str = "",
                        tail_vocabulary: str = "",
                    ) -> RefinerResult:
                        blocks, _ = build_refiner_request_blocks(
                            cfg,
                            "hello agent",
                            session_key=session_key,
                            tracker=tracker,
                            fallback_context=fallback_context,
                            mode=mode,
                            workspace_cwd=workspace_cwd,
                            vocabulary_hints=vocabulary_hints,
                            unbound_prior_chunk=unbound_prior_chunk,
                            tail_vocabulary=tail_vocabulary,
                        )
                        seen_calls.append((session_key, blocks))
                        used_p = any(b.startswith("<prior_session_reference") for b in blocks)
                        return RefinerResult("hello agent", "agy", "m", 1, used_prior_session=used_p)

                res0 = run_pipeline_once(
                    _make_voiced_wav(),
                    cfg=cfg,
                    env={"HOME": str(home)},
                    tracker=tr,
                    asr_provider=_CaptureAsr(text="hello agent"),
                    refiner=_BlockCapturingRefiner(),
                    origin_window=win,
                    dry_run=True,
                )
                self.assertTrue(res0.ok)
                self.assertIsNone(res0.session)
                self.assertEqual(res0.ctx_fallback, "prior_session")
                self.assertEqual(len(seen_calls), 1)
                key0, blocks0 = seen_calls[0]
                self.assertEqual(key0, "")  # NEVER fabricate shared ACP key on 0th utterance!
                prior_blk_0 = next(
                    (b for b in blocks0 if b.startswith("<prior_session_reference")), ""
                )
                self.assertIn("ZeroTurnPriorKernel", prior_blk_0)
                self.assertEqual(len(tr._pending_priors), 1)

                # 1) Now 1st utterance arrives: Claude writes its new transcript (new_sid != prior_sid).
                #    Even if another even-newer historical file appears, utterance #1 adopts the exact
                #    frozen pending prior block from utterance #0 (byte-identical HTTP prefix cache)!
                new_sid = "bbbb0000-1111-4222-8333-555555555555"
                _write_claude_jsonl(
                    home,
                    str(repo),
                    new_sid,
                    [("user", "first real prompt"), ("assistant", "first real reply")],
                    mtime=proc_start_ts + 5.0,
                )
                # Write another rival prior to prove pending handoff was adopted instead of re-selecting
                _write_claude_jsonl(
                    home,
                    str(repo),
                    "cccc0000-1111-4222-8333-666666666666",
                    _make_rich_turns("RivalLaterPrior", pairs=4, pad_chars=800),
                    mtime=proc_start_ts - 10.0,
                )
                tr._prior_cache.clear()

                res1 = run_pipeline_once(
                    _make_voiced_wav(),
                    cfg=cfg,
                    env={"HOME": str(home)},
                    tracker=tr,
                    asr_provider=_CaptureAsr(text="hello agent"),
                    refiner=_BlockCapturingRefiner(),
                    origin_window=win,
                    dry_run=True,
                )
                self.assertTrue(res1.ok)
                self.assertIsNotNone(res1.session)
                assert res1.session is not None
                self.assertEqual(res1.session.match.session_id, new_sid)
                key1, blocks1 = seen_calls[1]
                self.assertEqual(key1, f"claude:{new_sid}")
                prior_blk_1 = next(
                    (b for b in blocks1 if b.startswith("<prior_session_reference")), ""
                )
                self.assertEqual(prior_blk_0, prior_blk_1)
                self.assertEqual(len(tr._pending_priors), 0)

                # 2) Pending prior whose source_sid == state_sid MUST NOT be self-adopted
                canon = tr._canonical_prior_cwd(str(repo), is_remote=False)
                self_focus = "tty:/dev/ttys099"
                tr._pending_priors[(self_focus, 777, canon)] = sc._PendingPriorEntry(
                    ts=time.monotonic(),
                    source_sid=prior_sid,
                    prior_chunk="self-prior-should-not-adopt",
                    prior_hotwords=(),
                    body_cap=rp_mod.prior_chunk_body_budget(tr.context_max_chars),
                    focus_id=self_focus,
                    cli="claude",
                    pid=777,
                )
                resumed_match = SessionMatch(
                    cli="claude",
                    session_id=prior_sid,
                    jsonl_path=str(
                        home / ".claude" / "projects" / rp_mod.encode_claude_project_dir(str(repo))[0] / f"{prior_sid}.jsonl"
                    ),
                    cwd=str(repo),
                )
                # Make resumed session short (<4 turns) so it enters prior check path
                _write_claude_jsonl(
                    home, str(repo), prior_sid, [("user", "short resumed")], mtime=proc_start_ts + 20.0
                )
                tr._tls.last_route_evidence = sc.RouteEvidence(
                    resolved_cwd=str(repo), focus_id=self_focus, matched_pid=777
                )
                tr._sync_resolved_match(resumed_match, include_git_info=False)
                st_resumed = tr.get_state(resumed_match.session_key)
                assert st_resumed is not None
                self.assertNotEqual(st_resumed.cold_start_prior_chunk, "self-prior-should-not-adopt")

                # 3) Plain shell & ambiguous multi-CLI terminals MUST NOT get 0th-turn Layer 2
                self.assertEqual(
                    tr.resolve_zero_turn_prior(str(repo), route_evidence=sc.RouteEvidence()),
                    ("", ()),
                )
                self.assertEqual(
                    tr.resolve_zero_turn_prior(
                        str(repo),
                        route_evidence=sc.RouteEvidence(
                            zero_turn_cli="claude", zero_turn_ambiguous=True
                        ),
                    ),
                    ("", ()),
                )
            finally:
                tr.close()

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_daemon_stage2_forwards_unbound_prior_chunk_on_zero_turn_cold_start(self) -> None:
        import threading

        from agent_voice_input import daemon as daemon_mod
        from agent_voice_input import session_ctx as sc
        from agent_voice_input.platform_common import PasteOutcome

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "repo_daemon_zt"
            proc_root = Path(td) / "proc"
            home.mkdir()
            repo.mkdir()
            proc_root.mkdir()

            btime = 1_760_000_000
            proc_start_ts = btime + 2000.0
            prior_sid = "cccc0000-1111-4222-8333-444444444444"
            _write_claude_jsonl(
                home,
                str(repo),
                prior_sid,
                _make_rich_turns("DaemonStage2ZeroTurnPrior", pairs=3, pad_chars=500),
                mtime=proc_start_ts - 600.0,
            )
            self._write_fake_linux_proc(
                proc_root, 5001, comm="zsh", cwd=str(repo), cmdline=["-zsh"],
                btime=btime, start_offset_sec=1900, ppid=1,
            )
            self._write_fake_linux_proc(
                proc_root, 5002, comm="claude", cwd=str(repo), cmdline=["claude"],
                btime=btime, start_offset_sec=2000, ppid=5001,
            )
            tmux_snap = sc.TmuxServerSnapshot(
                clients=(
                    sc.TmuxClientInfo(
                        session_id="$0",
                        window_id="@0",
                        pane_id="%11",
                        activity=2100.0,
                        client_tty="/dev/ttys930",
                        client_pid=5000,
                        focused=True,
                        socket_path="/tmp/avi_zt_daemon.sock",
                    ),
                ),
                panes=(
                    sc.TmuxPaneInfo(
                        pane_id="%11",
                        session_id="$0",
                        window_id="@0",
                        window_active=True,
                        pane_active=True,
                        pane_pid=5001,
                        pane_tty="/dev/ttys931",
                        pane_title="claude",
                        current_path=str(repo),
                        socket_path="/tmp/avi_zt_daemon.sock",
                    ),
                ),
            )
            win = ForegroundWindow(
                hwnd=30,
                process="ghostty",
                bundle_id="com.mitchellh.ghostty",
                title="tmux",
                tty="/dev/ttys930",
                cwd=str(repo),
                tmux_socket="/tmp/avi_zt_daemon.sock",
                tmux_pane="%11",
            )
            wav_bytes = _make_voiced_wav()

            class _FakeZeroTurnPlatform:
                name = "fake_linux"

                def get_foreground_window(self) -> ForegroundWindow:
                    return win

                def start_recording(
                    self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: Any = None
                ) -> None:
                    del runtime_dir, loopback, seq_id

                def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                    return wav_bytes, "pulse"

                def cancel_recording(self) -> None:
                    pass

                def hud(self, state: str, text: str = "", duration_ms: int = 0, **kwargs: object) -> None:
                    del state, text, duration_ms, kwargs

                def beep(self, kind: str) -> None:
                    del kind

                def deliver_text(self, text: str, **kwargs: object) -> PasteOutcome:
                    del text, kwargs
                    return PasteOutcome(True, True, "ok", "ghostty")

                def close(self, *, deadline: float | None = None) -> None:
                    pass

            for run_stage2_thread in (True, False):
                seen_calls: list[tuple[str, str, str, list[str]]] = []

                class _CaptureDaemonRefiner(BaseRefiner):
                    provider_name = "deepseek"

                    def refine(
                        self,
                        asr_input,
                        *,
                        session_key: str = "",
                        tracker=None,
                        fallback_context: str = "",
                        is_cancelled=None,
                        cancel_token=None,
                        mode: str = "agent",
                        workspace_cwd: str = "",
                        vocabulary_hints: str = "",
                        unbound_prior_chunk: str = "",
                        tail_vocabulary: str = "",
                    ) -> RefinerResult:
                        del is_cancelled, cancel_token
                        blocks, _ = build_refiner_request_blocks(
                            cfg,
                            "hello stage2",
                            session_key=session_key,
                            tracker=tracker,
                            fallback_context=fallback_context,
                            mode=mode,
                            workspace_cwd=workspace_cwd,
                            vocabulary_hints=vocabulary_hints,
                            unbound_prior_chunk=unbound_prior_chunk,
                            tail_vocabulary=tail_vocabulary,
                        )
                        seen_calls.append(
                            (threading.current_thread().name, session_key, unbound_prior_chunk, blocks)
                        )
                        used_p = any(b.startswith("<prior_session_reference") for b in blocks)
                        return RefinerResult(
                            "hello stage2", "deepseek", "m", 1, used_prior_session=used_p
                        )

                tr = SessionTracker(
                    home_dir=home,
                    proc_root=proc_root,
                    env={"HOME": str(home)},
                    tmux_probe_fn=lambda: tmux_snap,
                    cold_start_fallback="auto",
                )
                cfg = Config(refiner=RefinerConfig(provider="deepseek", cold_start_fallback="auto"))
                rt_dir = Path(td) / f"rt_{run_stage2_thread}"
                rt_dir.mkdir()
                d = daemon_mod.VoiceInputDaemon(
                    cfg,
                    env={"HOME": str(home), "AGENT_VOICE_INPUT_HOME": str(Path(td) / "avi_home")},
                    runtime_dir=rt_dir,
                    platform=_FakeZeroTurnPlatform(),
                    asr_provider=_CaptureAsr(text="hello stage2"),
                    refiner=_CaptureDaemonRefiner(),
                    tracker=tr,
                    paste_settle_sec=0.0,
                )
                try:
                    patch_ctx = (
                        contextlib.nullcontext()
                        if run_stage2_thread
                        else patch.object(daemon_mod, "_will_run_stage2_refiner", return_value=False)
                    )
                    with patch_ctx:
                        d._last_trigger_ts = -1e9
                        self.assertTrue(d.handle_trigger("ptt_start")["ok"])
                        d._last_trigger_ts = -1e9
                        stop_res = d.handle_trigger("ptt_stop")
                        deadline = time.monotonic() + 5.0
                        while time.monotonic() < deadline and d.last_result.get("seq_id") != stop_res["seq_id"]:
                            time.sleep(0.02)
                    self.assertEqual(d.last_result.get("seq_id"), stop_res["seq_id"])
                    self.assertTrue(d.last_result.get("ok"), d.last_result)
                    self.assertEqual(d.last_result.get("ctx_fallback"), "prior_session")
                    self.assertEqual(len(seen_calls), 1)
                    th_name, skey, prior_arg, blocks = seen_calls[0]
                    self.assertTrue(th_name.startswith("avi-pipeline-worker-"), th_name)
                    self.assertEqual(skey, "")
                    self.assertIn("DaemonStage2ZeroTurnPrior", prior_arg)
                    self.assertTrue(
                        any(
                            b.startswith("<prior_session_reference") and "DaemonStage2ZeroTurnPrior" in b
                            for b in blocks
                        )
                    )
                finally:
                    d.close()
                    tr.close()


class TestCommit4S1AndDualStageHotwords(unittest.TestCase):
    """Commit 4: S1 compact relative paths + .agents/skills, unified Stage 1/2 dynamic terms, and cache invariance."""

    def test_s1_pure_skills_repo_256k_nul_truncation_relative_paths_and_budget(self) -> None:
        from agent_voice_input import _remote_probe as rp_mod
        from agent_voice_input import workspace_ctx as wctx

        # 1. Pure-skills repo (no source files at all) still discovers skill_names before extension filters
        raw_pure_skills = b".agents/skills/manage-hotwords/SKILL.md\x00.agents/skills/voice-eval/SKILL.md\x00"
        files_pure, skills_pure = rp_mod.select_repo_structure_from_git(
            rp_mod._decode_nul_git_paths(raw_pure_skills)
        )
        self.assertEqual(files_pure, [])
        self.assertEqual(skills_pure, ["manage-hotwords", "voice-eval"])

        # 2. 256 KiB truncation discards trailing incomplete non-NUL path cleanly
        truncated_raw = b"src/alpha.py\x00.agents/skills/valid-skill/SKILL.md\x00src/cut_mid_pa"
        decoded_paths = rp_mod._decode_nul_git_paths(truncated_raw)
        self.assertEqual(decoded_paths, ["src/alpha.py", ".agents/skills/valid-skill/SKILL.md"])
        files_t, skills_t = rp_mod.select_repo_structure_from_git(decoded_paths)
        self.assertEqual(files_t, ["src/alpha.py"])
        self.assertEqual(skills_t, ["valid-skill"])

        # 3. Same basename in different dirs preserved as compact relative paths; illegal chars rejected
        mixed_raw = b"\x00".join(
            [
                b"src/a/config.py",
                b"src/b/config.py",
                b"src/bad\nname.py",
                b"src/<evil>/x.py",
                b"../escape/config.py",
                b".agents/skills/deep-review/SKILL.md",
                b".agents/skills/bad skill!/SKILL.md",
                b".agents/skills/sub/extra/SKILL.md",
            ]
        ) + b"\x00"
        files_m, skills_m = rp_mod.select_repo_structure_from_git(rp_mod._decode_nul_git_paths(mixed_raw))
        self.assertEqual(files_m, ["src/a/config.py", "src/b/config.py"])
        self.assertEqual(skills_m, ["deep-review"])

        # 4. S1 combined budget <= 2,000 chars prioritizes skills over long file paths
        long_paths = [
            f".agents/skills/skill-{i:02d}/SKILL.md".encode("utf-8") for i in range(6)
        ] + [
            f"src/very_long_module_package_{i:02d}/sub_component_handler_{i:02d}/worker_service_{i:02d}.py".encode("utf-8")
            for i in range(25)
        ]
        files_b, skills_b = rp_mod.select_repo_structure_from_git(
            rp_mod._decode_nul_git_paths(b"\x00".join(long_paths) + b"\x00"),
            max_total_chars=450,
        )
        rendered_b = rp_mod.format_s1_workspace_sections(repo_files=files_b, skill_names=skills_b)
        self.assertEqual(len(skills_b), 6)
        self.assertIn("skills (spelling reference only): skill-00", rendered_b)
        self.assertLessEqual(len(rendered_b), 450)

        # 5. _file_stems_for_hotwords strips relative directory prefix -> ZERO '/' in ASR hotwords
        stems = wctx._file_stems_for_hotwords(
            ["src/agent_voice_input/session_ctx.py", "src/pkg/config.py", "src/other/config.py"],
            limit=8,
        )
        self.assertEqual(stems, ["session_ctx", "config"])
        self.assertTrue(all("/" not in s for s in stems))

        # 6. Unified merge_dynamic_hotwords: skills highest priority, workspace files capped at 8
        merged_clean = rp_mod.merge_dynamic_hotwords(
            skill_names=["manage-hotwords", "voice-eval"],
            workspace_files=[f"src/repo_file_{i}.py" for i in range(12)],
            file_limit=8,
        )
        self.assertEqual(merged_clean[:2], ["manage-hotwords", "voice-eval"])
        repo_kept = [t for t in merged_clean if t.startswith("repo_file_")]
        self.assertEqual(len(repo_kept), 8)
        self.assertTrue(all("/" not in t for t in merged_clean))

        merged_dirty = rp_mod.merge_dynamic_hotwords(
            skill_names=["manage-hotwords", "voice-eval"],
            git_hotwords=[f"dirty_file_{i}.py" for i in range(5)],
            workspace_files=[f"src/repo_file_{i}.py" for i in range(12)],
            file_limit=8,
        )
        self.assertEqual(merged_dirty[:2], ["manage-hotwords", "voice-eval"])
        self.assertEqual([t for t in merged_dirty if t.startswith("repo_file_")], [])
        self.assertIn("dirty_file_0.py", merged_dirty)

    @unittest.skipIf(shutil.which("git") is None, "git executable not available")
    def test_dirty_worktree_cold_cache_scans_skills_without_extra_git_subprocess(self) -> None:
        from agent_voice_input import session_ctx as sc
        from agent_voice_input import workspace_ctx as wctx

        with tempfile.TemporaryDirectory() as td, _isolated_git_os_environ():
            root = Path(td)
            repo = root / "dirty-skill-repo"
            (repo / "src").mkdir(parents=True)
            (repo / ".agents" / "skills" / "manage-hotwords").mkdir(parents=True)
            (repo / ".agents" / "skills" / "manage-hotwords" / "SKILL.md").write_text("# skill\n", encoding="utf-8")
            (repo / ".agents" / "skills" / "no-skill-file").mkdir(parents=True)
            (repo / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")

            git_env = _isolated_git_env(root)
            subprocess.run(["git", "init", "-q"], cwd=str(repo), env=git_env, check=True)
            subprocess.run(["git", "add", "."], cwd=str(repo), env=git_env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), env=git_env, check=True)
            # Make worktree dirty so git_status is non-empty and cold cache takes dirty branch
            (repo / "src" / "changed_hot.py").write_text("y = 2\n", encoding="utf-8")

            jpath = root / "rollout-dirty.jsonl"
            jpath.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "dirty-1", "source": "cli", "cwd": str(repo)}})
                + "\n",
                encoding="utf-8",
            )
            tr = sc.SessionTracker(home_dir=root, runtime_dir=root / "rt", proc_root=root / "no_proc")
            try:
                with patch("agent_voice_input.session_ctx.read_repo_structure", side_effect=AssertionError("git ls-files should NOT run on dirty cold cache!")):
                    snap = tr.sync_session(
                        match=sc.SessionMatch(
                            cli="codex",
                            session_id="dirty-1",
                            jsonl_path=str(jpath),
                            cwd=str(repo),
                            matched_by="test",
                        )
                    )
                    assert snap is not None
                    self.assertEqual(snap.hotwords[0], "manage-hotwords")
                    self.assertIn("changed_hot.py", snap.hotwords)
                    _, git_ctx = tr.get_refiner_context(snap.session_key, include_git_status=True)
                    self.assertIn("changed_files:", git_ctx)
                    self.assertIn("skills (spelling reference only): manage-hotwords", git_ctx)
                    self.assertNotIn("no-skill-file", git_ctx)
                if os.name != "nt":
                    # Direct helper symlink skip safety
                    sym_dir = repo / ".agents" / "skills" / "symlinked-skill"
                    sym_dir.symlink_to(repo / ".agents" / "skills" / "manage-hotwords")
                    self.assertEqual(wctx.read_workspace_skill_names(str(repo)), ["manage-hotwords"])
            finally:
                tr.close()

    @unittest.skipIf(shutil.which("git") is None, "git executable not available")
    def test_remote_probe_skill_names_whitelist_and_cache_reuse(self) -> None:
        from agent_voice_input import _remote_probe as rp_mod
        from agent_voice_input import remote_ssh
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td, _isolated_git_os_environ():
            root = Path(td)
            rhome = root / "rhome"
            rproc = root / "rproc"
            rrt = root / "rrt"
            repo = rhome / "repos" / "skill-svc"
            (repo / "src").mkdir(parents=True)
            (repo / ".agents" / "skills" / "voice-eval").mkdir(parents=True)
            (repo / ".agents" / "skills" / "voice-eval" / "SKILL.md").write_text("# eval\n", encoding="utf-8")
            (repo / "src" / "router.py").write_text("x = 1\n", encoding="utf-8")
            rproc.mkdir(parents=True)
            rrt.mkdir(parents=True)

            git_env = _isolated_git_env(rhome)
            subprocess.run(["git", "init", "-q"], cwd=str(repo), env=git_env, check=True)
            subprocess.run(["git", "add", "."], cwd=str(repo), env=git_env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), env=git_env, check=True)

            env = {
                "HOME": str(rhome),
                "USERPROFILE": str(rhome),
                "AVI_REMOTE_PROC_ROOT": str(rproc),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rrt),
                "AVI_DISABLE_TMUX_PROBE": "1",
            }
            if os.name == "nt":
                # _remote_probe._resolve_remote_session intentionally requires POSIX '/'-prefixed cwd_hint
                # when no token is present; supply the workspace hit directly on Windows so git ls-files,
                # skill_names extraction, schema validation, and SessionTracker caching still run end-to-end.
                win_ws_hit = {
                    "cli": "workspace",
                    "session_id": "cwd-win-skill-svc",
                    "jsonl_path": "",
                    "cwd": _expected_norm_path(repo),
                    "matched_by": "remote_cwd_only",
                    "pts_mtime": 0.0,
                    "jsonl_mtime": 0.0,
                    "thread_name": "",
                }
                with patch.object(rp_mod, "_resolve_remote_session", return_value=(win_ws_hit, "")):
                    resp = rp_mod.run_probe({"v": 2, "cwd_hint": "~/repos/skill-svc"}, env=env, home_dir=rhome, proc_root=rproc)
            else:
                resp = rp_mod.run_probe({"v": 2, "cwd_hint": "~/repos/skill-svc"}, env=env, home_dir=rhome, proc_root=rproc)
            self.assertTrue(resp["ok"])
            self.assertEqual(resp["repo_files"], ["src/router.py"])
            self.assertEqual(resp["skill_names"], ["voice-eval"])

            # Schema whitelist accepts valid skill_names, filters invalid ones, and tolerates missing field (legacy)
            validated = remote_ssh._validate_probe_response_schema(
                {**resp, "skill_names": ["voice-eval", "../bad", "ok_skill", "bad name"]},
            )
            self.assertEqual(validated["skill_names"], ["voice-eval", "ok_skill"])
            legacy_no_skills = dict(resp)
            legacy_no_skills.pop("skill_names", None)
            validated_legacy = remote_ssh._validate_probe_response_schema(legacy_no_skills)
            self.assertEqual(validated_legacy["skill_names"], [])

            # SessionTracker caches skill_names in _remote_files_cache and restores across files_included=False
            from agent_voice_input.config import RemoteHostConfig

            host_cfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
            tr = sc.SessionTracker(home_dir=root / "lhome", runtime_dir=root / "lrt", proc_root=root / "no_proc")
            try:
                base_payload = {
                    "ok": True,
                    "cli": "claude",
                    "session_id": "11112222-3333-4444-8555-666677778888",
                    "matched_by": "title_sid",
                    "cwd": str(repo),
                    "git_status": "",
                    "git_hotwords": [],
                    "repo_files": ["src/router.py"],
                    "skill_names": ["voice-eval"],
                    "shallow_files": [],
                    "files_included": True,
                    "turns": [("user", "check voice-eval")],
                    "evicted_chunks": 0,
                    "compaction_count": 0,
                }
                st1 = tr._apply_remote_probe_response(host_cfg, base_payload)
                assert st1 is not None
                self.assertEqual(st1.remote_skill_names, ["voice-eval"])
                self.assertEqual(st1.remote_repo_files, ["src/router.py"])

                # Subsequent poll with files_included=False restores skill_names & repo_files from cache
                poll2 = dict(base_payload, repo_files=[], skill_names=[], files_included=False)
                st2 = tr._apply_remote_probe_response(host_cfg, poll2)
                assert st2 is not None
                self.assertEqual(st2.remote_skill_names, ["voice-eval"])
                self.assertEqual(st2.remote_repo_files, ["src/router.py"])
                _, git_ctx = tr.get_refiner_context(st2.session_key, include_git_status=True)
                self.assertIn("repo_files (tracked, unchanged; spelling reference only): src/router.py", git_ctx)
                self.assertIn("skills (spelling reference only): voice-eval", git_ctx)
            finally:
                tr.close()

    def test_stage2_tail_vocabulary_zero_block0_churn_single_hop_alias_guard_and_echo_guard(self) -> None:
        from agent_voice_input import asr_base as ap
        from agent_voice_input import daemon_pipeline as dp
        from agent_voice_input import hotwords as hw_mod
        from agent_voice_input import hotwords_budget as hwb_mod
        from agent_voice_input import refiner_core as ref_mod
        from agent_voice_input import session_ctx as sc
        from agent_voice_input.llm_common import AsrContext

        # 1. Single-hop prepared Block 0 precomputed tail_vocabulary protects personal aliases beyond Block 0 cap
        extra_entry = hw_mod.HotwordEntry("HiddenManual", ("隐藏别名",))
        big_entries = [hw_mod.HotwordEntry(f"Base{i:03d}") for i in range(349)] + [extra_entry]
        # Force Block 0 to fill before HiddenManual by giving it low rank (plain at index 350 -> dropped if >350)
        full_plus = [hw_mod.HotwordEntry(f"Base{i:03d}") for i in range(340)] + [extra_entry]
        vocab_blk_small = hwb_mod.format_stage2_vocabulary_hints(full_plus[:340])
        precomputed = hwb_mod.format_dynamic_tail_vocabulary(
            ["隐藏别名", "HiddenManual", "FreshSkill"],
            vocabulary_block=vocab_blk_small,
            manual_entries=full_plus,
        )
        self.assertEqual(precomputed, f"{hwb_mod.DYNAMIC_TAIL_VOCAB_PREFIX}FreshSkill")
        ctx_pre = AsrContext(
            hotwords=["FreshSkill"],
            dynamic_hotwords=("隐藏别名", "HiddenManual", "FreshSkill"),
            hotwords_bucketed=True,
            context_blocks=(vocab_blk_small,),
            tail_vocabulary=precomputed,
        )
        self.assertEqual(ap._format_single_hop_tail_vocabulary(ctx_pre, [vocab_blk_small]), precomputed)
        # Empty precomputed "" (vs None) short-circuits cleanly without recomputing
        ctx_empty_pre = AsrContext(
            dynamic_hotwords=("ShouldNotAppear",),
            hotwords_bucketed=True,
            tail_vocabulary="",
        )
        self.assertEqual(ap._format_single_hop_tail_vocabulary(ctx_empty_pre, []), "")

        # 2. Stage 2 <workspace_git_status> merges tail_vocabulary cleanly with ZERO Block 0 / context_blocks churn
        cfg = Config()
        vocab_hints = hwb_mod.format_stage2_vocabulary_hints([hw_mod.HotwordEntry("Harness", ("哈尼斯",))])
        blocks_a, final_a = ref_mod.build_refiner_request_blocks(
            cfg,
            "跑一下 voice eval",
            vocabulary_hints=vocab_hints,
            tail_vocabulary=f"{hwb_mod.DYNAMIC_TAIL_VOCAB_PREFIX}voice-eval, router",
        )
        blocks_b, final_b = ref_mod.build_refiner_request_blocks(
            cfg,
            "跑一下 voice eval",
            vocabulary_hints=vocab_hints,
            tail_vocabulary=f"{hwb_mod.DYNAMIC_TAIL_VOCAB_PREFIX}manage-hotwords, other_mod",
        )
        # Prefix blocks (Block 0) remain 100% byte-identical!
        self.assertEqual(blocks_a, blocks_b)
        self.assertIn('<workspace_git_status read_only="true">', final_a)
        self.assertIn("Additional context terms (read-only): voice-eval, router", final_a)
        self.assertIn("Additional context terms (read-only): manage-hotwords, other_mod", final_b)

        # Also merges cleanly when an existing git_context body is already present
        final_with_git = ref_mod.build_final_refiner_block(
            "帮我看看",
            git_context="changed_files:\n M src/router.py\nskills (spelling reference only): voice-eval",
            tail_vocabulary=f"{hwb_mod.DYNAMIC_TAIL_VOCAB_PREFIX}voice-eval, router",
        )
        self.assertEqual(final_with_git.count('<workspace_git_status read_only="true">'), 1)
        self.assertIn("changed_files:", final_with_git)
        self.assertIn("skills (spelling reference only): voice-eval", final_with_git)
        self.assertIn("Additional context terms (read-only): voice-eval, router", final_with_git)

        # General mode strips tail_vocabulary in Stage 2 and single-hop
        blocks_gen, final_gen = ref_mod.build_refiner_request_blocks(
            cfg,
            "普通句子",
            mode="general",
            vocabulary_hints=vocab_hints,
            tail_vocabulary=f"{hwb_mod.DYNAMIC_TAIL_VOCAB_PREFIX}ShouldLeakNot",
        )
        self.assertNotIn("ShouldLeakNot", final_gen)
        self.assertEqual(blocks_gen, [vocab_hints])

        # 3. Protocol echo guard catches echoed dynamic tail header, exempts literal user dictation
        self.assertTrue(
            ref_mod._is_protocol_block_echo(
                "Additional context terms (read-only): voice-eval, router",
                "跑一下 voice eval",
            )
        )
        self.assertFalse(
            ref_mod._is_protocol_block_echo(
                "Additional context terms (read-only): voice-eval",
                "Additional context terms (read-only): voice-eval",
            )
        )

        # 4. End-to-end daemon_pipeline wires Stage 2 tail_vocabulary while excluding personal aliases
        if shutil.which("git"):
            with tempfile.TemporaryDirectory() as td, _isolated_git_os_environ():
                root = Path(td)
                home = root / "home"
                repo = root / "proj"
                (repo / ".agents" / "skills" / "voice-eval").mkdir(parents=True)
                (repo / ".agents" / "skills" / "voice-eval" / "SKILL.md").write_text("# eval\n", encoding="utf-8")
                (repo / "src").mkdir(parents=True)
                (repo / "src" / "router_core.py").write_text("x = 1\n", encoding="utf-8")
                hw_dir = home / ".agent-voice-input" / "hotwords"
                hw_dir.mkdir(parents=True)
                (hw_dir / "personal.txt").write_text("CustomProj <- router_core\n", encoding="utf-8")

                git_env = _isolated_git_env(home)
                subprocess.run(["git", "init", "-q"], cwd=str(repo), env=git_env, check=True)
                subprocess.run(["git", "add", "."], cwd=str(repo), env=git_env, check=True)
                subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), env=git_env, check=True)

                tr = sc.SessionTracker(home_dir=home, runtime_dir=root / "rt", proc_root=root / "no_proc")
                try:
                    seen_tail: list[str] = []

                    class _TailCaptureRefiner(BaseRefiner):
                        provider_name = "capture"

                        def refine(self, asr_input, *, tail_vocabulary: str = "", **kw) -> RefinerResult:
                            del kw
                            seen_tail.append(tail_vocabulary)
                            txt = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                            return RefinerResult(text=txt, provider="capture", model="m", latency_ms=1)

                    win = ForegroundWindow(hwnd=1, process="Ghostty", title="bash", cwd=str(repo))
                    env_p = {
                        "HOME": str(home),
                        "USERPROFILE": str(home),
                        "AGENT_VOICE_INPUT_HOME": str(home / ".agent-voice-input"),
                    }
                    res = dp.run_pipeline_once(
                        _make_voiced_wav(),
                        cfg=cfg,
                        env=env_p,
                        tracker=tr,
                        asr_provider=_CaptureAsr(text="跑一下 voice eval"),
                        refiner=_TailCaptureRefiner(),
                        origin_window=win,
                        dry_run=True,
                    )
                    self.assertTrue(res.ok)
                    self.assertEqual(len(seen_tail), 1)
                    self.assertIn("voice-eval", seen_tail[0])
                    # 'router_core' is a personal alias for CustomProj -> MUST be excluded from dynamic tail!
                    self.assertNotIn("router_core", seen_tail[0])
                finally:
                    tr.close()


class TestR1ColdReviewFixes(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, val in (
            ("agent_voice_input.session_ctx._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_registry._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_discovery.ps_proc_info_with_start", None),
        ):
            p = patch(target, return_value=val)
            p.start()
            self.addCleanup(p.stop)
    """Targeted regression tests for R1 cold-review P0/P1/P2 findings (01..13)."""

    def test_01_claude_fork_session_excludes_parent_sid_local_and_remote(self) -> None:
        from agent_voice_input import session_ctx as sc

        parent_sid = "11111111-2222-4333-8444-555555555555"
        child_sid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        explicit_sid = "99999999-8888-4777-8666-555555555555"

        # Argv parser: --fork-session NEVER pins --resume UUID; records it in excluded_parent_sids
        self.assertEqual(
            rp_mod._extract_claude_sid_from_argv(["claude", "--resume", parent_sid, "--fork-session"]),
            "",
        )
        self.assertEqual(
            rp_mod._parse_claude_argv_intent(["claude", "--fork-session", f"--resume={parent_sid}"]),
            ("", {parent_sid}, False),
        )
        self.assertEqual(
            rp_mod._parse_claude_argv_intent(
                ["claude", "--resume", parent_sid, "--fork-session", "--session-id", explicit_sid]
            ),
            (explicit_sid, {parent_sid}, False),
        )
        self.assertEqual(
            rp_mod._parse_claude_argv_intent(["claude", "--resume", parent_sid]),
            (parent_sid, set(), False),
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            repo = root / "proj"
            repo.mkdir(parents=True)
            proc_root = root / "proc"
            proc_root.mkdir()

            now = time.time()
            proc_start = now - 5.0
            # Parent log exists (even if recently touched after proc_start!)
            _write_claude_jsonl(home, str(repo), parent_sid, [("user", "parent msg")], mtime=now - 1.0)

            # Local _find_storage_session_for_cli with --fork-session MUST NOT bind parent
            hit_none = sc._find_storage_session_for_cli(
                "claude",
                home=home,
                proc_root=proc_root,
                eff_cwd=str(repo),
                window_title="claude",
                agent_pid=500,
                matched_by="tty_ps",
                proc_start_ts=proc_start,
                agent_argv=["claude", "--resume", parent_sid, "--fork-session"],
            )
            self.assertIsNone(hit_none)

            if os.name != "nt":
                # Local /proc and remote /proc with --fork-session MUST NOT bind parent
                btime = int(proc_start - 100)
                (proc_root / "stat").write_text(f"btime {btime}\n", encoding="utf-8")
                pdir = proc_root / "500"
                (pdir / "fd").mkdir(parents=True)
                (pdir / "comm").write_text("claude\n", encoding="utf-8")
                (pdir / "cmdline").write_bytes(
                    f"claude\x00--resume\x00{parent_sid}\x00--fork-session\x00".encode("utf-8")
                )
                (pdir / "stat").write_text(
                    "500 (claude) S 1 500 500 0 0 0 0 0 0 0 0 0 0 20 0 1 0 10000\n",
                    encoding="utf-8",
                )
                os.symlink(str(repo), pdir / "cwd")
                with patch("os.sysconf", return_value=100):
                    self.assertEqual(sc.scan_proc_root_sessions(home, proc_root), [])
                    self.assertEqual(rp_mod._scan_proc_candidates(home, proc_root), [])

            # Once the new forked transcript appears (mtime >= proc_start - 2s), bind child_sid!
            _write_claude_jsonl(home, str(repo), child_sid, [("user", "forked turn")], mtime=now)
            hit_child = sc._find_storage_session_for_cli(
                "claude",
                home=home,
                proc_root=proc_root,
                eff_cwd=str(repo),
                window_title="claude",
                agent_pid=500,
                matched_by="tty_ps",
                proc_start_ts=proc_start,
                agent_argv=["claude", "--resume", parent_sid, "--fork-session"],
            )
            self.assertIsNotNone(hit_child)
            assert hit_child is not None
            self.assertEqual(hit_child.session_id, child_sid)

            if os.name != "nt":
                with patch("os.sysconf", return_value=100):
                    local_proc = sc.scan_proc_root_sessions(home, proc_root)
                    self.assertEqual([c.session_id for c in local_proc], [child_sid])
                    rem_proc = rp_mod._scan_proc_candidates(home, proc_root)
                    self.assertEqual([c["session_id"] for c in rem_proc], [child_sid])

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_02_ssh_focused_tmux_pane_empty_never_falls_back_to_sibling_pane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            repo = root / "proj"
            repo.mkdir(parents=True)
            proc_root = root / "proc"
            proc_root.mkdir()

            sibling_sid = "12345678-1111-4222-8333-444444444444"
            rollout_dir = home / ".codex" / "sessions" / "2026" / "11" / "30"
            rollout_dir.mkdir(parents=True)
            rollout = rollout_dir / f"rollout-2026-11-30T01-00-00-{sibling_sid}.jsonl"
            rollout.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sibling_sid, "source": "cli", "cwd": str(repo)}}) + "\n",
                encoding="utf-8",
            )

            # Focused pane shell (pid 101) has NO active CLI descendants
            p101 = proc_root / "101"
            (p101 / "fd").mkdir(parents=True)
            (p101 / "comm").write_text("bash\n", encoding="utf-8")
            (p101 / "cmdline").write_bytes(b"bash\x00")
            (p101 / "stat").write_text("101 (bash) S 1 101 101 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            os.symlink(str(repo), p101 / "cwd")

            # Sibling pane (pid 202) runs Codex in the SAME repo
            p202 = proc_root / "202"
            (p202 / "fd").mkdir(parents=True)
            (p202 / "comm").write_text("codex\n", encoding="utf-8")
            (p202 / "cmdline").write_bytes(b"codex\x00")
            (p202 / "stat").write_text("202 (codex) S 1 202 202 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            os.symlink(str(repo), p202 / "cwd")
            os.symlink(str(rollout), p202 / "fd" / "5")

            focused_pane = {
                "pane_id": "%1",
                "pane_pid": 101,
                "cwd": str(repo),
                "pane_title": "bash",
            }
            with patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=focused_pane):
                # With cwd_hint: MUST return workspace/remote_cwd_only, NEVER sibling_sid!
                hit, err = rp_mod._resolve_remote_session(
                    {"v": 2, "cwd_hint": str(repo)}, home, proc_root, {"HOME": str(home)}
                )
                self.assertEqual(err, "")
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit["cli"], "workspace")
                self.assertEqual(hit["matched_by"], "remote_cwd_only")
                self.assertNotEqual(hit["session_id"], sibling_sid)

                # Without cwd_hint: still MUST NOT fall back to whole-machine scan!
                hit2, err2 = rp_mod._resolve_remote_session(
                    {"v": 2, "title": "tmux"}, home, proc_root, {"HOME": str(home)}
                )
                self.assertEqual(err2, "")
                self.assertIsNotNone(hit2)
                assert hit2 is not None
                self.assertEqual(hit2["cli"], "workspace")
                self.assertEqual(hit2["matched_by"], "remote_cwd_only")

            # Broad pane cwd (~): returns broad_cwd instead of hijacking sibling
            broad_pane = {"pane_id": "%1", "pane_pid": 101, "cwd": str(home), "pane_title": "bash"}
            with patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=broad_pane):
                hit3, err3 = rp_mod._resolve_remote_session(
                    {"v": 2, "title": "tmux"}, home, proc_root, {"HOME": str(home)}
                )
                self.assertIsNone(hit3)
                self.assertEqual(err3, "broad_cwd")

    def test_03_agy_sqlite_lock_skips_disk_fallback_no_neg_cache_and_no_partial_freeze(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            repo = root / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            # Healthy Claude prior in the same repo
            cl_prior_sid = "11111111-aaaa-4bbb-8ccc-000000000001"
            _write_claude_jsonl(
                home, str(repo), cl_prior_sid, _make_rich_turns("ClaudeHealthyPrior", pairs=3, pad_chars=500), mtime=now - 120
            )
            cur_sid = "22222222-aaaa-4bbb-8ccc-000000000002"
            cur_path = _write_claude_jsonl(home, str(repo), cur_sid, [("user", "hi")], mtime=now - 1)

            # AGY brain: (1) DB-only subagent with repo path in transcript; (2) valid root with NO cwd in transcript
            agy_dir = home / ".gemini" / "antigravity-cli"
            agy_dir.mkdir(parents=True)
            sub_cid = "db-only-subagent"
            sub_log = agy_dir / "brain" / sub_cid / ".system_generated" / "logs" / "transcript.jsonl"
            sub_log.parent.mkdir(parents=True)
            sub_log.write_text(
                "\n".join(
                    [
                        json.dumps({"source": "SYSTEM", "type": "SYSTEM_INFO", "content": f"Active Workspaces:\n- {repo}"}),
                        json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "SubagentSecretToken " + ("s" * 1200)}),
                        json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "SubagentReply " + ("r" * 400)}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(sub_log, (now - 10, now - 10))

            root_cid = "db-only-root-nocwd"
            root_log = agy_dir / "brain" / root_cid / ".system_generated" / "logs" / "transcript.jsonl"
            root_log.parent.mkdir(parents=True)
            root_log.write_text(
                "\n".join(
                    [
                        json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "AgyRootPrimaryToken " + ("a" * 1500)}),
                        json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "AgyRootReply " + ("b" * 1500)}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(root_log, (now - 5, now - 5))

            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                (sub_cid, json.dumps([repo.as_uri()]), "parent-xyz", 1, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                (root_cid, json.dumps([repo.as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
            )
            conn.commit()
            conn.close()

            tr = sc.SessionTracker(
                home_dir=home, proc_root=None, env={"HOME": str(home)}, cold_start_fallback="auto"
            )
            tr.prior_retry_cooldown_sec = 0.0
            try:
                # 1) Under SQLite lock: AGY disk fallback is SKIPPED (no subagent leak, no reject cache),
                #    healthy Claude candidate still discovered, status == transient_error,
                #    and local sync MUST NOT freeze partial chunk or mark checked=True!
                with patch("sqlite3.connect", side_effect=sqlite3.OperationalError("database is locked")):
                    res_locked = rp_mod.discover_cli_prior_sessions_with_status(
                        str(repo), home=home, file_cache=tr._prior_file_cache
                    )
                    self.assertEqual(res_locked.status, "transient_error")
                    locked_sids = [c["session_id"] for c in res_locked.candidates]
                    self.assertNotIn(sub_cid, locked_sids)
                    self.assertIn(cl_prior_sid, locked_sids)

                    snap_locked = tr.sync_session(
                        SessionMatch(cli="claude", session_id=cur_sid, jsonl_path=str(cur_path), cwd=str(repo)),
                        include_git_info=False,
                    )
                    assert snap_locked is not None
                    st_locked = tr.get_state(snap_locked.session_key)
                    assert st_locked is not None
                    self.assertFalse(st_locked.cold_start_prior_checked)
                    self.assertFalse(st_locked.cold_start_prior_hotwords_checked)
                    self.assertEqual(st_locked.cold_start_prior_chunk, "")
                    self.assertTrue(st_locked.cold_start_prior_needs_retry)
                    # Healthy Claude hotwords still surfaced temporarily
                    self.assertIn("ClaudeHealthyPriorManager", snap_locked.hotwords)

                # 2) Also verify disk fallback "no_cwd" cache entry does NOT block DB discovery later
                fp_root = rp_mod._stat_file_fingerprint(str(root_log))
                assert fp_root is not None
                tr._prior_file_cache.put("agy", str(root_log), fp_root[0], fp_root[1], {"kind": "no_cwd"})

                # 3) DB recovers -> retries cleanly, finds db-only-root-nocwd (not subagent), freezes chunk & marks checked!
                snap_ok = tr.sync_session(
                    SessionMatch(cli="claude", session_id=cur_sid, jsonl_path=str(cur_path), cwd=str(repo)),
                    include_git_info=False,
                )
                assert snap_ok is not None
                st_ok = tr.get_state(snap_ok.session_key)
                assert st_ok is not None
                self.assertTrue(st_ok.cold_start_prior_checked)
                self.assertTrue(st_ok.cold_start_prior_hotwords_checked)
                self.assertFalse(st_ok.cold_start_prior_needs_retry)
                self.assertIn("AgyRootPrimaryToken", st_ok.cold_start_prior_chunk)
                self.assertNotIn("SubagentSecretToken", st_ok.cold_start_prior_chunk)

                # 4) Remote partial response under transient_error MUST NOT freeze prior_turns or lock checked=True
                hcfg = RemoteHostConfig(name="devbox", ssh_target="devbox")
                rem_resp_partial = {
                    "ok": True,
                    "v": 2,
                    "not_modified": False,
                    "etag": "e-1",
                    "cli": "claude",
                    "session_id": cur_sid,
                    "cwd": str(repo),
                    "turns": [["user", "hi"]],
                    "prior_turns": [["assistant", "PartialClaudeShouldNotFreeze"]],
                    "prior_hotwords": ["ClaudeHealthyPrior"],
                    "prior_scan_status": "transient_error",
                    "evicted_chunks": 0,
                    "compaction_count": 0,
                }
                rem_st = tr._apply_remote_probe_response(hcfg, rem_resp_partial, req_max_chars=200_000)
                assert rem_st is not None
                self.assertFalse(rem_st.cold_start_prior_checked)
                self.assertFalse(rem_st.cold_start_prior_hotwords_checked)
                self.assertEqual(rem_st.cold_start_prior_chunk, "")
                self.assertTrue(rem_st.cold_start_prior_needs_retry)
                self.assertIn("ClaudeHealthyPrior", rem_st.cold_start_prior_hotwords)
            finally:
                tr.close()

    def test_04_claude_continue_and_resume_name_unhooked_first_turn(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            repo = root / "proj"
            repo.mkdir(parents=True)
            proc_root = root / "proc"
            proc_root.mkdir()

            now = time.time()
            proc_start = now - 5.0
            old_unclaimed = "11111111-0000-4000-8000-000000000001"
            old_claimed = "22222222-0000-4000-8000-000000000002"
            _write_claude_jsonl(home, str(repo), old_unclaimed, [("user", "my resumed work")], mtime=proc_start - 100.0)
            _write_claude_jsonl(home, str(repo), old_claimed, [("user", "sibling work")], mtime=proc_start - 20.0)

            claimed = {old_claimed: 999}

            # 1) Pure new session -> strict mtime >= proc_start - 2s -> None
            self.assertIsNone(
                sc._find_storage_session_for_cli(
                    "claude",
                    home=home,
                    proc_root=proc_root,
                    eff_cwd=str(repo),
                    window_title="claude",
                    agent_pid=600,
                    matched_by="tty_ps",
                    claimed_claude_sids=claimed,
                    proc_start_ts=proc_start,
                    agent_argv=["claude"],
                )
            )
            # 2) Unpinned --continue / -c / --resume <non-UUID name> without open FD -> never guesses old logs (R3-01)
            for argv in (["claude", "--continue"], ["claude", "-c"], ["claude", "--resume", "feat-login"]):
                self.assertIsNone(
                    sc._find_storage_session_for_cli(
                        "claude",
                        home=home,
                        proc_root=proc_root,
                        eff_cwd=str(repo),
                        window_title="claude",
                        agent_pid=600,
                        matched_by="tty_ps",
                        claimed_claude_sids=claimed,
                        proc_start_ts=proc_start,
                        agent_argv=argv,
                    ),
                    f"expected None for unpinned {argv}",
                )

            if os.name != "nt":
                # 3) Remote /proc: PID 600 runs `claude --continue` WITH direct open FD to old_unclaimed -> binds old_unclaimed!
                btime = int(proc_start - 200)
                (proc_root / "stat").write_text(f"btime {btime}\n", encoding="utf-8")
                for pid, cmd in (
                    (999, f"claude\x00--resume\x00{old_claimed}\x00"),
                    (600, "claude\x00--continue\x00"),
                ):
                    pdir = proc_root / str(pid)
                    (pdir / "fd").mkdir(parents=True)
                    (pdir / "comm").write_text("claude\n", encoding="utf-8")
                    (pdir / "cmdline").write_bytes(cmd.encode("utf-8"))
                    (pdir / "stat").write_text(
                        f"{pid} (claude) S 1 {pid} {pid} 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 20000\n",
                        encoding="utf-8",
                    )
                    os.symlink(str(repo), pdir / "cwd")
                os.symlink(
                    str(home / ".claude" / "projects" / rp_mod.encode_claude_project_dir(str(repo))[0] / f"{old_unclaimed}.jsonl"),
                    proc_root / "600" / "fd" / "7",
                )

                with patch("os.sysconf", return_value=100):
                    rem_cands = rp_mod._scan_proc_candidates(home, proc_root, allowed_pids={600})
                    self.assertEqual([c["session_id"] for c in rem_cands], [old_unclaimed])

    def test_05_zero_turn_prior_filters_by_production_jsonl_mtime(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)

            proc_start = 100.0
            cand_before = rp_mod.build_slim_prior_candidate(
                cli="codex",
                session_id="sid-before",
                jsonl_path=str(repo / "before.jsonl"),
                cwd=str(repo),
                jsonl_mtime=90.0,
                turns=_make_rich_turns("BeforeStartAlpha", pairs=2, pad_chars=600),
            )
            cand_tol = rp_mod.build_slim_prior_candidate(
                cli="codex",
                session_id="sid-tol",
                jsonl_path=str(repo / "tol.jsonl"),
                cwd=str(repo),
                jsonl_mtime=99.0,  # within -2s tolerance of proc_start=100
                turns=_make_rich_turns("WithinToleranceBeta", pairs=2, pad_chars=600),
            )
            cand_after = rp_mod.build_slim_prior_candidate(
                cli="codex",
                session_id="sid-after",
                jsonl_path=str(repo / "after.jsonl"),
                cwd=str(repo),
                jsonl_mtime=120.0,  # after proc_start=100
                turns=_make_rich_turns("AfterStartGamma", pairs=2, pad_chars=600),
            )
            assert cand_before and cand_tol and cand_after

            tr = sc.SessionTracker(home_dir=home, proc_root=None, env={"HOME": str(home)})
            try:
                ev = sc.RouteEvidence(
                    resolved_cwd=str(repo),
                    focus_id="tty:/dev/ttys910",
                    zero_turn_cli="codex",
                    zero_turn_pid=42,
                    zero_turn_proc_start=proc_start,
                )
                with patch.object(
                    tr, "_get_prior_candidates_cached", return_value=[cand_after, cand_tol, cand_before]
                ):
                    chunk, _hw = tr.resolve_zero_turn_prior(str(repo), route_evidence=ev)
                self.assertIn("BeforeStartAlpha", chunk)
                self.assertNotIn("WithinToleranceBeta", chunk)
                self.assertNotIn("AfterStartGamma", chunk)
            finally:
                tr.close()

    def test_06_pending_prior_keyed_by_focus_pid_cwd_and_blocks_desktop_theft(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            cand_a = rp_mod.build_slim_prior_candidate(
                cli="codex",
                session_id="prior-a",
                jsonl_path=str(repo / "a.jsonl"),
                cwd=str(repo),
                jsonl_mtime=now - 500,
                turns=_make_rich_turns("TermAPriorToken", pairs=2, pad_chars=600),
            )
            cand_b = rp_mod.build_slim_prior_candidate(
                cli="codex",
                session_id="prior-b",
                jsonl_path=str(repo / "b.jsonl"),
                cwd=str(repo),
                jsonl_mtime=now - 400,
                turns=_make_rich_turns("TermBPriorToken", pairs=2, pad_chars=600),
            )
            assert cand_a and cand_b

            tr = sc.SessionTracker(home_dir=home, proc_root=None, env={"HOME": str(home)})
            try:
                ev_a = sc.RouteEvidence(
                    resolved_cwd=str(repo),
                    focus_id="tty:/dev/ttys901",
                    zero_turn_cli="codex",
                    zero_turn_pid=101,
                    zero_turn_proc_start=now - 10,
                )
                ev_b = sc.RouteEvidence(
                    resolved_cwd=str(repo),
                    focus_id="tty:/dev/ttys902",
                    zero_turn_cli="codex",
                    zero_turn_pid=202,
                    zero_turn_proc_start=now - 10,
                )
                with patch.object(tr, "_get_prior_candidates_cached", return_value=[cand_a]):
                    chunk_a, _ = tr.resolve_zero_turn_prior(str(repo), route_evidence=ev_a)
                with patch.object(tr, "_get_prior_candidates_cached", return_value=[cand_b]):
                    chunk_b, _ = tr.resolve_zero_turn_prior(str(repo), route_evidence=ev_b)
                self.assertIn("TermAPriorToken", chunk_a)
                self.assertIn("TermBPriorToken", chunk_b)
                # Neither terminal overwrites the other!
                self.assertEqual(len(tr._pending_priors), 2)

                # Desktop Codex session via sync_ide_session MUST NOT steal terminal pending prior
                desk_jf = home / ".codex" / "sessions" / "2026" / "11" / "30" / "rollout-desk.jsonl"
                desk_jf.parent.mkdir(parents=True)
                desk_jf.write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": "desk-sid", "source": "cli", "cwd": str(repo)}}) + "\n"
                    + json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "hi"}]}}}) + "\n",
                    encoding="utf-8",
                )
                desk_match = SessionMatch(
                    cli="codex",
                    session_id="desk-sid",
                    jsonl_path=str(desk_jf),
                    cwd=str(repo),
                    matched_by="codex_desktop_db",
                )
                with patch.object(tr, "_get_prior_candidates_cached", return_value=[]):
                    tr._tls.last_route_evidence = sc.RouteEvidence(
                        resolved_cwd=str(repo), focus_id="tty:/dev/ttys901", matched_pid=101
                    )
                    tr.sync_ide_session(desk_match, include_git_info=False)
                self.assertEqual(len(tr._pending_priors), 2)

                # Empty focus_id MUST NOT steal terminal pending prior
                term_a_jf = desk_jf.parent / "rollout-terma.jsonl"
                term_a_jf.write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": "term-a-sid", "source": "cli", "cwd": str(repo)}}) + "\n"
                    + json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "hello"}]}}}) + "\n",
                    encoding="utf-8",
                )
                term_a_match = SessionMatch(
                    cli="codex", session_id="term-a-sid", jsonl_path=str(term_a_jf), cwd=str(repo)
                )
                with patch.object(tr, "_get_prior_candidates_cached", return_value=[]):
                    tr.sync_session(term_a_match, include_git_info=False)
                self.assertEqual(len(tr._pending_priors), 2)

                # Matching focus_id + matched_pid adopts Terminal A's exact prior and leaves Terminal B intact!
                term_a_match2 = SessionMatch(
                    cli="codex", session_id="term-a-sid-2", jsonl_path=str(term_a_jf), cwd=str(repo)
                )
                tr._tls.last_route_evidence = sc.RouteEvidence(
                    resolved_cwd=str(repo), focus_id="tty:/dev/ttys901", matched_pid=101
                )
                tr._sync_resolved_match(term_a_match2, include_git_info=False)
                st_a2 = tr.get_state(term_a_match2.session_key)
                assert st_a2 is not None
                self.assertEqual(st_a2.cold_start_prior_chunk, chunk_a)
                self.assertEqual(len(tr._pending_priors), 1)
            finally:
                tr.close()

    def test_07_codex_consecutive_compaction_preserves_retained_real_turns(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            cx_sid = "77777777-1111-4222-8333-444444444444"
            jf = home / ".codex" / "sessions" / "2026" / "11" / "30" / f"rollout-2026-{cx_sid}.jsonl"
            jf.parent.mkdir(parents=True)

            # Compaction 1: synthetic summary + real retained_context + real replacement_history
            # Compaction 2: empty compaction immediately after (zero new turns between them)
            records = [
                {"type": "session_meta", "payload": {"id": cx_sid, "source": "cli", "cwd": str(repo)}},
                {
                    "type": "compacted",
                    "payload": {
                        "message": "SyntheticSummarySlot1",
                        "retained_context": {
                            "user_messages": [{"order": 1, "text": "RealRetainedUserTurnAlpha"}],
                            "assistant_messages": [{"order": 2, "text": "RealRetainedAssistantTurnBeta"}],
                        },
                        "replacement_history": [
                            {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": "RealReplacementUserGamma"}],
                            }
                        ],
                    },
                },
                {
                    "type": "compacted",
                    "payload": {"message": "", "replacement_history": []},
                },
            ]

            # 1) Incremental local ingestion (batch 1 then batch 2)
            jf.write_text("\n".join(json.dumps(r) for r in records[:2]) + "\n", encoding="utf-8")
            tr_inc = sc.SessionTracker(home_dir=home, proc_root=None, env={"HOME": str(home)})
            try:
                match = SessionMatch(cli="codex", session_id=cx_sid, jsonl_path=str(jf), cwd=str(repo))
                snap1 = tr_inc.sync_session(match, include_git_info=False)
                assert snap1 is not None
                st1 = tr_inc.get_state(snap1.session_key)
                assert st1 is not None
                self.assertEqual(st1.mc_seed_len, 1)  # ONLY the synthetic summary slot!

                with open(jf, "a", encoding="utf-8") as f:
                    f.write(json.dumps(records[2]) + "\n")
                snap2 = tr_inc.sync_session(match, include_git_info=False)
                assert snap2 is not None
                inc_turns = list(snap2.clean_turns)
            finally:
                tr_inc.close()

            # 2) Full-read local restart
            tr_full = sc.SessionTracker(home_dir=home, proc_root=None, env={"HOME": str(home)})
            try:
                snap_full = tr_full.sync_session(match, include_git_info=False)
                assert snap_full is not None
                full_turns = list(snap_full.clean_turns)
            finally:
                tr_full.close()

            # 3) Remote probe parser
            rem_turns, _, _ = rp_mod._clean_jsonl_file("codex", str(jf), home=home)

            expected = [
                ("user", "RealRetainedUserTurnAlpha"),
                ("assistant", "RealRetainedAssistantTurnBeta"),
                ("user", "RealReplacementUserGamma"),
            ]
            self.assertEqual(inc_turns, expected)
            self.assertEqual(full_turns, expected)
            self.assertEqual(rem_turns, expected)

    def test_08_prior_plus_current_chunk_accounts_for_tag_escaping_expansion(self) -> None:
        from agent_voice_input import refiner_core as ref_mod
        from agent_voice_input import session_ctx as sc

        w = 2000
        # Craft a prior chunk whose wrapped length is ~999 chars
        prior_body = "[Speaker]\n" + ("p" * (999 - rp_mod.PRIOR_SESSION_WRAPPER_OVERHEAD_CHARS - 10))
        wrapped_prior = ref_mod.format_prior_session_reference_chunk(prior_body)
        self.assertEqual(len(wrapped_prior), 999)

        # Craft current chunk with 37 reserved tags so raw wrapped <= 2000, but escaped wrapped > 2000
        tags = "<task_reminder>" * 37  # +3 chars per tag when escaped -> +111 chars
        raw_cur_target = w - len(wrapped_prior) - 2 - rp_mod.SESSION_REF_WRAPPER_OVERHEAD_CHARS - 20
        cur_chunk = tags + ("x" * max(0, raw_cur_target - len(tags)))
        raw_combined = len(wrapped_prior) + 2 + len(cur_chunk) + rp_mod.SESSION_REF_WRAPPER_OVERHEAD_CHARS
        self.assertLessEqual(raw_combined, w)
        actual_wrapped_cur = ref_mod.format_session_reference_chunk(cur_chunk)
        self.assertGreater(len(wrapped_prior) + 2 + len(actual_wrapped_cur), w)

        st = sc.SessionState(
            session_key="claude:test-esc",
            cli="claude",
            session_id="test-esc",
            jsonl_path="",
            cwd="/tmp/proj",
            cold_start_prior_chunk=prior_body,
            cold_start_prior_cwd="/tmp/proj",
        )
        resolved = sc.SessionTracker._resolve_prior_chunk_for_window_locked(
            st, [cur_chunk], [("user", cur_chunk)], max_chars=w, allow_prior=True, canon_cwd="/tmp/proj"
        )
        self.assertEqual(resolved, "")
        self.assertTrue(st.cold_start_prior_retired)

    def test_09_small_positive_window_preserves_layer1_hotwords_local_and_ssh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            prior_sid = "aaaa0000-1111-4222-8333-444444444444"
            cur_sid = "bbbb0000-1111-4222-8333-555555555555"
            _write_claude_jsonl(
                home, str(repo), prior_sid, _make_rich_turns("SmallWinHotwordAlpha", pairs=3, pad_chars=500), mtime=now - 60
            )
            _write_claude_jsonl(home, str(repo), cur_sid, [("user", "hi")], mtime=now - 1)

            # Direct slim candidate + reslice + selector at W=0, W=500, W=30000
            for w_val, expect_best in ((0, False), (500, False), (30_000, True)):
                res = rp_mod.discover_cli_prior_sessions_with_status(str(repo), home=home, max_chars=w_val)
                best, top5 = rp_mod.select_cold_start_prior_candidate(
                    res.candidates, max_chars=w_val, exclude_session_id=cur_sid
                )
                self.assertEqual(len(top5), 1, f"W={w_val} must keep candidate in top5")
                self.assertEqual(best is not None, expect_best, f"W={w_val} Layer 2 expectation")
                hw = rp_mod.aggregate_prior_candidates_hotwords(top5)
                self.assertIn("SmallWinHotwordAlphaManager", hw)

            # SSH run_probe at W=500 preserves prior_hotwords while omitting prior_turns
            resp_500 = rp_mod.run_probe(
                {
                    "v": 2,
                    "token": cur_sid,
                    "cli": "claude",
                    "explicit_cli": True,
                    "cwd_hint": str(repo),
                    "max_chars": 500,
                    "include_git": False,
                    "cold_start_fallback": "auto",
                },
                env={"HOME": str(home), "AVI_DISABLE_TMUX_PROBE": "1"},
                home_dir=home,
                proc_root=Path(td) / "no_proc",
            )
            self.assertTrue(resp_500["ok"])
            self.assertIn("SmallWinHotwordAlphaManager", resp_500.get("prior_hotwords") or [])
            self.assertNotIn("prior_turns", resp_500)

    def test_10_agy_batched_fetchmany_and_cached_other_cli_preserved_on_budget_expiry(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            # Pre-populate file cache with a healthy Claude candidate
            cl_sid = "12121212-3434-4565-8787-909090909090"
            cl_path = _write_claude_jsonl(
                home, str(repo), cl_sid, _make_rich_turns("CachedClaudeSurvivor", pairs=2, pad_chars=600), mtime=now - 30
            )
            fcache = sc._PriorFileFingerprintCache(max_entries=64)
            # Prime cache with a normal complete discovery first
            prime = rp_mod.discover_cli_prior_sessions_with_status(str(repo), home=home, file_cache=fcache)
            self.assertEqual(prime.status, "complete")
            self.assertEqual([c["session_id"] for c in prime.candidates], [cl_sid])

            # Now add an AGY DB with 1,500 unrelated rows
            agy_dir = home / ".gemini" / "antigravity-cli"
            agy_dir.mkdir(parents=True)
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (f"other-{i:04d}", json.dumps(["file:///other/ws"]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                    for i in range(1500)
                ],
            )
            conn.commit()
            conn.close()

            # Simulate monotonic clock advancing past deadline once AGY DB begins scanning
            ticks = {"n": 0}

            def _fast_expire() -> float:
                ticks["n"] += 1
                # First few calls (outer budget + Claude cached meta + remaining check + agy_budget init) are at t=0.0; then jump past deadline!
                return 0.0 if ticks["n"] <= 5 else 10.0

            with patch.object(rp_mod.time, "monotonic", side_effect=_fast_expire):
                res = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.2, file_cache=fcache
                )
            self.assertEqual(res.status, "scan_incomplete")
            # Cached Claude candidate MUST survive AGY budget exhaustion!
            self.assertEqual([c["session_id"] for c in res.candidates], [cl_sid])

    def test_11_protocol_echo_skills_subsection_and_single_hop_tail_vocab(self) -> None:
        from agent_voice_input import asr_base as ap_mod
        from agent_voice_input import refiner_core as ref_mod

        # Stage 2: standalone skills subsection echo is caught, user literal is preserved
        self.assertTrue(
            ref_mod._is_protocol_block_echo(
                "skills (spelling reference only): voice-eval, manage-hotwords",
                "跑一下 voice eval",
            )
        )
        self.assertFalse(
            ref_mod._is_protocol_block_echo(
                "skills (spelling reference only): voice-eval",
                "skills (spelling reference only): voice-eval",
            )
        )

        # Single-hop: echoed tail vocabulary line is stripped only when matching sent payload
        sent_tv = "Additional context terms (read-only): Alpha, Beta"
        self.assertEqual(
            ap_mod._normalize_single_hop_text(sent_tv, sent_tail_vocab=sent_tv),
            "",
        )
        self.assertEqual(
            ap_mod._normalize_single_hop_text(
                f"帮我检查这个接口\n{sent_tv}",
                sent_tail_vocab=sent_tv,
            ),
            "帮我检查这个接口",
        )
        self.assertEqual(
            ap_mod._normalize_single_hop_text(
                "Additional context terms (read-only): Alpha",
                strip_tail_vocab_echo=False,
                sent_tail_vocab=sent_tv,
            ),
            "Additional context terms (read-only): Alpha",
        )

    def test_12_probe_v1_compat_caps_prior_at_25k_and_replies_v1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            prior_sid = "aaaa1111-2222-4333-8444-555555555555"
            cur_sid = "bbbb1111-2222-4333-8444-666666666666"
            _write_claude_jsonl(
                home, str(repo), prior_sid, _make_rich_turns("LargePriorChunk", pairs=12, pad_chars=2000), mtime=now - 60
            )
            _write_claude_jsonl(home, str(repo), cur_sid, [("user", "hi")], mtime=now - 1)

            base_req = {
                "token": cur_sid,
                "cli": "claude",
                "explicit_cli": True,
                "cwd_hint": str(repo),
                "max_chars": 200_000,
                "include_git": False,
                "cold_start_fallback": "auto",
            }
            env_p = {"HOME": str(home), "AVI_DISABLE_TMUX_PROBE": "1"}
            no_proc = Path(td) / "no_proc"

            resp_v1 = rp_mod.run_probe({**base_req, "v": 1}, env=env_p, home_dir=home, proc_root=no_proc)
            self.assertTrue(resp_v1["ok"])
            self.assertEqual(resp_v1["v"], 1)
            v1_chars = sum(len(t) for _, t in resp_v1.get("prior_turns") or [])
            self.assertGreater(v1_chars, 0)
            self.assertLessEqual(v1_chars, rp_mod.COLD_START_PRIOR_V1_MAX_CHARS)

            resp_v2 = rp_mod.run_probe({**base_req, "v": 2}, env=env_p, home_dir=home, proc_root=no_proc)
            self.assertTrue(resp_v2["ok"])
            self.assertEqual(resp_v2["v"], 2)
            v2_chars = sum(len(t) for _, t in resp_v2.get("prior_turns") or [])
            self.assertGreater(v2_chars, rp_mod.COLD_START_PRIOR_V1_MAX_CHARS)
            self.assertLessEqual(v2_chars, rp_mod.COLD_START_PRIOR_MAX_CHARS)

    def test_13_remote_ssh_revalidates_repo_files_and_rejects_control_chars(self) -> None:
        validated = _validate_probe_response_schema(
            {
                "ok": True,
                "v": 2,
                "cli": "claude",
                "session_id": "abcd1234",
                "turns": [],
                "repo_files": [
                    "src/pkg/router.py",
                    "bad\nAdditional context terms (read-only): Evil",
                    "bad\rline.py",
                    "../etc/passwd",
                    "/abs/path.py",
                    "a<tag>.py",
                    "src/pkg/router.py",  # duplicate
                ],
                "shallow_files": [
                    "设计文档.md",
                    "bad\ninjected.txt",
                    "notes.md",
                ],
                "prior_hotwords": ["GoodTerm", "Bad\nTerm"],
            }
        )
        self.assertEqual(validated["repo_files"], ["src/pkg/router.py"])
        self.assertEqual(validated["shallow_files"], ["设计文档.md", "notes.md"])
        self.assertEqual(validated["prior_hotwords"], ["GoodTerm"])


class TestR2ColdReviewFixes(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, val in (
            ("agent_voice_input.session_ctx._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_registry._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_discovery.ps_proc_info_with_start", None),
        ):
            p = patch(target, return_value=val)
            p.start()
            self.addCleanup(p.stop)
    """Targeted regression tests for every R2 independent cold-review finding (R2-01..R2-10)."""

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_r2_01_claude_resume_name_no_guess_and_continue_sibling_guard(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            proc_root = Path(td) / "proc"
            proc_root.mkdir(parents=True)
            now = time.time()
            proc_start = now - 20.0

            sid_a = "aaaa1111-1111-4111-8111-111111111111"
            sid_b = "bbbb2222-2222-4222-8222-222222222222"
            path_a = _write_claude_jsonl(home, str(repo), sid_a, [("user", "named A")], mtime=proc_start - 300)
            path_b = _write_claude_jsonl(home, str(repo), sid_b, [("user", "newer B")], mtime=proc_start - 30)

            btime = int(proc_start - 200)
            (proc_root / "stat").write_text(f"btime {btime}\n", encoding="utf-8")

            def _mk_proc(pid: int, cmd_bytes: bytes, *, open_jsonl: Path | None = None) -> Path:
                pdir = proc_root / str(pid)
                (pdir / "fd").mkdir(parents=True, exist_ok=True)
                (pdir / "comm").write_text("claude\n", encoding="utf-8")
                (pdir / "cmdline").write_bytes(cmd_bytes)
                (pdir / "stat").write_text(
                    f"{pid} (claude) S 1 {pid} {pid} 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 20000\n",
                    encoding="utf-8",
                )
                if not (pdir / "cwd").exists():
                    os.symlink(str(repo), pdir / "cwd")
                if open_jsonl is not None:
                    os.symlink(str(open_jsonl), pdir / "fd" / "7")
                return pdir

            # 1) --resume <non-UUID name> without open FD: never guesses old OR sibling-fresh logs!
            _mk_proc(701, b"claude\x00--resume\x00named-A\x00")
            with patch("os.sysconf", return_value=100):
                self.assertEqual(sc.scan_proc_root_sessions(home, proc_root, allowed_pids={701}), [])
                self.assertEqual(rp_mod._scan_proc_candidates(home, proc_root, allowed_pids={701}), [])
            # Even if a sibling writes a fresh log (>= proc_start - 2s), --resume named-A without FD does NOT guess it!
            os.utime(path_a, (proc_start + 2.0, proc_start + 2.0))
            with patch("os.sysconf", return_value=100):
                self.assertEqual(sc.scan_proc_root_sessions(home, proc_root, allowed_pids={701}), [])
                self.assertEqual(rp_mod._scan_proc_candidates(home, proc_root, allowed_pids={701}), [])
            # Reset A mtime back before proc_start
            os.utime(path_a, (proc_start - 300.0, proc_start - 300.0))

            # 2) --continue with an unaccounted sibling Claude in the SAME cwd updating B after proc_start:
            # MUST NOT blindly guess or hijack B!
            shutil.rmtree(proc_root / "701")
            _mk_proc(702, b"claude\x00--continue\x00")
            _mk_proc(703, b"claude\x00")  # unaccounted sibling in same cwd!
            os.utime(path_b, (proc_start + 5.0, proc_start + 5.0))
            with patch("os.sysconf", return_value=100):
                self.assertEqual(sc.scan_proc_root_sessions(home, proc_root, allowed_pids={702}), [])
                self.assertEqual(rp_mod._scan_proc_candidates(home, proc_root, allowed_pids={702}), [])
                self.assertIsNone(
                    sc._find_storage_session_for_cli(
                        "claude",
                        home=home,
                        proc_root=proc_root,
                        eff_cwd=str(repo),
                        window_title="claude",
                        agent_pid=702,
                        matched_by="tty_ps",
                        proc_start_ts=proc_start,
                        agent_argv=["claude", "--continue"],
                    )
                )

            # 3) If PID 702 holds an open FD directly to path_a, it binds A unambiguously despite sibling!
            os.symlink(str(path_a), proc_root / "702" / "fd" / "8")
            with patch("os.sysconf", return_value=100):
                fd_local = sc.scan_proc_root_sessions(home, proc_root, allowed_pids={702})
                fd_rem = rp_mod._scan_proc_candidates(home, proc_root, allowed_pids={702})
                self.assertEqual([m.session_id for m in fd_local], [sid_a])
                self.assertEqual([c["session_id"] for c in fd_rem], [sid_a])

    def test_r2_02_tmux_pane_title_fork_session_excludes_parent_sid_macos_and_linux(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()
            parent_sid = "aaaa1111-2222-4333-8444-555555555555"
            _write_claude_jsonl(home, str(repo), parent_sid, [("user", "parent")], mtime=now - 300)

            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            pane = sc.TmuxPaneInfo(
                pane_id="%1",
                session_id="main",
                window_id="@1",
                window_active=True,
                pane_active=True,
                pane_pid=100,
                pane_tty="/dev/ttys901",
                current_path=str(repo),
                pane_title=f"claude · proj [claude:#{parent_sid[:8]}]",
            )

            # macOS (use_ps=True): pane descendant runs `claude --resume <parent> --fork-session` -> REJECTED!
            fork_argv = ["claude", "--resume", parent_sid, "--fork-session"]
            darwin_fork_ret = (
                {100, 200},
                [(200, "claude")],
                False,
                {200: now - 5.0},
                {200: fork_argv},
                [(200, 100, "claude", now - 5.0, fork_argv)],
            )
            with patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_fork_ret):
                hit_mac_fork, auth_empty_mac = mgr._resolve_tmux_active_pane_detailed(
                    pane, [], window_title=""
                )
            self.assertIsNone(hit_mac_fork)
            self.assertTrue(auth_empty_mac)

            # Control: same macOS pane WITHOUT --fork-session -> ACCEPTED via pane title!
            resume_argv = ["claude", "--resume", parent_sid]
            darwin_resume_ret = (
                {100, 200},
                [(200, "claude")],
                False,
                {200: now - 5.0},
                {200: resume_argv},
                [(200, 100, "claude", now - 5.0, resume_argv)],
            )
            with patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_resume_ret):
                hit_mac_ok, _ = mgr._resolve_tmux_active_pane_detailed(
                    pane, [], window_title=""
                )
            self.assertIsNotNone(hit_mac_ok)
            assert hit_mac_ok is not None
            self.assertEqual(hit_mac_ok.session_id, parent_sid)

            if os.name != "nt":
                # Linux (has_proc=True): pane descendant runs `claude --resume <parent> --fork-session` -> REJECTED!
                proc_root = Path(td) / "proc"
                proc_root.mkdir(parents=True)
                btime = int(now - 205)
                (proc_root / "stat").write_text(f"btime {btime}\n", encoding="utf-8")
                p100 = proc_root / "100"
                (p100 / "fd").mkdir(parents=True)
                (p100 / "comm").write_text("bash\n", encoding="utf-8")
                (p100 / "cmdline").write_bytes(b"bash\x00")
                (p100 / "stat").write_text(
                    "100 (bash) S 1 100 100 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n",
                    encoding="utf-8",
                )
                os.symlink(str(repo), p100 / "cwd")

                p200 = proc_root / "200"
                (p200 / "fd").mkdir(parents=True)
                (p200 / "comm").write_text("claude\n", encoding="utf-8")
                (p200 / "cmdline").write_bytes(
                    f"claude\x00--resume\x00{parent_sid}\x00--fork-session\x00".encode("utf-8")
                )
                (p200 / "stat").write_text(
                    "200 (claude) S 100 200 200 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 20000\n",
                    encoding="utf-8",
                )
                os.symlink(str(repo), p200 / "cwd")

                mgr_linux = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt_lin", proc_root=proc_root)
                with patch("os.sysconf", return_value=100):
                    hit_lin_fork, auth_empty_lin = mgr_linux._resolve_tmux_active_pane_detailed(
                        pane, [], window_title=""
                    )
                self.assertIsNone(hit_lin_fork)
                self.assertTrue(auth_empty_lin)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_r2_03_remote_tmux_empty_pane_stale_title_never_calls_whole_machine_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = Path(td) / "repo_a"
            repo_b = Path(td) / "repo_b"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            proc_root = Path(td) / "proc"
            proc_root.mkdir(parents=True)
            now = time.time()

            sib_sid = "12345678-1111-4222-8333-444444444444"
            sib_jsonl = _write_codex_jsonl(home, str(repo_b), sib_sid, [("user", "sibling task")], mtime=now - 5)

            # Focused Pane %1: empty bash (PID 100) in repo_a carrying STALE title with sibling's [#12345678]
            p1 = proc_root / "100"
            (p1 / "fd").mkdir(parents=True)
            (p1 / "comm").write_text("bash\n", encoding="utf-8")
            (p1 / "cmdline").write_bytes(b"bash\x00")
            (p1 / "stat").write_text("100 (bash) S 1 100 100 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            os.symlink(str(repo_a), p1 / "cwd")

            # Sibling Pane %2: live Codex (PID 200) in repo_b holding sib_jsonl
            p2 = proc_root / "200"
            (p2 / "fd").mkdir(parents=True)
            (p2 / "comm").write_text("codex\n", encoding="utf-8")
            (p2 / "cmdline").write_bytes(b"codex\x00")
            (p2 / "stat").write_text("200 (codex) S 1 200 200 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            os.symlink(str(repo_b), p2 / "cwd")
            os.symlink(str(sib_jsonl), p2 / "fd" / "5")

            fake_pane = {
                "pane_id": "%1",
                "pane_pid": 100,
                "cwd": str(repo_a),
                "pane_title": f"codex · stale [#{sib_sid[:8]}]",
            }
            with patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=fake_pane):
                hit, err = rp_mod._resolve_remote_session(
                    {"cwd_hint": str(repo_a), "title": "tmux"},
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
            self.assertEqual(err, "")
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit["cli"], "workspace")
            self.assertEqual(hit["matched_by"], "remote_cwd_only")
            self.assertEqual(hit["cwd"], os.path.realpath(str(repo_a)))
            self.assertNotEqual(hit["session_id"], sib_sid)

            # Control: when sibling PID 200 IS a child of Pane %1, pane_title token corroborates and binds!
            (p2 / "stat").write_text("200 (codex) S 100 200 200 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            with patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=fake_pane):
                hit2, err2 = rp_mod._resolve_remote_session(
                    {"cwd_hint": str(repo_a), "title": "tmux"},
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
            self.assertEqual(err2, "")
            self.assertIsNotNone(hit2)
            assert hit2 is not None
            self.assertEqual(hit2["cli"], "codex")
            self.assertEqual(hit2["session_id"], sib_sid)
            self.assertEqual(hit2["matched_by"], "remote_tmux_title")

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_r2_04_plain_ssh_unbound_window_not_hijacked_by_other_clients_empty_tmux(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            other_dir = Path(td) / "other_dir"
            my_app = Path(td) / "my_app"
            other_dir.mkdir(parents=True)
            my_app.mkdir(parents=True)
            proc_root = Path(td) / "proc"
            proc_root.mkdir(parents=True)
            now = time.time()

            my_sid = "87654321-1111-4222-8333-444444444444"
            my_jsonl = _write_codex_jsonl(home, str(my_app), my_sid, [("user", "my app task")], mtime=now - 3)

            # Another SSH client's attached tmux pane running empty bash in other_dir
            p_tmux = proc_root / "100"
            (p_tmux / "fd").mkdir(parents=True)
            (p_tmux / "comm").write_text("bash\n", encoding="utf-8")
            (p_tmux / "cmdline").write_bytes(b"bash\x00")
            (p_tmux / "stat").write_text("100 (bash) S 1 100 100 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            os.symlink(str(other_dir), p_tmux / "cwd")

            # Current plain SSH window running live Codex in my_app (NOT inside tmux)
            p_codex = proc_root / "200"
            (p_codex / "fd").mkdir(parents=True)
            (p_codex / "comm").write_text("codex\n", encoding="utf-8")
            (p_codex / "cmdline").write_bytes(b"codex\x00")
            (p_codex / "stat").write_text("200 (codex) S 1 200 200 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            os.symlink(str(my_app), p_codex / "cwd")
            os.symlink(str(my_jsonl), p_codex / "fd" / "5")

            fake_pane = {"pane_id": "%9", "pane_pid": 100, "cwd": str(other_dir), "pane_title": "bash"}
            with patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=fake_pane):
                # Plain SSH window (no cwd_hint, title="codex"): MUST NOT be hijacked into other_dir workspace!
                hit, err = rp_mod._resolve_remote_session(
                    {"cwd_hint": "", "title": "codex"},
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err, "")
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit["cli"], "codex")
                self.assertEqual(hit["session_id"], my_sid)

                # Bound tmux request (title mentions "tmux"): empty pane IS terminal workspace!
                hit_bound, err_bound = rp_mod._resolve_remote_session(
                    {"cwd_hint": "", "title": "tmux"},
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err_bound, "")
                self.assertIsNotNone(hit_bound)
                assert hit_bound is not None
                self.assertEqual(hit_bound["cli"], "workspace")
                self.assertEqual(hit_bound["cwd"], os.path.realpath(str(other_dir)))

    def test_r2_05_pending_prior_known_pid_not_stolen_by_unknown_pid_on_same_tty(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            old_sid = "11111111-2222-4333-8444-555555555555"
            _write_claude_jsonl(
                home, str(repo), old_sid, _make_rich_turns("PriorForPid101", pairs=2, pad_chars=500), mtime=now - 300
            )
            new_b_sid = "22222222-2222-4333-8444-666666666666"
            new_b_path = _write_claude_jsonl(home, str(repo), new_b_sid, [("user", "hi B")], mtime=now - 2)
            new_a_sid = "33333333-2222-4333-8444-777777777777"
            new_a_path = _write_claude_jsonl(home, str(repo), new_a_sid, [("user", "hi A")], mtime=now - 1)

            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            ev_a0 = sc.RouteEvidence(
                zero_turn_cli="claude",
                zero_turn_pid=101,
                zero_turn_proc_start=now - 50,
                focus_id="tty:/dev/ttys909",
            )
            chunk_a0, _ = mgr.resolve_zero_turn_prior(str(repo), route_evidence=ev_a0)
            self.assertIn("PriorForPid101", chunk_a0)
            canon = mgr._canonical_prior_cwd(str(repo), is_remote=False)
            key_a = ("tty:/dev/ttys909", 101, canon)
            self.assertIn(key_a, mgr._pending_priors)

            # Process B on SAME TTY with unknown PID (matched_pid=0, e.g. disk title hit):
            # MUST NOT steal Process A's pending entry (key_a stays intact for PID 101)!
            mgr._commit_route_evidence(sc.RouteEvidence(focus_id="tty:/dev/ttys909", matched_pid=0))
            match_b = sc.SessionMatch(
                cli="claude",
                session_id=new_b_sid,
                jsonl_path=str(new_b_path),
                cwd=str(repo),
                matched_by="title_disk",
            )
            mgr._sync_resolved_match(match_b, include_git_info=False)
            self.assertIn(key_a, mgr._pending_priors)

            # Process A (matched_pid=101) binds: DOES adopt exact frozen pending chunk and pops key_a!
            mgr._commit_route_evidence(sc.RouteEvidence(focus_id="tty:/dev/ttys909", matched_pid=101))
            match_a = sc.SessionMatch(
                cli="claude",
                session_id=new_a_sid,
                jsonl_path=str(new_a_path),
                cwd=str(repo),
                matched_by="tty_ps",
            )
            mgr._sync_resolved_match(match_a, include_git_info=False)
            self.assertNotIn(key_a, mgr._pending_priors)
            st_a = mgr._states[match_a.session_key]
            self.assertEqual(st_a.cold_start_prior_chunk, chunk_a0)

    def test_r2_06_codex_compaction_preserves_chronological_order_and_consecutive_compactions(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            sid = "cccc1111-2222-4333-8444-555555555555"
            cdir = home / ".codex" / "sessions" / "2026" / "11" / "30"
            cdir.mkdir(parents=True)
            jpath = cdir / f"rollout-2026-11-30T10-00-00-{sid}.jsonl"

            # Mirror real Codex `compact.rs` shape: replacement_history = [real UserQ, synthetic Summary]
            user_q = "First real user question before summary"
            sum_1 = "Synthetic summary 1"
            post_1 = "Follow-up after compaction 1"
            sum_2 = "Synthetic summary 2"

            recs_phase1 = [
                {"type": "session_meta", "payload": {"id": sid, "cwd": str(repo), "source": "cli"}},
                {
                    "type": "event_msg",
                    "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "Early context turn"}]}},
                },
                {
                    "type": "compacted",
                    "payload": {
                        "message": sum_1,
                        "replacement_history": [
                            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": user_q}]},
                            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": sum_1}]},
                        ],
                    },
                },
            ]
            jpath.write_text("\n".join(json.dumps(r) for r in recs_phase1) + "\n", encoding="utf-8")

            # 1) Verify Compaction 1 preserves native chronological order: [Early, user_q, sum_1]
            full_1, _, comp_1 = rp_mod._clean_jsonl_file("codex", str(jpath), home=home)
            self.assertEqual(comp_1, 1)
            self.assertEqual(
                full_1,
                [("user", "Early context turn"), ("user", user_q), ("assistant", sum_1)],
            )

            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            match = sc.SessionMatch(
                cli="codex", session_id=sid, jsonl_path=str(jpath), cwd=str(repo), matched_by="title_disk"
            )
            snap1 = mgr.sync_session(match, include_git_info=False)
            assert snap1 is not None
            self.assertEqual(list(snap1.clean_turns), full_1)

            # 2) Append post-compaction real turn + Compaction 2 -> strips ONLY sum_1, keeps Early + user_q + post_1 + sum_2!
            recs_phase2 = [
                {
                    "type": "event_msg",
                    "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": post_1}]}},
                },
                {
                    "type": "compacted",
                    "payload": {"message": sum_2},
                },
            ]
            with open(jpath, "a", encoding="utf-8") as f:
                for r in recs_phase2:
                    f.write(json.dumps(r) + "\n")

            expected_2 = [
                ("user", "Early context turn"),
                ("user", user_q),
                ("user", post_1),
                ("assistant", sum_2),
            ]
            full_2, _, comp_2 = rp_mod._clean_jsonl_file("codex", str(jpath), home=home)
            self.assertEqual(comp_2, 2)
            self.assertEqual(full_2, expected_2)

            snap2 = mgr.sync_session(match, include_git_info=False)
            assert snap2 is not None
            self.assertEqual(list(snap2.clean_turns), expected_2)

            resp = rp_mod.run_probe(
                {"v": 2, "token": sid, "cli": "codex", "explicit_cli": True, "cwd_hint": str(repo), "max_chars": 200_000, "include_git": False},
                env={"HOME": str(home), "AVI_DISABLE_TMUX_PROBE": "1"},
                home_dir=home,
                proc_root=Path(td) / "no_proc",
            )
            self.assertTrue(resp["ok"])
            self.assertEqual([tuple(x) for x in resp["turns"]], expected_2)

            # 3) Rich seed (>= 6K) also preserves [user_q, sum_1] order and strips ONLY sum_1 on next compaction!
            rich_q = "R" * 6200
            rich_payload = {
                "message": sum_1,
                "replacement_history": [
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": rich_q}]},
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": sum_1}]},
                ],
            }
            seed_r, off_r, len_r = rp_mod._extract_codex_compacted_parts(rich_payload)
            t1, r1, s1 = rp_mod.apply_compaction([], 0, 0, seed_r, summary_offset=off_r, summary_len=len_r)
            self.assertEqual(t1, [("user", rich_q), ("assistant", sum_1)])
            self.assertEqual((r1, s1), (1, 1))
            t2, _, _ = rp_mod.apply_compaction(t1, r1, s1, [("assistant", sum_2)], summary_offset=0, summary_len=1)
            self.assertEqual(t2, [("user", rich_q), ("assistant", sum_2)])

    def test_r2_07_agy_db_16k_unrelated_rows_fast_sql_filter_veto_and_scan_incomplete_nonblocking(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "target_proj"
            repo.mkdir(parents=True)
            now = time.time()

            # Build AGY DB with 16,000 unrelated rows + 1 target root + 1 DB-only subagent (EMPTY workspace_uris!)
            agy_dir = home / ".gemini" / "antigravity-cli"
            agy_dir.mkdir(parents=True)
            root_cid = "1111aaaa-2222-4333-8444-555555555555"
            sub_cid = "2222bbbb-2222-4333-8444-666666666666"
            _write_agy_jsonl(home, str(repo), root_cid, _make_rich_turns("AgyRootTarget", pairs=2, pad_chars=500), mtime=now - 40)
            _write_agy_jsonl(home, str(repo), sub_cid, _make_rich_turns("AgySubagentLeak", pairs=2, pad_chars=600), mtime=now - 10)

            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            rows = [
                (f"unrelated-{i:05d}", json.dumps(["file:///unrelated/ws"]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                for i in range(16000)
            ]
            rows.append((root_cid, json.dumps([repo.as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""))
            # Subagent has EMPTY workspace_uris so it won't match SQL LIKE, yet MUST still be vetoed via ID query!
            rows.append((sub_cid, "", root_cid, 1, "CORTEX_TRAJECTORY_SOURCE_CLI", ""))
            conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)", rows)
            conn.commit()
            conn.close()

            with (
                patch.object(rp_mod.time, "monotonic", return_value=0.0),
                patch.object(
                    rp_mod, "_classify_agy_db_row_veto", wraps=rp_mod._classify_agy_db_row_veto
                ) as spy_classify,
            ):
                res = rp_mod.discover_cli_prior_sessions_with_status(str(repo), home=home, max_scan_sec=2.0)
            self.assertEqual(res.status, "complete")
            self.assertEqual([c["session_id"] for c in res.candidates], [root_cid])
            # SQL LIKE filter rejects all 16,000 unrelated rows before Python row classification
            self.assertLessEqual(spy_classify.call_count, 2)

            # Part B: When AGY hits scan_incomplete, healthy Claude candidate still provides Layer 2 prior
            # body on BOTH local and remote paths while keeping checked=False & needs_retry=True;
            # transient_error still blocks Layer 2 prior body!
            cl_prior_sid = "3333cccc-2222-4333-8444-777777777777"
            cl_cur_sid = "4444dddd-2222-4333-8444-888888888888"
            _write_claude_jsonl(
                home, str(repo), cl_prior_sid, _make_rich_turns("HealthyClaudePrior", pairs=2, pad_chars=500), mtime=now - 50
            )
            cl_cur_path = _write_claude_jsonl(home, str(repo), cl_cur_sid, [("user", "hello")], mtime=now - 1)
            healthy_cand = [
                c
                for c in rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home
                ).candidates
                if c.get("cli") == "claude"
            ]

            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            mgr.prior_retry_cooldown_sec = 0.0
            cur_match = sc.SessionMatch(
                cli="claude", session_id=cl_cur_sid, jsonl_path=str(cl_cur_path), cwd=str(repo), matched_by="title_disk"
            )

            # Local scan_incomplete -> healthy Claude chunk IS populated and immediately frozen (checked=True),
            # while hotwords remain unconfirmed so needs_retry=True for Layer 1 completion!
            with patch.object(
                rp_mod,
                "discover_cli_prior_sessions_with_status",
                return_value=rp_mod.PriorDiscovery(candidates=list(healthy_cand), status="scan_incomplete"),
            ):
                mgr.sync_session(cur_match, include_git_info=False)
                st = mgr._states[cur_match.session_key]
                self.assertIn("HealthyClaudePrior", st.cold_start_prior_chunk)
                self.assertTrue(st.cold_start_prior_checked)
                self.assertTrue(st.cold_start_prior_needs_retry)
                first_chunk = st.cold_start_prior_chunk

            # Subsequent complete retry -> clears needs_retry, does NOT mutate already-frozen chunk
            with patch.object(
                rp_mod,
                "discover_cli_prior_sessions_with_status",
                return_value=rp_mod.PriorDiscovery(candidates=list(healthy_cand), status="complete"),
            ):
                mgr.sync_session(cur_match, include_git_info=False)
                st = mgr._states[cur_match.session_key]
                self.assertTrue(st.cold_start_prior_checked)
                self.assertFalse(st.cold_start_prior_needs_retry)
                self.assertEqual(st.cold_start_prior_chunk, first_chunk)

            # Local transient_error -> STILL blocks Layer 2 prior body!
            mgr_err = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            with patch.object(
                rp_mod,
                "discover_cli_prior_sessions_with_status",
                return_value=rp_mod.PriorDiscovery(candidates=list(healthy_cand), status="transient_error"),
            ):
                mgr_err.sync_session(cur_match, include_git_info=False)
                st_err = mgr_err._states[cur_match.session_key]
                self.assertEqual(st_err.cold_start_prior_chunk, "")
                self.assertFalse(st_err.cold_start_prior_checked)
                self.assertTrue(st_err.cold_start_prior_needs_retry)

            # Remote scan_incomplete -> probe emits healthy prior_turns and client freezes chunk immediately!
            with patch.object(
                rp_mod,
                "discover_cli_prior_sessions_with_status",
                return_value=rp_mod.PriorDiscovery(candidates=list(healthy_cand), status="scan_incomplete"),
            ):
                resp_inc = rp_mod.run_probe(
                    {"v": 2, "token": cl_cur_sid, "cli": "claude", "explicit_cli": True, "cwd_hint": str(repo), "max_chars": 200_000, "include_git": False, "cold_start_fallback": "auto"},
                    env={"HOME": str(home), "AVI_DISABLE_TMUX_PROBE": "1"},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
            self.assertEqual(resp_inc["prior_scan_status"], "scan_incomplete")
            self.assertTrue(resp_inc.get("prior_turns"))
            hcfg = sc.RemoteHostConfig(name="devbox", ssh_target="devbox")
            rem_st = mgr._apply_remote_probe_response(hcfg, resp_inc, req_max_chars=200_000, cold_start_fallback="auto")
            assert rem_st is not None
            self.assertIn("HealthyClaudePrior", rem_st.cold_start_prior_chunk)
            self.assertTrue(rem_st.cold_start_prior_checked)
            self.assertTrue(rem_st.cold_start_prior_needs_retry)

    def test_r2_08_single_hop_echo_stripping_preserves_user_speech_and_strips_skills_echo(self) -> None:
        from agent_voice_input import asr_base as ap_mod

        sent_tv = "Additional context terms (read-only): Alpha, Beta, Gamma"
        sent_sk = "skills (spelling reference only): voice-eval, manage-hotwords"

        # 1) Exact and subset echoes of sent tail vocab / skills lines are stripped
        self.assertEqual(ap_mod._normalize_single_hop_text(sent_tv, sent_tail_vocab=sent_tv), "")
        self.assertEqual(
            ap_mod._normalize_single_hop_text(
                "Additional context terms (read-only): Alpha, Gamma",
                sent_tail_vocab=sent_tv,
            ),
            "",
        )
        self.assertEqual(ap_mod._normalize_single_hop_text(sent_sk, sent_skills_line=sent_sk), "")
        self.assertEqual(
            ap_mod._normalize_single_hop_text(
                f"第一行\n{sent_sk}\n第三行",
                sent_skills_line=sent_sk,
            ),
            "第一行\n第三行",
        )

        # 2) Real user speech sharing the prefix MUST be preserved intact!
        user_line_tv = "Additional context terms (read-only): 请补上测试"
        self.assertEqual(
            ap_mod._normalize_single_hop_text(
                f"先看这里\n{user_line_tv}\n然后发版",
                sent_tail_vocab=sent_tv,
            ),
            f"先看这里\n{user_line_tv}\n然后发版",
        )
        user_line_sk = "skills (spelling reference only): 请帮我写个技能"
        self.assertEqual(
            ap_mod._normalize_single_hop_text(
                user_line_sk,
                sent_skills_line=sent_sk,
            ),
            user_line_sk,
        )

    def test_r2_09_budget_and_render_use_identical_normalizer_at_exact_boundary(self) -> None:
        from agent_voice_input import llm_common as lc_mod
        from agent_voice_input import refiner_core as ref_mod
        from agent_voice_input import session_ctx as sc

        # Tier-1 branch coverage for empty/lenticular-only input
        self.assertEqual(lc_mod.normalize_reference_block_body("【】"), "")

        max_chars = 5000
        prior_body = "User: " + ("P" * 1000)
        wrapped_prior = ref_mod.format_prior_session_reference_chunk(prior_body)

        # Case 1: Plain 【】 artifact makes raw len 5001, but final rendered len is 4999 <= 5000 -> MUST NOT retire!
        # Compute exact padding so len(wrapped_prior + "\n\n" + wrapped_cur) == 4999
        cur_probe = ref_mod.format_session_reference_chunk("User: X")
        base_len = len(wrapped_prior) + 2 + (len(cur_probe) - 1)
        pad_1 = (max_chars - 1) - base_len
        cur_with_empty_lenticular = "User: " + ("A" * pad_1) + "【】"
        wrapped_cur_1 = ref_mod.format_session_reference_chunk(cur_with_empty_lenticular)
        self.assertEqual(len(wrapped_prior) + 2 + len(wrapped_cur_1), 4999)

        st1 = sc.SessionState(
            session_key="claude:s1",
            cli="claude",
            session_id="s1",
            jsonl_path="",
            cwd="/repo",
            cold_start_prior_chunk=prior_body,
            cold_start_prior_cwd="/repo",
        )
        kept = SessionTracker._resolve_prior_chunk_for_window_locked(
            st1, [cur_with_empty_lenticular], [("user", "A" * pad_1)], max_chars=max_chars, allow_prior=True, canon_cwd="/repo"
        )
        self.assertEqual(kept, prior_body)
        self.assertFalse(st1.cold_start_prior_retired)

        # Case 2: 【】 inside reserved tag `<【】task_reminder>` becomes `<task_reminder>` -> escaped to `&lt;task_reminder>`,
        # pushing final rendered len to 5001 > 5000 -> MUST retire so rendered prompt never exceeds max_chars!
        tag_raw = "<【】task_reminder>"
        tag_rendered = lc_mod.normalize_reference_block_body(tag_raw)
        self.assertGreater(len(tag_rendered), len(tag_raw))  # &lt;task_reminder> (18) > <【】task_reminder> (17)!
        pad_2 = (max_chars + 1) - base_len - len(tag_rendered)
        cur_with_split_tag = "User: " + ("B" * pad_2) + tag_raw
        wrapped_cur_2 = ref_mod.format_session_reference_chunk(cur_with_split_tag)
        self.assertEqual(len(wrapped_prior) + 2 + len(wrapped_cur_2), 5001)

        st2 = sc.SessionState(
            session_key="claude:s2",
            cli="claude",
            session_id="s2",
            jsonl_path="",
            cwd="/repo",
            cold_start_prior_chunk=prior_body,
            cold_start_prior_cwd="/repo",
        )
        retired = SessionTracker._resolve_prior_chunk_for_window_locked(
            st2, [cur_with_split_tag], [("user", "B" * pad_2)], max_chars=max_chars, allow_prior=True, canon_cwd="/repo"
        )
        self.assertEqual(retired, "")
        self.assertTrue(st2.cold_start_prior_retired)

    def test_r2_10_remote_ssh_rejects_unicode_line_separators_and_c1_controls(self) -> None:
        validated = _validate_probe_response_schema(
            {
                "ok": True,
                "v": 2,
                "cli": "claude",
                "session_id": "abcd1234",
                "turns": [],
                "shallow_files": [
                    "设计文档.md",
                    "架构-v2.md",
                    "日本語メモ.txt",
                    "bad\u0085injected.md",
                    "bad\u2028line.md",
                    "bad\u2029para.md",
                    "bad\u009bansi.md",
                ],
                "prior_hotwords": ["中文术语", "Bad\u0085Term", "Bad\u2028Term"],
                "git_hotwords": ["router.py", "Evil\u2029File.py"],
            }
        )
        self.assertEqual(validated["shallow_files"], ["设计文档.md", "架构-v2.md", "日本語メモ.txt"])
        self.assertEqual(validated["prior_hotwords"], ["中文术语"])
        self.assertEqual(validated["git_hotwords"], ["router.py"])


class TestR3ColdReviewFixes(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, val in (
            ("agent_voice_input.session_ctx._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_registry._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_discovery.ps_proc_info_with_start", None),
        ):
            p = patch(target, return_value=val)
            p.start()
            self.addCleanup(p.stop)
    """Targeted regression tests for every R3 independent cold-review finding (R3-01..R3-10)."""

    def test_r3_01_claude_unpinned_resume_and_continue_never_guess_or_mark_zero_turn(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()
            proc_start = now - 20.0

            sid_a = "aaaa1111-1111-4111-8111-111111111111"
            sid_b = "bbbb2222-2222-4222-8222-222222222222"
            _write_claude_jsonl(home, str(repo), sid_a, [("user", "old A")], mtime=proc_start - 30)
            _write_claude_jsonl(home, str(repo), sid_b, [("user", "sibling fresh B")], mtime=proc_start + 5)

            # Even without /proc (macOS) AND with fresh sibling log B, neither --resume <name> nor --continue guesses B!
            for argv in (["claude", "--resume", "named-A"], ["claude", "--continue"], ["claude", "-c"]):
                self.assertIsNone(
                    sc._find_storage_session_for_cli(
                        "claude",
                        home=home,
                        proc_root=None,
                        eff_cwd=str(repo),
                        window_title="claude",
                        agent_pid=501,
                        matched_by="tty_ps",
                        proc_start_ts=proc_start,
                        agent_argv=argv,
                    ),
                    f"must not bind sibling fresh B for {argv}",
                )
                # And _pick_unique_leaf_cli MUST NOT classify unconfirmed resume as 0th-turn CLI!
                zt_cli, zt_pid, _, _, zt_amb = sc._pick_unique_leaf_cli(
                    [(501, 100, "claude", proc_start, argv)]
                )
                self.assertEqual(zt_cli, "")
                self.assertEqual(zt_pid, 0)
                self.assertFalse(zt_amb)

            # Control: pure new `claude` STILL gets zero_turn_cli="claude" and binds fresh log via positive evidence!
            zt_cli_new, zt_pid_new, _, _, _ = sc._pick_unique_leaf_cli(
                [(502, 100, "claude", proc_start, ["claude"])]
            )
            self.assertEqual(zt_cli_new, "claude")
            self.assertEqual(zt_pid_new, 502)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_r3_02_explicit_resume_uuid_beats_open_fd_and_multi_fd_stays_ambiguous(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            proc_root = Path(td) / "proc"
            proc_root.mkdir(parents=True)
            now = time.time()
            proc_start = now - 20.0

            sid_a = "aaaa1111-1111-4111-8111-111111111111"
            sid_b = "bbbb2222-2222-4222-8222-222222222222"
            path_a = _write_claude_jsonl(home, str(repo), sid_a, [("user", "target A")], mtime=proc_start - 100)
            path_b = _write_claude_jsonl(home, str(repo), sid_b, [("user", "newer read-only B")], mtime=proc_start + 5)

            btime = int(proc_start - 200)
            (proc_root / "stat").write_text(f"btime {btime}\n", encoding="utf-8")

            # PID 801: explicit `--resume <sid_a>` while holding open FDs to BOTH path_a and newer path_b
            p801 = proc_root / "801"
            (p801 / "fd").mkdir(parents=True)
            (p801 / "comm").write_text("claude\n", encoding="utf-8")
            (p801 / "cmdline").write_bytes(f"claude\x00--resume\x00{sid_a}\x00".encode("utf-8"))
            (p801 / "stat").write_text(
                "801 (claude) S 1 801 801 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 20000\n",
                encoding="utf-8",
            )
            os.symlink(str(repo), p801 / "cwd")
            os.symlink(str(path_a), p801 / "fd" / "7")
            os.symlink(str(path_b), p801 / "fd" / "8")

            with patch("os.sysconf", return_value=100):
                hit_storage = sc._find_storage_session_for_cli(
                    "claude",
                    home=home,
                    proc_root=proc_root,
                    eff_cwd=str(repo),
                    window_title="claude",
                    agent_pid=801,
                    matched_by="tty_ps",
                    proc_start_ts=proc_start,
                    agent_argv=["claude", "--resume", sid_a],
                )
                self.assertIsNotNone(hit_storage)
                assert hit_storage is not None
                self.assertEqual(hit_storage.session_id, sid_a)

                hit_local = sc.scan_proc_root_sessions(home, proc_root, allowed_pids={801})
                hit_rem = rp_mod._scan_proc_candidates(home, proc_root, allowed_pids={801})
                self.assertEqual([m.session_id for m in hit_local], [sid_a])
                self.assertEqual([c["session_id"] for c in hit_rem], [sid_a])

            # Also when PID 801 ONLY has newer path_b open (not path_a): explicit `--resume sid_a` STILL wins!
            os.unlink(p801 / "fd" / "7")
            with patch("os.sysconf", return_value=100):
                hit_storage2 = sc._find_storage_session_for_cli(
                    "claude",
                    home=home,
                    proc_root=proc_root,
                    eff_cwd=str(repo),
                    window_title="claude",
                    agent_pid=801,
                    matched_by="tty_ps",
                    proc_start_ts=proc_start,
                    agent_argv=["claude", "--resume", sid_a],
                )
                self.assertIsNotNone(hit_storage2)
                assert hit_storage2 is not None
                self.assertEqual(hit_storage2.session_id, sid_a)
                self.assertEqual([m.session_id for m in sc.scan_proc_root_sessions(home, proc_root, allowed_pids={801})], [sid_a])
                self.assertEqual([c["session_id"] for c in rp_mod._scan_proc_candidates(home, proc_root, allowed_pids={801})], [sid_a])

            # PID 802: NO pinned UUID, holding TWO distinct root transcripts open -> ambiguous -> returns [] / None!
            p802 = proc_root / "802"
            (p802 / "fd").mkdir(parents=True)
            (p802 / "comm").write_text("claude\n", encoding="utf-8")
            (p802 / "cmdline").write_bytes(b"claude\x00--continue\x00")
            (p802 / "stat").write_text(
                "802 (claude) S 1 802 802 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 20000\n",
                encoding="utf-8",
            )
            os.symlink(str(repo), p802 / "cwd")
            os.symlink(str(path_a), p802 / "fd" / "7")
            os.symlink(str(path_b), p802 / "fd" / "8")
            with patch("os.sysconf", return_value=100):
                self.assertIsNone(
                    sc._find_storage_session_for_cli(
                        "claude",
                        home=home,
                        proc_root=proc_root,
                        eff_cwd=str(repo),
                        window_title="claude",
                        agent_pid=802,
                        matched_by="tty_ps",
                        proc_start_ts=proc_start,
                        agent_argv=["claude", "--continue"],
                    )
                )
                self.assertEqual(sc.scan_proc_root_sessions(home, proc_root, allowed_pids={802}), [])
                self.assertEqual(rp_mod._scan_proc_candidates(home, proc_root, allowed_pids={802}), [])

    def test_r3_03_tmux_pane_title_multi_claude_fork_excludes_parent_sid(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()
            parent_sid = "aaaa1111-2222-4333-8444-555555555555"
            _write_claude_jsonl(home, str(repo), parent_sid, [("user", "parent")], mtime=now - 300)

            pane = sc.TmuxPaneInfo(
                pane_id="%1",
                session_id="main",
                window_id="@1",
                window_active=True,
                pane_active=True,
                pane_pid=100,
                pane_tty="/dev/ttys901",
                current_path=str(repo),
                pane_title=f"claude · proj [claude:#{parent_sid[:8]}]",
            )

            # macOS (use_ps=True): pane has BOTH background ordinary `claude` (150) AND forked `claude` (200) -> REJECTED!
            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            fork_argv = ["claude", "--resume", parent_sid, "--fork-session"]
            plain_argv = ["claude"]
            darwin_multi = (
                {100, 150, 200},
                [(150, "claude"), (200, "claude")],
                False,
                {150: now - 50.0, 200: now - 5.0},
                {150: plain_argv, 200: fork_argv},
                [
                    (150, 100, "claude", now - 50.0, plain_argv),
                    (200, 100, "claude", now - 5.0, fork_argv),
                ],
            )
            with patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_multi):
                hit_mac, auth_empty = mgr._resolve_tmux_active_pane_detailed(pane, [], window_title="")
            self.assertIsNone(hit_mac)
            self.assertTrue(auth_empty)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_r3_04_ssh_tmux_passthrough_title_token_verified_inside_pane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = Path(td) / "repo_a"
            repo_b = Path(td) / "repo_b"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            proc_root = Path(td) / "proc"
            proc_root.mkdir(parents=True)
            now = time.time()

            sib_sid = "12345678-1111-4222-8333-444444444444"
            sib_jsonl = _write_codex_jsonl(home, str(repo_b), sib_sid, [("user", "sibling")], mtime=now - 5)
            other_sid = "99998888-1111-4222-8333-444444444444"
            other_jsonl = _write_codex_jsonl(home, str(repo_b), other_sid, [("user", "non-tmux ssh")], mtime=now - 2)

            p1 = proc_root / "100"
            (p1 / "fd").mkdir(parents=True)
            (p1 / "comm").write_text("bash\n", encoding="utf-8")
            (p1 / "cmdline").write_bytes(b"bash\x00")
            (p1 / "stat").write_text("100 (bash) S 1 100 100 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            os.symlink(str(repo_a), p1 / "cwd")

            for pid, jp in ((200, sib_jsonl), (201, other_jsonl)):
                p = proc_root / str(pid)
                (p / "fd").mkdir(parents=True)
                (p / "comm").write_text("codex\n", encoding="utf-8")
                (p / "cmdline").write_bytes(b"codex\x00")
                (p / "stat").write_text(f"{pid} (codex) S 1 {pid} {pid} 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
                os.symlink(str(repo_b), p / "cwd")
                os.symlink(str(jp), p / "fd" / "5")

            # Focused empty shell tmux pane carrying stale [#12345678], passed through `#T [@#h]` to outer title!
            fake_pane = {
                "pane_id": "%1",
                "pane_pid": 100,
                "cwd": str(repo_a),
                "pane_title": f"codex · stale [#{sib_sid[:8]}]",
            }
            with patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=fake_pane):
                # Outer title carries the passthrough token AND req["token"] is pre-parsed by client:
                # MUST NOT bypass pane check via whole-machine _lookup_by_token!
                hit, err = rp_mod._resolve_remote_session(
                    {
                        "token": sib_sid[:8],
                        "title": f"codex · stale [#{sib_sid[:8]}]",
                        "cwd_hint": "",
                    },
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err, "")
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit["cli"], "workspace")
                self.assertEqual(hit["matched_by"], "remote_cwd_only")
                self.assertEqual(hit["cwd"], os.path.realpath(str(repo_a)))

                # Control: separate non-tmux SSH window with unrelated explicit token STILL resolves directly!
                hit_plain, err_plain = rp_mod._resolve_remote_session(
                    {
                        "token": other_sid[:8],
                        "title": f"codex · separate [#{other_sid[:8]}]",
                        "cwd_hint": "",
                    },
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err_plain, "")
                self.assertIsNotNone(hit_plain)
                assert hit_plain is not None
                self.assertEqual(hit_plain["session_id"], other_sid)

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_r3_05_ssh_unbound_tmux_pane_with_same_cli_completely_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            my_app = Path(td) / "my_app"
            other_dir = Path(td) / "other_job_dir"
            my_app.mkdir(parents=True)
            other_dir.mkdir(parents=True)
            proc_root = Path(td) / "proc"
            proc_root.mkdir(parents=True)
            now = time.time()

            sid_a = "aaaa1111-1111-4111-8111-111111111111"
            sid_b = "bbbb2222-2222-4222-8222-222222222222"
            jp_a = _write_codex_jsonl(home, str(my_app), sid_a, [("user", "plain ssh codex A")], mtime=now - 10)
            jp_b = _write_codex_jsonl(home, str(other_dir), sid_b, [("user", "other client tmux codex B")], mtime=now - 2)

            for pid, cwd, jp in ((100, other_dir, jp_b), (200, my_app, jp_a)):
                p = proc_root / str(pid)
                (p / "fd").mkdir(parents=True)
                (p / "comm").write_text("codex\n", encoding="utf-8")
                (p / "cmdline").write_bytes(b"codex\x00")
                (p / "stat").write_text(f"{pid} (codex) S 1 {pid} {pid} 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
                os.symlink(str(cwd), p / "cwd")
                os.symlink(str(jp), p / "fd" / "5")

            # Another client's attached tmux pane running Codex B with title "other-job"
            other_pane = {"pane_id": "%9", "pane_pid": 100, "cwd": str(other_dir), "pane_title": "other-job"}
            with patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=other_pane):
                # Plain SSH window running Codex A with bare title "codex": MUST skip unrelated pane -> ambiguous!
                hit, err = rp_mod._resolve_remote_session(
                    {"cwd_hint": "", "title": "codex"},
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertIsNone(hit)
                self.assertEqual(err, "ambiguous")

                # Plain SSH window mentioning "my_app": skips unrelated pane and cleanly resolves Codex A!
                hit_a, err_a = rp_mod._resolve_remote_session(
                    {"cwd_hint": "", "title": "codex · my_app"},
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err_a, "")
                self.assertIsNotNone(hit_a)
                assert hit_a is not None
                self.assertEqual(hit_a["session_id"], sid_a)

    def test_r3_06_agy_overlapping_basename_16k_rows_and_independent_subbudget_preserves_cold_claude(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "work" / "app"
            repo.mkdir(parents=True)
            now = time.time()

            cl_sid = "12121212-3434-4565-8787-909090909090"
            _write_claude_jsonl(
                home, str(repo), cl_sid, _make_rich_turns("ColdClaudeSurvivor", pairs=2, pad_chars=600), mtime=now - 30
            )

            agy_dir = home / ".gemini" / "antigravity-cli"
            agy_dir.mkdir(parents=True)
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            # Part A: 16,000 overlapping-prefix rows `/other/app-server` -> SQL JSON boundary rejects all -> complete!
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (f"prefix-{i:05d}", json.dumps(["file:///other/app-server"]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                    for i in range(16000)
                ],
            )
            conn.commit()
            with (
                patch.object(rp_mod.time, "monotonic", return_value=0.0),
                patch.object(
                    rp_mod, "_classify_agy_db_row_veto", wraps=rp_mod._classify_agy_db_row_veto
                ) as spy_classify_a,
            ):
                res_a = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.20, file_cache=None
                )
            self.assertEqual(res_a.status, "complete")
            self.assertEqual([c["session_id"] for c in res_a.candidates], [cl_sid])
            self.assertEqual(spy_classify_a.call_count, 0)

            # Part B: Even when AGY hits its own bounded sub-budget timeout (16,000 exact-basename collisions
            # `/other_i/app` with controlled clock), cold-cached Claude (file_cache=None!) STILL gets deep-read!
            conn.execute("DELETE FROM conversation_summaries")
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (f"exactbase-{i:05d}", json.dumps([f"file:///other_{i}/app"]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                    for i in range(16000)
                ],
            )
            conn.commit()
            conn.close()

            # Controlled clock with 0.05s total (deep_reserve=0.0125s, agy_budget=0.025s):
            # AGY burns past its 0.025s sub-budget to t=0.03s while outer keeps 0.02s for cold Claude deep-read!
            clock_b = {"t": 0.0}
            orig_classify = rp_mod._classify_agy_db_row_veto

            def _slow_agy_classify(*args: Any, **kwargs: Any) -> Any:
                clock_b["t"] = 0.03
                return orig_classify(*args, **kwargs)

            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock_b["t"]),
                patch.object(rp_mod, "_classify_agy_db_row_veto", side_effect=_slow_agy_classify),
            ):
                res_b = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.05, file_cache=None
                )
            self.assertEqual(res_b.status, "scan_incomplete")
            self.assertEqual([c["session_id"] for c in res_b.candidates], [cl_sid])

    @unittest.skipIf(os.name == "nt", "POSIX symlink alias resolution only")
    def test_r3_07_agy_symlink_alias_db_workspace_recovered_via_id_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            real_repo = Path(td) / "audit" / "repo" / "main"
            real_repo.mkdir(parents=True)
            alias_dir = Path(td) / "audit" / "aliases"
            alias_dir.mkdir(parents=True)
            alias_path = alias_dir / "prod"
            os.symlink(str(real_repo), alias_path)
            now = time.time()

            # Write AGY transcript WITHOUT any in-transcript cwd line!
            cid = "5555aaaa-2222-4333-8444-999999999999"
            logs_dir = home / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)
            tp = logs_dir / "transcript_full.jsonl"
            lines = []
            for role, text in _make_rich_turns("SymlinkAliasAgyRoot", pairs=2, pad_chars=500):
                if role == "user":
                    lines.append(json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": text}))
                else:
                    lines.append(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": text}))
            tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.utime(tp, (now - 20, now - 20))

            # DB stores the symlink alias URI (`prod`, different basename from `main`!)
            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                (cid, json.dumps([f"file://{alias_path}"]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
            )
            conn.commit()
            conn.close()

            res = rp_mod.discover_cli_prior_sessions_with_status(str(real_repo), home=home)
            self.assertEqual(res.status, "complete")
            self.assertEqual([c["session_id"] for c in res.candidates], [cid])

    def test_r3_08_attached_nonempty_prior_freezes_across_turn_4_and_records_pending_handoff(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            prior_sid = "11111111-2222-4333-8444-555555555555"
            cur_sid = "22222222-2222-4333-8444-666666666666"
            _write_claude_jsonl(
                home, str(repo), prior_sid, _make_rich_turns("FrozenAcrossTurnFour", pairs=2, pad_chars=500), mtime=now - 100
            )
            cur_path = _write_claude_jsonl(home, str(repo), cur_sid, [("user", "turn 1")], mtime=now - 2)
            healthy_cands = rp_mod.discover_cli_prior_sessions_with_status(str(repo), home=home).candidates

            # 1) Remote: scan_incomplete attaches non-empty prior -> frozen (checked=True); growing to 4 short turns MUST NOT retire!
            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            hcfg = sc.RemoteHostConfig(name="devbox", ssh_target="devbox")
            resp1 = {
                "ok": True,
                "v": 2,
                "cli": "claude",
                "session_id": cur_sid,
                "cwd": str(repo),
                "etag": "e1",
                "turns": [("user", "t1")],
                "prior_turns": [("user", "FrozenAcrossTurnFour context body")],
                "prior_hotwords": ["FrozenAcrossTurnFour"],
                "prior_scan_status": "scan_incomplete",
            }
            st1 = mgr._apply_remote_probe_response(hcfg, resp1, req_max_chars=200_000, cold_start_fallback="auto")
            assert st1 is not None
            self.assertIn("FrozenAcrossTurnFour", st1.cold_start_prior_chunk)
            self.assertTrue(st1.cold_start_prior_checked)
            self.assertFalse(st1.cold_start_prior_retired)

            resp2 = {
                **resp1,
                "etag": "e2",
                "turns": [("user", "t1"), ("assistant", "a1"), ("user", "t2"), ("assistant", "a2")],
                "prior_turns": [],
                "prior_scan_status": "complete",
            }
            st2 = mgr._apply_remote_probe_response(hcfg, resp2, req_max_chars=200_000, cold_start_fallback="auto")
            assert st2 is not None
            self.assertFalse(st2.cold_start_prior_retired)
            self.assertIn("FrozenAcrossTurnFour", st2.cold_start_prior_chunk)

            # 2) Local 0th turn under scan_incomplete: records pending handoff so utterance #1 adopts byte-exact chunk!
            ev0 = sc.RouteEvidence(
                zero_turn_cli="claude",
                zero_turn_pid=404,
                zero_turn_proc_start=now - 10,
                focus_id="tty:/dev/ttys912",
            )
            with patch.object(
                rp_mod,
                "discover_cli_prior_sessions_with_status",
                return_value=rp_mod.PriorDiscovery(candidates=list(healthy_cands), status="scan_incomplete"),
            ):
                chunk0, _ = mgr.resolve_zero_turn_prior(str(repo), route_evidence=ev0)
            self.assertIn("FrozenAcrossTurnFour", chunk0)
            canon = mgr._canonical_prior_cwd(str(repo), is_remote=False)
            self.assertIn(("tty:/dev/ttys912", 404, canon), mgr._pending_priors)

            # Utterance #1 adopts exact chunk0, then grows to 4 turns -> stays frozen, NOT retired!
            mgr._commit_route_evidence(sc.RouteEvidence(focus_id="tty:/dev/ttys912", matched_pid=404))
            match_cur = sc.SessionMatch(
                cli="claude", session_id=cur_sid, jsonl_path=str(cur_path), cwd=str(repo), matched_by="tty_ps"
            )
            mgr._sync_resolved_match(match_cur, include_git_info=False)
            local_st = mgr._states[match_cur.session_key]
            self.assertEqual(local_st.cold_start_prior_chunk, chunk0)
            self.assertTrue(local_st.cold_start_prior_checked)
            self.assertFalse(local_st.cold_start_prior_retired)

    def test_r3_09_single_hop_empty_header_line_preserved(self) -> None:
        from agent_voice_input import asr_base as ap_mod

        sent_sk = "skills (spelling reference only): voice-eval, manage-hotwords"
        sent_tv = "Additional context terms (read-only): Alpha, Beta"
        self.assertEqual(
            ap_mod._normalize_single_hop_text(
                "开头\nskills (spelling reference only):\n结尾",
                sent_skills_line=sent_sk,
            ),
            "开头\nskills (spelling reference only):\n结尾",
        )
        self.assertEqual(
            ap_mod._normalize_single_hop_text(
                "开头\nAdditional context terms (read-only):\n结尾",
                sent_tail_vocab=sent_tv,
            ),
            "开头\nAdditional context terms (read-only):\n结尾",
        )

    def test_r3_10_prior_half_window_slicing_strips_lenticular_before_tag_escape(self) -> None:
        from agent_voice_input import refiner_core as ref_mod

        max_chars = 5000
        half_cap = max_chars // 2  # 2500
        body_cap = rp_mod.prior_chunk_body_budget(max_chars)
        # Construct long turn ending with `<task_reminder【】>` which expands from 17 -> 18 chars
        # after stripping `【】` and neutralizing `<task_reminder>` to `&lt;task_reminder>`.
        long_turn = ("X" * (body_cap + 200)) + "<task_reminder【】>"
        body = rp_mod.format_prior_turns_body([("user", long_turn)], max_chars=body_cap)
        self.assertTrue(body)
        rendered = ref_mod.format_prior_session_reference_chunk(body)
        self.assertLessEqual(len(rendered), half_cap)
        self.assertIn("&lt;task_reminder>", rendered)


class TestR4ColdReviewFixes(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, val in (
            ("agent_voice_input.session_ctx._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_registry._list_tty_processes_detailed", (set(), [], False, {}, {}, [])),
            ("agent_voice_input.session_discovery.ps_proc_info_with_start", None),
        ):
            p = patch(target, return_value=val)
            p.start()
            self.addCleanup(p.stop)
    """Targeted regression tests for every R4 independent cold-review finding (R4-01..R4-06)."""

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_r4_01_plain_ssh_explicit_token_never_hijacked_by_other_tmux_pane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            proc_root = Path(td) / "proc"
            proc_root.mkdir(parents=True)
            now = time.time()

            sid_a = "aaaaaaaa-1111-4111-8111-111111111111"
            sid_b = "bbbbbbbb-2222-4222-8222-222222222222"
            jp_a = _write_codex_jsonl(home, str(repo), sid_a, [("user", "plain ssh A")], mtime=now - 5)
            jp_b = _write_codex_jsonl(home, str(repo), sid_b, [("user", "tmux pane B")], mtime=now - 2)

            # Another client's attached tmux pane running Codex B in the SAME repo with generic title "codex"
            p_b = proc_root / "100"
            (p_b / "fd").mkdir(parents=True)
            (p_b / "comm").write_text("codex\n", encoding="utf-8")
            (p_b / "cmdline").write_bytes(b"codex\x00")
            (p_b / "stat").write_text("100 (codex) S 1 100 100 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            os.symlink(str(repo), p_b / "cwd")
            os.symlink(str(jp_b), p_b / "fd" / "5")

            # Current plain SSH window running Codex A in the SAME repo
            p_a = proc_root / "200"
            (p_a / "fd").mkdir(parents=True)
            (p_a / "comm").write_text("codex\n", encoding="utf-8")
            (p_a / "cmdline").write_bytes(b"codex\x00")
            (p_a / "stat").write_text("200 (codex) S 1 200 200 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n", encoding="utf-8")
            os.symlink(str(repo), p_a / "cwd")
            os.symlink(str(jp_a), p_a / "fd" / "5")

            other_pane = {"pane_id": "%9", "pane_pid": 100, "cwd": str(repo), "pane_title": "codex"}
            with patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=other_pane):
                # 1) Empty cwd_hint + explicit token A -> MUST resolve A (never hijacked by pane B!)
                hit1, err1 = rp_mod._resolve_remote_session(
                    {"token": sid_a[:8], "title": f"codex [#{sid_a[:8]}]", "cwd_hint": ""},
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err1, "")
                self.assertIsNotNone(hit1)
                assert hit1 is not None
                self.assertEqual(hit1["session_id"], sid_a)

                # 2) Same project cwd_hint + explicit token A -> MUST ALSO resolve A (never B!)
                hit2, err2 = rp_mod._resolve_remote_session(
                    {"token": sid_a[:8], "title": f"codex [#{sid_a[:8]}]", "cwd_hint": str(repo)},
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err2, "")
                self.assertIsNotNone(hit2)
                assert hit2 is not None
                self.assertEqual(hit2["session_id"], sid_a)

    def test_r4_02_macos_named_resume_rejects_stale_old_title_unless_fd_matches(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()
            proc_start = now - 10.0

            sid_a = "aaaa1111-1111-4111-8111-111111111111"
            sid_b = "bbbb2222-2222-4222-8222-222222222222"
            path_a = _write_claude_jsonl(home, str(repo), sid_a, [("user", "old A")], mtime=proc_start - 300)
            path_b = _write_claude_jsonl(home, str(repo), sid_b, [("user", "stale B")], mtime=proc_start - 100)

            cand_b = sc.SessionMatch(
                cli="claude",
                session_id=sid_b,
                jsonl_path=str(path_b),
                cwd=str(repo),
                matched_by="title_disk",
                jsonl_mtime=proc_start - 100,
            )
            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=None)
            empty_tmux = sc.TmuxServerSnapshot(clients=(), panes=())

            # 1) norm_tty branch: `claude --resume name-A` with NO open FD -> MUST reject stale title B!
            resume_argv = ["claude", "--resume", "name-A"]
            tty_ret = (
                {301},
                [(301, "claude")],
                False,
                {301: proc_start},
                {301: resume_argv},
                [(301, 1, "claude", proc_start, resume_argv)],
            )
            with patch.object(sc, "_list_tty_processes_detailed", return_value=tty_ret), patch.object(
                sc, "_query_pids_open_files_and_cwds", return_value=({301: []}, {301: str(repo)})
            ):
                self.assertEqual(
                    mgr._darwin_check_unhooked_session_liveness(cand_b, empty_tmux, norm_tty="/dev/ttys905"),
                    "dead",
                )

            # 2) Non-tty rows branch: `claude --resume name-A` with NO open FD -> MUST ALSO reject stale title B!
            rows = [(301, 1, "S+", "ttys005", resume_argv)]
            mgr._tls.darwin_ps_starts = {301: proc_start}
            with patch.object(
                sc, "_query_pids_open_files_and_cwds", return_value=({301: []}, {301: str(repo)})
            ):
                self.assertEqual(
                    mgr._darwin_check_unhooked_session_liveness(cand_b, empty_tmux, rows=rows),
                    "dead",
                )

            # 3) When PID 301 holds UNIQUE open FD to path_b -> accepted on BOTH branches!
            with patch.object(sc, "_list_tty_processes_detailed", return_value=tty_ret), patch.object(
                sc, "_query_pids_open_files_and_cwds", return_value=({301: [str(path_b)]}, {301: str(repo)})
            ):
                self.assertEqual(
                    mgr._darwin_check_unhooked_session_liveness(cand_b, empty_tmux, norm_tty="/dev/ttys905"),
                    "live",
                )
            with patch.object(
                sc, "_query_pids_open_files_and_cwds", return_value=({301: [str(path_b)]}, {301: str(repo)})
            ):
                self.assertEqual(
                    mgr._darwin_check_unhooked_session_liveness(cand_b, empty_tmux, rows=rows),
                    "live",
                )

            # 4) When PID 301 holds TWO distinct open FDs (path_a + path_b) -> ambiguous -> rejected!
            with patch.object(sc, "_list_tty_processes_detailed", return_value=tty_ret), patch.object(
                sc,
                "_query_pids_open_files_and_cwds",
                return_value=({301: [str(path_a), str(path_b)]}, {301: str(repo)}),
            ):
                self.assertEqual(
                    mgr._darwin_check_unhooked_session_liveness(cand_b, empty_tmux, norm_tty="/dev/ttys905"),
                    "dead",
                )

    def test_r4_03_macos_darwin_scan_passes_files_by_pid_for_claude_unique_fd(self) -> None:
        from agent_voice_input import session_ctx as sc
        from agent_voice_input import session_registry as sreg

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()
            proc_start = now - 20.0

            sid_a = "aaaa1111-1111-4111-8111-111111111111"
            path_a = _write_claude_jsonl(home, str(repo), sid_a, [("user", "resumed A")], mtime=proc_start - 300)

            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=None)
            empty_tmux = sc.TmuxServerSnapshot(clients=(), panes=())
            rows = [(401, 1, "S+", "ttys007", ["claude", "--continue"])]
            mgr._tls.darwin_ps_starts = {401: proc_start}

            with patch.object(mgr, "_list_darwin_user_ps_rows", return_value=rows), patch.object(
                sc,
                "_query_pids_open_files_and_cwds",
                return_value=({401: [str(path_a)]}, {401: str(repo)}),
            ):
                cands = mgr._scan_darwin_live_non_tmux_sessions(empty_tmux)
            self.assertEqual([c.session_id for c in cands], [sid_a])

            # Focus TTY path on macOS (`proc_root=None`) also forwards open_files for `--resume name-A`!
            tty_ret = (
                {401},
                [(401, "claude")],
                False,
                {401: proc_start},
                {401: ["claude", "--resume", "name-A"]},
                [(401, 1, "claude", proc_start, ["claude", "--resume", "name-A"])],
            )
            with patch.object(sreg, "_list_tty_processes_detailed", return_value=tty_ret), patch.object(
                sreg,
                "_query_pids_open_files_and_cwds",
                return_value=({401: [str(path_a)]}, {401: str(repo)}),
            ):
                hit, stop_fb, _ev = sreg._resolve_by_window_tty_detailed(
                    "/dev/ttys907",
                    norm_cwd=str(repo),
                    window_title="claude",
                    runtime_dirs=[],
                    home=home,
                    proc_root=None,
                )
            self.assertTrue(stop_fb)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit.session_id, sid_a)

    def test_r4_04_claude_explicit_new_session_id_retains_zero_turn_prior_eligibility(self) -> None:
        from agent_voice_input import session_ctx as sc

        now = time.time()
        new_uuid = "12345678-1234-4123-8123-123456789abc"
        # Explicit new `--session-id <UUID>` retains 0th-turn CLI/PID eligibility!
        zt_cli, zt_pid, _, _, zt_amb = sc._pick_unique_leaf_cli(
            [(101, 100, "claude", now - 5.0, ["claude", "--session-id", new_uuid])]
        )
        self.assertEqual((zt_cli, zt_pid, zt_amb), ("claude", 101, False))

        # `--fork-session` with `--resume` + `--session-id` is ALSO a brand-new session -> eligible!
        zt_cli_f, zt_pid_f, _, _, _ = sc._pick_unique_leaf_cli(
            [(102, 100, "claude", now - 5.0, ["claude", "--resume", new_uuid, "--fork-session"])]
        )
        self.assertEqual((zt_cli_f, zt_pid_f), ("claude", 102))

        # Resuming an existing session (`--resume <UUID>`, `--resume name`, `--continue`) -> NOT 0th-turn!
        for argv in (
            ["claude", "--resume", new_uuid],
            ["claude", "--resume", "feat-x"],
            ["claude", "--continue"],
            ["claude", "-c"],
        ):
            c_k, c_pid, _, _, _ = sc._pick_unique_leaf_cli([(103, 100, "claude", now - 5.0, argv)])
            self.assertEqual((c_k, c_pid), ("", 0), f"expected non-zero-turn for {argv}")

    def test_r4_05_agy_budget_uses_remaining_time_and_preserves_cold_claude_deep_read(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "work" / "app"
            repo.mkdir(parents=True)
            now = time.time()

            cl_sid = "12121212-3434-4565-8787-909090909090"
            _write_claude_jsonl(
                home, str(repo), cl_sid, _make_rich_turns("ColdClaudeBudgetFloor", pairs=2, pad_chars=600), mtime=now - 30
            )
            agy_dir = home / ".gemini" / "antigravity-cli"
            agy_dir.mkdir(parents=True)
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (f"dup-{i:04d}", json.dumps([f"file:///other_{i}/app"]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                    for i in range(1000)
                ],
            )
            conn.commit()
            conn.close()

            # Controlled clock: budget starts at t=0.0 (deadline=0.20); after Claude/Codex meta,
            # clock is at t=0.15 (only 0.05s left <= 0.06s deep reserve) -> AGY skipped cleanly
            # with scan_incomplete AND uncached cold Claude candidate IS still deep-read!
            clock_state = {"t": 0.0}
            orig_discover_codex = rp_mod._discover_codex_prior_meta

            def _slow_codex(*args, **kwargs):
                res_cx = orig_discover_codex(*args, **kwargs)
                clock_state["t"] = 0.15
                return res_cx

            with patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock_state["t"]), patch.object(
                rp_mod, "_discover_codex_prior_meta", side_effect=_slow_codex
            ):
                res = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.20, file_cache=None
                )
            self.assertEqual(res.status, "scan_incomplete")
            self.assertEqual([c["session_id"] for c in res.candidates], [cl_sid])

    def test_r4_06_zero_to_first_turn_handoff_preserves_partial_hotwords_retry(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            cl_prior_sid = "11111111-2222-4333-8444-555555555555"
            cx_prior_sid = "99999999-2222-4333-8444-555555555555"
            cur_sid = "22222222-2222-4333-8444-666666666666"
            _write_claude_jsonl(
                home, str(repo), cl_prior_sid, _make_rich_turns("PartialClaudeToken", pairs=2, pad_chars=500), mtime=now - 100
            )
            _write_codex_jsonl(
                home, str(repo), cx_prior_sid, _make_rich_turns("FullCodexExtraToken", pairs=2, pad_chars=500), mtime=now - 200
            )
            cur_path = _write_claude_jsonl(home, str(repo), cur_sid, [("user", "turn 1")], mtime=now - 2)

            all_cands = rp_mod.discover_cli_prior_sessions_with_status(str(repo), home=home).candidates
            claude_only = [c for c in all_cands if c["cli"] == "claude"]

            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            mgr.prior_retry_cooldown_sec = 0.0

            # 0th turn hits scan_incomplete (only Claude discovered so far)
            ev0 = sc.RouteEvidence(
                zero_turn_cli="claude",
                zero_turn_pid=505,
                zero_turn_proc_start=now - 10,
                focus_id="tty:/dev/ttys915",
            )
            with patch.object(
                rp_mod,
                "discover_cli_prior_sessions_with_status",
                return_value=rp_mod.PriorDiscovery(candidates=list(claude_only), status="scan_incomplete"),
            ):
                chunk0, hw0 = mgr.resolve_zero_turn_prior(str(repo), route_evidence=ev0)
            self.assertIn("PartialClaudeToken", chunk0)
            self.assertTrue(any("PartialClaudeToken" in w for w in hw0))
            canon = mgr._canonical_prior_cwd(str(repo), is_remote=False)
            pending_entry = mgr._pending_priors[("tty:/dev/ttys915", 505, canon)]
            self.assertFalse(pending_entry.hotwords_complete)

            # Utterance #1 adopts byte-exact frozen chunk0; while discovery is STILL scan_incomplete,
            # chunk stays frozen AND hotwords remain unchecked with needs_retry=True!
            mgr._commit_route_evidence(sc.RouteEvidence(focus_id="tty:/dev/ttys915", matched_pid=505))
            match_cur = sc.SessionMatch(
                cli="claude", session_id=cur_sid, jsonl_path=str(cur_path), cwd=str(repo), matched_by="tty_ps"
            )
            with patch.object(
                rp_mod,
                "discover_cli_prior_sessions_with_status",
                return_value=rp_mod.PriorDiscovery(candidates=list(claude_only), status="scan_incomplete"),
            ):
                mgr._sync_resolved_match(match_cur, include_git_info=False)
            st = mgr._states[match_cur.session_key]
            self.assertEqual(st.cold_start_prior_chunk, chunk0)
            self.assertTrue(st.cold_start_prior_checked)
            self.assertFalse(st.cold_start_prior_hotwords_checked)
            self.assertTrue(st.cold_start_prior_needs_retry)

            # Next sync returns complete with BOTH Claude + Codex -> hotwords updated & checked,
            # while frozen chunk0 remains byte-identical!
            with patch.object(
                rp_mod,
                "discover_cli_prior_sessions_with_status",
                return_value=rp_mod.PriorDiscovery(candidates=list(all_cands), status="complete"),
            ):
                mgr._sync_resolved_match(match_cur, include_git_info=False)
            self.assertEqual(st.cold_start_prior_chunk, chunk0)
            self.assertTrue(st.cold_start_prior_hotwords_checked)
            self.assertFalse(st.cold_start_prior_needs_retry)
            self.assertTrue(any("FullCodexExtraToken" in w for w in st.cold_start_prior_hotwords))


class TestR5ColdReviewFixes(unittest.TestCase):
    """Targeted regression tests for the final 5 R5 cold-review findings."""

    @unittest.skipIf(os.name == "nt", "POSIX /proc symlink only")
    def test_r5_01_ssh_free_text_tmux_in_topic_never_overrides_explicit_token(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = Path(td) / "repo_a"
            repo_b = Path(td) / "repo_b"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            proc_root = Path(td) / "proc"
            proc_root.mkdir(parents=True)
            now = time.time()

            sid_a = "aaaa1111-1111-4111-8111-111111111111"
            sid_b = "bbbb2222-2222-4222-8222-222222222222"
            sid_c = "cccc3333-3333-4333-8333-333333333333"
            jp_a = _write_codex_jsonl(home, str(repo_a), sid_a, [("user", "plain ssh A")], mtime=now - 10)
            jp_b = _write_codex_jsonl(home, str(repo_b), sid_b, [("user", "tmux pane B")], mtime=now - 2)
            _write_codex_jsonl(home, str(repo_b), sid_c, [("user", "stale passthrough C")], mtime=now - 300)

            for pid, cwd, jp in ((100, repo_b, jp_b), (200, repo_a, jp_a)):
                p = proc_root / str(pid)
                (p / "fd").mkdir(parents=True)
                (p / "comm").write_text("codex\n", encoding="utf-8")
                (p / "cmdline").write_bytes(b"codex\x00")
                (p / "stat").write_text(
                    f"{pid} (codex) S 1 {pid} {pid} 0 0 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n",
                    encoding="utf-8",
                )
                os.symlink(str(cwd), p / "cwd")
                os.symlink(str(jp), p / "fd" / "5")

            other_pane = {"pane_id": "%9", "pane_pid": 100, "cwd": str(repo_b), "pane_title": "codex"}
            with patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=other_pane):
                # 1) Free-text topic containing "tmux" + explicit [#A8]: MUST return A, NEVER remote_tmux_proc:B!
                hit1, err1 = rp_mod._resolve_remote_session(
                    {
                        "token": sid_a[:8],
                        "title": f"codex · fix tmux routing [#{sid_a[:8]}]",
                        "cwd_hint": "",
                    },
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err1, "")
                self.assertIsNotNone(hit1)
                assert hit1 is not None
                self.assertEqual(hit1["session_id"], sid_a)

                # 2) Even if cwd_hint matches pane_cwd, conflicting explicit [#A8] MUST still return A, NEVER B!
                hit2, err2 = rp_mod._resolve_remote_session(
                    {
                        "token": sid_a[:8],
                        "title": f"codex · fix tmux routing [#{sid_a[:8]}]",
                        "cwd_hint": str(repo_b),
                    },
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err2, "")
                self.assertIsNotNone(hit2)
                assert hit2 is not None
                self.assertEqual(hit2["session_id"], sid_a)

                # 3) Explicit "tmux [@devbox]" with NO token still binds the attached pane -> remote_tmux_proc:B!
                hit3, err3 = rp_mod._resolve_remote_session(
                    {"title": "tmux [@devbox]", "cwd_hint": ""},
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err3, "")
                self.assertIsNotNone(hit3)
                assert hit3 is not None
                self.assertEqual(hit3["session_id"], sid_b)
                self.assertEqual(hit3["matched_by"], "remote_tmux_proc")

            # 4) Stale `#T [@#h]` passthrough token [#C8] in pane_title while pane runs conflicting B:
            # MUST degrade to workspace/remote_cwd_only (neither conflicting B nor stale disk C)!
            stale_passthrough_pane = {
                "pane_id": "%9",
                "pane_pid": 100,
                "cwd": str(repo_b),
                "pane_title": f"codex · stale [#{sid_c[:8]}]",
            }
            with patch.object(rp_mod, "_probe_remote_tmux_active_pane", return_value=stale_passthrough_pane):
                hit4, err4 = rp_mod._resolve_remote_session(
                    {
                        "token": sid_c[:8],
                        "title": f"codex · stale [#{sid_c[:8]}]",
                        "cwd_hint": "",
                    },
                    home,
                    proc_root,
                    {"HOME": str(home)},
                )
                self.assertEqual(err4, "")
                self.assertIsNotNone(hit4)
                assert hit4 is not None
                self.assertEqual(hit4["cli"], "workspace")
                self.assertEqual(hit4["matched_by"], "remote_cwd_only")

    def test_r5_02_macos_tmux_pane_title_enforces_named_resume_fd_and_pinned_uuid(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()
            proc_start = now - 10.0

            sid_a = "aaaa1111-1111-4111-8111-111111111111"
            sid_b = "bbbb2222-2222-4222-8222-222222222222"
            path_a = _write_claude_jsonl(home, str(repo), sid_a, [("user", "old A")], mtime=proc_start - 300)
            path_b = _write_claude_jsonl(home, str(repo), sid_b, [("user", "stale B")], mtime=proc_start - 100)

            pane = sc.TmuxPaneInfo(
                pane_id="%1",
                session_id="main",
                window_id="@1",
                window_active=True,
                pane_active=True,
                pane_pid=100,
                pane_tty="/dev/ttys901",
                current_path=str(repo),
                pane_title=f"claude · proj [claude:#{sid_b[:8]}]",
            )
            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")

            # 1) `claude --resume name-A` with NO open FD -> MUST query FDs and reject stale pane title B!
            named_argv = ["claude", "--resume", "name-A"]
            darwin_named = (
                {100, 200},
                [(200, "claude")],
                False,
                {200: proc_start},
                {200: named_argv},
                [(200, 100, "claude", proc_start, named_argv)],
            )
            with patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_named), patch.object(
                sc, "_query_pids_open_files_and_cwds", return_value=({200: []}, {200: str(repo)})
            ) as mock_lsof:
                hit_no_fd, auth_empty = mgr._resolve_tmux_active_pane_detailed(pane, [], window_title="")
            self.assertIsNone(hit_no_fd)
            self.assertTrue(auth_empty)
            self.assertGreaterEqual(mock_lsof.call_count, 1)

            # 2) `claude --resume name-A` holding UNIQUE open root FD to path_b -> ACCEPTED!
            with patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_named), patch.object(
                sc, "_query_pids_open_files_and_cwds", return_value=({200: [str(path_b)]}, {200: str(repo)})
            ):
                hit_fd_ok, _ = mgr._resolve_tmux_active_pane_detailed(pane, [], window_title="")
            self.assertIsNotNone(hit_fd_ok)
            assert hit_fd_ok is not None
            self.assertEqual(hit_fd_ok.session_id, sid_b)

            # 3) `claude --resume name-A` holding TWO distinct root FDs -> ambiguous -> REJECTED!
            with patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_named), patch.object(
                sc,
                "_query_pids_open_files_and_cwds",
                return_value=({200: [str(path_a), str(path_b)]}, {200: str(repo)}),
            ):
                hit_two_fds, auth_empty_two = mgr._resolve_tmux_active_pane_detailed(pane, [], window_title="")
            self.assertIsNone(hit_two_fds)
            self.assertTrue(auth_empty_two)

            # 4) `claude --resume <sid_a>` even when stale B's mtime > proc_start:
            # MUST reject stale pane_title:B and recover the TRUE pinned session A via tmux_proc_scan!
            os.utime(path_b, (proc_start + 2.0, proc_start + 2.0))
            pinned_a_argv = ["claude", "--resume", sid_a]
            darwin_pinned_a = (
                {100, 200},
                [(200, "claude")],
                False,
                {200: proc_start},
                {200: pinned_a_argv},
                [(200, 100, "claude", proc_start, pinned_a_argv)],
            )
            with patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_pinned_a):
                hit_other_pin, _ = mgr._resolve_tmux_active_pane_detailed(pane, [], window_title="")
            self.assertIsNotNone(hit_other_pin)
            assert hit_other_pin is not None
            self.assertEqual(hit_other_pin.session_id, sid_a)
            self.assertEqual(hit_other_pin.matched_by, "tmux_proc_scan")

            # 5) Unwritten explicit `--session-id <new_sid>` while stale B's mtime > proc_start:
            # MUST reject stale pane_title:B and stay empty (authoritative_empty=True)!
            new_sid = "cccc3333-3333-4333-8333-333333333333"
            pinned_new_argv = ["claude", "--session-id", new_sid]
            darwin_pinned_new = (
                {100, 200},
                [(200, "claude")],
                False,
                {200: proc_start},
                {200: pinned_new_argv},
                [(200, 100, "claude", proc_start, pinned_new_argv)],
            )
            with patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_pinned_new):
                hit_new_pin, auth_empty_new = mgr._resolve_tmux_active_pane_detailed(pane, [], window_title="")
            self.assertIsNone(hit_new_pin)
            self.assertTrue(auth_empty_new)

    def test_r5_03_macos_explicit_resume_uuid_a_rejects_newer_stale_title_b(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            proc_start = 100.0

            sid_a = "aaaa1111-1111-4111-8111-111111111111"
            sid_b = "bbbb2222-2222-4222-8222-222222222222"
            path_b = _write_claude_jsonl(home, str(repo), sid_b, [("user", "active B in other win")], mtime=102.0)

            cand_b = sc.SessionMatch(
                cli="claude",
                session_id=sid_b,
                jsonl_path=str(path_b),
                cwd=str(repo),
                matched_by="title_disk",
                jsonl_mtime=102.0,
            )
            mgr = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=None)
            empty_tmux = sc.TmuxServerSnapshot(clients=(), panes=())

            # Process is explicitly pinned to UUID A while B is updated at mtime=102 > proc_start=100:
            # MUST return "dead" on BOTH norm_tty and non-tty rows branches!
            argv_a = ["claude", "--resume", sid_a]
            tty_a = ({301}, [(301, "claude")], False, {301: proc_start}, {301: argv_a}, [(301, 1, "claude", proc_start, argv_a)])
            with patch.object(sc, "_list_tty_processes_detailed", return_value=tty_a):
                self.assertEqual(
                    mgr._darwin_check_unhooked_session_liveness(cand_b, empty_tmux, norm_tty="/dev/ttys905"),
                    "dead",
                )

            rows_a = [(301, 1, "S+", "ttys005", argv_a)]
            mgr._tls.darwin_ps_starts = {301: proc_start}
            with patch.object(
                sc, "_query_pids_open_files_and_cwds", return_value=({301: []}, {301: str(repo)})
            ):
                self.assertEqual(
                    mgr._darwin_check_unhooked_session_liveness(cand_b, empty_tmux, rows=rows_a),
                    "dead",
                )

            # Control: explicitly pinned to UUID B -> "live" on BOTH branches!
            argv_b = ["claude", "--resume", sid_b]
            tty_b = ({301}, [(301, "claude")], False, {301: proc_start}, {301: argv_b}, [(301, 1, "claude", proc_start, argv_b)])
            with patch.object(sc, "_list_tty_processes_detailed", return_value=tty_b):
                self.assertEqual(
                    mgr._darwin_check_unhooked_session_liveness(cand_b, empty_tmux, norm_tty="/dev/ttys905"),
                    "live",
                )
            rows_b = [(301, 1, "S+", "ttys005", argv_b)]
            with patch.object(
                sc, "_query_pids_open_files_and_cwds", return_value=({301: []}, {301: str(repo)})
            ):
                self.assertEqual(
                    mgr._darwin_check_unhooked_session_liveness(cand_b, empty_tmux, rows=rows_b),
                    "live",
                )

    def test_r5_04_agy_slow_deep_read_never_starves_cold_claude_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            # Older healthy Claude cold candidate (>= 1000 chars) + newer short/slow AGY candidate (< 1000 chars)
            cl_sid = "12121212-3434-4565-8787-909090909090"
            agy_cid = "99999999-8888-4777-8666-555555555555"
            _write_claude_jsonl(
                home,
                str(repo),
                cl_sid,
                _make_rich_turns("ColdClaudeSurvivesSlowAgyDeepRead", pairs=2, pad_chars=650),
                mtime=now - 30,
            )
            _write_agy_jsonl(
                home,
                str(repo),
                agy_cid,
                [("user", "short agy turn"), ("assistant", "ok")],
                mtime=now - 5,
            )

            # Controlled clock: budget starts at t=0.0 (deadline=0.20), metadata finishes cleanly at t=0.10,
            # AGY deep-read burns 0.11s (pushing clock past deadline=0.20)!
            clock = {"t": 0.0}
            orig_clean = rp_mod._clean_jsonl_file
            orig_agy_meta = rp_mod._discover_agy_prior_meta

            def _fake_monotonic() -> float:
                return clock["t"]

            def _timed_agy_meta(*args: Any, **kwargs: Any) -> Any:
                res = orig_agy_meta(*args, **kwargs)
                clock["t"] = 0.10
                return res

            def _timed_clean(cli: str, jpath: str, *args: Any, **kwargs: Any) -> Any:
                res = orig_clean(cli, jpath, *args, **kwargs)
                if cli == "agy":
                    clock["t"] += 0.11
                else:
                    clock["t"] += 0.005
                return res

            with patch.object(rp_mod.time, "monotonic", side_effect=_fake_monotonic), patch.object(
                rp_mod, "_discover_agy_prior_meta", side_effect=_timed_agy_meta
            ), patch.object(rp_mod, "_clean_jsonl_file", side_effect=_timed_clean):
                res = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.20
                )
            self.assertEqual([c["session_id"] for c in res.candidates], [cl_sid])

            # Second-order check: even if a newer short Claude candidate fails (<1000 chars) BEFORE AGY,
            # and AGY then burns past deadline=0.20, a second older healthy Claude candidate is STILL
            # rescued by the post-expiry non-AGY floor!
            cl_short_sid = "13131313-3434-4565-8787-909090909090"
            _write_claude_jsonl(
                home,
                str(repo),
                cl_short_sid,
                [("user", "too short"), ("assistant", "ok")],
                mtime=now - 10,
            )
            clock["t"] = 0.0
            with patch.object(rp_mod.time, "monotonic", side_effect=_fake_monotonic), patch.object(
                rp_mod, "_discover_agy_prior_meta", side_effect=_timed_agy_meta
            ), patch.object(rp_mod, "_clean_jsonl_file", side_effect=_timed_clean):
                res2 = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.20
                )
            self.assertEqual([c["session_id"] for c in res2.candidates], [cl_sid])

            # Ordering check: when BOTH newer AGY and older Claude are healthy within budget,
            # returned list preserves mtime-descending order [agy_cid, cl_sid]!
            _write_agy_jsonl(
                home,
                str(repo),
                agy_cid,
                _make_rich_turns("HealthyNewerAgyPrior", pairs=2, pad_chars=650),
                mtime=now - 2,
            )
            clock["t"] = 0.0
            with patch.object(rp_mod.time, "monotonic", side_effect=_fake_monotonic):
                res3 = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=1.0
                )
            self.assertEqual(res3.status, "complete")
            self.assertEqual([c["session_id"] for c in res3.candidates], [agy_cid, cl_sid])


class TestR6ColdReviewFixes(unittest.TestCase):
    """Targeted regression tests for R6-01..R6-03."""

    @unittest.skipIf(os.name == "nt", "POSIX chmod 0o700/0o600 + macOS tmux registry only")
    def test_r6_01_macos_tmux_registry_cross_pane_and_foreign_pid_cannot_rebind_forked_parent(self) -> None:
        from agent_voice_input import session_ctx as sc
        from agent_voice_input import session_registry as sreg

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            rt_dir = Path(td) / "rt"
            sdir = rt_dir / "sessions"
            repo.mkdir(parents=True)
            sdir.mkdir(parents=True)
            os.chmod(rt_dir, 0o700)
            os.chmod(sdir, 0o700)
            now = time.time()
            proc_start = now - 10.0

            sid_b = "bbbb2222-2222-4222-8222-222222222222"
            path_b = _write_claude_jsonl(home, str(repo), sid_b, [("user", "parent B")], mtime=proc_start - 300)

            pane2 = sc.TmuxPaneInfo(
                pane_id="%2",
                session_id="main",
                window_id="@1",
                window_active=True,
                pane_active=True,
                pane_pid=100,
                pane_tty="/dev/ttys902",
                current_path=str(repo),
                pane_title=f"claude · proj [claude:#{sid_b[:8]}]",
                socket_path="/tmp/tmux-test/default",
            )
            mgr = SessionTracker(home_dir=home, proc_root=Path(td) / "no_proc")
            fork_argv = ["claude", "--resume", sid_b, "--fork-session"]
            darwin_pane2 = (
                {100, 200},
                [(200, "claude")],
                False,
                {200: proc_start},
                {200: fork_argv},
                [(200, 100, "claude", proc_start, fork_argv)],
            )

            reg_file = sdir / f"claude-{sid_b[:8]}.json"

            def _write_reg(**fields: Any) -> None:
                payload = {
                    "cli": "claude",
                    "session_id": sid_b,
                    "jsonl_path": str(path_b),
                    "cwd": str(repo),
                    "updated_at": now,
                }
                payload.update(fields)
                reg_file.write_text(json.dumps(payload), encoding="utf-8")
                os.chmod(reg_file, 0o600)

            # 1) Live registry record belonging to OTHER pane %1 (tty /dev/ttys901, live PID 501):
            # MUST be rejected by pane/tty ownership check -> None, authoritative_empty=True!
            _write_reg(tmux_pane="%1", tmux_socket="/tmp/tmux-test/default", tty="/dev/ttys901", agent_pid=501)
            with (
                patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_pane2),
                patch.object(sc, "_is_pid_alive", return_value=True),
                patch.object(sreg, "_is_same_user_pid_alive", return_value=True),
                patch.object(sreg, "_probe_nonproc_cli_pid_state", return_value="alive"),
            ):
                hit1, auth_empty1 = mgr._resolve_tmux_active_pane_detailed(pane2, [rt_dir], window_title="")
            self.assertIsNone(hit1)
            self.assertTrue(auth_empty1)

            # 2) Live registry record with NO tmux_pane/tty metadata, only foreign alive agent_pid=501:
            # PID 501 is NOT in pane2's darwin_live_pids {100, 200} -> MUST be rejected!
            _write_reg(agent_pid=501)
            with (
                patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_pane2),
                patch.object(sc, "_is_pid_alive", return_value=True),
                patch.object(sreg, "_is_same_user_pid_alive", return_value=True),
                patch.object(sreg, "_probe_nonproc_cli_pid_state", return_value="alive"),
            ):
                hit2, auth_empty2 = mgr._resolve_tmux_active_pane_detailed(pane2, [rt_dir], window_title="")
            self.assertIsNone(hit2)
            self.assertTrue(auth_empty2)

            # 3) Registry record matching pane %2 with unknown agent_pid=0 while pane %2 runs --fork-session:
            # MUST still enforce pane --fork-session parent exclusion!
            _write_reg(tmux_pane="%2", tmux_socket="/tmp/tmux-test/default", tty="/dev/ttys902", agent_pid=0)
            with patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_pane2):
                hit3, auth_empty3 = mgr._resolve_tmux_active_pane_detailed(pane2, [rt_dir], window_title="")
            self.assertIsNone(hit3)
            self.assertTrue(auth_empty3)

            # 4) Control: pane %1 actually runs `claude --resume <B>` with PID 501 inside pane %1 -> ACCEPTED!
            pane1 = sc.TmuxPaneInfo(
                pane_id="%1",
                session_id="main",
                window_id="@1",
                window_active=True,
                pane_active=True,
                pane_pid=500,
                pane_tty="/dev/ttys901",
                current_path=str(repo),
                pane_title=f"claude · proj [claude:#{sid_b[:8]}]",
                socket_path="/tmp/tmux-test/default",
            )
            resume_b_argv = ["claude", "--resume", sid_b]
            darwin_pane1 = (
                {500, 501},
                [(501, "claude")],
                False,
                {501: proc_start},
                {501: resume_b_argv},
                [(501, 500, "claude", proc_start, resume_b_argv)],
            )
            _write_reg(tmux_pane="%1", tmux_socket="/tmp/tmux-test/default", tty="/dev/ttys901", agent_pid=501)
            with (
                patch.object(sc, "_list_tty_processes_detailed", return_value=darwin_pane1),
                patch.object(sc, "_is_pid_alive", return_value=True),
                patch.object(sreg, "_is_same_user_pid_alive", return_value=True),
                patch.object(sreg, "_probe_nonproc_cli_pid_state", return_value="alive"),
            ):
                hit4, _ = mgr._resolve_tmux_active_pane_detailed(pane1, [rt_dir], window_title="")
            self.assertIsNotNone(hit4)
            assert hit4 is not None
            self.assertEqual((hit4.session_id, hit4.matched_by), (sid_b, "tmux_registry"))

    def test_r6_02_symmetric_natural_mtime_order_and_grace_never_starves_newer_healthy_agy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            # 1) Newer fast healthy AGY + older slow short Claude:
            # Natural mtime order reads AGY FIRST -> AGY succeeds immediately, NEVER starved!
            agy_cid = "99999999-8888-4777-8666-555555555555"
            cl_sid = "12121212-3434-4565-8787-909090909090"
            _write_agy_jsonl(
                home,
                str(repo),
                agy_cid,
                _make_rich_turns("NewerHealthyAgyNeverStarved", pairs=2, pad_chars=650),
                mtime=now - 5,
            )
            _write_claude_jsonl(
                home,
                str(repo),
                cl_sid,
                [("user", "slow short claude"), ("assistant", "ok")],
                mtime=now - 30,
            )

            clock = {"t": 0.0}
            orig_clean = rp_mod._clean_jsonl_file
            orig_agy_meta = rp_mod._discover_agy_prior_meta

            def _timed_agy_meta(*args: Any, **kwargs: Any) -> Any:
                res = orig_agy_meta(*args, **kwargs)
                clock["t"] = 0.10
                return res

            def _slow_claude_clean(cli: str, jpath: str, *args: Any, **kwargs: Any) -> Any:
                res = orig_clean(cli, jpath, *args, **kwargs)
                if cli == "claude":
                    clock["t"] += 0.11
                else:
                    clock["t"] += 0.002
                return res

            with patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]), patch.object(
                rp_mod, "_discover_agy_prior_meta", side_effect=_timed_agy_meta
            ), patch.object(rp_mod, "_clean_jsonl_file", side_effect=_slow_claude_clean):
                res1 = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.20
                )
            self.assertEqual([c["session_id"] for c in res1.candidates], [agy_cid])

            # 2) Symmetric reverse: newer slow short Claude burns past deadline, older fast healthy AGY
            # MUST STILL be rescued via symmetric post-expiry grace!
            cl_path = next((home / ".claude" / "projects").rglob(f"{cl_sid}.jsonl"))
            os.utime(cl_path, (now - 2, now - 2))
            clock["t"] = 0.0
            with patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]), patch.object(
                rp_mod, "_discover_agy_prior_meta", side_effect=_timed_agy_meta
            ), patch.object(rp_mod, "_clean_jsonl_file", side_effect=_slow_claude_clean):
                res2 = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.20
                )
            self.assertEqual([c["session_id"] for c in res2.candidates], [agy_cid])

    def test_r6_03_current_session_occupying_slot1_still_gets_grace_for_older_healthy_prior(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            # Current Claude session (1 turn >= 1000 chars, newest) + slow short AGY + older healthy Claude!
            cur_sid = "11111111-1111-4111-8111-111111111111"
            agy_cid_1 = "91111111-8888-4777-8666-555555555555"
            old_sid = "22222222-2222-4222-8222-222222222222"
            _write_claude_jsonl(
                home,
                str(repo),
                cur_sid,
                [("user", "CurrentTurnOne " + ("x" * 1100))],
                mtime=now - 2,
            )
            _write_agy_jsonl(
                home,
                str(repo),
                agy_cid_1,
                [("user", "short agy 1"), ("assistant", "ok")],
                mtime=now - 10,
            )
            _write_claude_jsonl(
                home,
                str(repo),
                old_sid,
                _make_rich_turns("OlderHealthyClaudePriorR603", pairs=2, pad_chars=650),
                mtime=now - 30,
            )

            clock = {"t": 0.0}
            orig_clean = rp_mod._clean_jsonl_file
            orig_agy_meta = rp_mod._discover_agy_prior_meta

            def _timed_agy_meta(*args: Any, **kwargs: Any) -> Any:
                res = orig_agy_meta(*args, **kwargs)
                clock["t"] = 0.10
                return res

            def _slow_agy_clean(cli: str, jpath: str, *args: Any, **kwargs: Any) -> Any:
                res = orig_clean(cli, jpath, *args, **kwargs)
                if cli == "agy":
                    clock["t"] += 0.11
                else:
                    clock["t"] += 0.005
                return res

            with patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]), patch.object(
                rp_mod, "_discover_agy_prior_meta", side_effect=_timed_agy_meta
            ), patch.object(rp_mod, "_clean_jsonl_file", side_effect=_slow_agy_clean):
                res = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.20
                )
            self.assertEqual([c["session_id"] for c in res.candidates], [cur_sid, old_sid])
            chosen, _ = rp_mod.select_cold_start_prior_candidate(res.candidates, exclude_session_id=cur_sid)
            self.assertIsNotNone(chosen)
            assert chosen is not None
            self.assertEqual(chosen["session_id"], old_sid)

            # Even with 3 slow short AGY entries between cur_sid and old_sid, the final grace slot is
            # reserved for an untried CLI source so old_sid is STILL selected after excluding cur_sid!
            for idx, m_off in enumerate((12, 14), start=2):
                _write_agy_jsonl(
                    home,
                    str(repo),
                    f"9{idx}111111-8888-4777-8666-555555555555",
                    [("user", f"short agy {idx}"), ("assistant", "ok")],
                    mtime=now - m_off,
                )
            clock["t"] = 0.0
            with patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]), patch.object(
                rp_mod, "_discover_agy_prior_meta", side_effect=_timed_agy_meta
            ), patch.object(rp_mod, "_clean_jsonl_file", side_effect=_slow_agy_clean):
                res2 = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.20
                )
            chosen2, _ = rp_mod.select_cold_start_prior_candidate(res2.candidates, exclude_session_id=cur_sid)
            self.assertIsNotNone(chosen2)
            assert chosen2 is not None
            self.assertEqual(chosen2["session_id"], old_sid)

    def test_r7_01_final_grace_lookahead_skips_oversized_or_unreadable_other_source(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            # Order (mtime desc):
            # 1) cl_burn: slow short Claude burning past deadline
            # 2) cl_short_grace1: short Claude taking grace slot #1 (grace_clis_tried={"claude"})
            # 3) cl_healthy: healthy Claude facing grace slot #2
            # 4) agy_oversized: untried AGY behind cl_healthy whose file exceeds 16 MiB (> grace_max_file_bytes)
            # Final grace lookahead MUST NOT yield cl_healthy to agy_oversized!
            cl_burn = "11111111-0000-4111-8111-111111111111"
            cl_short = "22222222-0000-4222-8222-222222222222"
            cl_healthy = "33333333-0000-4333-8333-333333333333"
            agy_huge = "99999999-0000-4999-8999-999999999999"

            _write_claude_jsonl(home, str(repo), cl_burn, [("user", "burn"), ("assistant", "ok")], mtime=now - 5)
            _write_claude_jsonl(home, str(repo), cl_short, [("user", "short"), ("assistant", "ok")], mtime=now - 10)
            _write_claude_jsonl(
                home,
                str(repo),
                cl_healthy,
                _make_rich_turns("HealthyClaudeKeptOverOversizedAgy", pairs=2, pad_chars=650),
                mtime=now - 15,
            )
            agy_huge_path = _write_agy_jsonl(
                home,
                str(repo),
                agy_huge,
                _make_rich_turns("OversizedAgyTail", pairs=2, pad_chars=650),
                mtime=now - 20,
            )

            clock = {"t": 0.0}
            orig_clean = rp_mod._clean_jsonl_file
            orig_agy_meta = rp_mod._discover_agy_prior_meta
            orig_fp = rp_mod._stat_file_fingerprint
            huge_real = os.path.realpath(str(agy_huge_path))

            def _timed_agy_meta(*args: Any, **kwargs: Any) -> Any:
                res = orig_agy_meta(*args, **kwargs)
                clock["t"] = 0.10
                return res

            def _timed_clean(cli: str, jpath: str, *args: Any, **kwargs: Any) -> Any:
                res = orig_clean(cli, jpath, *args, **kwargs)
                if cl_burn in jpath:
                    clock["t"] += 0.11
                else:
                    clock["t"] += 0.005
                return res

            def _fp_with_huge_agy(path: Any) -> tuple[int, int, float] | None:
                fp = orig_fp(path)
                if fp is not None and os.path.realpath(str(path)) == huge_real:
                    return (20 * 1024 * 1024, fp[1], fp[2])
                return fp

            with patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]), patch.object(
                rp_mod, "_discover_agy_prior_meta", side_effect=_timed_agy_meta
            ), patch.object(rp_mod, "_clean_jsonl_file", side_effect=_timed_clean), patch.object(
                rp_mod, "_stat_file_fingerprint", side_effect=_fp_with_huge_agy
            ):
                res = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.20
                )
            self.assertEqual([c["session_id"] for c in res.candidates], [cl_healthy])

            # Also verify unreadable/missing stat (fp=None) on the untried source does NOT block cl_healthy!
            def _fp_with_missing_agy(path: Any) -> tuple[int, int, float] | None:
                if os.path.realpath(str(path)) == huge_real:
                    return None
                return orig_fp(path)

            clock["t"] = 0.0
            with patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]), patch.object(
                rp_mod, "_discover_agy_prior_meta", side_effect=_timed_agy_meta
            ), patch.object(rp_mod, "_clean_jsonl_file", side_effect=_timed_clean), patch.object(
                rp_mod, "_stat_file_fingerprint", side_effect=_fp_with_missing_agy
            ):
                res2 = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=0.20
                )
            self.assertEqual([c["session_id"] for c in res2.candidates], [cl_healthy])

    def test_zero_turn_prior_dropped_by_stage2_refiner_does_not_misreport_prior_session(self) -> None:
        """P2-2: when Stage 2 trims/drops candidate 0th-turn prior (used_prior_session=False),
        pipeline summary must NOT report ctx_fallback='prior_session' (preserves 'prior_hotwords' or '')."""
        from agent_voice_input.daemon_pipeline import (
            ForegroundWindow,
            build_pipeline_summary,
            run_pipeline_once,
        )
        from agent_voice_input.refiner_core import BaseRefiner, RefinerResult

        class _StaticPriorTracker(SessionTracker):
            def __init__(self, prior_chunk: str, prior_hw: list[str], *, home: Path) -> None:
                super().__init__(home_dir=home, env={"HOME": str(home)})
                self._p_chunk = prior_chunk
                self._p_hw = prior_hw

            @property
            def last_route_evidence(self) -> Any:
                return type("_Ev", (), {"zero_turn_cli": "claude", "zero_turn_ambiguous": False})()

            def sync_session(self, *args: Any, **kwargs: Any) -> Any:
                return None

            def resolve_zero_turn_prior(self, *args: Any, **kwargs: Any) -> tuple[str, list[str]]:
                return self._p_chunk, list(self._p_hw)

            def build_workspace_hotwords(self, cwd: str) -> list[str]:
                del cwd
                return []

        class _FlagRefiner(BaseRefiner):
            provider_name = "agy"

            def __init__(self, *, used_prior: bool) -> None:
                self._used_prior = used_prior

            def refine(self, asr_input: Any, **kw: Any) -> RefinerResult:
                del asr_input, kw
                return RefinerResult("refined text", "agy", "gemini-4-hydrogen", 5, used_prior_session=self._used_prior)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            repo = home / "proj"
            repo.mkdir()
            win = ForegroundWindow(process="Ghostty", title="claude", cwd=str(repo))
            cfg = Config(
                refiner=RefinerConfig(provider="agy", cold_start_fallback="auto", include_git_status=False)
            )
            # 1. Stage 1 got both prior chunk + prior hotwords, Stage 2 dropped prior -> ctx_fallback == 'prior_hotwords'
            tr_both = _StaticPriorTracker("[Speaker]\nold", ["KestrelDB"], home=home)
            res_hw = run_pipeline_once(
                _make_voiced_wav(),
                cfg=cfg,
                env={"HOME": str(home)},
                tracker=tr_both,
                asr_provider=_CaptureAsr(text="draft"),
                refiner=_FlagRefiner(used_prior=False),
                origin_window=win,
                dry_run=True,
            )
            self.assertTrue(res_hw.ok)
            self.assertEqual(res_hw.ctx_fallback, "prior_hotwords")
            self.assertEqual(build_pipeline_summary(1, res_hw, dry_run=True)["ctx_fallback"], "prior_hotwords")

            # 2. Stage 1 got prior chunk ONLY (no prior hotwords), Stage 2 dropped prior -> ctx_fallback == ''
            tr_chunk_only = _StaticPriorTracker("[Speaker]\nold", [], home=home)
            res_none = run_pipeline_once(
                _make_voiced_wav(),
                cfg=cfg,
                env={"HOME": str(home)},
                tracker=tr_chunk_only,
                asr_provider=_CaptureAsr(text="draft"),
                refiner=_FlagRefiner(used_prior=False),
                origin_window=win,
                dry_run=True,
            )
            self.assertTrue(res_none.ok)
            self.assertEqual(res_none.ctx_fallback, "")
            self.assertEqual(build_pipeline_summary(2, res_none, dry_run=True)["ctx_fallback"], "")

            # 3. Contrast: when Stage 2 keeps prior (used_prior_session=True) -> ctx_fallback == 'prior_session'
            res_kept = run_pipeline_once(
                _make_voiced_wav(),
                cfg=cfg,
                env={"HOME": str(home)},
                tracker=tr_chunk_only,
                asr_provider=_CaptureAsr(text="draft"),
                refiner=_FlagRefiner(used_prior=True),
                origin_window=win,
                dry_run=True,
            )
            self.assertTrue(res_kept.ok)
            self.assertEqual(res_kept.ctx_fallback, "prior_session")
            self.assertEqual(build_pipeline_summary(3, res_kept, dry_run=True)["ctx_fallback"], "prior_session")

            # 4. Contrast: single-hop ASR attaching prior chunk directly still reports ctx_fallback == 'prior_session'
            sh_asr = _CaptureAsr(text="single hop text", single_hop=True)
            res_sh = run_pipeline_once(
                _make_voiced_wav(),
                cfg=cfg,
                env={"HOME": str(home)},
                tracker=tr_chunk_only,
                asr_provider=sh_asr,
                refiner=_FlagRefiner(used_prior=False),
                origin_window=win,
                dry_run=True,
            )
            self.assertTrue(res_sh.ok)
            self.assertEqual(res_sh.ctx_fallback, "prior_session")
            self.assertEqual(build_pipeline_summary(4, res_sh, dry_run=True)["ctx_fallback"], "prior_session")


class TestColdStartBudgetAndAgyDiskSupplement(unittest.TestCase):
    def test_local_and_remote_scan_budget_constants_and_run_probe_caps_remote_scan(self) -> None:
        self.assertEqual(rp_mod.COLD_START_MAX_SCAN_SEC, 5.0)
        self.assertEqual(rp_mod.COLD_START_REMOTE_MAX_SCAN_SEC, 3.0)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "remote-budget-demo"
            repo.mkdir(parents=True)
            sid = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
            cx_dir = home / ".codex" / "sessions" / "2026" / "05" / "01"
            cx_dir.mkdir(parents=True)
            jf = cx_dir / f"rollout-2026-05-01T10-00-00-{sid}.jsonl"
            jf.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(repo)}}) + "\n",
                encoding="utf-8",
            )

            seen_scan_secs: list[float] = []
            orig_discover = rp_mod.discover_cli_prior_sessions

            def _spy_discover(*args: Any, **kwargs: Any):
                seen_scan_secs.append(float(kwargs.get("max_scan_sec", -1.0)))
                return orig_discover(*args, **kwargs)

            fake_proc = Path(td) / "proc"
            fake_proc.mkdir()
            with patch.object(rp_mod, "discover_cli_prior_sessions", side_effect=_spy_discover):
                resp = rp_mod.run_probe(
                    {
                        "v": 2,
                        "token": sid,
                        "cli": "codex",
                        "cold_start_fallback": "auto",
                    },
                    env={"HOME": str(home), "AVI_DISABLE_TMUX_PROBE": "1"},
                    home_dir=home,
                    proc_root=fake_proc,
                )
            self.assertTrue(resp.get("ok"))
            self.assertEqual(seen_scan_secs, [rp_mod.COLD_START_REMOTE_MAX_SCAN_SEC])

    def test_agy_db_goal_early_exit_skips_brain_scandir(self) -> None:
        self.assertEqual(rp_mod.COLD_START_MAX_META_BYTES, 32 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "work" / "agy-db-early-exit"
            repo.mkdir(parents=True)
            now = time.time()

            goal = 4
            db_cids = [f"{i:08x}-1111-4111-8111-111111111111" for i in range(1, goal + 5)]
            for idx, cid in enumerate(db_cids):
                _write_agy_jsonl(
                    home,
                    str(repo),
                    cid,
                    _make_rich_turns(f"AgyDbFast{idx}", pairs=2, pad_chars=500),
                    mtime=now - 10 - idx,
                )
            # Extra unindexed disk sessions under brain/ that must NOT be scanned once DB meets goal
            for idx in range(3):
                _write_agy_jsonl(
                    home,
                    str(repo),
                    f"dead{idx:04x}-9999-4999-8999-999999999999",
                    _make_rich_turns(f"AgyUnindexed{idx}", pairs=2, pad_chars=500),
                    mtime=now - 1 - idx,
                )

            agy_dir = home / ".gemini" / "antigravity-cli"
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (cid, json.dumps([repo.resolve().as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                    for cid in db_cids
                ],
            )
            conn.commit()
            conn.close()

            broot = agy_dir / "brain"
            orig_scandir = rp_mod.os.scandir

            def _forbid_brain_scandir(path: Any):
                if os.path.realpath(str(path)) == os.path.realpath(str(broot)):
                    raise AssertionError("must not scandir brain/ when DB already meets goal")
                return orig_scandir(path)

            budget = rp_mod._PriorScanBudget(max_scan_sec=3.0)
            with (
                patch.object(rp_mod.os, "scandir", side_effect=_forbid_brain_scandir),
                patch.object(
                    rp_mod, "_read_agy_prior_head_meta", wraps=rp_mod._read_agy_prior_head_meta
                ) as spy_sub,
            ):
                cands = rp_mod._discover_agy_prior_meta(
                    str(repo), home, wsl=False, goal=goal, budget=budget, file_cache=None
                )
            self.assertFalse(budget.incomplete)
            self.assertEqual(len(cands), goal)
            self.assertEqual([c["session_id"] for c in cands], db_cids[:goal])
            self.assertEqual(spy_sub.call_count, goal)

            # End-to-end discovery with max_keep=2 (goal=12 -> still < 8? use 14 DB rows? here test goal=2 via max_keep)
            # Verify discover_cli_prior_sessions_with_status also returns complete cleanly with >= per_source_goal DB rows
            for extra in range(goal + 5, 16):
                cid = f"{extra:08x}-1111-4111-8111-111111111111"
                _write_agy_jsonl(
                    home,
                    str(repo),
                    cid,
                    _make_rich_turns(f"AgyDbFast{extra}", pairs=2, pad_chars=500),
                    mtime=now - 10 - extra,
                )
                conn = sqlite3.connect(str(db_path))
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                    (cid, json.dumps([repo.resolve().as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
                )
                conn.commit()
                conn.close()

            with patch.object(rp_mod.os, "scandir", side_effect=_forbid_brain_scandir):
                disc = rp_mod.discover_cli_prior_sessions_with_status(str(repo), home=home, max_keep=2)
            self.assertEqual(disc.status, "complete")
            self.assertEqual(len(disc.candidates), 2)

    def test_agy_db_full_of_short_sessions_falls_through_to_later_db_and_disk_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "work" / "agy-short-db"
            repo.mkdir(parents=True)
            now = time.time()

            # 1) DB top 14 rows are short (<1000 chars), 15th DB row is substantial, NO unindexed disk session
            db_cids = [f"{i:08x}-1111-4111-8111-111111111111" for i in range(1, 16)]
            short_turns = [("user", "hi"), ("assistant", "ok")]
            for idx, cid in enumerate(db_cids[:14]):
                _write_agy_jsonl(home, str(repo), cid, short_turns, mtime=now - 10 - idx)
            cid_db_15th = db_cids[14]
            _write_agy_jsonl(
                home,
                str(repo),
                cid_db_15th,
                _make_rich_turns("AgyDbFifteenthSubstantial", pairs=3, pad_chars=500),
                mtime=now - 30,
            )

            agy_dir = home / ".gemini" / "antigravity-cli"
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (cid, json.dumps([repo.resolve().as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                    for cid in db_cids
                ],
            )
            conn.commit()
            conn.close()

            disc_db = rp_mod.discover_cli_prior_sessions_with_status(str(repo), home=home)
            self.assertEqual(disc_db.status, "complete")
            self.assertEqual([c["session_id"] for c in disc_db.candidates], [cid_db_15th])

            # 2) All 15 DB rows are short, disk has 1 unindexed substantial session -> falls through to disk!
            _write_agy_jsonl(home, str(repo), cid_db_15th, short_turns, mtime=now - 30)
            cid_rich_disk = "ffffffff-9999-4999-8999-999999999999"
            _write_agy_jsonl(
                home,
                str(repo),
                cid_rich_disk,
                _make_rich_turns("AgyDiskSubstantial", pairs=3, pad_chars=500),
                mtime=now - 5,
            )

            disc = rp_mod.discover_cli_prior_sessions_with_status(str(repo), home=home)
            self.assertEqual(disc.status, "complete")
            self.assertEqual([c["session_id"] for c in disc.candidates], [cid_rich_disk])
            picked, pool = rp_mod.select_cold_start_prior_candidate(disc.candidates)
            self.assertIsNotNone(picked)
            assert picked is not None
            self.assertEqual(picked["session_id"], cid_rich_disk)
            self.assertEqual(len(pool), 1)

            # 3) M1-R1: DB has goal-1 (13) short rows + 2 unindexed disk sessions (newest short, 2nd rich)
            # -> disk fallback uses independent quota and MUST NOT truncate after 1 short disk session!
            repo_m1 = Path(td) / "work" / "agy-goal-minus-1"
            repo_m1.mkdir(parents=True)
            db13_cids = [f"{0x20 + i:08x}-1111-4111-8111-111111111111" for i in range(13)]
            for idx, cid in enumerate(db13_cids):
                _write_agy_jsonl(home, str(repo_m1), cid, short_turns, mtime=now - 20 - idx)
            cid_disk_short = "eeeeeeee-1111-4111-8111-000000000001"
            cid_disk_rich2 = "eeeeeeee-1111-4111-8111-000000000002"
            _write_agy_jsonl(home, str(repo_m1), cid_disk_short, short_turns, mtime=now - 2)
            _write_agy_jsonl(
                home,
                str(repo_m1),
                cid_disk_rich2,
                _make_rich_turns("AgyDiskSecondSubstantial", pairs=3, pad_chars=500),
                mtime=now - 3,
            )
            conn = sqlite3.connect(str(db_path))
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (cid, json.dumps([repo_m1.resolve().as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                    for cid in db13_cids
                ],
            )
            conn.commit()
            conn.close()

            disc_m1 = rp_mod.discover_cli_prior_sessions_with_status(str(repo_m1), home=home)
            self.assertEqual(disc_m1.status, "complete")
            self.assertEqual([c["session_id"] for c in disc_m1.candidates], [cid_disk_rich2])

            # 4) M1-R2: Global deep-read cap (max_deep_reads=21) is strictly enforced across all stages
            repo_cap = Path(td) / "work" / "agy-deep-cap"
            repo_cap.mkdir(parents=True)
            for i in range(7):
                _write_claude_jsonl(
                    home, str(repo_cap), f"77770000-0000-4000-8000-{i:012d}", short_turns, mtime=now - 1 - i
                )
            cap_db_cids = [f"{0x50 + i:08x}-1111-4111-8111-111111111111" for i in range(21)]
            for idx, cid in enumerate(cap_db_cids):
                _write_agy_jsonl(home, str(repo_cap), cid, short_turns, mtime=now - 20 - idx)
            for idx in range(14):
                _write_agy_jsonl(
                    home, str(repo_cap), f"99990000-0000-4000-8000-{idx:012d}", short_turns, mtime=now - 60 - idx
                )
            conn = sqlite3.connect(str(db_path))
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (cid, json.dumps([repo_cap.resolve().as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                    for cid in cap_db_cids
                ],
            )
            conn.commit()
            conn.close()

            with patch.object(rp_mod, "_clean_jsonl_file", wraps=rp_mod._clean_jsonl_file) as spy_clean:
                disc_cap = rp_mod.discover_cli_prior_sessions_with_status(str(repo_cap), home=home)
            self.assertEqual(disc_cap.status, "complete")
            self.assertLessEqual(spy_clean.call_count, 21)

            # 5) M1-R3: >= 33 short DB rows + 1 newer unindexed substantial disk session ->
            # remaining DB rows are excluded from brain/ re-discovery and merged by mtime desc
            # so the newer disk session wins cleanly within the global 21-read cap!
            repo_m1r3 = Path(td) / "work" / "agy-35-short-db"
            repo_m1r3.mkdir(parents=True)
            db35_cids = [f"{0x90 + i:08x}-1111-4111-8111-111111111111" for i in range(35)]
            for idx, cid in enumerate(db35_cids):
                _write_agy_jsonl(home, str(repo_m1r3), cid, short_turns, mtime=now - 10 - idx)
            cid_newest_unindexed = "ffffffff-3333-4333-8333-000000000035"
            _write_agy_jsonl(
                home,
                str(repo_m1r3),
                cid_newest_unindexed,
                _make_rich_turns("AgyNewestUnindexedOver35Db", pairs=3, pad_chars=500),
                mtime=now - 1,
            )
            conn = sqlite3.connect(str(db_path))
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (cid, json.dumps([repo_m1r3.resolve().as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                    for cid in db35_cids
                ],
            )
            conn.commit()
            conn.close()

            with patch.object(rp_mod, "_clean_jsonl_file", wraps=rp_mod._clean_jsonl_file) as spy_m1r3:
                disc_m1r3 = rp_mod.discover_cli_prior_sessions_with_status(str(repo_m1r3), home=home)
            self.assertEqual(disc_m1r3.status, "complete")
            self.assertEqual([c["session_id"] for c in disc_m1r3.candidates], [cid_newest_unindexed])
            self.assertLessEqual(spy_m1r3.call_count, 21)

    def test_agy_db_partial_under_goal_supplements_from_disk_and_preserves_db_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "work" / "agy-partial"
            repo.mkdir(parents=True)
            now = time.time()

            cid_db = "dddddddd-4444-4444-8444-444444444444"
            cid_disk = "eeeeeeee-5555-4555-8555-555555555555"
            _write_agy_jsonl(
                home, str(repo), cid_db, _make_rich_turns("AgyDbOne", pairs=2, pad_chars=500), mtime=now - 10
            )
            _write_agy_jsonl(
                home, str(repo), cid_disk, _make_rich_turns("AgyDiskTwo", pairs=2, pad_chars=500), mtime=now - 5
            )

            agy_dir = home / ".gemini" / "antigravity-cli"
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                (cid_db, json.dumps([repo.resolve().as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
            )
            conn.commit()
            conn.close()

            # 1) Normal budget: DB has 1 (< goal=2), so disk scan supplements cid_disk -> both returned
            budget_ok = rp_mod._PriorScanBudget(max_scan_sec=3.0)
            cands_both = rp_mod._discover_agy_prior_meta(
                str(repo), home, wsl=False, goal=2, budget=budget_ok, file_cache=None
            )
            self.assertEqual({c["session_id"] for c in cands_both}, {cid_db, cid_disk})
            self.assertFalse(budget_ok.incomplete)

            # 2) Disk supplement expires right after DB completes -> DB candidate is preserved!
            clock_state = {"t": 0.0}
            orig_db_scan = rp_mod._scan_agy_cli_db_for_prior

            def _db_then_expire(*args: Any, **kwargs: Any):
                res = orig_db_scan(*args, **kwargs)
                clock_state["t"] = 5.0
                return res

            with patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock_state["t"]), patch.object(
                rp_mod, "_scan_agy_cli_db_for_prior", side_effect=_db_then_expire
            ):
                budget_exp = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                cands_preserved = rp_mod._discover_agy_prior_meta(
                    str(repo), home, wsl=False, goal=2, budget=budget_exp, file_cache=None
                )
            self.assertEqual([c["session_id"] for c in cands_preserved], [cid_db])
            self.assertTrue(budget_exp.incomplete)

    def test_agy_db_skips_known_subagents_and_handles_2500_plus_brain_dirs(self) -> None:
        self.assertEqual(rp_mod.COLD_START_MAX_ENTRIES_PER_SOURCE, 16384)
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            real_repo = Path(td) / "work" / "real-target-repo"
            other_repo = Path(td) / "work" / "unrelated-other-repo"
            real_repo.mkdir(parents=True)
            other_repo.mkdir(parents=True)
            if os.name != "nt":
                query_repo = Path(td) / "work" / "alias-link-name"
                query_repo.symlink_to(real_repo)
            else:
                query_repo = real_repo

            now = time.time()
            broot = home / ".gemini" / "antigravity-cli" / "brain"
            broot.mkdir(parents=True)

            # Populate 2,500 DB-known subagents / avi-refiner sessions under brain/ (exceeds legacy 2048 cap)
            db_rows: list[tuple[str, str, str, int, str, str]] = []
            other_uri = json.dumps([other_repo.resolve().as_uri()])
            for idx in range(2300):
                cid = f"10000000-0000-4000-8000-{idx:012d}"
                (broot / cid).mkdir()
                db_rows.append(
                    (cid, other_uri, "99999999-0000-4000-8000-000000000000", 1, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                )
            for idx in range(200):
                cid = f"20000000-0000-4000-8000-{idx:012d}"
                (broot / cid).mkdir()
                db_rows.append((cid, other_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "avi-refiner"))

            # 1) Unindexed fresh root session on real_repo (not in DB at all)
            cid_unindexed = "aaaaaaaa-1111-4111-8111-111111111111"
            _write_agy_jsonl(
                home,
                str(real_repo),
                cid_unindexed,
                _make_rich_turns("FreshUnindexedRoot", pairs=2, pad_chars=450),
                mtime=now - 5,
            )

            # 2) DB-indexed root session stored under real_repo URI, queried via symlink alias (different basename)
            cid_symlink = "bbbbbbbb-2222-4222-8222-222222222222"
            _write_agy_jsonl(
                home,
                str(real_repo),
                cid_symlink,
                _make_rich_turns("SymlinkedDbRoot", pairs=2, pad_chars=450),
                mtime=now - 10,
            )
            db_rows.append(
                (
                    cid_symlink,
                    json.dumps([real_repo.resolve().as_uri()]),
                    "",
                    0,
                    "CORTEX_TRAJECTORY_SOURCE_CLI",
                    "",
                )
            )

            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)", db_rows)
            conn.commit()
            conn.close()

            # Default entry cap (16384): completes cleanly and finds both unindexed + DB-indexed root sessions
            disc_default = rp_mod.discover_cli_prior_sessions_with_status(str(query_repo), home=home)
            self.assertEqual(disc_default.status, "complete")
            self.assertEqual({c["session_id"] for c in disc_default.candidates}, {cid_unindexed, cid_symlink})

            # Tight entry cap (max_entries_per_source=10): proves all 2,500 DB-known subagent/avi-refiner
            # directories are skipped in memory before consuming dir_entries_seen or disk stat!
            disc_tight = rp_mod.discover_cli_prior_sessions_with_status(
                str(query_repo),
                home=home,
                max_entries_per_source=10,
            )
            self.assertEqual(disc_tight.status, "complete")
            self.assertEqual({c["session_id"] for c in disc_tight.candidates}, {cid_unindexed, cid_symlink})

            # Budget expiry during the secondary veto SQL query fails safe as scan_incomplete
            mono_calls = [0]

            def _expire_on_second_query() -> float:
                mono_calls[0] += 1
                # Calls 1..3 cover budget init + primary query; call 4+ expires inside veto_sql
                return 0.0 if mono_calls[0] <= 3 else 10.0

            with patch.object(rp_mod.time, "monotonic", side_effect=_expire_on_second_query):
                b_exp = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                _, _, st_exp = rp_mod._scan_agy_cli_db_for_prior(str(query_repo), home, wsl=False, budget=b_exp)
            self.assertEqual(st_exp, "scan_incomplete")

    def test_agy_db_sqlite_progress_handler_interrupts_veto_scan_before_first_row(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "work" / "agy-progress-target"
            other_repo = Path(td) / "work" / "agy-progress-other"
            repo.mkdir(parents=True)
            other_repo.mkdir(parents=True)
            now = time.time()

            # Disk-only candidate that MUST NOT be released if DB veto scan is interrupted mid-SQL!
            cid_disk_sub = "deadbeef-0000-4000-8000-000000000001"
            _write_agy_jsonl(
                home,
                str(repo),
                cid_disk_sub,
                _make_rich_turns("DiskSubagentMustStayVetoed", pairs=2, pad_chars=450),
                mtime=now - 5,
            )

            # Populate 4,000 unrelated root rows with ZERO veto matches so veto_sql must scan the entire
            # table before yielding a first row — exercising SQLite progress_handler interruption directly.
            other_uri = json.dumps([other_repo.resolve().as_uri()])
            db_rows = [
                (f"30000000-0000-4000-8000-{i:012d}", other_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                for i in range(4000)
            ]
            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)", db_rows)
            conn.commit()
            conn.close()

            # Trigger expiry inside SQLite progress_handler during the secondary veto_sql scan
            # (after the primary query finishes and before veto_sql returns any row).
            clock_state = {"t": 0.0, "calls": 0}
            orig_connect = sqlite3.connect
            in_veto = {"active": False}

            class _SpyConn(sqlite3.Connection):
                def execute(self, sql: str, *args: Any, **kwargs: Any):  # type: ignore[override]
                    if "parent_conversation_id IS NOT NULL" in sql:
                        in_veto["active"] = True
                    return super().execute(sql, *args, **kwargs)

            def _mono_progress() -> float:
                clock_state["calls"] += 1
                if in_veto["active"]:
                    # Progress handler runs inside veto_sql before first row is produced
                    return 10.0
                return 0.0

            with (
                patch.object(rp_mod.time, "monotonic", side_effect=_mono_progress),
                patch.object(rp_mod, "_SQLITE_PROGRESS_STEP", 50),
                patch("sqlite3.connect", side_effect=lambda *a, **kw: orig_connect(*a, factory=_SpyConn, **kw)),
            ):
                b = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                cands, _veto, st = rp_mod._scan_agy_cli_db_for_prior(str(repo), home, wsl=False, budget=b)
                self.assertEqual(st, "scan_incomplete")
                self.assertTrue(b.incomplete)
                self.assertFalse(b.transient_error)
                self.assertEqual(cands, [])

                # End-to-end _discover_agy_prior_meta MUST NOT fall through to disk when veto scan was interrupted
                in_veto["active"] = False
                b2 = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                disc_cands = rp_mod._discover_agy_prior_meta(
                    str(repo), home, wsl=False, goal=2, budget=b2, file_cache=None
                )
                self.assertEqual(disc_cands, [])
                self.assertTrue(b2.incomplete)
                self.assertFalse(b2.transient_error)

            # Also verify _query_agy_db_vetoed_cids_for_ids interrupts cleanly via progress_handler
            q_calls = {"n": 0}

            def _mono_in_query() -> float:
                q_calls["n"] += 1
                # Call 1 = budget init; Call 2 = connect remaining_sec; Call 3 = pre-loop check;
                # Call 4+ = SQLite progress_handler inside IN (...)
                return 0.0 if q_calls["n"] <= 3 else 10.0

            with (
                patch.object(rp_mod.time, "monotonic", side_effect=_mono_in_query),
                patch.object(rp_mod, "_SQLITE_PROGRESS_STEP", 50),
            ):
                b3 = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                _v3, _m3, ok_v = rp_mod._query_agy_db_vetoed_cids_for_ids(
                    str(db_path),
                    [cid_disk_sub],
                    target_cwd=str(repo),
                    home=home,
                    wsl=False,
                    budget=b3,
                )
            self.assertFalse(ok_v)
            self.assertTrue(b3.incomplete)
            self.assertFalse(b3.transient_error)

    def test_agy_disk_scandir_skip_known_cids_checks_budget_periodically(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "work" / "agy-skip-budget"
            other_repo = Path(td) / "work" / "agy-skip-other"
            repo.mkdir(parents=True)
            other_repo.mkdir(parents=True)
            broot = home / ".gemini" / "antigravity-cli" / "brain"
            broot.mkdir(parents=True)

            # Create 300 DB-vetoed directories so the skip-known-CIDs branch runs > 256 iterations
            other_uri = json.dumps([other_repo.resolve().as_uri()])
            db_rows = []
            for idx in range(300):
                cid = f"40000000-0000-4000-8000-{idx:012d}"
                (broot / cid).mkdir()
                db_rows.append(
                    (cid, other_uri, "99999999-0000-4000-8000-000000000000", 1, "CORTEX_TRAJECTORY_SOURCE_CLI", "")
                )
            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)", db_rows)
            conn.commit()
            conn.close()

            clock = {"t": 0.0}
            iter_seen = {"n": 0}
            orig_scandir = rp_mod.os.scandir

            class _CountingScandir:
                def __init__(self, path: Any) -> None:
                    self._cm = orig_scandir(path)

                def __enter__(self) -> Any:
                    self._it = self._cm.__enter__()
                    return self

                def __exit__(self, *exc: Any) -> Any:
                    return self._cm.__exit__(*exc)

                def __iter__(self) -> Any:
                    for entry in self._it:
                        iter_seen["n"] += 1
                        if iter_seen["n"] >= 120:
                            clock["t"] = 10.0
                        yield entry

            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]),
                patch.object(rp_mod.os, "scandir", side_effect=lambda p: _CountingScandir(p)),
            ):
                b = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                cands = rp_mod._discover_agy_prior_meta(
                    str(repo), home, wsl=False, goal=2, budget=b, file_cache=None
                )
            self.assertEqual(cands, [])
            self.assertTrue(b.incomplete)
            # Stopped right at the 128-entry periodic check instead of iterating all 300 skipped dirs
            self.assertEqual(iter_seen["n"], 128)

    def test_remote_probe_total_budget_trims_and_skips_stages_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "budget-trim-repo"
            repo.mkdir(parents=True)
            (repo / ".git").mkdir()
            sid = "88888888-9999-4aaa-8bbb-cccccccccccc"
            cx_dir = home / ".codex" / "sessions" / "2026" / "05" / "01"
            cx_dir.mkdir(parents=True)
            jf = cx_dir / f"rollout-2026-05-01T10-00-00-{sid}.jsonl"
            jf.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(repo)}}) + "\n",
                encoding="utf-8",
            )

            clock = {"t": 0.0}
            seen_calls: list[tuple[str, float]] = []

            def _fake_subproc_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
                subcmd = next(
                    (tok for tok in cmd if tok in ("list-clients", "list-panes", "status", "ls-files", "log")),
                    "other",
                )
                seen_calls.append((subcmd, float(kw.get("timeout", -1.0))))
                if subcmd == "list-clients":
                    clock["t"] += 0.4
                    return subprocess.CompletedProcess(cmd, 1, b"", b"")
                if subcmd == "status":
                    clock["t"] += 0.8
                    return subprocess.CompletedProcess(cmd, 0, b"", b"")
                if subcmd == "ls-files":
                    clock["t"] += 0.78
                    return subprocess.CompletedProcess(cmd, 0, b"src/app.py\0README.md\0", b"")
                raise AssertionError(f"subprocess {subcmd} must be skipped once probe budget is exhausted")

            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]),
                patch.object(rp_mod.subprocess, "run", side_effect=_fake_subproc_run),
                patch.object(
                    rp_mod,
                    "discover_cli_prior_sessions",
                    side_effect=AssertionError("prior scan must be skipped once probe budget is exhausted"),
                ),
            ):
                resp = rp_mod.run_probe(
                    {
                        "v": 2,
                        "token": sid,
                        "cli": "codex",
                        "cold_start_fallback": "auto",
                        "probe_budget_sec": 2.0,
                    },
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
            self.assertTrue(resp.get("ok"))
            self.assertEqual([c[0] for c in seen_calls], ["list-clients", "status", "ls-files"])
            self.assertAlmostEqual(seen_calls[0][1], 1.5, places=3)
            self.assertAlmostEqual(seen_calls[1][1], 1.6, places=3)
            self.assertAlmostEqual(seen_calls[2][1], 0.8, places=3)
            self.assertIn("src/app.py", resp.get("repo_files") or [])
            self.assertEqual(resp.get("prior_scan_status"), "scan_incomplete")

    def test_remote_probe_deadline_interrupts_jsonl_deep_read_without_committing_etag(self) -> None:
        from agent_voice_input.config import RemoteConfig, RemoteHostConfig
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "slow-jsonl-repo"
            repo.mkdir(parents=True)
            sid = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
            cx_dir = home / ".codex" / "sessions" / "2026" / "05" / "02"
            cx_dir.mkdir(parents=True)
            jf = cx_dir / f"rollout-2026-05-02T10-00-00-{sid}.jsonl"
            lines = [
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(repo)}}),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {"type": "item_completed", "item": {"type": "user_message", "text": "first turn content"}},
                    }
                ),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {"type": "item_completed", "item": {"type": "agent_message", "text": "second turn content"}},
                    }
                ),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {"type": "item_completed", "item": {"type": "user_message", "text": "third turn content"}},
                    }
                ),
            ]
            jf.write_text("\n".join(lines) + "\n", encoding="utf-8")

            clock = {"t": 0.0}
            orig_read_line = rp_mod._read_bounded_line
            read_calls = {"n": 0}

            def _slow_read_line(f: Any, *args: Any, **kwargs: Any) -> tuple[bytes, bool]:
                read_calls["n"] += 1
                res = orig_read_line(f, *args, **kwargs)
                # Advance past probe_budget_sec=2.0 mid-file (after line 2, before EOF)
                if read_calls["n"] == 2:
                    clock["t"] = 2.5
                return res

            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]),
                patch.object(rp_mod, "_read_bounded_line", side_effect=_slow_read_line),
            ):
                resp = rp_mod.run_probe(
                    {
                        "v": 2,
                        "token": sid,
                        "cli": "codex",
                        "cold_start_fallback": "auto",
                        "probe_budget_sec": 2.0,
                    },
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )

            self.assertTrue(resp.get("ok"))
            self.assertEqual(resp.get("session_id"), sid)
            self.assertEqual(resp.get("etag"), "")
            self.assertEqual(resp.get("turns"), [])
            self.assertTrue(resp.get("transcript_incomplete"))
            self.assertFalse(resp.get("files_included"))
            self.assertEqual(resp.get("prior_scan_status"), "scan_incomplete")
            # Stopped right after line 2 rather than reading all lines to EOF
            self.assertEqual(read_calls["n"], 2)

            # Verify SessionTracker preserves existing synced turns & ETag on a transcript_incomplete response
            host_cfg = RemoteHostConfig(name="devbox", ssh_target="u@devbox")
            tracker = SessionTracker(remote_cfg=RemoteConfig(hosts=(host_cfg,)), env={"HOME": str(home)})
            try:
                st1 = tracker._apply_remote_probe_response(
                    host_cfg,
                    {
                        "ok": True,
                        "v": 2,
                        "not_modified": False,
                        "etag": "100:200",
                        "cli": "codex",
                        "session_id": sid,
                        "cwd": str(repo),
                        "turns": [["user", "existing turn"], ["assistant", "existing reply"]],
                        "files_included": True,
                        "repo_files": ["src/keep.py"],
                        "prior_scan_status": "complete",
                    },
                )
                assert st1 is not None
                self.assertEqual(st1.remote_etag, "100:200")
                self.assertEqual(len(st1.clean_turns), 2)

                st2 = tracker._apply_remote_probe_response(host_cfg, resp)
                assert st2 is not None
                self.assertEqual(st2.remote_etag, "100:200")
                self.assertEqual(st2.clean_turns, [("user", "existing turn"), ("assistant", "existing reply")])
                self.assertEqual(st2.remote_repo_files, ["src/keep.py"])
            finally:
                tracker.close()

    def test_prior_discovery_hard_deadline_caps_grace_reads_and_midfile_deep_read(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            sid1 = "11111111-aaaa-4111-8111-111111111111"
            sid2 = "22222222-bbbb-4222-8222-222222222222"
            _write_claude_jsonl(home, str(repo), sid1, _make_rich_turns("PriorOne", pairs=3, pad_chars=500), mtime=now - 5)
            _write_claude_jsonl(home, str(repo), sid2, _make_rich_turns("PriorTwo", pairs=3, pad_chars=500), mtime=now - 10)

            # 1) When hard_deadline has already expired after metadata scan, NO post-expiry grace deep-read runs.
            clock = {"t": 0.0}
            orig_meta = rp_mod._discover_claude_prior_meta

            def _meta_burns_past_hard(*a: Any, **kw: Any) -> Any:
                res = orig_meta(*a, **kw)
                clock["t"] = 2.5
                return res

            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]),
                patch.object(rp_mod, "_discover_claude_prior_meta", side_effect=_meta_burns_past_hard),
                patch.object(
                    rp_mod,
                    "_clean_jsonl_file",
                    side_effect=AssertionError("grace deep-read must not run past hard_deadline"),
                ),
            ):
                disc = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=1.0, hard_deadline=2.0
                )
            self.assertEqual(disc.candidates, [])
            self.assertEqual(disc.status, "scan_incomplete")

            # 2) Mid-file expiry during deep-read aborts cleanly without returning partial turns or polluting cache
            clock2 = {"t": 0.0}
            orig_rl = rp_mod._read_bounded_line
            rl_n = {"n": 0}

            def _expire_mid_prior(f: Any, *args: Any, **kwargs: Any) -> tuple[bytes, bool]:
                rl_n["n"] += 1
                res = orig_rl(f, *args, **kwargs)
                if rl_n["n"] == 2:
                    clock2["t"] = 2.5
                return res

            class _SpyCache:
                def __init__(self) -> None:
                    self.puts: list[Any] = []

                def get(self, *a: Any, **kw: Any) -> None:
                    return None

                def put(self, *a: Any, **kw: Any) -> None:
                    self.puts.append((a, kw))

            spy_cache = _SpyCache()
            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock2["t"]),
                patch.object(rp_mod, "_read_bounded_line", side_effect=_expire_mid_prior),
            ):
                disc2 = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo), home=home, max_scan_sec=1.0, hard_deadline=2.0, file_cache=spy_cache
                )
            self.assertEqual(disc2.candidates, [])
            self.assertEqual(disc2.status, "scan_incomplete")
            # Metadata discovery may cache file-header cwd (`kind=="meta"`), but interrupted
            # deep-read MUST NOT cache a truncated `slim` or false `reject` entry.
            deep_cache_kinds = [p[0][4].get("kind") for p in spy_cache.puts]
            self.assertTrue(all(k == "meta" for k in deep_cache_kinds), deep_cache_kinds)

    def test_remote_probe_budget_exhausted_skips_file_scan_with_files_included_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            git_repo = home / "repos" / "budget-exhausted-git"
            git_repo.mkdir(parents=True)
            (git_repo / ".git").mkdir()
            plain_dir = home / "repos" / "budget-exhausted-plain"
            plain_dir.mkdir(parents=True)
            (plain_dir / "notes.md").write_text("# hello\n", encoding="utf-8")

            sid_git = "66666666-1111-4111-8111-111111111111"
            sid_plain = "66666666-2222-4222-8222-222222222222"
            cx_dir = home / ".codex" / "sessions" / "2026" / "05" / "03"
            cx_dir.mkdir(parents=True)
            (cx_dir / f"rollout-2026-05-03T10-00-00-{sid_git}.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid_git, "source": "cli", "cwd": str(git_repo)}})
                + "\n",
                encoding="utf-8",
            )
            (cx_dir / f"rollout-2026-05-03T10-01-00-{sid_plain}.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid_plain, "source": "cli", "cwd": str(plain_dir)}})
                + "\n",
                encoding="utf-8",
            )

            # 1) Git repo: session resolution burns all 2.0s -> git status/ls-files skipped -> files_included=False
            clock = {"t": 0.0}

            def _burn_in_tmux(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
                if "list-clients" in cmd:
                    clock["t"] = 2.0
                    return subprocess.CompletedProcess(cmd, 1, b"", b"")
                raise AssertionError(f"git subprocess must not run after budget exhaustion: {cmd}")

            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]),
                patch.object(rp_mod.subprocess, "run", side_effect=_burn_in_tmux),
            ):
                resp_git = rp_mod.run_probe(
                    {"v": 2, "token": sid_git, "cli": "codex", "probe_budget_sec": 2.0},
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
            self.assertTrue(resp_git.get("ok"))
            self.assertEqual(resp_git.get("repo_files"), [])
            self.assertFalse(resp_git.get("files_included"))

            # 2) Non-Git dir: budget exhausted before shallow scan -> files_included=False
            clock["t"] = 0.0
            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]),
                patch.object(rp_mod.subprocess, "run", side_effect=_burn_in_tmux),
            ):
                resp_plain = rp_mod.run_probe(
                    {"v": 2, "token": sid_plain, "cli": "codex", "probe_budget_sec": 2.0},
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
            self.assertTrue(resp_plain.get("ok"))
            self.assertEqual(resp_plain.get("shallow_files"), [])
            self.assertFalse(resp_plain.get("files_included"))

            # 3) Empty Git repo that actually completes ls-files with rc=0 still reports files_included=True
            def _empty_git_ok(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
                if "list-clients" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, b"", b"")
                if "status" in cmd or "ls-files" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, b"", b"")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with patch.object(rp_mod.subprocess, "run", side_effect=_empty_git_ok):
                resp_empty_ok = rp_mod.run_probe(
                    {"v": 2, "token": sid_git, "cli": "codex", "probe_budget_sec": 5.0},
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
            self.assertTrue(resp_empty_ok.get("ok"))
            self.assertEqual(resp_empty_ok.get("repo_files"), [])
            self.assertTrue(resp_empty_ok.get("files_included"))

    def test_agy_sqlite_connect_timeout_clamped_to_remaining_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "work" / "agy-lock-budget"
            repo.mkdir(parents=True)
            agy_dir = home / ".gemini" / "antigravity-cli"
            agy_dir.mkdir(parents=True)
            db_path = agy_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.commit()
            conn.close()

            orig_connect = sqlite3.connect
            seen_timeouts: list[float] = []

            def _spy_connect(*args: Any, **kwargs: Any) -> Any:
                seen_timeouts.append(float(kwargs.get("timeout", -1.0)))
                return orig_connect(*args, **kwargs)

            # Remaining budget = 0.05s (< 0.30s default) -> both connect paths pass timeout=0.05
            clock = {"t": 0.0}
            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]),
                patch("sqlite3.connect", side_effect=_spy_connect),
            ):
                b1 = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                clock["t"] = 0.95
                _, _, st1 = rp_mod._scan_agy_cli_db_for_prior(str(repo), home, wsl=False, budget=b1)
                self.assertEqual(st1, "ok")

                clock["t"] = 0.0
                b2 = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                clock["t"] = 0.95
                _, _, ok2 = rp_mod._query_agy_db_vetoed_cids_for_ids(
                    str(db_path),
                    ["aaaaaaaa-1111-4111-8111-111111111111"],
                    target_cwd=str(repo),
                    home=home,
                    wsl=False,
                    budget=b2,
                )
                self.assertTrue(ok2)

            self.assertEqual(len(seen_timeouts), 2)
            self.assertAlmostEqual(seen_timeouts[0], 0.05, places=4)
            self.assertAlmostEqual(seen_timeouts[1], 0.05, places=4)

            # Expired budget (rem <= 0) -> both return incomplete immediately without calling sqlite3.connect
            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]),
                patch("sqlite3.connect", side_effect=AssertionError("must not connect when budget expired")),
            ):
                clock["t"] = 0.0
                b3 = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                clock["t"] = 1.05
                _, _, st3 = rp_mod._scan_agy_cli_db_for_prior(str(repo), home, wsl=False, budget=b3)
                self.assertEqual(st3, "scan_incomplete")
                self.assertTrue(b3.incomplete)
                self.assertFalse(b3.transient_error)

                clock["t"] = 0.0
                b4 = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                clock["t"] = 1.05
                _, _, ok4 = rp_mod._query_agy_db_vetoed_cids_for_ids(
                    str(db_path),
                    ["aaaaaaaa-1111-4111-8111-111111111111"],
                    target_cwd=str(repo),
                    home=home,
                    wsl=False,
                    budget=b4,
                )
                self.assertFalse(ok4)
                self.assertTrue(b4.incomplete)
                self.assertFalse(b4.transient_error)

    def test_remote_probe_jsonl_oserror_marks_incomplete_and_preserves_existing_context(self) -> None:
        from agent_voice_input.config import RemoteConfig, RemoteHostConfig
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "eio-repo"
            repo.mkdir(parents=True)
            sid = "88888888-1111-4111-8111-111111111111"
            cx_dir = home / ".codex" / "sessions" / "2026" / "05" / "04"
            cx_dir.mkdir(parents=True)
            jf = cx_dir / f"rollout-2026-05-04T10-00-00-{sid}.jsonl"
            turn_lines = [
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(repo)}}),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {"type": "item_completed", "item": {"type": "UserMessage", "text": "initial question"}},
                    }
                ),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "text": "initial answer"}},
                    }
                ),
            ]
            jf.write_text("\n".join(turn_lines) + "\n", encoding="utf-8")

            host_cfg = RemoteHostConfig(name="devbox", ssh_target="u@devbox")
            tracker = SessionTracker(remote_cfg=RemoteConfig(hosts=(host_cfg,)), env={"HOME": str(home)})
            try:
                resp1 = rp_mod.run_probe(
                    {"v": 2, "token": sid, "cli": "codex", "include_git": False},
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
                self.assertTrue(resp1.get("ok"))
                self.assertFalse(resp1.get("transcript_incomplete"))
                etag1 = str(resp1.get("etag") or "")
                self.assertTrue(etag1)

                st1 = tracker._apply_remote_probe_response(host_cfg, resp1)
                assert st1 is not None
                self.assertEqual(st1.remote_etag, etag1)
                self.assertEqual(
                    st1.clean_turns,
                    [("user", "initial question"), ("assistant", "initial answer")],
                )

                # Mutate file so stat yields a new ETag, then inject OSError during readline()
                turn_lines.append(
                    json.dumps(
                        {
                            "type": "event_msg",
                            "payload": {"type": "item_completed", "item": {"type": "UserMessage", "text": "follow up"}},
                        }
                    )
                )
                jf.write_text("\n".join(turn_lines) + "\n", encoding="utf-8")

                orig_fdopen = rp_mod.os.fdopen

                class _FailingReader:
                    def __init__(self, inner: Any) -> None:
                        self._inner = inner

                    def __enter__(self) -> "_FailingReader":
                        self._inner.__enter__()
                        return self

                    def __exit__(self, *exc: Any) -> Any:
                        return self._inner.__exit__(*exc)

                    def readline(self, size: int = -1) -> bytes:
                        raise OSError("simulated read error")

                with patch.object(
                    rp_mod.os,
                    "fdopen",
                    side_effect=lambda fd, mode="r", *a, **kw: _FailingReader(orig_fdopen(fd, mode, *a, **kw)),
                ):
                    resp_err = rp_mod.run_probe(
                        {
                            "v": 2,
                            "token": sid,
                            "cli": "codex",
                            "etag": etag1,
                            "session_key_hint": f"codex:{sid}",
                            "include_git": False,
                        },
                        env={"HOME": str(home)},
                        home_dir=home,
                        proc_root=Path(td) / "no_proc",
                    )
                self.assertTrue(resp_err.get("ok"))
                self.assertTrue(resp_err.get("transcript_incomplete"))
                self.assertEqual(resp_err.get("etag"), "")
                self.assertEqual(resp_err.get("turns"), [])

                st_err = tracker._apply_remote_probe_response(host_cfg, resp_err)
                assert st_err is not None
                self.assertEqual(st_err.remote_etag, etag1)
                self.assertEqual(
                    st_err.clean_turns,
                    [("user", "initial question"), ("assistant", "initial answer")],
                )

                # Subsequent healthy probe recovers full turns and advances ETag
                resp_ok = rp_mod.run_probe(
                    {
                        "v": 2,
                        "token": sid,
                        "cli": "codex",
                        "etag": st_err.remote_etag,
                        "session_key_hint": f"codex:{sid}",
                        "include_git": False,
                    },
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
                self.assertTrue(resp_ok.get("ok"))
                self.assertFalse(resp_ok.get("transcript_incomplete"))
                st_ok = tracker._apply_remote_probe_response(host_cfg, resp_ok)
                assert st_ok is not None
                self.assertNotEqual(st_ok.remote_etag, etag1)
                self.assertEqual(len(st_ok.clean_turns), 3)
                self.assertEqual(st_ok.clean_turns[-1], ("user", "follow up"))

                # Valid 0-byte empty transcript still syncs normally with transcript_incomplete=False and non-empty ETag
                sid_empty = "88888888-2222-4222-8222-222222222222"
                empty_jf = _write_claude_jsonl(home, str(repo), sid_empty, [])
                empty_jf.write_text("", encoding="utf-8")
                self.assertEqual(empty_jf.stat().st_size, 0)
                resp_empty = rp_mod.run_probe(
                    {"v": 2, "token": sid_empty, "cli": "claude", "include_git": False},
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
                self.assertTrue(resp_empty.get("ok"))
                self.assertFalse(resp_empty.get("transcript_incomplete"))
                self.assertTrue(resp_empty.get("etag"))
                self.assertEqual(resp_empty.get("turns"), [])
            finally:
                tracker.close()

    def test_remote_probe_oversized_line_drain_aborts_at_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "oversized-drain-repo"
            repo.mkdir(parents=True)
            sid = "99999999-1111-4111-8111-111111111111"
            cx_dir = home / ".codex" / "sessions" / "2026" / "05" / "04"
            cx_dir.mkdir(parents=True)
            jf = cx_dir / f"rollout-2026-05-04T10-00-00-{sid}.jsonl"
            # Small 320 KiB oversized single line when MAX_LINE_BYTES is patched down to 256
            meta_line = (
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(repo)}})
                + "\n"
            )
            oversized_line = ("x" * (65536 * 5)) + "\n"
            trailing_turn = (
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {"type": "item_completed", "item": {"type": "UserMessage", "text": "after huge"}},
                    }
                )
                + "\n"
            )
            jf.write_text(meta_line + oversized_line + trailing_turn, encoding="utf-8")

            clock = {"t": 0.0}
            drain_reads = {"n": 0}
            orig_fdopen = rp_mod.os.fdopen

            class _CountingReader:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner

                def __enter__(self) -> "_CountingReader":
                    self._inner.__enter__()
                    return self

                def __exit__(self, *exc: Any) -> Any:
                    return self._inner.__exit__(*exc)

                def readline(self, size: int = -1) -> bytes:
                    data = self._inner.readline(size)
                    if size == 65536:
                        drain_reads["n"] += 1
                        if drain_reads["n"] == 2:
                            clock["t"] = 2.5
                    return data

            with (
                patch.object(rp_mod, "MAX_LINE_BYTES", 256),
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: clock["t"]),
                patch.object(
                    rp_mod.os,
                    "fdopen",
                    side_effect=lambda fd, mode="r", *a, **kw: _CountingReader(orig_fdopen(fd, mode, *a, **kw)),
                ),
            ):
                resp = rp_mod.run_probe(
                    {
                        "v": 2,
                        "token": sid,
                        "cli": "codex",
                        "include_git": False,
                        "probe_budget_sec": 2.0,
                    },
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )

            self.assertTrue(resp.get("ok"))
            self.assertTrue(resp.get("transcript_incomplete"))
            self.assertEqual(resp.get("etag"), "")
            self.assertEqual(resp.get("turns"), [])
            self.assertEqual(drain_reads["n"], 2)

    def test_remote_probe_shallow_files_scandir_oserror_sets_files_included_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            plain_dir = home / "repos" / "non-git-scandir-err"
            plain_dir.mkdir(parents=True)
            sid = "aaaaaaaa-2222-4222-8222-222222222222"
            cx_dir = home / ".codex" / "sessions" / "2026" / "05" / "04"
            cx_dir.mkdir(parents=True)
            (cx_dir / f"rollout-2026-05-04T10-00-00-{sid}.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(plain_dir)}})
                + "\n",
                encoding="utf-8",
            )

            real_plain = os.path.realpath(str(plain_dir))
            orig_scandir = rp_mod.os.scandir

            def _fail_root_scandir(path: Any = ".") -> Any:
                if os.path.realpath(str(path)) == real_plain:
                    raise OSError("simulated mount unreadable")
                return orig_scandir(path)

            with patch.object(rp_mod.os, "scandir", side_effect=_fail_root_scandir):
                resp_err = rp_mod.run_probe(
                    {"v": 2, "token": sid, "cli": "codex", "probe_budget_sec": 5.0},
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )
            self.assertTrue(resp_err.get("ok"))
            self.assertEqual(resp_err.get("shallow_files"), [])
            self.assertFalse(resp_err.get("files_included"))

            # Healthy empty non-Git workspace still reports files_included=True
            resp_ok = rp_mod.run_probe(
                {"v": 2, "token": sid, "cli": "codex", "probe_budget_sec": 5.0},
                env={"HOME": str(home)},
                home_dir=home,
                proc_root=Path(td) / "no_proc",
            )
            self.assertTrue(resp_ok.get("ok"))
            self.assertEqual(resp_ok.get("shallow_files"), [])
            self.assertTrue(resp_ok.get("files_included"))

    def test_remote_probe_outer_path_recheck_failure_marks_incomplete_and_preserves_state(self) -> None:
        from agent_voice_input.config import RemoteConfig, RemoteHostConfig
        from agent_voice_input.remote_ssh import _validate_probe_response_schema
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "recheck-fail-repo"
            repo.mkdir(parents=True)
            sid = "bbbbbbbb-1111-4111-8111-111111111111"
            cx_dir = home / ".codex" / "sessions" / "2026" / "05" / "05"
            cx_dir.mkdir(parents=True)
            jf = cx_dir / f"rollout-2026-05-05T10-00-00-{sid}.jsonl"
            jf.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(repo)}}),
                        json.dumps(
                            {
                                "type": "event_msg",
                                "payload": {
                                    "type": "item_completed",
                                    "item": {"type": "UserMessage", "text": "keep existing turn"},
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            host_cfg = RemoteHostConfig(name="devbox", ssh_target="u@devbox")
            tracker = SessionTracker(remote_cfg=RemoteConfig(hosts=(host_cfg,)), env={"HOME": str(home)})
            try:
                resp1 = _validate_probe_response_schema(
                    rp_mod.run_probe(
                        {"v": 2, "token": sid, "cli": "codex", "include_git": False},
                        env={"HOME": str(home)},
                        home_dir=home,
                        proc_root=Path(td) / "no_proc",
                    )
                )
                st1 = tracker._apply_remote_probe_response(host_cfg, resp1)
                assert st1 is not None
                etag1 = st1.remote_etag
                self.assertTrue(etag1)
                self.assertEqual(st1.clean_turns, [("user", "keep existing turn")])

                # Let session resolution locate the file (call #1), then fail run_probe's outer recheck (call #2)
                orig_resolve = rp_mod._resolve_safe_transcript_path
                calls = {"n": 0}

                def _fail_outer_recheck(*args: Any, **kwargs: Any) -> str:
                    calls["n"] += 1
                    if calls["n"] >= 2:
                        return ""
                    return orig_resolve(*args, **kwargs)

                with patch.object(rp_mod, "_resolve_safe_transcript_path", side_effect=_fail_outer_recheck):
                    raw_resp2 = rp_mod.run_probe(
                        {
                            "v": 2,
                            "token": sid,
                            "cli": "codex",
                            "etag": etag1,
                            "session_key_hint": f"codex:{sid}",
                            "include_git": False,
                        },
                        env={"HOME": str(home)},
                        home_dir=home,
                        proc_root=Path(td) / "no_proc",
                    )
                self.assertGreaterEqual(calls["n"], 2)
                resp2 = _validate_probe_response_schema(raw_resp2)
                self.assertTrue(resp2.get("ok"))
                self.assertTrue(resp2.get("transcript_incomplete"))
                self.assertEqual(resp2.get("etag"), "")
                self.assertEqual(resp2.get("turns"), [])

                st2 = tracker._apply_remote_probe_response(host_cfg, resp2)
                assert st2 is not None
                self.assertEqual(st2.remote_etag, etag1)
                self.assertEqual(st2.clean_turns, [("user", "keep existing turn")])
            finally:
                tracker.close()

    def test_remote_probe_explicit_files_included_false_with_skills_skips_cache_and_legacy_infers(self) -> None:
        from agent_voice_input.config import RemoteConfig, RemoteHostConfig
        from agent_voice_input.remote_ssh import _validate_probe_response_schema
        from agent_voice_input.session_ctx import SessionTracker

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            plain_dir = home / "repos" / "non-git-with-skill"
            skill_dir = plain_dir / ".agents" / "skills" / "demo-skill"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# demo\n", encoding="utf-8")
            sid = "cccccccc-2222-4222-8222-222222222222"
            cx_dir = home / ".codex" / "sessions" / "2026" / "05" / "05"
            cx_dir.mkdir(parents=True)
            (cx_dir / f"rollout-2026-05-05T10-00-00-{sid}.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(plain_dir)}})
                + "\n",
                encoding="utf-8",
            )

            real_plain = os.path.realpath(str(plain_dir))
            orig_scandir = rp_mod.os.scandir

            def _fail_root_only(path: Any = ".") -> Any:
                if os.path.realpath(str(path)) == real_plain:
                    raise OSError("root listing denied")
                return orig_scandir(path)

            with patch.object(rp_mod.os, "scandir", side_effect=_fail_root_only):
                raw_err = rp_mod.run_probe(
                    {"v": 2, "token": sid, "cli": "codex", "probe_budget_sec": 5.0},
                    env={"HOME": str(home)},
                    home_dir=home,
                    proc_root=Path(td) / "no_proc",
                )

            parsed_err = _validate_probe_response_schema(raw_err)
            self.assertIs(parsed_err.get("files_included"), False)
            self.assertEqual(parsed_err.get("shallow_files"), [])
            self.assertEqual(parsed_err.get("skill_names"), ["demo-skill"])

            host_cfg = RemoteHostConfig(name="devbox", ssh_target="u@devbox")
            tracker = SessionTracker(remote_cfg=RemoteConfig(hosts=(host_cfg,)), env={"HOME": str(home)})
            try:
                st1 = tracker._apply_remote_probe_response(host_cfg, parsed_err)
                assert st1 is not None
                self.assertNotIn((host_cfg.name, st1.cwd), tracker._remote_files_cache)
                self.assertEqual(st1.remote_skill_names, ["demo-skill"])

                # Next request for the same session MUST still request include_repo_files=True
                req_next, _ = tracker._build_remote_req_and_key(
                    host_cfg,
                    effective_title=f"codex [codex:{sid}]",
                    cwd_hint=st1.cwd,
                    include_git_info=True,
                )
                self.assertTrue(req_next["include_repo_files"])

                # Legacy probe response omitting "files_included" still infers completion from non-empty lists
                legacy_raw = dict(raw_err)
                legacy_raw.pop("files_included", None)
                parsed_legacy = _validate_probe_response_schema(legacy_raw)
                self.assertIsNone(parsed_legacy.get("files_included"))
                st_leg = tracker._apply_remote_probe_response(host_cfg, parsed_legacy)
                assert st_leg is not None
                self.assertIn((host_cfg.name, st_leg.cwd), tracker._remote_files_cache)
                req_cached, _ = tracker._build_remote_req_and_key(
                    host_cfg,
                    effective_title=f"codex [codex:{sid}]",
                    cwd_hint=st_leg.cwd,
                    include_git_info=True,
                )
                self.assertFalse(req_cached["include_repo_files"])
            finally:
                tracker.close()


class TestA6AgyIdeCliBidirectionalPrior(unittest.TestCase):
    """A6: Bidirectional exact-cwd (rank == 2) cold-start prior sharing between AGY 2.0 Desktop and local CLIs."""

    @staticmethod
    def _write_ide_plain_transcript(
        ide_root: Path,
        cid: str,
        turns: list[tuple[str, str]],
        *,
        mtime: float,
    ) -> Path:
        logs_dir = ide_root / "brain" / cid / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        tp = logs_dir / "transcript_full.jsonl"
        lines = [
            json.dumps(
                {
                    "source": "USER_EXPLICIT" if r == "user" else "MODEL",
                    "type": "USER_INPUT" if r == "user" else "PLANNER_RESPONSE",
                    "content": t,
                },
                ensure_ascii=False,
            )
            for r, t in turns
        ]
        tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.utime(tp, (mtime, mtime))
        return tp

    @staticmethod
    def _write_ide_db(ide_root: Path, rows: list[tuple[object, ...]]) -> Path:
        ide_root.mkdir(parents=True, exist_ok=True)
        db_path = ide_root / "conversation_summaries.db"
        for suffix in ("", "-wal", "-shm"):
            p_old = Path(f"{db_path}{suffix}")
            if os.path.lexists(p_old):
                p_old.unlink()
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
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        return db_path

    def test_bidirectional_ide_cli_exact_cwd_symlink_and_boundary_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            parent_dir = home / "repos"
            repo = parent_dir / "a6-main"
            child_dir = repo / "subpkg"
            sibling_dir = parent_dir / "a6-sibling"
            for d in (repo, child_dir, sibling_dir):
                d.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                link_repo = home / "links" / "a6-link"
                link_repo.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(repo, link_repo)
            else:
                link_repo = repo

            now = time.time()
            ide_root = home / ".gemini" / "antigravity"
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            cfg = Config(refiner=RefinerConfig(provider="auto", cold_start_fallback="auto"))

            # Seed one rich AGY 2.0 DB session (stored via realpath) and non-matching parent/child/sibling sessions
            self._write_ide_plain_transcript(
                ide_root, "ide-db-exact", _make_rich_turns("AgyDesktopKernel", pairs=2, pad_chars=1100), mtime=now - 20
            )
            self._write_ide_plain_transcript(
                ide_root, "ide-db-parent", _make_rich_turns("ParentLeak", pairs=2, pad_chars=1100), mtime=now - 5
            )
            self._write_ide_plain_transcript(
                ide_root, "ide-db-child", _make_rich_turns("ChildLeak", pairs=2, pad_chars=1100), mtime=now - 4
            )
            self._write_ide_plain_transcript(
                ide_root, "ide-db-sibling", _make_rich_turns("SiblingLeak", pairs=2, pad_chars=1100), mtime=now - 3
            )
            self._write_ide_db(
                ide_root,
                [
                    ("ide-db-exact", "Exact Desktop", json.dumps([repo.as_uri()]), "2026-12-13T10:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("ide-db-parent", "Parent Desktop", json.dumps([parent_dir.as_uri()]), "2026-12-13T10:01:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("ide-db-child", "Child Desktop", json.dumps([child_dir.as_uri()]), "2026-12-13T10:02:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("ide-db-sibling", "Sibling Desktop", json.dumps([sibling_dir.as_uri()]), "2026-12-13T10:03:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ],
            )
            # Also seed a legacy IDE brain session in an isolated second root (antigravity-ide)
            ide2_brain = home / ".gemini" / "antigravity-ide" / "brain"
            logs2 = ide2_brain / "ide-legacy-exact" / ".system_generated" / "logs"
            logs2.mkdir(parents=True, exist_ok=True)
            tp_leg = logs2 / "transcript_full.jsonl"
            leg_lines = [
                json.dumps({"source": "SYSTEM", "type": "SYSTEM_INFO", "content": f"Active Workspaces:\n- {repo}\n"}),
                *[
                    json.dumps(
                        {
                            "source": "USER_EXPLICIT" if r == "user" else "MODEL",
                            "type": "USER_INPUT" if r == "user" else "PLANNER_RESPONSE",
                            "content": t,
                        }
                    )
                    for r, t in _make_rich_turns("AgyLegacyBridge", pairs=2, pad_chars=900)
                ],
            ]
            tp_leg.write_text("\n".join(leg_lines) + "\n", encoding="utf-8")
            os.utime(tp_leg, (now - 80, now - 80))

            # Direction 1: Claude / Codex / agy CLI cold starts on symlink path pull AGY Desktop priors!
            claude_cold = _write_claude_jsonl(home, str(link_repo), "claude-cold-1", [], mtime=now - 1)
            codex_cold = _write_codex_jsonl(home, str(repo), "codex-cold-1", [], mtime=now - 1)
            agy_cli_cold = _write_agy_jsonl(home, str(link_repo), "agy-cli-cold-1", [], ide=False, mtime=now - 1)

            tracker1 = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                for cli_name, sid, path, cwd_val in (
                    ("claude", "claude-cold-1", claude_cold, str(link_repo)),
                    ("codex", "codex-cold-1", codex_cold, str(repo)),
                    ("agy", "agy-cli-cold-1", agy_cli_cold, str(link_repo)),
                ):
                    snap = tracker1.sync_session(
                        SessionMatch(cli=cli_name, session_id=sid, jsonl_path=str(path), cwd=cwd_val),
                        include_git_info=False,
                    )
                    self.assertTrue(snap.prior_hotwords_used, cli_name)
                    self.assertIn("AgyDesktopKernelController", snap.hotwords, cli_name)
                    self.assertIn("AgyLegacyBridgeController", snap.hotwords, cli_name)
                    for leak in ("ParentLeakController", "ChildLeakController", "SiblingLeakController"):
                        self.assertNotIn(leak, snap.hotwords, cli_name)
                    blocks, _ = build_refiner_context_chunks(cfg, session_key=snap.session_key, tracker=tracker1)
                    self.assertTrue(blocks and blocks[0].startswith("<prior_session_reference"), cli_name)
                    self.assertIn("AgyDesktopKernelController", blocks[0], cli_name)
            finally:
                tracker1.close()

            # Direction 2: AGY Desktop (ide_db_title & ide_brain) pulls Claude / Codex / agy CLI priors via symlink!
            _write_claude_jsonl(
                home, str(link_repo), "claude-rich-1", _make_rich_turns("ClaudeMesh", pairs=2, pad_chars=1200), mtime=now - 15
            )
            _write_codex_jsonl(
                home, str(repo), "codex-rich-1", _make_rich_turns("CodexEngine", pairs=2, pad_chars=1200), mtime=now - 12
            )
            _write_agy_jsonl(
                home, str(link_repo), "agy-cli-rich-1", _make_rich_turns("AgyCliPipeline", pairs=2, pad_chars=1200), ide=False, mtime=now - 10
            )
            _write_claude_jsonl(
                home, str(child_dir), "claude-child-leak", _make_rich_turns("ChildCliLeak", pairs=2, pad_chars=1200), mtime=now - 2
            )
            _write_claude_jsonl(
                home, str(sibling_dir), "claude-sib-leak", _make_rich_turns("SiblingCliLeak", pairs=2, pad_chars=1200), mtime=now - 2
            )
            ide_cur_db = self._write_ide_plain_transcript(ide_root, "ide-cur-db", [("user", "hi")], mtime=now - 1)
            ide_cur_leg = self._write_ide_plain_transcript(ide_root, "ide-cur-leg", [("user", "hi")], mtime=now - 1)

            tracker2 = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                for sid, tp, mby in (
                    ("ide-cur-db", ide_cur_db, "ide_db_title"),
                    ("ide-cur-leg", ide_cur_leg, "ide_brain"),
                ):
                    snap_ide = tracker2.sync_ide_session(
                        SessionMatch(cli="agy", session_id=sid, jsonl_path=str(tp), cwd=str(repo), matched_by=mby),
                        include_git_info=False,
                    )
                    self.assertTrue(snap_ide.prior_hotwords_used, mby)
                    for expected_hw in (
                        "ClaudeMeshController",
                        "CodexEngineController",
                        "AgyCliPipelineController",
                        "AgyDesktopKernelController",
                    ):
                        self.assertIn(expected_hw, snap_ide.hotwords, (mby, expected_hw))
                    for leak in ("ChildCliLeakController", "SiblingCliLeakController", "ParentLeakController"):
                        self.assertNotIn(leak, snap_ide.hotwords, (mby, leak))
                    blocks_ide, _ = build_refiner_context_chunks(cfg, session_key=snap_ide.session_key, tracker=tracker2)
                    self.assertTrue(blocks_ide and blocks_ide[0].startswith("<prior_session_reference"), mby)
                    # Newest same-bucket candidate is agy-cli-rich-1 (now - 10)
                    self.assertIn("AgyCliPipelineController", blocks_ide[0], mby)
            finally:
                tracker2.close()

    def test_agy_ide_multi_workspace_strict_single_local_guard_db_and_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = home / "repos" / "mw-a"
            repo_b = home / "repos" / "mw-b"
            repo_a.mkdir(parents=True, exist_ok=True)
            repo_b.mkdir(parents=True, exist_ok=True)
            has_symlink = os.name != "nt"
            link_a = home / "links" / "mw-a-alias"
            if has_symlink:
                link_a.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(repo_a, link_a)

            now = time.time()
            ide_root = home / ".gemini" / "antigravity"
            env = {"HOME": str(home), "USERPROFILE": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}

            # Write transcripts WITH legacy SYSTEM cwd=repo_a so any DB-veto bypass would resurrect them!
            db_transcript_specs = [
                ("db-multi-ab", "MultiAbLeak", 50),
                ("db-multi-vscrem", "MultiVscRemLeak", 45),
                ("db-multi-ssh", "MultiSshLeak", 44),
                ("db-multi-broad", "MultiBroadLeak", 43),
                ("db-malformed-ok", "MalformedIgnoredOk", 35),
            ]
            if has_symlink:
                db_transcript_specs.append(("db-alias-ok", "AliasCollapseOk", 40))
            for cid, token, dt in db_transcript_specs:
                _write_agy_jsonl(
                    home, str(repo_a), cid, _make_rich_turns(token, pairs=2, pad_chars=900), ide=True, mtime=now - dt
                )

            db_entries = [
                ("db-multi-ab", "Multi AB", json.dumps([repo_a.as_uri(), repo_b.as_uri()]), "2026-12-13T10:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("db-multi-vscrem", "Multi VscRem", json.dumps([repo_a.as_uri(), "vscode-remote://ssh-remote+prod/srv/app"]), "2026-12-13T10:01:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("db-multi-ssh", "Multi SSH", json.dumps([repo_a.as_uri(), "ssh://prod/srv/app"]), "2026-12-13T10:02:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("db-multi-broad", "Multi Broad", json.dumps([repo_a.as_uri(), home.as_uri()]), "2026-12-13T10:03:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ("db-malformed-ok", "Malformed Ignored", json.dumps(["file://[invalid/path", repo_a.as_uri()]), "2026-12-13T10:05:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
            ]
            if has_symlink:
                db_entries.append(
                    ("db-alias-ok", "Symlink Alias", json.dumps([repo_a.as_uri(), link_a.as_uri()]), "2026-12-13T10:04:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, "")
                )
            self._write_ide_db(ide_root, db_entries)

            cands_a = discover_antigravity_ide_prior_sessions(str(repo_a), home=home, wsl=False, env=env)
            expected_db_ids = {"db-alias-ok", "db-malformed-ok"} if has_symlink else {"db-malformed-ok"}
            self.assertEqual({c["session_id"] for c in cands_a}, expected_db_ids)
            self.assertEqual(discover_antigravity_ide_prior_sessions(str(repo_b), home=home, wsl=False, env=env), [])

            # Legacy brain/ (no DB in second root antigravity-ide): strict single local workspace
            ide2_brain = home / ".gemini" / "antigravity-ide" / "brain"

            def _mk_legacy_sub(cid: str, token: str, ws_uris: list[str], mtime: float) -> None:
                logs_dir = ide2_brain / cid / ".system_generated" / "logs"
                sub_dir = ide2_brain / cid / ".system_generated" / "subagents"
                logs_dir.mkdir(parents=True, exist_ok=True)
                sub_dir.mkdir(parents=True, exist_ok=True)
                (sub_dir / "meta.json").write_text(json.dumps({"workspaceUris": ws_uris}), encoding="utf-8")
                tp = logs_dir / "transcript_full.jsonl"
                tp.write_text(
                    "\n".join(
                        json.dumps(
                            {
                                "source": "USER_EXPLICIT" if r == "user" else "MODEL",
                                "type": "USER_INPUT" if r == "user" else "PLANNER_RESPONSE",
                                "content": t,
                            }
                        )
                        for r, t in _make_rich_turns(token, pairs=2, pad_chars=900)
                    )
                    + "\n",
                    encoding="utf-8",
                )
                os.utime(tp, (mtime, mtime))

            _mk_legacy_sub("leg-multi-ab", "LegMultiAb", [repo_a.as_uri(), repo_b.as_uri()], now - 30)
            _mk_legacy_sub("leg-multi-rem", "LegMultiRem", [repo_a.as_uri(), "vscode-remote://ssh-remote+prod/app"], now - 29)
            _mk_legacy_sub("leg-multi-ssh", "LegMultiSsh", [repo_a.as_uri(), "ssh://prod/app"], now - 28)
            if has_symlink:
                _mk_legacy_sub("leg-alias-ok", "LegAliasOk", [repo_a.as_uri(), link_a.as_uri()], now - 25)
            _mk_legacy_sub("leg-malformed-ok", "LegMalformedOk", ["file://[invalid/path", repo_a.as_uri()], now - 24)

            # Legacy multi-line Active Workspaces block in SYSTEM prompt -> rejected
            logs_aw = ide2_brain / "leg-sys-multi-aw" / ".system_generated" / "logs"
            logs_aw.mkdir(parents=True, exist_ok=True)
            tp_aw = logs_aw / "transcript_full.jsonl"
            tp_aw.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "source": "SYSTEM",
                                "type": "SYSTEM_PROMPT",
                                "content": f"Active Workspaces:\n- {repo_a}\n- {repo_b}\nCommand Working Directory: {repo_a}\n",
                            }
                        ),
                        *[
                            json.dumps(
                                {
                                    "source": "USER_EXPLICIT" if r == "user" else "MODEL",
                                    "type": "USER_INPUT" if r == "user" else "PLANNER_RESPONSE",
                                    "content": t,
                                }
                            )
                            for r, t in _make_rich_turns("LegSysMultiAw", pairs=2, pad_chars=900)
                        ],
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(tp_aw, (now - 20, now - 20))

            # Legacy conflicting evidence: workspaceUris has only A while SYSTEM Active Workspaces lists [A, ~/other-repo] -> rejected!
            other_tilde_repo = home / "other-repo"
            other_tilde_repo.mkdir(parents=True, exist_ok=True)
            conflict_cid = "leg-conflict-ws-vs-sys-tilde"
            conflict_logs = ide2_brain / conflict_cid / ".system_generated" / "logs"
            conflict_sub = ide2_brain / conflict_cid / ".system_generated" / "subagents"
            conflict_logs.mkdir(parents=True, exist_ok=True)
            conflict_sub.mkdir(parents=True, exist_ok=True)
            (conflict_sub / "meta.json").write_text(
                json.dumps({"workspaceUris": [repo_a.as_uri()]}), encoding="utf-8"
            )
            tp_conflict = conflict_logs / "transcript_full.jsonl"
            tp_conflict.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "source": "SYSTEM",
                                "type": "SYSTEM_PROMPT",
                                "content": f"Active Workspaces:\n- {repo_a}\n- ~/other-repo\nCommand Working Directory: {repo_a}\n",
                            }
                        ),
                        *[
                            json.dumps(
                                {
                                    "source": "USER_EXPLICIT" if r == "user" else "MODEL",
                                    "type": "USER_INPUT" if r == "user" else "PLANNER_RESPONSE",
                                    "content": t,
                                }
                            )
                            for r, t in _make_rich_turns("LegConflictTildeLeak", pairs=2, pad_chars=900)
                        ],
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(tp_conflict, (now - 18, now - 18))

            # Local absolute path containing '://' must NOT be misclassified as remote sentinel
            from agent_voice_input import workspace_agy as wagy_mod

            self.assertEqual(
                wagy_mod._decode_agy_uri_or_path(
                    "/tmp/repo://weird/dir", home, keep_remote_sentinel=True, wsl=False, env=env
                ),
                "/tmp/repo://weird/dir",
            )
            self.assertEqual(
                wagy_mod._decode_agy_uri_or_path(
                    "ssh://prod/srv/app", home, keep_remote_sentinel=True, wsl=False, env=env
                ),
                wagy_mod._AGY_REMOTE_URI_SENTINEL,
            )

            cands_both = discover_antigravity_ide_prior_sessions(str(repo_a), home=home, wsl=False, env=env)
            expected_both = (
                {"db-alias-ok", "db-malformed-ok", "leg-alias-ok", "leg-malformed-ok"}
                if has_symlink
                else {"db-malformed-ok", "leg-malformed-ok"}
            )
            self.assertEqual({c["session_id"] for c in cands_both}, expected_both)
            self.assertEqual(discover_antigravity_ide_prior_sessions(str(repo_b), home=home, wsl=False, env=env), [])
            self.assertEqual(
                discover_antigravity_ide_prior_sessions(str(other_tilde_repo), home=home, wsl=False, env=env), []
            )

    def test_fast_path_unified_cache_file_cache_reuse_and_budget_split(self) -> None:
        from agent_voice_input import workspace_agy as wagy_mod

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "perf-proj"
            repo.mkdir(parents=True, exist_ok=True)
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            now = time.time()

            # 1) Zero-overhead fast path when neither AGY IDE root exists (or exists empty without DB/brain/)
            for create_empty_root in (False, True):
                if create_empty_root:
                    (home / ".gemini" / "antigravity").mkdir(parents=True, exist_ok=True)
                status_fp: list[str] = []
                with (
                    patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect must not run on fast path")),
                    patch.object(wagy_mod.os, "scandir", side_effect=AssertionError("os.scandir must not run on fast path")),
                ):
                    res_fp = discover_antigravity_ide_prior_sessions(
                        str(repo), home=home, wsl=False, env=env, status_out=status_fp
                    )
                self.assertEqual(res_fp, [])
                self.assertEqual(status_fp, ["complete"])

            # 2) Unified 60s cache ("local", canon) shared across scope="cli" and scope="agy_ide"
            _write_claude_jsonl(home, str(repo), "cli-cache-1", _make_rich_turns("CliCacheToken"), mtime=now - 30)
            ide_root = home / ".gemini" / "antigravity"
            tp_ide = self._write_ide_plain_transcript(
                ide_root, "ide-cache-1", _make_rich_turns("IdeCacheToken"), mtime=now - 20
            )
            self._write_ide_db(
                ide_root,
                [("ide-cache-1", "Ide Cache", json.dumps([repo.as_uri()]), "2026-12-13T10:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, "")],
            )
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, prior_cache_ttl_sec=60.0)
            try:
                with (
                    patch(
                        "agent_voice_input.session_ctx.discover_cli_prior_sessions",
                        wraps=rp_mod.discover_cli_prior_sessions,
                    ) as m_cli,
                    patch(
                        "agent_voice_input.session_ctx.discover_antigravity_ide_prior_sessions",
                        wraps=discover_antigravity_ide_prior_sessions,
                    ) as m_ide,
                ):
                    c1 = tracker._get_prior_candidates_cached(str(repo), scope="cli")
                    c2 = tracker._get_prior_candidates_cached(str(repo), scope="agy_ide")
                    hw = tracker.get_workspace_prior_hotwords(str(repo), scope="agy_ide")
                    self.assertEqual(m_cli.call_count, 1)
                    self.assertEqual(m_ide.call_count, 1)
                    self.assertEqual({c["session_id"] for c in c1}, {"cli-cache-1", "ide-cache-1"})
                    self.assertEqual([c["session_id"] for c in c2], [c["session_id"] for c in c1])
                    self.assertIn("CliCacheTokenController", hw)
                    self.assertIn("IdeCacheTokenController", hw)
                    self.assertIn(("local", _expected_norm_path(repo)), tracker._prior_cache)

                # 3) After 60s cache expires, AGY IDE reuses tracker._prior_file_cache (0 extra _clean_jsonl_file calls)
                #    and normalizes cached session_id to lowercase just like cold build_slim_prior_candidate.
                mixed_cid = "Ide-Mixed-Case-9"
                tp_mixed = self._write_ide_plain_transcript(
                    ide_root, mixed_cid, _make_rich_turns("MixedCaseToken"), mtime=now - 15
                )
                slim_cold, cut_cold = wagy_mod._load_agy_ide_prior_slim_cached(
                    tp_mixed,
                    cid=mixed_cid,
                    safe_ws=_expected_norm_path(repo),
                    mtime=now - 15,
                    max_chars=tracker.context_max_chars,
                    wsl=False,
                    file_cache=tracker._prior_file_cache,
                )
                self.assertFalse(cut_cold)
                assert slim_cold is not None
                self.assertEqual(slim_cold["session_id"], mixed_cid.lower())
                with patch.object(
                    wagy_mod,
                    "_clean_jsonl_file",
                    side_effect=AssertionError("mixed-case CID must hit _prior_file_cache"),
                ):
                    slim_hit, cut_hit = wagy_mod._load_agy_ide_prior_slim_cached(
                        tp_mixed,
                        cid=mixed_cid,
                        safe_ws=_expected_norm_path(repo),
                        mtime=now - 15,
                        max_chars=tracker.context_max_chars,
                        wsl=False,
                        file_cache=tracker._prior_file_cache,
                    )
                self.assertFalse(cut_hit)
                assert slim_hit is not None
                self.assertEqual(slim_hit["session_id"], mixed_cid.lower())

                tracker._prior_cache.clear()
                with patch.object(
                    wagy_mod,
                    "_clean_jsonl_file",
                    side_effect=AssertionError("IDE transcript must hit _prior_file_cache without re-parsing"),
                ):
                    c3 = tracker._get_prior_candidates_cached(str(repo), scope="agy_ide")
                self.assertEqual({c["session_id"] for c in c3}, {"cli-cache-1", "ide-cache-1"})

                # Modifying IDE transcript invalidates fingerprint and re-parses cleanly
                tracker._prior_cache.clear()
                tp_ide.write_text(
                    tp_ide.read_text(encoding="utf-8")
                    + json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Added FreshReloadToken and FreshReloadToken " + ("z" * 400)})
                    + "\n",
                    encoding="utf-8",
                )
                os.utime(tp_ide, (now - 5, now - 5))
                with patch.object(wagy_mod, "_clean_jsonl_file", wraps=rp_mod._clean_jsonl_file) as m_clean:
                    c4 = tracker._get_prior_candidates_cached(str(repo), scope="agy_ide")
                    self.assertEqual(m_clean.call_count, 1)
                ide_c4 = next(c for c in c4 if c["session_id"] == "ide-cache-1")
                self.assertIn("FreshReloadToken", " ".join(t for _, t in ide_c4.get("tail_turns") or ()))

                # 4) Budget splitting: primary side gets < outer deadline and cannot starve secondary side;
                #    scan_incomplete does not write 60s cache.
                tracker._prior_cache.clear()
                seen_order: list[tuple[str, float]] = []
                base_mono = time.monotonic()
                outer_dl = base_mono + 2.0

                def _fake_cli(*_a: object, **kw: object) -> list[dict[str, object]]:
                    seen_order.append(("cli", float(kw["hard_deadline"])))  # type: ignore[arg-type]
                    if kw.get("status_out") is not None:
                        kw["status_out"].append("scan_incomplete")  # type: ignore[union-attr]
                    return []

                def _fake_ide(*_a: object, **kw: object) -> list[dict[str, object]]:
                    seen_order.append(("ide", float(kw["deadline"])))  # type: ignore[arg-type]
                    if kw.get("status_out") is not None:
                        kw["status_out"].append("complete")  # type: ignore[union-attr]
                    return [
                        {
                            "cli": "agy",
                            "session_id": "ide-survived",
                            "jsonl_path": str(tp_ide),
                            "cwd": str(repo),
                            "jsonl_mtime": now - 10,
                            "total_chars": 2000,
                            "turn_count": 2,
                            "tail_turns": [("user", "SurviveToken " + ("a" * 1000))],
                            "hotword_counts": (("SurviveToken", 3),),
                        }
                    ]

                with (
                    patch("agent_voice_input.session_ctx.discover_cli_prior_sessions", side_effect=_fake_cli),
                    patch("agent_voice_input.session_ctx.discover_antigravity_ide_prior_sessions", side_effect=_fake_ide),
                ):
                    st_split: list[str] = []
                    c_split = tracker._get_prior_candidates_cached(
                        str(repo), scope="cli", status_out=st_split, deadline=outer_dl
                    )
                self.assertEqual([s for s, _ in seen_order], ["cli", "ide"])
                self.assertGreater(seen_order[0][1], base_mono)
                self.assertLess(seen_order[0][1], outer_dl)
                self.assertAlmostEqual(seen_order[1][1], outer_dl, places=5)
                self.assertEqual(st_split, ["scan_incomplete"])
                self.assertEqual([c["session_id"] for c in c_split], ["ide-survived"])
                self.assertEqual(len(tracker._prior_cache), 0)

                # Scope="agy_ide" reverses priority (IDE primary, CLI secondary)
                seen_order.clear()
                outer_dl2 = time.monotonic() + 2.0
                with (
                    patch("agent_voice_input.session_ctx.discover_cli_prior_sessions", side_effect=_fake_cli),
                    patch("agent_voice_input.session_ctx.discover_antigravity_ide_prior_sessions", side_effect=_fake_ide),
                ):
                    _ = tracker._get_prior_candidates_cached(str(repo), scope="agy_ide", deadline=outer_dl2)
                self.assertEqual([s for s, _ in seen_order], ["ide", "cli"])
                self.assertLess(seen_order[0][1], outer_dl2)
                self.assertAlmostEqual(seen_order[1][1], outer_dl2, places=5)
            finally:
                tracker.close()

            # 5) Inner-loop deadline guards genuinely hit row_idx == 32 (DB) and entry_idx == 16 (legacy scandir)
            other_repo = home / "repos" / "other-perf-proj"
            other_repo.mkdir(parents=True, exist_ok=True)
            real_now = time.monotonic()
            db_dl = real_now + 5.0
            clock_db = {"t": real_now}
            orig_classify = wagy_mod._classify_agy_db_prior_workspace
            classify_calls = {"n": 0}

            def _slow_classify(*args: object, **kwargs: object) -> tuple[bool, bool]:
                classify_calls["n"] += 1
                if classify_calls["n"] >= 5:
                    clock_db["t"] = db_dl + 1.0
                return orig_classify(*args, **kwargs)  # type: ignore[arg-type]

            # Write 40 (>32) non-matching workspace rows so per-match check never fires and row_idx == 32 stops loop
            many_rows = [
                (
                    f"cid-row-{i:03d}",
                    f"Row {i}",
                    json.dumps([other_repo.as_uri()]),
                    "2026-12-13T10:00:00Z",
                    "CORTEX_TRAJECTORY_SOURCE_CASCADE",
                    "",
                    0,
                    "",
                )
                for i in range(40)
            ]
            self._write_ide_db(ide_root, many_rows)
            st_db_dl: list[str] = []
            with (
                patch.object(wagy_mod.time, "monotonic", side_effect=lambda: clock_db["t"]),
                patch.object(wagy_mod, "_classify_agy_db_prior_workspace", side_effect=_slow_classify),
            ):
                _ = discover_antigravity_ide_prior_sessions(
                    str(repo), home=home, wsl=False, env=env, deadline=db_dl, status_out=st_db_dl
                )
            self.assertEqual(st_db_dl, ["scan_incomplete"])
            self.assertEqual(
                classify_calls["n"],
                32,
                "DB loop must process rows 0..31 and abort precisely at the row_idx == 32 checkpoint",
            )

            # Legacy scandir inner loop deadline guard: 24 (>16) dirs, advance clock after entry_idx == 0 passes
            (ide_root / "conversation_summaries.db").unlink()
            for suffix in ("-wal", "-shm"):
                p_ex = ide_root / f"conversation_summaries.db{suffix}"
                if p_ex.exists():
                    p_ex.unlink()
            for i in range(24):
                (ide_root / "brain" / f"leg-dir-{i:02d}").mkdir(parents=True, exist_ok=True)
            leg_now = time.monotonic()
            leg_dl = leg_now + 5.0
            leg_clock = {"t": leg_now}
            yielded_dirs = {"n": 0}
            orig_scandir = wagy_mod.os.scandir

            class _CountingScandir:
                def __init__(self, path: object) -> None:
                    self._cm = orig_scandir(path)  # type: ignore[arg-type]

                def __enter__(self) -> "_CountingScandir":
                    self._it = self._cm.__enter__()
                    return self

                def __exit__(self, *exc: object) -> None:
                    self._cm.__exit__(*exc)

                def __iter__(self) -> "_CountingScandir":
                    return self

                def __next__(self) -> os.DirEntry[str]:
                    entry = next(self._it)
                    yielded_dirs["n"] += 1
                    # entry_idx == 0 passes check with leg_now; expire clock once entry_idx == 1 is yielded
                    # so loop runs through entry_idx 1..15 and stops at entry_idx == 16 (17th yielded entry).
                    if yielded_dirs["n"] >= 2:
                        leg_clock["t"] = leg_dl + 1.0
                    return entry

            st_leg_dl: list[str] = []
            with (
                patch.object(wagy_mod.time, "monotonic", side_effect=lambda: leg_clock["t"]),
                patch.object(wagy_mod.os, "scandir", side_effect=_CountingScandir),
            ):
                _ = discover_antigravity_ide_prior_sessions(
                    str(repo), home=home, wsl=False, env=env, deadline=leg_dl, status_out=st_leg_dl
                )
            self.assertEqual(st_leg_dl, ["scan_incomplete"])
            self.assertEqual(
                yielded_dirs["n"],
                17,
                "legacy scandir must pass entry_idx == 0 and abort precisely at entry_idx == 16 checkpoint",
            )

    def test_permanent_corrupt_ide_db_does_not_poison_cli_while_transient_lock_blocks_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "err-iso"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}

            # Healthy CLI prior + legacy IDE brain transcript (which MUST stay blocked when IDE DB is broken!)
            _write_claude_jsonl(
                home, str(repo), "cli-healthy-prior", _make_rich_turns("CliHealthyCore", pairs=2, pad_chars=1100), mtime=now - 30
            )
            _write_agy_jsonl(
                home, str(repo), "ide-vetoed-legacy", _make_rich_turns("IdeVetoedLegacy", pairs=2, pad_chars=1100), ide=True, mtime=now - 5
            )
            ide_root = home / ".gemini" / "antigravity"
            db_path = ide_root / "conversation_summaries.db"
            cur_cli = _write_claude_jsonl(home, str(repo), "cur-cli-1", [], mtime=now - 1)

            # 1) Corrupt IDE DB / missing column / symlink DB -> fail-closed (no legacy resurrection),
            #    yet status is "complete" so healthy CLI freezes Layer 2 and populates 60s cache!
            ext_db = Path(td) / "ext.db"
            ext_db.write_bytes(b"")

            modes = ("corrupt", "bad_schema") if os.name == "nt" else ("corrupt", "bad_schema", "symlink")
            for mode in modes:
                if os.path.lexists(db_path):
                    db_path.unlink()
                if mode == "corrupt":
                    db_path.write_bytes(b"not a valid sqlite header at all")
                elif mode == "bad_schema":
                    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                        conn.execute("CREATE TABLE conversation_summaries (title TEXT)")
                        conn.commit()
                else:
                    os.symlink(ext_db, db_path)

                ide_st: list[str] = []
                ide_cands = discover_antigravity_ide_prior_sessions(
                    str(repo), home=home, wsl=False, env=env, status_out=ide_st
                )
                self.assertEqual(ide_cands, [], mode)
                self.assertEqual(ide_st, ["complete"], mode)

                tr = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
                try:
                    snap = tr.sync_session(
                        SessionMatch(cli="claude", session_id="cur-cli-1", jsonl_path=str(cur_cli), cwd=str(repo)),
                        include_git_info=False,
                    )
                    self.assertIn("CliHealthyCoreController", snap.hotwords, mode)
                    self.assertNotIn("IdeVetoedLegacyController", snap.hotwords, mode)
                    st = tr.get_state("claude:cur-cli-1")
                    assert st is not None
                    self.assertTrue(st.cold_start_prior_checked, mode)
                    self.assertFalse(st.cold_start_prior_needs_retry, mode)
                    self.assertIn("CliHealthyCoreController", st.cold_start_prior_chunk, mode)
                    self.assertEqual(len(tr._prior_cache), 1, mode)
                finally:
                    tr.close()

            # 2) Transient IDE DB lock -> healthy CLI Layer 1 hotwords surface, Layer 2 NOT frozen,
            #    0 cache entries, retry succeeds after unlock!
            if os.path.lexists(db_path):
                db_path.unlink()
            self._write_ide_plain_transcript(
                ide_root, "ide-db-recovered", _make_rich_turns("IdeRecoveredKing", pairs=2, pad_chars=1100), mtime=now - 2
            )
            self._write_ide_db(
                ide_root,
                [("ide-db-recovered", "Recovered", json.dumps([repo.as_uri()]), "2026-12-13T10:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, "")],
            )
            tr_lock = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            tr_lock.prior_retry_cooldown_sec = 0.0
            try:
                class _LockedConn:
                    def execute(self, *_a: object, **_kw: object):
                        raise sqlite3.OperationalError("database is locked")

                    def close(self) -> None:
                        pass

                with patch(
                    "agent_voice_input.workspace_agy.open_readonly_sqlite",
                    side_effect=lambda *_a, **_kw: contextlib.nullcontext(_LockedConn()),
                ):
                    snap_locked = tr_lock.sync_session(
                        SessionMatch(cli="claude", session_id="cur-cli-1", jsonl_path=str(cur_cli), cwd=str(repo)),
                        include_git_info=False,
                    )
                self.assertIn("CliHealthyCoreController", snap_locked.hotwords)
                st_lk = tr_lock.get_state("claude:cur-cli-1")
                assert st_lk is not None
                self.assertFalse(st_lk.cold_start_prior_checked)
                self.assertEqual(st_lk.cold_start_prior_chunk, "")
                self.assertTrue(st_lk.cold_start_prior_needs_retry)
                self.assertEqual(len(tr_lock._prior_cache), 0)

                # After unlock: retry succeeds, freezes winning IdeRecoveredKing (newer than CliHealthyCore), caches!
                snap_ok = tr_lock.sync_session(
                    SessionMatch(cli="claude", session_id="cur-cli-1", jsonl_path=str(cur_cli), cwd=str(repo)),
                    include_git_info=False,
                )
                st_ok = tr_lock.get_state("claude:cur-cli-1")
                assert st_ok is not None
                self.assertTrue(st_ok.cold_start_prior_checked)
                self.assertFalse(st_ok.cold_start_prior_needs_retry)
                self.assertIn("IdeRecoveredKingController", st_ok.cold_start_prior_chunk)
                self.assertIn("CliHealthyCoreController", snap_ok.hotwords)
                self.assertIn("IdeRecoveredKingController", snap_ok.hotwords)
                self.assertEqual(len(tr_lock._prior_cache), 1)
            finally:
                tr_lock.close()

    def test_dedupe_case_insensitive_no_double_hotwords_and_no_early_top5_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "dedupe-proj"
            repo.mkdir(parents=True, exist_ok=True)
            env = {"HOME": str(home), "USERPROFILE": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            now = time.time()

            def _mk_cand(cli: str, sid: str, path: str, mtime: float, chars: int, hw: str) -> dict[str, object]:
                return {
                    "cli": cli,
                    "session_id": sid,
                    "jsonl_path": path,
                    "cwd": str(repo),
                    "jsonl_mtime": mtime,
                    "total_chars": chars,
                    "turn_count": 2,
                    "tail_turns": [("user", f"Work on {hw} " + ("x" * max(0, chars - 20)))],
                    "hotword_counts": ((hw, 3),),
                }

            # Same (cli, session_id) differing only in case, empty session_id path dedupe (symlink alias on POSIX),
            # plus >5 combined candidates so downstream exclude_session_id still yields 5 valid candidates!
            shared_empty_sid_path = repo / "empty_sid.jsonl"
            shared_empty_sid_path.write_text("{}", encoding="utf-8")
            if os.name != "nt":
                link_empty_sid_path = repo / "empty_sid_link.jsonl"
                os.symlink(shared_empty_sid_path, link_empty_sid_path)
            else:
                link_empty_sid_path = shared_empty_sid_path

            cli_list = [
                _mk_cand("AGY", "DUP-CID-1", str(repo / "cli_dup.jsonl"), now - 5, 1800, "DupHotwordToken"),
                _mk_cand("agy", "", str(shared_empty_sid_path), now - 60, 1500, "EmptySidTok"),
                _mk_cand("claude", "c-cur-excluded", str(repo / "c0.jsonl"), now - 1, 2000, "CurExcludedTok"),
                _mk_cand("claude", "c-1", str(repo / "c1.jsonl"), now - 10, 2000, "TokOne"),
                _mk_cand("claude", "c-2", str(repo / "c2.jsonl"), now - 20, 2000, "TokTwo"),
                _mk_cand("claude", "c-3", str(repo / "c3.jsonl"), now - 30, 2000, "TokThree"),
            ]
            ide_list = [
                _mk_cand("agy", "dup-cid-1", str(repo / "ide_dup.jsonl"), now - 5, 2400, "DupHotwordToken"),
                _mk_cand("agy", "", str(link_empty_sid_path), now - 60, 1900, "EmptySidTok"),
                _mk_cand("agy", "i-4", str(repo / "i4.jsonl"), now - 40, 2000, "TokFour"),
                _mk_cand("agy", "i-5", str(repo / "i5.jsonl"), now - 50, 2000, "TokFive"),
            ]

            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                with (
                    patch("agent_voice_input.session_ctx.discover_cli_prior_sessions", return_value=cli_list),
                    patch("agent_voice_input.session_ctx.discover_antigravity_ide_prior_sessions", return_value=ide_list),
                ):
                    merged = tracker._get_prior_candidates_cached(str(repo), scope="cli")

                # 8 unique candidates preserved (NOT truncated to 5): DUP-CID-1 and empty-sid symlink deduped
                self.assertEqual(len(merged), 8)
                dup_entries = [c for c in merged if str(c["session_id"]).lower() == "dup-cid-1"]
                self.assertEqual(len(dup_entries), 1)
                self.assertEqual(dup_entries[0]["total_chars"], 2400)
                empty_sid_entries = [c for c in merged if not str(c["session_id"])]
                self.assertEqual(len(empty_sid_entries), 1)
                self.assertEqual(empty_sid_entries[0]["total_chars"], 1900)

                # Verify single-session hotword is NOT double-counted by duplicate sessions:
                # DupHotwordToken has count=3 in 1 deduped session; without dedupe doc_freq would be 2 & count 6,
                # wrongly beating RivalTok (doc_freq=1, count=4). With dedupe RivalTok (count=4) MUST rank first!
                rival = {
                    **_mk_cand("claude", "s-rival", str(repo / "sr.jsonl"), now - 10, 2000, "RivalHigherFreqToken"),
                    "hotword_counts": (("RivalHigherFreqToken", 4),),
                }
                ranked_hw = rp_mod.aggregate_prior_candidates_hotwords([dup_entries[0], rival])
                self.assertLess(ranked_hw.index("RivalHigherFreqToken"), ranked_hw.index("DupHotwordToken"))

                # Downstream selection excluding "c-cur-excluded" still fills full Top-5!
                _, top5 = rp_mod.select_cold_start_prior_candidate(
                    merged, max_chars=tracker.context_max_chars, exclude_session_id="c-cur-excluded"
                )
                self.assertEqual(len(top5), 5)
                self.assertNotIn("c-cur-excluded", [c["session_id"] for c in top5])
            finally:
                tracker.close()

    def test_existing_isolation_regressions_live_title_pending_handoff_and_off_mode(self) -> None:
        from agent_voice_input.session_ctx import RouteEvidence, _PendingPriorEntry
        from agent_voice_input.workspace_agy import resolve_antigravity_ide_session_by_title

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "iso-reg"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            ide_root = home / ".gemini" / "antigravity"

            # 1) Live resolve_antigravity_ide_session_by_title still rejects CORTEX_TRAJECTORY_SOURCE_CLI rows
            self._write_ide_plain_transcript(
                ide_root, "cli-mirrored-cid", _make_rich_turns("CliMirrored"), mtime=now - 10
            )
            self._write_ide_db(
                ide_root,
                [("cli-mirrored-cid", "Mirrored CLI Chat", json.dumps([repo.as_uri()]), "2026-12-13T10:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CLI", "", 0, "")],
            )
            self.assertIsNone(
                resolve_antigravity_ide_session_by_title("Mirrored CLI Chat", home=home, wsl=False, env=env)
            )

            # 2) AGY IDE (ide_db_title & ide_brain) MUST NOT claim a terminal's _pending_priors
            ide_cur_tp = self._write_ide_plain_transcript(ide_root, "ide-no-claim", [("user", "hi")], mtime=now - 1)
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                canon_repo = _expected_norm_path(repo)
                pending_key = ("term-focus-1", 4242, canon_repo)
                tracker._pending_priors[pending_key] = _PendingPriorEntry(
                    ts=time.monotonic(),
                    cli="agy",
                    source_sid="term-prior-sid",
                    prior_chunk="<prior_session_reference>\nTerminalPendingSecretToken\n</prior_session_reference>",
                    prior_hotwords=("TerminalPendingSecretToken",),
                    body_cap=rp_mod.prior_chunk_body_budget(tracker.context_max_chars),
                    focus_id="term-focus-1",
                    pid=4242,
                    hotwords_complete=True,
                )
                tracker._tls.last_route_evidence = RouteEvidence(focus_id="term-focus-1", matched_pid=4242)
                for mby, sid in (("ide_db_title", "ide-no-claim-db"), ("ide_brain", "ide-no-claim-brain")):
                    snap = tracker.sync_ide_session(
                        SessionMatch(cli="agy", session_id=sid, jsonl_path=str(ide_cur_tp), cwd=str(repo), matched_by=mby),
                        include_git_info=False,
                    )
                    self.assertNotIn("TerminalPendingSecretToken", snap.hotwords, mby)
                    st = tracker.get_state(snap.session_key)
                    assert st is not None
                    self.assertNotIn("TerminalPendingSecretToken", st.cold_start_prior_chunk, mby)
                # Terminal pending prior remains untouched for the terminal itself!
                self.assertIn(pending_key, tracker._pending_priors)
            finally:
                tracker.close()

            # 3) cold_start_fallback="off" -> 0 calls to BOTH CLI and IDE discoverers across all entry points
            cur_cli = _write_claude_jsonl(home, str(repo), "off-cli-1", [], mtime=now - 1)
            tracker_off = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="off")
            try:
                with (
                    patch("agent_voice_input.session_ctx.discover_cli_prior_sessions") as m_cli_off,
                    patch("agent_voice_input.session_ctx.discover_antigravity_ide_prior_sessions") as m_ide_off,
                ):
                    tracker_off.sync_session(
                        SessionMatch(cli="claude", session_id="off-cli-1", jsonl_path=str(cur_cli), cwd=str(repo)),
                        include_git_info=False,
                    )
                    tracker_off.sync_ide_session(
                        SessionMatch(cli="agy", session_id="ide-no-claim", jsonl_path=str(ide_cur_tp), cwd=str(repo), matched_by="ide_db_title"),
                        include_git_info=False,
                    )
                    self.assertEqual(tracker_off.get_workspace_prior_hotwords(str(repo), scope="cli"), [])
                    self.assertEqual(tracker_off.get_workspace_prior_hotwords(str(repo), scope="agy_ide"), [])
                    self.assertEqual(
                        tracker_off.resolve_zero_turn_prior(
                            str(repo),
                            route_evidence=RouteEvidence(zero_turn_cli="claude", focus_id="f1", zero_turn_pid=100),
                        ),
                        ("", ()),
                    )
                    m_cli_off.assert_not_called()
                    m_ide_off.assert_not_called()
            finally:
                tracker_off.close()

    def test_live_multi_workspace_and_mixed_remote_agy_desktop_disables_cold_start_prior(self) -> None:
        from agent_voice_input.workspace_agy import (
            resolve_antigravity_ide_session,
            resolve_antigravity_ide_session_by_title,
        )

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = home / "repos" / "live-a"
            repo_b = home / "repos" / "live-b"
            repo_a.mkdir(parents=True, exist_ok=True)
            repo_b.mkdir(parents=True, exist_ok=True)
            now = time.time()
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            ide_root = home / ".gemini" / "antigravity"
            cfg = Config(refiner=RefinerConfig(cold_start_fallback="auto", include_git_status=False))

            # Rich CLI history strictly in repo_a that MUST NOT leak into multi-workspace/mixed desktop sessions
            _write_claude_jsonl(
                home,
                str(repo_a),
                "cli-prior-a",
                _make_rich_turns("RepoACliSecret", pairs=2, pad_chars=1100),
                mtime=now - 30,
            )

            self._write_ide_plain_transcript(ide_root, "cid-live-single", [("user", "hi")], mtime=now - 5)
            self._write_ide_plain_transcript(ide_root, "cid-live-ab", [("user", "hi")], mtime=now - 4)
            self._write_ide_plain_transcript(ide_root, "cid-live-ab-dup1", [("user", "hi")], mtime=now - 6)
            self._write_ide_plain_transcript(ide_root, "cid-live-ab-dup2", [("user", "hi")], mtime=now - 3)
            self._write_ide_plain_transcript(ide_root, "cid-live-mixed", [("user", "hi")], mtime=now - 2)
            self._write_ide_db(
                ide_root,
                [
                    ("cid-live-single", "Live Single A", json.dumps([repo_a.as_uri()]), "2026-12-13T10:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-live-ab", "Live Multi AB", json.dumps([repo_a.as_uri(), repo_b.as_uri()]), "2026-12-13T10:01:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-live-ab-dup1", "Live Multi AB SameSet", json.dumps([repo_a.as_uri(), repo_b.as_uri()]), "2026-12-13T10:00:30Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-live-ab-dup2", "Live Multi AB SameSet", json.dumps([repo_b.as_uri(), repo_a.as_uri()]), "2026-12-13T10:02:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-live-mixed", "Live Mixed Remote A", json.dumps(["vscode-remote://ssh-remote+prod/srv/app", repo_a.as_uri()]), "2026-12-13T10:03:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ],
            )

            m_single = resolve_antigravity_ide_session_by_title("Live Single A", home=home, wsl=False, env=env)
            m_ab = resolve_antigravity_ide_session_by_title("Live Multi AB", home=home, wsl=False, env=env)
            m_ab_set = resolve_antigravity_ide_session_by_title("Live Multi AB SameSet", home=home, wsl=False, env=env)
            m_mixed = resolve_antigravity_ide_session_by_title("Live Mixed Remote A", home=home, wsl=False, env=env)

            assert m_single is not None and m_ab is not None and m_ab_set is not None and m_mixed is not None
            canon_a = _expected_norm_path(repo_a)
            canon_b = _expected_norm_path(repo_b)
            # Live title binding & cwd remain intact for all cases!
            self.assertEqual((m_single.session_id, m_single.cwd, m_single.cold_start_prior_eligible), ("cid-live-single", canon_a, True))
            self.assertEqual((m_ab.session_id, m_ab.cwd, m_ab.cold_start_prior_eligible), ("cid-live-ab", canon_a, False))
            self.assertEqual((m_ab_set.session_id, m_ab_set.cwd, m_ab_set.cold_start_prior_eligible), ("cid-live-ab-dup2", canon_b, False))
            self.assertEqual((m_mixed.session_id, m_mixed.cwd, m_mixed.cold_start_prior_eligible), ("cid-live-mixed", canon_a, False))

            # Legacy brain/ live multi-workspace session keeps live binding & cwd=repo_a, disables prior
            ide2_brain = home / ".gemini" / "antigravity-ide" / "brain"
            leg_logs = ide2_brain / "cid-leg-live-ab" / ".system_generated" / "logs"
            leg_logs.mkdir(parents=True, exist_ok=True)
            leg_tp = leg_logs / "transcript_full.jsonl"
            leg_tp.write_text(
                json.dumps(
                    {
                        "source": "SYSTEM",
                        "type": "SYSTEM_PROMPT",
                        "content": f"Active Workspaces:\n- {repo_a}\n- {repo_b}\n",
                    }
                )
                + "\n"
                + json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hi"})
                + "\n",
                encoding="utf-8",
            )
            os.utime(leg_tp, (now - 1, now - 1))
            m_leg_ab = resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=now, wsl=False, env=env)
            assert m_leg_ab is not None
            self.assertEqual((m_leg_ab.session_id, m_leg_ab.cwd, m_leg_ab.cold_start_prior_eligible), ("cid-leg-live-ab", canon_a, False))

            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                # Multi-workspace and mixed remote desktop sessions MUST NOT pull Layer 1 hotwords or Layer 2 body
                for label, m in (("db_ab", m_ab), ("db_ab_set", m_ab_set), ("db_mixed", m_mixed), ("leg_ab", m_leg_ab)):
                    snap = tracker.sync_ide_session(m, include_git_info=False)
                    self.assertFalse(snap.prior_hotwords_used, label)
                    self.assertNotIn("RepoACliSecretController", snap.hotwords, label)
                    st = tracker.get_state(snap.session_key)
                    assert st is not None
                    self.assertEqual(st.cold_start_prior_chunk, "", label)
                    self.assertEqual(st.cold_start_prior_hotwords, (), label)
                    blocks, _ = build_refiner_context_chunks(cfg, session_key=snap.session_key, tracker=tracker)
                    self.assertFalse(any(b.startswith("<prior_session_reference") for b in blocks), label)

                # Single-workspace desktop session still receives repo_a's CLI prior normally
                snap_ok = tracker.sync_ide_session(m_single, include_git_info=False)
                self.assertTrue(snap_ok.prior_hotwords_used)
                self.assertIn("RepoACliSecretController", snap_ok.hotwords)
                blocks_ok, _ = build_refiner_context_chunks(cfg, session_key=snap_ok.session_key, tracker=tracker)
                self.assertTrue(blocks_ok and blocks_ok[0].startswith("<prior_session_reference"))
                self.assertIn("RepoACliSecretController", blocks_ok[0])

                # If that session later expands to multi-workspace, prior is retired immediately
                m_single_expanded = SessionMatch(
                    cli="agy",
                    session_id=m_single.session_id,
                    jsonl_path=m_single.jsonl_path,
                    cwd=canon_a,
                    matched_by="ide_db_title",
                    cold_start_prior_eligible=False,
                )
                snap_exp = tracker.sync_ide_session(m_single_expanded, include_git_info=False)
                self.assertFalse(snap_exp.prior_hotwords_used)
                self.assertNotIn("RepoACliSecretController", snap_exp.hotwords)
                blocks_exp, _ = build_refiner_context_chunks(cfg, session_key=snap_exp.session_key, tracker=tracker)
                self.assertFalse(any(b.startswith("<prior_session_reference") for b in blocks_exp))
            finally:
                tracker.close()

    def test_prior_scan_cancellation_propagates_without_caching_or_freezing(self) -> None:
        from agent_voice_input.cancel import CancelToken, OperationCancelled

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "cancel-prior"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            ide_root = home / ".gemini" / "antigravity"

            cli_cand = {
                "cli": "claude",
                "session_id": "cli-cancel-src",
                "jsonl_path": str(repo / "cli-src.jsonl"),
                "cwd": str(repo),
                "jsonl_mtime": now - 10,
                "total_chars": 2200,
                "turn_count": 2,
                "tail_turns": [("user", "CancelLeakCliToken " + ("a" * 1100))],
                "hotword_counts": (("CancelLeakCliToken", 4),),
            }
            ide_cand = {
                "cli": "agy",
                "session_id": "ide-cancel-src",
                "jsonl_path": str(repo / "ide-src.jsonl"),
                "cwd": str(repo),
                "jsonl_mtime": now - 15,
                "total_chars": 2200,
                "turn_count": 2,
                "tail_turns": [("user", "CancelLeakIdeToken " + ("b" * 1100))],
                "hotword_counts": (("CancelLeakIdeToken", 4),),
            }

            cur_cli = _write_claude_jsonl(home, str(repo), "cur-cancel-cli", [], mtime=now - 1)
            cur_ide = self._write_ide_plain_transcript(ide_root, "cur-cancel-ide", [("user", "hi")], mtime=now - 1)

            # 1) CLI as primary side cancels mid-scan -> propagates OperationCancelled, no cache, no freeze!
            tr1 = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                tok1 = CancelToken()

                def _cli_cancel_primary(*_a: object, **kw: object) -> list[dict[str, object]]:
                    tok1.cancel("user_stop")
                    if kw.get("status_out") is not None:
                        kw["status_out"].append("complete")  # type: ignore[union-attr]
                    return [cli_cand]

                with (
                    patch("agent_voice_input.session_ctx.discover_cli_prior_sessions", side_effect=_cli_cancel_primary),
                    patch(
                        "agent_voice_input.session_ctx.discover_antigravity_ide_prior_sessions",
                        side_effect=AssertionError("secondary side must not run after primary cancel"),
                    ),
                ):
                    with self.assertRaises(OperationCancelled):
                        tr1.sync_session(
                            SessionMatch(cli="claude", session_id="cur-cancel-cli", jsonl_path=str(cur_cli), cwd=str(repo)),
                            include_git_info=False,
                            cancel_token=tok1,
                        )
                self.assertEqual(len(tr1._prior_cache), 0)
                st1 = tr1.get_state("claude:cur-cancel-cli")
                assert st1 is not None
                self.assertFalse(st1.cold_start_prior_checked)
                self.assertEqual(st1.cold_start_prior_chunk, "")
                self.assertEqual(st1.cold_start_prior_hotwords, ())
            finally:
                tr1.close()

            # 2) CLI as secondary side (scope="agy_ide") cancels mid-scan -> propagates OperationCancelled,
            #    MUST NOT write 60s shared cache or freeze Layer 2!
            tr2 = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                tok2 = CancelToken()

                def _ide_ok_primary(*_a: object, **kw: object) -> list[dict[str, object]]:
                    if kw.get("status_out") is not None:
                        kw["status_out"].append("complete")  # type: ignore[union-attr]
                    return [ide_cand]

                def _cli_cancel_secondary(*_a: object, **kw: object) -> list[dict[str, object]]:
                    tok2.cancel("superseded")
                    if kw.get("status_out") is not None:
                        kw["status_out"].append("complete")  # type: ignore[union-attr]
                    return [cli_cand]

                with (
                    patch("agent_voice_input.session_ctx.discover_antigravity_ide_prior_sessions", side_effect=_ide_ok_primary),
                    patch("agent_voice_input.session_ctx.discover_cli_prior_sessions", side_effect=_cli_cancel_secondary),
                ):
                    with self.assertRaises(OperationCancelled):
                        tr2.sync_ide_session(
                            SessionMatch(
                                cli="agy",
                                session_id="cur-cancel-ide",
                                jsonl_path=str(cur_ide),
                                cwd=str(repo),
                                matched_by="ide_db_title",
                            ),
                            include_git_info=False,
                            cancel_token=tok2,
                        )
                self.assertEqual(len(tr2._prior_cache), 0)
                st2 = tr2.get_state("agy:cur-cancel-ide")
                assert st2 is not None
                self.assertFalse(st2.cold_start_prior_checked)
                self.assertEqual(st2.cold_start_prior_chunk, "")
                self.assertEqual(st2.cold_start_prior_hotwords, ())
            finally:
                tr2.close()

            # 3) Control: ordinary deadline expiry (NOT cancelled) still freezes healthy primary candidate
            #    while skipping the 60s shared cache.
            tr3 = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                tok3 = CancelToken()
                base_t = time.monotonic()
                opt_dl = base_t + 1.0
                clock3 = {"t": base_t}

                def _cli_slow_ok(*_a: object, **kw: object) -> list[dict[str, object]]:
                    clock3["t"] = opt_dl + 0.5
                    if kw.get("status_out") is not None:
                        kw["status_out"].append("complete")  # type: ignore[union-attr]
                    return [cli_cand]

                with (
                    patch("agent_voice_input.session_ctx.time.monotonic", side_effect=lambda: clock3["t"]),
                    patch("agent_voice_input.cancel.time.monotonic", side_effect=lambda: clock3["t"]),
                    patch("agent_voice_input.session_ctx.discover_cli_prior_sessions", side_effect=_cli_slow_ok),
                    patch(
                        "agent_voice_input.session_ctx.discover_antigravity_ide_prior_sessions",
                        side_effect=AssertionError("secondary side skipped after outer deadline expired"),
                    ),
                ):
                    snap3 = tr3.sync_session(
                        SessionMatch(cli="claude", session_id="cur-cancel-cli", jsonl_path=str(cur_cli), cwd=str(repo)),
                        include_git_info=False,
                        optional_deadline=opt_dl,
                        cancel_token=tok3,
                    )
                self.assertIn("CancelLeakCliToken", snap3.hotwords)
                self.assertEqual(len(tr3._prior_cache), 0)
                st3 = tr3.get_state("claude:cur-cancel-cli")
                assert st3 is not None
                self.assertTrue(st3.cold_start_prior_checked)
                self.assertIn("CancelLeakCliToken", st3.cold_start_prior_chunk)
            finally:
                tr3.close()

    def test_r2_legacy_structured_workspace_preserves_dot_and_encoded_hash_isolation(self) -> None:
        from agent_voice_input.workspace_agy import (
            _extract_paths_from_metadata_block,
            discover_antigravity_ide_prior_sessions,
        )

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "repo"
            repo_dot = home / "repos" / "repo."
            repo_hash = home / "repos" / "repo#Lib"
            # Win32 NTFS silently strips trailing '.' on directory names (repo. == repo); keep repo + repo#Lib on Windows.
            has_trailing_dot_dir = os.name != "nt"
            for d in ((repo, repo_dot, repo_hash) if has_trailing_dot_dir else (repo, repo_hash)):
                d.mkdir(parents=True, exist_ok=True)
            now = time.time()
            env = {"HOME": str(home), "USERPROFILE": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            brain = home / ".gemini" / "antigravity" / "brain"

            def _write_legacy_wsuri(cid: str, uri: str, marker: str, mtime: float) -> None:
                cdir = brain / cid
                (cdir / ".system_generated" / "subagents").mkdir(parents=True, exist_ok=True)
                (cdir / ".system_generated" / "subagents" / "sub.json").write_text(
                    json.dumps({"workspaceUris": [uri]}), encoding="utf-8"
                )
                logs = cdir / ".system_generated" / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                tp = logs / "transcript_full.jsonl"
                tp.write_text(
                    "\n".join(
                        json.dumps(
                            {
                                "source": "USER_EXPLICIT" if r == "user" else "MODEL",
                                "type": "USER_INPUT" if r == "user" else "PLANNER_RESPONSE",
                                "content": t,
                            }
                        )
                        for r, t in _make_rich_turns(marker, pairs=2, pad_chars=900)
                    )
                    + "\n",
                    encoding="utf-8",
                )
                os.utime(tp, (mtime, mtime))

            _write_legacy_wsuri("leg-plain-wsuri", repo.as_uri(), "PlainRepoSecret", now - 30)
            if has_trailing_dot_dir:
                _write_legacy_wsuri("leg-dot-wsuri", repo_dot.as_uri(), "DotRepoSecret", now - 25)
            # Path.as_uri() encodes '#' as '%23' -> file:///.../repo%23Lib
            hash_uri = repo_hash.as_uri()
            self.assertIn("%23Lib", hash_uri)
            _write_legacy_wsuri("leg-hash-wsuri", hash_uri, "HashRepoSecret", now - 20)

            if has_trailing_dot_dir:
                # Also verify SYSTEM Command Working Directory preserves trailing dot without stripping
                cdir_sys = brain / "leg-dot-syscwd"
                logs_sys = cdir_sys / ".system_generated" / "logs"
                logs_sys.mkdir(parents=True, exist_ok=True)
                tp_sys = logs_sys / "transcript_full.jsonl"
                tp_sys.write_text(
                    "\n".join(
                        [
                            json.dumps(
                                {
                                    "source": "SYSTEM",
                                    "type": "SYSTEM_PROMPT",
                                    "content": f"Command Working Directory: {repo_dot}\n",
                                }
                            ),
                            *[
                                json.dumps(
                                    {
                                        "source": "USER_EXPLICIT" if r == "user" else "MODEL",
                                        "type": "USER_INPUT" if r == "user" else "PLANNER_RESPONSE",
                                        "content": t,
                                    }
                                )
                                for r, t in _make_rich_turns("DotSysCwdSecret", pairs=2, pad_chars=900)
                            ],
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                os.utime(tp_sys, (now - 15, now - 15))

            cands_plain = discover_antigravity_ide_prior_sessions(str(repo), home=home, wsl=False, env=env)
            cands_hash = discover_antigravity_ide_prior_sessions(str(repo_hash), home=home, wsl=False, env=env)

            self.assertEqual({c["session_id"] for c in cands_plain}, {"leg-plain-wsuri"})
            if has_trailing_dot_dir:
                cands_dot = discover_antigravity_ide_prior_sessions(str(repo_dot), home=home, wsl=False, env=env)
                self.assertEqual({c["session_id"] for c in cands_dot}, {"leg-dot-wsuri", "leg-dot-syscwd"})
            self.assertEqual({c["session_id"] for c in cands_hash}, {"leg-hash-wsuri"})

            # Prose metadata extraction still cleans trailing punctuation and #L line suffixes
            meta_paths = _extract_paths_from_metadata_block(
                f"See {repo / 'app.py'}#L42. Also {(repo / 'lib.py').as_uri()}.",
                home,
                wsl=False,
                env=env,
            )
            self.assertEqual(
                meta_paths,
                [_expected_norm_path(repo / "lib.py", resolve=False), _expected_norm_path(repo / "app.py", resolve=False)],
            )

            # Windows 8.3 short paths (containing '~', e.g. RUNNER~1 / PROGRA~1) must not truncate or trigger ambiguous_win_line
            win83_rejected: list[bool] = []
            win83_paths = _extract_paths_from_metadata_block(
                (
                    r"See C:\Users\RUNNER~1\AppData\Local\Temp\repo\app.py#L42. "
                    r"Also file:///C:/Users/RUNNER~1/AppData/Local/Temp/repo/lib.py."
                    "\n"
                    r"Check C:\PROGRA~1\tool\main.py."
                ),
                home,
                wsl=False,
                env=env,
                rejected_out=win83_rejected,
            )
            self.assertEqual(win83_rejected, [])
            self.assertEqual(
                win83_paths,
                [
                    "C:/Users/RUNNER~1/AppData/Local/Temp/repo/lib.py",
                    "C:/Users/RUNNER~1/AppData/Local/Temp/repo/app.py",
                    "C:/PROGRA~1/tool/main.py",
                ],
            )

    def test_r2_zero_turn_prior_late_cancel_leaves_no_pending_handoff(self) -> None:
        from agent_voice_input import session_ctx as sc
        from agent_voice_input.cancel import CancelToken, OperationCancelled

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "repos" / "zt-late-cancel"
            repo.mkdir(parents=True, exist_ok=True)
            now = time.time()
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            prior_cand = {
                "cli": "claude",
                "session_id": "zt-prior-src",
                "jsonl_path": str(repo / "src.jsonl"),
                "cwd": str(repo),
                "jsonl_mtime": now - 30,
                "total_chars": 2200,
                "turn_count": 2,
                "tail_turns": [("user", "LateCancelLeakToken " + ("x" * 1100))],
                "hotword_counts": (("LateCancelLeakToken", 4),),
            }
            cur_tp = _write_claude_jsonl(home, str(repo), "cur-turn1-sid", [("user", "hello")], mtime=now - 1)
            ev = sc.RouteEvidence(
                focus_id="focus-term-1",
                matched_pid=4321,
                zero_turn_cli="claude",
                zero_turn_pid=4321,
                zero_turn_proc_start=now - 5,
            )
            claim_ev = sc.RouteEvidence(focus_id="focus-term-1", matched_pid=4321)
            match_cur = SessionMatch(
                cli="claude",
                session_id="cur-turn1-sid",
                jsonl_path=str(cur_tp),
                cwd=str(repo),
                matched_by="tty_ps",
            )

            # Control: without cancel, the same route evidence & _sync_resolved_match path claims the pending handoff
            tr_ctrl = SessionTracker(home_dir=home, proc_root=Path(td) / "proc", env=env, cold_start_fallback="auto")
            try:
                with (
                    patch.object(tr_ctrl, "_get_prior_candidates_cached", return_value=[prior_cand]),
                    patch("agent_voice_input.session_ctx._collect_live_claimed_claude_sids", return_value={}),
                ):
                    chunk_ctrl, _ = tr_ctrl.resolve_zero_turn_prior(str(repo), route_evidence=ev)
                self.assertIn("LateCancelLeakToken", chunk_ctrl)
                self.assertEqual(len(tr_ctrl._pending_priors), 1)
                tr_ctrl._commit_route_evidence(claim_ev)
                with patch.object(tr_ctrl, "_get_prior_candidates_cached", return_value=[]):
                    snap_ctrl = tr_ctrl._sync_resolved_match(match_cur, include_git_info=False)
                self.assertTrue(snap_ctrl.prior_hotwords_used)
                self.assertIn("LateCancelLeakToken", snap_ctrl.hotwords)
                st_ctrl = tr_ctrl.get_state("claude:cur-turn1-sid")
                assert st_ctrl is not None
                self.assertEqual(st_ctrl.cold_start_prior_chunk, chunk_ctrl)
                self.assertEqual(len(tr_ctrl._pending_priors), 0)
            finally:
                tr_ctrl.close()

            # Case A: cancel fires during live claimed-SID / proc ownership check after scan finishes
            tr_a = SessionTracker(home_dir=home, proc_root=Path(td) / "proc", env=env, cold_start_fallback="auto")
            try:
                tok_a = CancelToken()

                def _cancel_in_claimed(*_a: object, **_kw: object) -> dict[str, int]:
                    tok_a.cancel("user_stop")
                    return {}

                with (
                    patch.object(tr_a, "_get_prior_candidates_cached", return_value=[prior_cand]),
                    patch("agent_voice_input.session_ctx._collect_live_claimed_claude_sids", side_effect=_cancel_in_claimed),
                ):
                    with self.assertRaises(OperationCancelled):
                        tr_a.resolve_zero_turn_prior(str(repo), route_evidence=ev, cancel_token=tok_a)

                self.assertEqual(len(tr_a._pending_priors), 0)
                tr_a._commit_route_evidence(claim_ev)
                with patch.object(tr_a, "_get_prior_candidates_cached", return_value=[]):
                    snap_a = tr_a._sync_resolved_match(match_cur, include_git_info=False)
                self.assertFalse(snap_a.prior_hotwords_used)
                self.assertNotIn("LateCancelLeakToken", snap_a.hotwords)
                st_a = tr_a.get_state("claude:cur-turn1-sid")
                assert st_a is not None
                self.assertEqual(st_a.cold_start_prior_chunk, "")
            finally:
                tr_a.close()

            # Case B: cancel fires right before locking to write _pending_priors
            tr_b = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                tok_b = CancelToken()
                orig_fmt = sc.format_prior_turns_body

                def _fmt_and_cancel(*a: object, **kw: object) -> str:
                    res = orig_fmt(*a, **kw)  # type: ignore[arg-type]
                    tok_b.cancel("superseded")
                    return res

                with (
                    patch.object(tr_b, "_get_prior_candidates_cached", return_value=[prior_cand]),
                    patch("agent_voice_input.session_ctx.format_prior_turns_body", side_effect=_fmt_and_cancel),
                ):
                    with self.assertRaises(OperationCancelled):
                        tr_b.resolve_zero_turn_prior(str(repo), route_evidence=ev, cancel_token=tok_b)

                self.assertEqual(len(tr_b._pending_priors), 0)
                tr_b._commit_route_evidence(claim_ev)
                with patch.object(tr_b, "_get_prior_candidates_cached", return_value=[]):
                    snap_b = tr_b._sync_resolved_match(match_cur, include_git_info=False)
                self.assertFalse(snap_b.prior_hotwords_used)
                self.assertNotIn("LateCancelLeakToken", snap_b.hotwords)
                st_b = tr_b.get_state("claude:cur-turn1-sid")
                assert st_b is not None
                self.assertEqual(st_b.cold_start_prior_chunk, "")
            finally:
                tr_b.close()

    def test_r2_legacy_session_regains_prior_eligibility_without_reviving_retired_prose(self) -> None:
        from agent_voice_input.workspace_agy import resolve_antigravity_ide_session

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = home / "repos" / "legacy-upgrade-a"
            repo_b = home / "repos" / "legacy-upgrade-b"
            repo_a.mkdir(parents=True, exist_ok=True)
            repo_b.mkdir(parents=True, exist_ok=True)
            now = time.time()
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            cfg = Config(refiner=RefinerConfig(cold_start_fallback="auto", include_git_status=False))

            _write_claude_jsonl(
                home,
                str(repo_a),
                "cli-prior-upgrade",
                _make_rich_turns("LegacyUpgradePrior", pairs=2, pad_chars=1100),
                mtime=now - 30,
            )

            # 1) Legacy session initially has only L2 metadata path (no explicit workspaceUris / SYSTEM cwd)
            cdir = home / ".gemini" / "antigravity" / "brain" / "cid-leg-upgrade"
            logs = cdir / ".system_generated" / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            tp = logs / "transcript_full.jsonl"
            tp.write_text(
                json.dumps(
                    {
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": f"hello\n<ADDITIONAL_METADATA>\n{repo_a / 'src' / 'main.py'}\n</ADDITIONAL_METADATA>",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(tp, (now - 5, now - 5))

            m1 = resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=now, wsl=False, env=env)
            assert m1 is not None
            self.assertEqual((m1.session_id, m1.matched_by, m1.cold_start_prior_eligible), ("cid-leg-upgrade", "ide_brain", False))

            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                snap1 = tracker.sync_ide_session(m1, include_git_info=False)
                self.assertFalse(snap1.prior_hotwords_used)
                self.assertNotIn("LegacyUpgradePriorController", snap1.hotwords)
                st = tracker.get_state(snap1.session_key)
                assert st is not None
                self.assertFalse(st.cold_start_prior_eligible)
                self.assertFalse(st.cold_start_prior_retired)
                self.assertEqual(st.cold_start_prior_chunk, "")

                # 2) Same legacy session later gains explicit single-workspace workspaceUris -> regains eligibility
                sub_dir = cdir / ".system_generated" / "subagents"
                sub_dir.mkdir(parents=True, exist_ok=True)
                sub_f = sub_dir / "sub.json"
                sub_f.write_text(json.dumps({"workspaceUris": [repo_a.as_uri()]}), encoding="utf-8")

                m2 = resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=now, wsl=False, env=env)
                assert m2 is not None
                self.assertEqual((m2.session_id, m2.matched_by, m2.cold_start_prior_eligible), ("cid-leg-upgrade", "ide_brain", True))

                snap2 = tracker.sync_ide_session(m2, include_git_info=False)
                self.assertTrue(snap2.prior_hotwords_used)
                self.assertIn("LegacyUpgradePriorController", snap2.hotwords)
                blocks2, _ = build_refiner_context_chunks(cfg, session_key=snap2.session_key, tracker=tracker)
                self.assertTrue(blocks2 and blocks2[0].startswith("<prior_session_reference"))
                self.assertIn("LegacyUpgradePriorController", blocks2[0])

                # 3) Session expands to multi-workspace -> prior is retired immediately
                sub_f.write_text(json.dumps({"workspaceUris": [repo_a.as_uri(), repo_b.as_uri()]}), encoding="utf-8")
                os.utime(sub_f, (now + 1, now + 1))
                m3 = resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=now + 2, wsl=False, env=env)
                assert m3 is not None
                self.assertFalse(m3.cold_start_prior_eligible)

                snap3 = tracker.sync_ide_session(m3, include_git_info=False)
                self.assertFalse(snap3.prior_hotwords_used)
                st3 = tracker.get_state(snap3.session_key)
                assert st3 is not None
                self.assertTrue(st3.cold_start_prior_retired)
                self.assertEqual(st3.cold_start_prior_chunk, "")

                # 4) Even if it shrinks back to single workspace later, retired prose MUST NOT revive
                sub_f.write_text(json.dumps({"workspaceUris": [repo_a.as_uri()]}), encoding="utf-8")
                os.utime(sub_f, (now + 3, now + 3))
                m4 = resolve_antigravity_ide_session(str(repo_a), home=home, now_ts=now + 4, wsl=False, env=env)
                assert m4 is not None
                self.assertTrue(m4.cold_start_prior_eligible)

                snap4 = tracker.sync_ide_session(m4, include_git_info=False)
                st4 = tracker.get_state(snap4.session_key)
                assert st4 is not None
                self.assertTrue(st4.cold_start_prior_eligible)
                self.assertTrue(st4.cold_start_prior_retired)
                self.assertEqual(st4.cold_start_prior_chunk, "")
                blocks4, _ = build_refiner_context_chunks(cfg, session_key=snap4.session_key, tracker=tracker)
                self.assertFalse(any(b.startswith("<prior_session_reference") for b in blocks4))
            finally:
                tracker.close()

    def test_r2_live_title_malformed_uri_matches_history_strict_single_workspace(self) -> None:
        from agent_voice_input.workspace_agy import resolve_antigravity_ide_session_by_title

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = home / "repos" / "malformed-a"
            repo_b = home / "repos" / "malformed-b"
            repo_a.mkdir(parents=True, exist_ok=True)
            repo_b.mkdir(parents=True, exist_ok=True)
            now = time.time()
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            ide_root = home / ".gemini" / "antigravity"
            cfg = Config(refiner=RefinerConfig(cold_start_fallback="auto", include_git_status=False))

            _write_claude_jsonl(
                home,
                str(repo_a),
                "cli-prior-malformed",
                _make_rich_turns("MalformedOkSecret", pairs=2, pad_chars=1100),
                mtime=now - 30,
            )

            self._write_ide_plain_transcript(ide_root, "cid-mal-single", [("user", "hi")], mtime=now - 5)
            self._write_ide_plain_transcript(ide_root, "cid-mal-dup1", [("user", "hi")], mtime=now - 6)
            self._write_ide_plain_transcript(ide_root, "cid-mal-dup2", [("user", "hi")], mtime=now - 2)
            self._write_ide_plain_transcript(ide_root, "cid-mal-remote", [("user", "hi")], mtime=now - 4)
            self._write_ide_plain_transcript(ide_root, "cid-mal-ab", [("user", "hi")], mtime=now - 3)
            malformed_pair = json.dumps(["file://[invalid/path", repo_a.as_uri()])
            self._write_ide_db(
                ide_root,
                [
                    ("cid-mal-single", "Live Malformed Single", malformed_pair, "2026-12-13T10:00:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-mal-dup1", "Live Malformed Multi", malformed_pair, "2026-12-13T10:00:30Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-mal-dup2", "Live Malformed Multi", malformed_pair, "2026-12-13T10:02:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-mal-remote", "Live Remote Mixed", json.dumps(["vscode-remote://ssh-remote+prod/srv/app", repo_a.as_uri()]), "2026-12-13T10:03:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ("cid-mal-ab", "Live Two Local", json.dumps([repo_a.as_uri(), repo_b.as_uri()]), "2026-12-13T10:04:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                ],
            )

            canon_a = _expected_norm_path(repo_a)
            m_single = resolve_antigravity_ide_session_by_title("Live Malformed Single", home=home, wsl=False, env=env)
            m_multi = resolve_antigravity_ide_session_by_title("Live Malformed Multi", home=home, wsl=False, env=env)
            m_remote = resolve_antigravity_ide_session_by_title("Live Remote Mixed", home=home, wsl=False, env=env)
            m_ab = resolve_antigravity_ide_session_by_title("Live Two Local", home=home, wsl=False, env=env)

            assert m_single is not None and m_multi is not None and m_remote is not None and m_ab is not None
            self.assertEqual((m_single.session_id, m_single.cwd, m_single.cold_start_prior_eligible), ("cid-mal-single", canon_a, True))
            self.assertEqual((m_multi.session_id, m_multi.cwd, m_multi.cold_start_prior_eligible), ("cid-mal-dup2", canon_a, True))
            self.assertEqual((m_remote.session_id, m_remote.cwd, m_remote.cold_start_prior_eligible), ("cid-mal-remote", canon_a, False))
            self.assertEqual((m_ab.session_id, m_ab.cwd, m_ab.cold_start_prior_eligible), ("cid-mal-ab", canon_a, False))

            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                for label, m in (("single", m_single), ("multi", m_multi)):
                    snap = tracker.sync_ide_session(m, include_git_info=False)
                    self.assertTrue(snap.prior_hotwords_used, label)
                    self.assertIn("MalformedOkSecretController", snap.hotwords, label)
                    blocks, _ = build_refiner_context_chunks(cfg, session_key=snap.session_key, tracker=tracker)
                    self.assertTrue(blocks and blocks[0].startswith("<prior_session_reference"), label)
                    self.assertIn("MalformedOkSecretController", blocks[0], label)
            finally:
                tracker.close()


class TestCoworkColdStartPrior(unittest.TestCase):
    """A7: Claude Desktop Cowork pure-single-local-dir forward cold-start prior & race guards."""

    @staticmethod
    def _claude_app_root(home: Path, variant: str = "Claude") -> Path:
        if os.name == "nt":
            return home / "AppData" / "Roaming" / variant
        return home / "Library" / "Application Support" / variant

    @staticmethod
    def _mk_cowork(
        acct: Path,
        raw_sid: str,
        cli_sid: str,
        title: str,
        *,
        folders: object = None,
        folder_kinds: object = None,
        include_folders_key: bool = True,
        last_activity: int = 1795446000000,
        primary_turns: list[tuple[str, str]] | None = None,
        meta_mtime: float | None = None,
        audit_sid: str | None = None,
    ) -> Path:
        sid8 = raw_sid[:8]
        sdir = acct / sid8
        (sdir / "outputs").mkdir(parents=True, exist_ok=True)
        meta: dict[str, object] = {
            "sessionId": f"local_{raw_sid}",
            "title": title,
            "cwd": str(sdir / "outputs"),
            "isArchived": False,
            "lastActivityAt": last_activity,
            "createdAt": last_activity - 1000,
        }
        if cli_sid:
            meta["cliSessionId"] = cli_sid
        if include_folders_key:
            meta["userSelectedFolders"] = folders if folders is not None else []
        if folder_kinds is not None:
            meta["resolvedFolderKinds"] = folder_kinds
        meta_path = acct / f"local_{raw_sid}.json"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        if meta_mtime is not None:
            os.utime(meta_path, (meta_mtime, meta_mtime))
        turns = primary_turns if primary_turns is not None else [
            ("user", "Start Cowork draft."),
            ("assistant", "Ready to help."),
        ]
        if cli_sid:
            p_tp = sdir / ".claude" / "projects" / "session" / f"{cli_sid}.jsonl"
            p_tp.parent.mkdir(parents=True, exist_ok=True)
            lines: list[str] = [
                json.dumps({"type": "system", "cwd": "/private/var/empty", "sessionId": cli_sid})
            ]
            for role, text in turns:
                lines.append(
                    json.dumps(
                        {
                            "type": role,
                            "sessionId": cli_sid,
                            "message": {"role": role, "content": [{"type": "text", "text": text}]},
                        },
                        ensure_ascii=False,
                    )
                )
            p_tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if audit_sid is not None:
            a_tp = sdir / "audit.jsonl"
            a_lines: list[str] = [
                json.dumps({"type": "system", "cwd": "/private/var/empty", "sessionId": audit_sid})
            ]
            for role, text in turns:
                a_lines.append(
                    json.dumps(
                        {
                            "type": role,
                            "sessionId": audit_sid,
                            "message": {"role": role, "content": [{"type": "text", "text": text}]},
                        },
                        ensure_ascii=False,
                    )
                )
            a_tp.write_text("\n".join(a_lines) + "\n", encoding="utf-8")
        return sdir

    def test_pure_single_local_dir_borrows_exact_cwd_prior_and_respects_modes(self) -> None:
        from agent_voice_input.workspace_claude import resolve_claude_desktop_session_by_title

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            parent_dir = home / "repos"
            repo = parent_dir / "cowork-alpha"
            child_dir = repo / "packages" / "sub"
            repo.mkdir(parents=True)
            child_dir.mkdir(parents=True)
            cowork_acct = (
                self._claude_app_root(home, "Claude") / "local-agent-mode-sessions" / "org1" / "acct1"
            )
            cowork_acct.mkdir(parents=True)
            env = {"HOME": str(home), "USERPROFILE": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            now = time.time()
            canon_repo = _expected_norm_path(repo)
            cfg_auto = Config(refiner=RefinerConfig(cold_start_fallback="auto", include_git_status=False))

            # Seed exact-cwd, parent-cwd, and child-cwd CLI priors.
            _write_claude_jsonl(
                home,
                str(repo),
                "cli-exact-prior",
                _make_rich_turns("ExactCoworkAlpha", pairs=2, pad_chars=1000),
                mtime=now - 30,
            )
            _write_claude_jsonl(
                home,
                str(parent_dir),
                "cli-parent-prior",
                _make_rich_turns("ParentLeakToken", pairs=2, pad_chars=1000),
                mtime=now - 10,
            )
            _write_claude_jsonl(
                home,
                str(child_dir),
                "cli-child-prior",
                _make_rich_turns("ChildLeakToken", pairs=2, pad_chars=1000),
                mtime=now - 10,
            )

            # 1) All 4 valid resolvedFolderKinds representations for pure single local dir.
            kind_variants: list[tuple[str, str, str, object]] = [
                ("none", "1111aaaa-0000-4000-8000-000000000001", "a1000001-1111-4111-8111-111111111111", None),
                ("str_list", "1111aaaa-0000-4000-8000-000000000002", "a1000002-1111-4111-8111-111111111111", ["local"]),
                ("mapping", "1111aaaa-0000-4000-8000-000000000003", "a1000003-1111-4111-8111-111111111111", {str(repo): "local"}),
                (
                    "list_mapping",
                    "1111aaaa-0000-4000-8000-000000000004",
                    "a1000004-1111-4111-8111-111111111111",
                    [{"path": str(repo), "kind": "local"}],
                ),
            ]
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                for label, raw_sid, cli_sid, kinds in kind_variants:
                    self._mk_cowork(
                        cowork_acct,
                        raw_sid,
                        cli_sid,
                        f"Cowork {label}",
                        folders=[str(repo)],
                        folder_kinds=kinds,
                    )
                    m = resolve_claude_desktop_session_by_title(
                        f"Cowork {label} - Claude",
                        page_url=f"app://localhost/cowork/local_{raw_sid}",
                        home=home,
                        wsl=False,
                        env=env,
                    )
                    assert m is not None, label
                    self.assertEqual(m.matched_by, "claude_desktop_cowork", label)
                    self.assertEqual(m.cwd, canon_repo, label)
                    self.assertTrue(m.cold_start_prior_eligible, label)

                    snap = tracker.sync_ide_session(m, include_git_info=False)
                    self.assertTrue(snap.prior_hotwords_used, label)
                    self.assertIn("ExactCoworkAlphaController", snap.hotwords, label)
                    self.assertNotIn("ParentLeakTokenController", snap.hotwords, label)
                    self.assertNotIn("ChildLeakTokenController", snap.hotwords, label)
                    blocks, _ = build_refiner_context_chunks(cfg_auto, session_key=snap.session_key, tracker=tracker)
                    self.assertTrue(blocks and blocks[0].startswith("<prior_session_reference"), label)
                    self.assertIn("ExactCoworkAlphaController", blocks[0], label)
                    self.assertNotIn("ParentLeakTokenController", blocks[0], label)
                    self.assertNotIn("ChildLeakTokenController", blocks[0], label)

                # 2) Parent/child isolation: a repo with NO exact-cwd history MUST NOT borrow parent or child history.
                sibling = parent_dir / "cowork-empty-exact"
                sibling_child = sibling / "nested"
                sibling_child.mkdir(parents=True)
                _write_claude_jsonl(
                    home,
                    str(sibling_child),
                    "cli-sib-child-prior",
                    _make_rich_turns("SiblingChildSecret", pairs=2, pad_chars=1000),
                    mtime=now - 5,
                )
                raw_no_exact = "1111aaaa-0000-4000-8000-000000000005"
                cli_no_exact = "a1000005-1111-4111-8111-111111111111"
                self._mk_cowork(
                    cowork_acct,
                    raw_no_exact,
                    cli_no_exact,
                    "No Exact Prior",
                    folders=[str(sibling)],
                    folder_kinds=["local"],
                )
                m_no_exact = resolve_claude_desktop_session_by_title(
                    "No Exact Prior - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_no_exact}",
                    home=home,
                    wsl=False,
                    env=env,
                )
                assert m_no_exact is not None
                self.assertTrue(m_no_exact.cold_start_prior_eligible)
                snap_no_exact = tracker.sync_ide_session(m_no_exact, include_git_info=False)
                self.assertFalse(snap_no_exact.prior_hotwords_used)
                self.assertNotIn("ParentLeakTokenController", snap_no_exact.hotwords)
                self.assertNotIn("SiblingChildSecretController", snap_no_exact.hotwords)
                prior_no_exact, _, _ = tracker.get_refiner_context_with_prior(
                    snap_no_exact.session_key, workspace_cwd=snap_no_exact.match.cwd
                )
                self.assertEqual(prior_no_exact, "")

                # 3) >= COLD_START_SWEET_MIN_TURNS (4 turns): Layer 2 prose chunk skipped/retired, Layer 1 hotwords still work.
                raw_mature = "1111aaaa-0000-4000-8000-000000000006"
                cli_mature = "a1000006-1111-4111-8111-111111111111"
                self._mk_cowork(
                    cowork_acct,
                    raw_mature,
                    cli_mature,
                    "Mature Cowork",
                    folders=[str(repo)],
                    primary_turns=[
                        ("user", "Turn 1"),
                        ("assistant", "Reply 1"),
                        ("user", "Turn 2"),
                        ("assistant", "Reply 2"),
                    ],
                )
                m_mature = resolve_claude_desktop_session_by_title(
                    "Mature Cowork - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_mature}",
                    home=home,
                    wsl=False,
                    env=env,
                )
                assert m_mature is not None
                snap_mature = tracker.sync_ide_session(m_mature, include_git_info=False)
                self.assertTrue(snap_mature.prior_hotwords_used)
                self.assertIn("ExactCoworkAlphaController", snap_mature.hotwords)
                st_mature = tracker.get_state(snap_mature.session_key)
                assert st_mature is not None
                self.assertTrue(st_mature.cold_start_prior_retired)
                self.assertEqual(st_mature.cold_start_prior_chunk, "")
                blocks_mature, _ = build_refiner_context_chunks(cfg_auto, session_key=snap_mature.session_key, tracker=tracker)
                self.assertFalse(any(b.startswith("<prior_session_reference") for b in blocks_mature))
            finally:
                tracker.close()

            # 4) cold_start_fallback modes: "hotwords" (Layer 1 only) and "off" (0 discovery calls).
            raw_modes = "1111aaaa-0000-4000-8000-000000000007"
            cli_modes = "a1000007-1111-4111-8111-111111111111"
            self._mk_cowork(cowork_acct, raw_modes, cli_modes, "Modes Cowork", folders=[str(repo)])
            m_modes = resolve_claude_desktop_session_by_title(
                "Modes Cowork - Claude",
                page_url=f"app://localhost/cowork/local_{raw_modes}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_modes is not None

            tracker_hw = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="hotwords")
            try:
                snap_hw = tracker_hw.sync_ide_session(m_modes, include_git_info=False)
                self.assertTrue(snap_hw.prior_hotwords_used)
                self.assertIn("ExactCoworkAlphaController", snap_hw.hotwords)
                prior_hw_chunk, _, _ = tracker_hw.get_refiner_context_with_prior(
                    snap_hw.session_key, workspace_cwd=snap_hw.match.cwd
                )
                self.assertEqual(prior_hw_chunk, "")
            finally:
                tracker_hw.close()

            tracker_off = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="off")
            try:
                with (
                    patch("agent_voice_input.session_ctx.discover_cli_prior_sessions") as m_cli_disc,
                    patch("agent_voice_input.session_ctx.discover_antigravity_ide_prior_sessions") as m_ide_disc,
                ):
                    snap_off = tracker_off.sync_ide_session(m_modes, include_git_info=False)
                    self.assertFalse(snap_off.prior_hotwords_used)
                    self.assertNotIn("ExactCoworkAlphaController", snap_off.hotwords)
                    prior_off_chunk, _, _ = tracker_off.get_refiner_context_with_prior(
                        snap_off.session_key, workspace_cwd=snap_off.match.cwd
                    )
                    self.assertEqual(prior_off_chunk, "")
                    m_cli_disc.assert_not_called()
                    m_ide_disc.assert_not_called()
            finally:
                tracker_off.close()

    @unittest.skipIf(os.name == "nt", "POSIX symlink alias dedup only")
    def test_symlink_alias_dedup_folds_to_eligible_single_dir(self) -> None:
        from agent_voice_input.workspace_claude import resolve_claude_desktop_session_by_title

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_real = home / "repos" / "real-project"
            repo_real.mkdir(parents=True)
            repo_link = home / "repos" / "link-project"
            os.symlink(repo_real, repo_link)
            cowork_acct = (
                home / "Library" / "Application Support" / "Claude" / "local-agent-mode-sessions" / "org1" / "acct1"
            )
            cowork_acct.mkdir(parents=True)
            env = {"HOME": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            now = time.time()
            canon_real = os.path.realpath(str(repo_real))
            cfg = Config(refiner=RefinerConfig(cold_start_fallback="auto", include_git_status=False))

            _write_claude_jsonl(
                home,
                str(repo_real),
                "cli-symlink-prior",
                _make_rich_turns("SymlinkFoldToken", pairs=2, pad_chars=1000),
                mtime=now - 20,
            )

            raw_sid = "2222bbbb-0000-4000-8000-000000000001"
            cli_sid = "b2000001-2222-4222-8222-222222222222"
            self._mk_cowork(
                cowork_acct,
                raw_sid,
                cli_sid,
                "Symlink Fold Cowork",
                folders=[str(repo_link), str(repo_real)],
                folder_kinds=["local", "local"],
            )
            m = resolve_claude_desktop_session_by_title(
                "Symlink Fold Cowork - Claude",
                page_url=f"app://localhost/cowork/local_{raw_sid}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m is not None
            self.assertEqual(m.cwd, canon_real)
            self.assertTrue(m.cold_start_prior_eligible)

            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                snap = tracker.sync_ide_session(m, include_git_info=False)
                self.assertTrue(snap.prior_hotwords_used)
                self.assertIn("SymlinkFoldTokenController", snap.hotwords)
                blocks, _ = build_refiner_context_chunks(cfg, session_key=snap.session_key, tracker=tracker)
                self.assertTrue(blocks and blocks[0].startswith("<prior_session_reference"))
                self.assertIn("SymlinkFoldTokenController", blocks[0])
            finally:
                tracker.close()

    def test_impure_folder_matrix_and_dual_root_conflict_veto_priors(self) -> None:
        from agent_voice_input.workspace_claude import (
            _extract_cowork_folders,
            _extract_cowork_folders_detailed,
            resolve_claude_desktop_session_by_title,
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "impure-a"
            repo_b = home / "repos" / "impure-b"
            user_outputs = home / "repos" / "outputs"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            user_outputs.mkdir(parents=True)
            broken_link = home / "repos" / "broken-link"
            if os.name != "nt":
                os.symlink(home / "repos" / "does-not-exist", broken_link)

            cowork_acct = (
                self._claude_app_root(home, "Claude") / "local-agent-mode-sessions" / "org1" / "acct1"
            )
            cowork_3p_acct = (
                self._claude_app_root(home, "Claude-3p") / "local-agent-mode-sessions" / "org2" / "acct2"
            )
            cowork_acct.mkdir(parents=True)
            cowork_3p_acct.mkdir(parents=True)
            env = {"HOME": str(home), "USERPROFILE": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            now = time.time()
            canon_a = _expected_norm_path(repo_a)

            _write_claude_jsonl(
                home,
                str(repo_a),
                "cli-impure-prior",
                _make_rich_turns("ImpureVetoSecret", pairs=2, pad_chars=1000),
                mtime=now - 20,
            )

            # Direct check on _extract_cowork_folders_detailed & 2-tuple wrapper compatibility.
            v_conf, u_conf, nl_conf, mal_conf = _extract_cowork_folders_detailed(
                [str(repo_a)],
                {str(repo_a): "local", str(repo_a) + "/": "remote"},
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual(v_conf, ())
            self.assertEqual(len(u_conf), 1)
            self.assertEqual(nl_conf, ())
            self.assertTrue(mal_conf)
            self.assertEqual(
                _extract_cowork_folders(
                    [str(repo_a), "/cloud/shared-drive"],
                    {str(repo_a): "local", "/cloud/shared-drive": "remote"},
                    home=home,
                    wsl=False,
                    env=env,
                ),
                ((canon_a,), ()),
            )

            # Matrix of impure sessions -> all must set cold_start_prior_eligible == False and leak 0 priors.
            sandbox_raw = "3333cccc-0000-4000-8000-000000000010"
            sandbox_sdir = cowork_acct / sandbox_raw[:8]
            (sandbox_sdir / "outputs").mkdir(parents=True, exist_ok=True)
            cases: list[tuple[str, str, str, object, object, str]] = [
                (
                    "local_plus_remote",
                    "3333cccc-0000-4000-8000-000000000001",
                    "c3000001-3333-4333-8333-333333333333",
                    [str(repo_a), "/cloud/shared-drive"],
                    {str(repo_a): "local", "/cloud/shared-drive": "remote"},
                    canon_a,  # retains cwd for compatibility, but eligible=False
                ),
                (
                    "local_plus_unmounted",
                    "3333cccc-0000-4000-8000-000000000002",
                    "c3000002-3333-4333-8333-333333333333",
                    [str(repo_a), "/Volumes/UnmountedDrive/proj"],
                    None,
                    "",
                ),
                (
                    "local_plus_broad_home",
                    "3333cccc-0000-4000-8000-000000000003",
                    "c3000003-3333-4333-8333-333333333333",
                    [str(repo_a), str(home)],
                    None,
                    "",
                ),
                *(
                    [
                        (
                            "local_plus_broken_symlink",
                            "3333cccc-0000-4000-8000-000000000004",
                            "c3000004-3333-4333-8333-333333333333",
                            [str(repo_a), str(broken_link)],
                            None,
                            "",
                        ),
                    ]
                    if os.name != "nt"
                    else []
                ),
                (
                    "two_local_dirs",
                    "3333cccc-0000-4000-8000-000000000005",
                    "c3000005-3333-4333-8333-333333333333",
                    [str(repo_a), str(repo_b)],
                    ["local", "local"],
                    "",
                ),
                (
                    "zero_dirs",
                    "3333cccc-0000-4000-8000-000000000006",
                    "c3000006-3333-4333-8333-333333333333",
                    [],
                    None,
                    "",
                ),
                (
                    "malformed_non_str_elem",
                    "3333cccc-0000-4000-8000-000000000007",
                    "c3000007-3333-4333-8333-333333333333",
                    [str(repo_a), 123],
                    None,
                    "",
                ),
                (
                    "malformed_blank_elem",
                    "3333cccc-0000-4000-8000-000000000008",
                    "c3000008-3333-4333-8333-333333333333",
                    [str(repo_a), "   "],
                    None,
                    "",
                ),
                (
                    "dict_norm_key_conflict",
                    "3333cccc-0000-4000-8000-000000000009",
                    "c3000009-3333-4333-8333-333333333333",
                    [str(repo_a)],
                    {repo_a.as_uri(): "local", str(repo_a) + "/": "remote"},
                    "",
                ),
                (
                    "sandbox_outputs_subpath",
                    sandbox_raw,
                    "c3000010-3333-4333-8333-333333333333",
                    [str(sandbox_sdir / "outputs")],
                    ["local"],
                    "",
                ),
            ]
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                for label, raw_sid, cli_sid, folders, kinds, expected_cwd in cases:
                    self._mk_cowork(
                        cowork_acct,
                        raw_sid,
                        cli_sid,
                        f"Impure {label}",
                        folders=folders,
                        folder_kinds=kinds,
                    )
                    m = resolve_claude_desktop_session_by_title(
                        f"Impure {label} - Claude",
                        page_url=f"app://localhost/cowork/local_{raw_sid}",
                        home=home,
                        wsl=False,
                        env=env,
                    )
                    assert m is not None, label
                    self.assertEqual(m.cwd, expected_cwd, label)
                    self.assertFalse(m.cold_start_prior_eligible, label)

                    snap = tracker.sync_ide_session(m, include_git_info=False)
                    self.assertFalse(snap.prior_hotwords_used, label)
                    self.assertNotIn("ImpureVetoSecretController", snap.hotwords, label)
                    prior_chunk, _, _ = tracker.get_refiner_context_with_prior(
                        snap.session_key, workspace_cwd=snap.match.cwd
                    )
                    self.assertEqual(prior_chunk, "", label)

                # Legitimate user project literally named "outputs" outside base_dir MUST NOT be misclassified as sandbox!
                raw_user_out = "3333cccc-0000-4000-8000-000000000011"
                cli_user_out = "c3000011-3333-4333-8333-333333333333"
                self._mk_cowork(
                    cowork_acct,
                    raw_user_out,
                    cli_user_out,
                    "User Outputs Project",
                    folders=[str(user_outputs)],
                    folder_kinds=["local"],
                )
                m_user_out = resolve_claude_desktop_session_by_title(
                    "User Outputs Project - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_user_out}",
                    home=home,
                    wsl=False,
                    env=env,
                )
                assert m_user_out is not None
                self.assertEqual(m_user_out.cwd, _expected_norm_path(user_outputs))
                self.assertTrue(m_user_out.cold_start_prior_eligible)
            finally:
                tracker.close()

            # Claude vs Claude-3p same-SID duplicate: pure local on one side vs local+remote on the other -> fail closed!
            dup_raw = "3333cccc-0000-4000-8000-000000000099"
            dup_cli = "c3000099-3333-4333-8333-333333333333"
            self._mk_cowork(
                cowork_acct,
                dup_raw,
                dup_cli,
                "Dup Conflict Cowork",
                folders=[str(repo_a)],
                folder_kinds=["local"],
            )
            self._mk_cowork(
                cowork_3p_acct,
                dup_raw,
                dup_cli,
                "Dup Conflict Cowork",
                folders=[str(repo_a), "/cloud/shared-drive"],
                folder_kinds=["local", "remote"],
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Dup Conflict Cowork - Claude",
                    page_url=f"app://localhost/cowork/local_{dup_raw}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

    def test_dynamic_evolution_concurrent_downgrade_race_and_no_pending_handoff(self) -> None:
        import threading
        from agent_voice_input.session_ctx import RouteEvidence, _PendingPriorEntry
        from agent_voice_input.workspace_claude import resolve_claude_desktop_session_by_title

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo_a = home / "repos" / "dyn-a"
            repo_b = home / "repos" / "dyn-b"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            cowork_acct = (
                self._claude_app_root(home, "Claude") / "local-agent-mode-sessions" / "org1" / "acct1"
            )
            cowork_acct.mkdir(parents=True)
            env = {"HOME": str(home), "USERPROFILE": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            now = time.time()
            canon_a = _expected_norm_path(repo_a)
            cfg = Config(refiner=RefinerConfig(cold_start_fallback="auto", include_git_status=False))

            _write_claude_jsonl(
                home,
                str(repo_a),
                "cli-dyn-prior",
                _make_rich_turns("DynamicCoworkSecret", pairs=2, pad_chars=1000),
                mtime=now - 30,
            )

            # A) 0 dirs -> pure single dir (attaches prior) -> expand to 2 local dirs (retires) -> shrink back (never revives).
            raw_a = "4444dddd-0000-4000-8000-000000000001"
            cli_a = "d4000001-4444-4444-8444-444444444444"
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                self._mk_cowork(cowork_acct, raw_a, cli_a, "Dyn A", folders=[], meta_mtime=now + 1)
                m0 = resolve_claude_desktop_session_by_title(
                    "Dyn A - Claude", page_url=f"app://localhost/cowork/local_{raw_a}", home=home, wsl=False, env=env
                )
                assert m0 is not None
                self.assertEqual((m0.cwd, m0.cold_start_prior_eligible), ("", False))
                snap0 = tracker.sync_ide_session(m0, include_git_info=False)
                self.assertFalse(snap0.prior_hotwords_used)
                st0 = tracker.get_state(snap0.session_key)
                assert st0 is not None
                self.assertFalse(st0.cold_start_prior_retired)

                self._mk_cowork(cowork_acct, raw_a, cli_a, "Dyn A", folders=[str(repo_a)], meta_mtime=now + 2)
                m1 = resolve_claude_desktop_session_by_title(
                    "Dyn A - Claude", page_url=f"app://localhost/cowork/local_{raw_a}", home=home, wsl=False, env=env
                )
                assert m1 is not None
                self.assertEqual((m1.cwd, m1.cold_start_prior_eligible), (canon_a, True))
                snap1 = tracker.sync_ide_session(m1, include_git_info=False)
                self.assertTrue(snap1.prior_hotwords_used)
                self.assertIn("DynamicCoworkSecretController", snap1.hotwords)
                blocks1, _ = build_refiner_context_chunks(cfg, session_key=snap1.session_key, tracker=tracker)
                self.assertTrue(blocks1 and blocks1[0].startswith("<prior_session_reference"))

                self._mk_cowork(cowork_acct, raw_a, cli_a, "Dyn A", folders=[str(repo_a), str(repo_b)], meta_mtime=now + 3)
                m2 = resolve_claude_desktop_session_by_title(
                    "Dyn A - Claude", page_url=f"app://localhost/cowork/local_{raw_a}", home=home, wsl=False, env=env
                )
                assert m2 is not None
                self.assertEqual((m2.cwd, m2.cold_start_prior_eligible), ("", False))
                snap2 = tracker.sync_ide_session(m2, include_git_info=False)
                self.assertFalse(snap2.prior_hotwords_used)
                st2 = tracker.get_state(snap2.session_key)
                assert st2 is not None
                self.assertTrue(st2.cold_start_prior_retired)
                self.assertEqual(st2.cold_start_prior_chunk, "")

                self._mk_cowork(cowork_acct, raw_a, cli_a, "Dyn A", folders=[str(repo_a)], meta_mtime=now + 4)
                m3 = resolve_claude_desktop_session_by_title(
                    "Dyn A - Claude", page_url=f"app://localhost/cowork/local_{raw_a}", home=home, wsl=False, env=env
                )
                assert m3 is not None
                self.assertTrue(m3.cold_start_prior_eligible)
                snap3 = tracker.sync_ide_session(m3, include_git_info=False)
                self.assertFalse(snap3.prior_hotwords_used)
                blocks3, _ = build_refiner_context_chunks(cfg, session_key=snap3.session_key, tracker=tracker)
                self.assertFalse(any(b.startswith("<prior_session_reference") for b in blocks3))

                # B) Same-cwd downgrade (pure local -> local + remote -> shrink back): retires immediately & never revives.
                raw_b = "4444dddd-0000-4000-8000-000000000002"
                cli_b = "d4000002-4444-4444-8444-444444444444"
                self._mk_cowork(cowork_acct, raw_b, cli_b, "Dyn B", folders=[str(repo_a)], meta_mtime=now + 5)
                mb1 = resolve_claude_desktop_session_by_title(
                    "Dyn B - Claude", page_url=f"app://localhost/cowork/local_{raw_b}", home=home, wsl=False, env=env
                )
                assert mb1 is not None
                snap_b1 = tracker.sync_ide_session(mb1, include_git_info=False)
                self.assertTrue(snap_b1.prior_hotwords_used)

                self._mk_cowork(
                    cowork_acct,
                    raw_b,
                    cli_b,
                    "Dyn B",
                    folders=[str(repo_a), "/cloud/shared-drive"],
                    folder_kinds=["local", "remote"],
                    meta_mtime=now + 6,
                )
                mb2 = resolve_claude_desktop_session_by_title(
                    "Dyn B - Claude", page_url=f"app://localhost/cowork/local_{raw_b}", home=home, wsl=False, env=env
                )
                assert mb2 is not None
                self.assertEqual((mb2.cwd, mb2.cold_start_prior_eligible), (canon_a, False))
                snap_b2 = tracker.sync_ide_session(mb2, include_git_info=False)
                self.assertFalse(snap_b2.prior_hotwords_used)
                stb2 = tracker.get_state(snap_b2.session_key)
                assert stb2 is not None
                self.assertTrue(stb2.cold_start_prior_retired)
                self.assertEqual(stb2.cold_start_prior_chunk, "")

                self._mk_cowork(cowork_acct, raw_b, cli_b, "Dyn B", folders=[str(repo_a)], meta_mtime=now + 7)
                mb3 = resolve_claude_desktop_session_by_title(
                    "Dyn B - Claude", page_url=f"app://localhost/cowork/local_{raw_b}", home=home, wsl=False, env=env
                )
                assert mb3 is not None
                snap_b3 = tracker.sync_ide_session(mb3, include_git_info=False)
                self.assertFalse(snap_b3.prior_hotwords_used)
                blocks_b3, _ = build_refiner_context_chunks(cfg, session_key=snap_b3.session_key, tracker=tracker)
                self.assertFalse(any(b.startswith("<prior_session_reference") for b in blocks_b3))

                # C) Concurrent same-cwd eligibility downgrade race (deterministic threading.Event, zero time.sleep).
                raw_race = "4444dddd-0000-4000-8000-000000000003"
                cli_race = "d4000003-4444-4444-8444-444444444444"
                self._mk_cowork(cowork_acct, raw_race, cli_race, "Race Cowork", folders=[str(repo_a)], meta_mtime=now + 8)
                m_race_ok = resolve_claude_desktop_session_by_title(
                    "Race Cowork - Claude", page_url=f"app://localhost/cowork/local_{raw_race}", home=home, wsl=False, env=env
                )
                assert m_race_ok is not None
                self.assertEqual((m_race_ok.cwd, m_race_ok.cold_start_prior_eligible), (canon_a, True))
                m_race_down = SessionMatch(
                    cli=m_race_ok.cli,
                    session_id=m_race_ok.session_id,
                    jsonl_path=m_race_ok.jsonl_path,
                    cwd=m_race_ok.cwd,
                    matched_by=m_race_ok.matched_by,
                    jsonl_mtime=m_race_ok.jsonl_mtime,
                    cold_start_prior_eligible=False,
                )

                entered_discovery = threading.Event()
                allow_finish = threading.Event()
                orig_get_priors = tracker._get_prior_candidates_cached

                def _gated_get_priors(*args, **kwargs):
                    entered_discovery.set()
                    self.assertTrue(allow_finish.wait(timeout=5.0))
                    return orig_get_priors(*args, **kwargs)

                t1_result: list[object] = []
                t1_err: list[BaseException] = []

                def _run_sync1() -> None:
                    try:
                        t1_result.append(tracker.sync_ide_session(m_race_ok, include_git_info=False))
                    except BaseException as exc:
                        t1_err.append(exc)

                with patch.object(tracker, "_get_prior_candidates_cached", side_effect=_gated_get_priors):
                    t1 = threading.Thread(target=_run_sync1)
                    t1.start()
                    try:
                        self.assertTrue(entered_discovery.wait(timeout=5.0))
                        # Concurrent sync2 downgrades eligible=False on the EXACT same cwd before sync1 re-locks!
                        snap_down = tracker.sync_ide_session(m_race_down, include_git_info=False)
                        self.assertFalse(snap_down.prior_hotwords_used)
                    finally:
                        allow_finish.set()
                        t1.join(timeout=5.0)
                self.assertFalse(t1.is_alive())
                self.assertEqual(t1_err, [])
                self.assertEqual(len(t1_result), 1)
                snap_race1 = t1_result[0]
                self.assertFalse(snap_race1.prior_hotwords_used)
                self.assertNotIn("DynamicCoworkSecretController", snap_race1.hotwords)
                st_race = tracker.get_state(snap_race1.session_key)
                assert st_race is not None
                self.assertFalse(st_race.cold_start_prior_eligible)
                self.assertEqual(st_race.cold_start_prior_chunk, "")
                self.assertEqual(st_race.cold_start_prior_hotwords, ())
                prior_race, _, _ = tracker.get_refiner_context_with_prior(
                    snap_race1.session_key, workspace_cwd=snap_race1.match.cwd
                )
                self.assertEqual(prior_race, "")

                # D) Cowork MUST NEVER claim a terminal's _pending_priors even on matching canon_cwd/focus/pid.
                raw_pend = "4444dddd-0000-4000-8000-000000000004"
                cli_pend = "d4000004-4444-4444-8444-444444444444"
                self._mk_cowork(cowork_acct, raw_pend, cli_pend, "Pending Guard Cowork", folders=[str(repo_a)], meta_mtime=now + 9)
                m_pend = resolve_claude_desktop_session_by_title(
                    "Pending Guard Cowork - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_pend}",
                    home=home,
                    wsl=False,
                    env=env,
                )
                assert m_pend is not None
                pending_key = ("term-focus-cw", 5151, canon_a)
                tracker._pending_priors[pending_key] = _PendingPriorEntry(
                    ts=time.monotonic(),
                    cli="claude",
                    source_sid="term-cw-prior-sid",
                    prior_chunk="<prior_session_reference>\nTerminalCoworkPendingToken\n</prior_session_reference>",
                    prior_hotwords=("TerminalCoworkPendingToken",),
                    body_cap=rp_mod.prior_chunk_body_budget(tracker.context_max_chars),
                    focus_id="term-focus-cw",
                    pid=5151,
                    hotwords_complete=True,
                )
                tracker._tls.last_route_evidence = RouteEvidence(focus_id="term-focus-cw", matched_pid=5151)
                snap_pend = tracker.sync_ide_session(m_pend, include_git_info=False)
                self.assertIn(pending_key, tracker._pending_priors)
                self.assertNotIn("TerminalCoworkPendingToken", snap_pend.hotwords)
                st_pend = tracker.get_state(snap_pend.session_key)
                assert st_pend is not None
                self.assertNotIn("TerminalCoworkPendingToken", st_pend.cold_start_prior_chunk)
                # Still borrows normal on-disk exact-cwd CLI prior independently.
                self.assertTrue(snap_pend.prior_hotwords_used)
                self.assertIn("DynamicCoworkSecretController", snap_pend.hotwords)
            finally:
                tracker.close()

    def test_round1_path_display_conflict_cross_root_sandbox_uri_host_and_audit_sid(self) -> None:
        from agent_voice_input.workspace_claude import (
            _extract_cowork_folders_detailed,
            resolve_claude_desktop_session_by_title,
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo = home / "repos" / "r1-alpha"
            dup_a = home / "repos" / "a" / "shared"
            dup_b = home / "repos" / "b" / "shared"
            user_outputs = home / "repos" / "outputs"
            for d in (repo, dup_a, dup_b, user_outputs):
                d.mkdir(parents=True)
            cowork_acct = (
                self._claude_app_root(home, "Claude") / "local-agent-mode-sessions" / "org1" / "acct1"
            )
            cowork_3p_acct = (
                self._claude_app_root(home, "Claude-3p") / "local-agent-mode-sessions" / "org2" / "acct2"
            )
            cowork_acct.mkdir(parents=True)
            cowork_3p_acct.mkdir(parents=True)
            env = {"HOME": str(home), "USERPROFILE": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            canon_repo = _expected_norm_path(repo)

            # P1 #1: list[Mapping] path vs display cross-conflict (exact path & unique basename)
            v1, u1, nl1, mal1 = _extract_cowork_folders_detailed(
                [str(repo)],
                [{"path": str(repo), "kind": "local"}, {"display": str(repo), "kind": "remote"}],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual((v1, nl1, mal1), ((), (), True))
            self.assertEqual(len(u1), 1)

            v2, u2, nl2, mal2 = _extract_cowork_folders_detailed(
                [str(repo)],
                [{"path": str(repo), "kind": "local"}, {"display": repo.name, "kind": "remote"}],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual((v2, nl2, mal2), ((), (), True))
            self.assertEqual(len(u2), 1)

            # Consistent path + display still passes; duplicate basename with one unmatched still resolves cleanly
            v_ok, u_ok, nl_ok, mal_ok = _extract_cowork_folders_detailed(
                [str(repo)],
                [{"path": str(repo), "kind": "local"}, {"display": repo.name, "kind": "local"}],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual((v_ok, u_ok, nl_ok, mal_ok), ((canon_repo,), (), (), False))

            v_dup, u_dup, nl_dup, mal_dup = _extract_cowork_folders_detailed(
                [str(dup_a), str(dup_b)],
                [{"path": str(dup_a), "kind": "local"}, {"display": "shared", "kind": "remote"}],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual((v_dup, u_dup, mal_dup), ((_expected_norm_path(dup_a),), (), False))
            self.assertEqual(len(nl_dup), 1)

            # Round 2 P1: duplicate path or path + file:// URI alias must not hide display basename conflict
            repo_uri = repo.as_uri()
            for alias_label, alias_folders in (
                ("dup_path", [str(repo), str(repo)]),
                ("path_and_file_uri", [str(repo), repo_uri]),
            ):
                va, ua, nla, mala = _extract_cowork_folders_detailed(
                    alias_folders,
                    [{"display": str(repo), "kind": "local"}, {"display": repo.name, "kind": "remote"}],
                    home=home,
                    wsl=False,
                    env=env,
                )
                self.assertEqual((va, nla, mala), ((), (), True), alias_label)
                self.assertEqual(len(ua), 1, alias_label)

            # Consistent basename display with path + file:// URI alias still resolves cleanly
            va_ok, ua_ok, nla_ok, mala_ok = _extract_cowork_folders_detailed(
                [str(repo), repo_uri],
                [{"display": repo.name, "kind": "local"}],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual((va_ok, ua_ok, nla_ok, mala_ok), ((canon_repo,), (), (), False))

            # Truly distinct directories sharing a basename keep ambiguity / conflict fail-safe
            v_amb, u_amb, nl_amb, mal_amb = _extract_cowork_folders_detailed(
                [str(dup_a), str(dup_b)],
                [{"display": "shared", "kind": "local"}],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual((v_amb, nl_amb, mal_amb), ((), (), True))
            self.assertEqual(len(u_amb), 2)

            v_amb2, u_amb2, nl_amb2, mal_amb2 = _extract_cowork_folders_detailed(
                [str(dup_a), str(dup_b)],
                [
                    {"display": str(dup_a), "kind": "local"},
                    {"display": str(dup_b), "kind": "local"},
                    {"display": "shared", "kind": "remote"},
                ],
                home=home,
                wsl=False,
                env=env,
            )
            self.assertEqual((v_amb2, nl_amb2, mal_amb2), ((), (), True))
            self.assertEqual(len(u_amb2), 2)

            # End-to-end: path + file:// URI alias with conflicting display basename denies prior borrow
            raw_p1_alias = "5555ee01-0000-4000-8000-000000000001"
            cli_p1_alias = "e5000011-5555-4555-8555-555555555555"
            self._mk_cowork(
                cowork_acct,
                raw_p1_alias,
                cli_p1_alias,
                "Path Alias Display Conflict",
                folders=[str(repo), repo_uri],
                folder_kinds=[{"display": str(repo), "kind": "local"}, {"display": repo.name, "kind": "remote"}],
            )
            m_p1_alias = resolve_claude_desktop_session_by_title(
                "Path Alias Display Conflict - Claude",
                page_url=f"app://localhost/cowork/local_{raw_p1_alias}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_p1_alias is not None
            self.assertEqual((m_p1_alias.cwd, m_p1_alias.cold_start_prior_eligible), ("", False))

            # End-to-end single-account and dual-account disambiguation on path/display conflict
            raw_p1 = "5555eeee-0000-4000-8000-000000000001"
            cli_p1 = "e5000001-5555-4555-8555-555555555555"
            self._mk_cowork(
                cowork_acct,
                raw_p1,
                cli_p1,
                "Path Display Conflict",
                folders=[str(repo)],
                folder_kinds=[{"path": str(repo), "kind": "local"}, {"display": str(repo), "kind": "remote"}],
            )
            m_p1 = resolve_claude_desktop_session_by_title(
                "Path Display Conflict - Claude",
                page_url=f"app://localhost/cowork/local_{raw_p1}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_p1 is not None
            self.assertEqual((m_p1.cwd, m_p1.cold_start_prior_eligible), ("", False))

            raw_p1_dual = "5555eeee-0000-4000-8000-000000000002"
            cli_p1_dual = "e5000002-5555-4555-8555-555555555555"
            self._mk_cowork(
                cowork_acct,
                raw_p1_dual,
                cli_p1_dual,
                "Path Display Dual",
                folders=[str(repo)],
                folder_kinds=[{"path": str(repo), "kind": "local"}],
            )
            self._mk_cowork(
                cowork_3p_acct,
                raw_p1_dual,
                cli_p1_dual,
                "Path Display Dual",
                folders=[str(repo)],
                folder_kinds=[{"path": str(repo), "kind": "local"}, {"display": str(repo), "kind": "remote"}],
                last_activity=1795446999000,
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Path Display Dual - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_p1_dual}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

            # P2 #3: Cross-account Cowork sandbox root check (Claude-3p wins but folder is inside Claude root sandbox)
            raw_sb = "5555eeee-0000-4000-8000-000000000003"
            cli_sb = "e5000003-5555-4555-8555-555555555555"
            claude_sandbox_outputs = cowork_acct / raw_sb[:8] / "outputs"
            claude_sandbox_outputs.mkdir(parents=True, exist_ok=True)
            self._mk_cowork(
                cowork_acct,
                raw_sb,
                cli_sb,
                "Cross Root Sandbox",
                folders=[str(claude_sandbox_outputs)],
                folder_kinds=["local"],
                last_activity=1795446000000,
            )
            self._mk_cowork(
                cowork_3p_acct,
                raw_sb,
                cli_sb,
                "Cross Root Sandbox",
                folders=[str(claude_sandbox_outputs)],
                folder_kinds=["local"],
                last_activity=1795446999000,  # Claude-3p wins max()
            )
            m_sb = resolve_claude_desktop_session_by_title(
                "Cross Root Sandbox - Claude",
                page_url=f"app://localhost/cowork/local_{raw_sb}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_sb is not None
            self.assertEqual((m_sb.cwd, m_sb.cold_start_prior_eligible), ("", False))

            # Legitimate user project literally named "outputs" outside both roots stays eligible
            raw_uout = "5555eeee-0000-4000-8000-000000000004"
            cli_uout = "e5000004-5555-4555-8555-555555555555"
            self._mk_cowork(
                cowork_3p_acct,
                raw_uout,
                cli_uout,
                "User Outputs 3P",
                folders=[str(user_outputs)],
                folder_kinds=["local"],
            )
            m_uout = resolve_claude_desktop_session_by_title(
                "User Outputs 3P - Claude",
                page_url=f"app://localhost/cowork/local_{raw_uout}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_uout is not None
            self.assertEqual(
                (m_uout.cwd, m_uout.cold_start_prior_eligible),
                (_expected_norm_path(user_outputs), True),
            )

            # P2 #4: Non-local / unresolved URI host info preserved across dual-account disambiguation
            _, u_ha, _, _ = _extract_cowork_folders_detailed(
                ["file://hostA/shared"], None, home=home, wsl=False, env=env
            )
            _, u_hb, _, _ = _extract_cowork_folders_detailed(
                ["file://hostB/shared"], None, home=home, wsl=False, env=env
            )
            self.assertNotEqual(u_ha, u_hb)
            self.assertIn("hosta", u_ha[0])
            self.assertIn("hostb", u_hb[0])

            for label, raw_uri, f_a, f_b, kinds in (
                (
                    "file_unresolved",
                    "5555eeee-0000-4000-8000-000000000005",
                    ["file://hostA/shared"],
                    ["file://hostB/shared"],
                    None,
                ),
                (
                    "file_non_local",
                    "5555eeee-0000-4000-8000-000000000006",
                    ["file://hostA/shared"],
                    ["file://hostB/shared"],
                    ["remote"],
                ),
                (
                    "ssh_non_local",
                    "5555eeee-0000-4000-8000-000000000007",
                    ["ssh://hostA/shared"],
                    ["ssh://hostB/shared"],
                    ["remote"],
                ),
            ):
                cli_uri = f"e500000{raw_uri[-1]}-5555-4555-8555-555555555555"
                self._mk_cowork(
                    cowork_acct,
                    raw_uri,
                    cli_uri,
                    f"URI Host {label}",
                    folders=f_a,
                    folder_kinds=kinds,
                    last_activity=1795446000000,
                )
                self._mk_cowork(
                    cowork_3p_acct,
                    raw_uri,
                    cli_uri,
                    f"URI Host {label}",
                    folders=f_b,
                    folder_kinds=kinds,
                    last_activity=1795446999000,
                )
                self.assertIsNone(
                    resolve_claude_desktop_session_by_title(
                        f"URI Host {label} - Claude",
                        page_url=f"app://localhost/cowork/local_{raw_uri}",
                        home=home,
                        wsl=False,
                        env=env,
                    ),
                    label,
                )

            # P2 #5: Multi-account missing cliSessionId relying on audit.jsonl verifies actual SID consistency
            # Each case uses a distinct 8-char SID prefix so sandbox directories never collide.
            raw_aud_diff = "5555ee11-0000-4000-8000-000000000008"
            self._mk_cowork(
                cowork_acct,
                raw_aud_diff,
                "",
                "Audit SID Diff",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446000000,
                audit_sid="f1000001-6666-4666-8666-666666666666",
            )
            self._mk_cowork(
                cowork_3p_acct,
                raw_aud_diff,
                "",
                "Audit SID Diff",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446999000,
                audit_sid="f2000002-6666-4666-8666-666666666666",
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Audit SID Diff - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_aud_diff}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

            # Missing audit.jsonl on one candidate -> cannot confirm consistency -> fail closed
            raw_aud_miss = "5555ee22-0000-4000-8000-000000000009"
            sdir_aud_miss = self._mk_cowork(
                cowork_acct,
                raw_aud_miss,
                "",
                "Audit SID Missing",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446000000,
                audit_sid=None,
            )
            self._mk_cowork(
                cowork_3p_acct,
                raw_aud_miss,
                "",
                "Audit SID Missing",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446999000,
                audit_sid="f3000003-6666-4666-8666-666666666666",
            )
            self.assertFalse((sdir_aud_miss / "audit.jsonl").exists())
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Audit SID Missing - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_aud_miss}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

            # Positive control: both accounts missing cliSessionId but audit.jsonl actual SIDs match -> binds cleanly
            raw_aud_same = "5555ee33-0000-4000-8000-00000000000a"
            same_actual_sid = "f4000004-6666-4666-8666-666666666666"
            self._mk_cowork(
                cowork_acct,
                raw_aud_same,
                "",
                "Audit SID Same",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446000000,
                audit_sid=same_actual_sid,
            )
            self._mk_cowork(
                cowork_3p_acct,
                raw_aud_same,
                "",
                "Audit SID Same",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446999000,
                audit_sid=same_actual_sid,
            )
            m_aud_same = resolve_claude_desktop_session_by_title(
                "Audit SID Same - Claude",
                page_url=f"app://localhost/cowork/local_{raw_aud_same}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_aud_same is not None
            self.assertEqual(m_aud_same.session_id, same_actual_sid)
            self.assertEqual(m_aud_same.cwd, canon_repo)
            self.assertTrue(m_aud_same.cold_start_prior_eligible)

            # Round 2 P2: partial missing cliSessionId (Claude has cliSessionId=X, Claude-3p lacks it)
            raw_aud_part_same = "5555ee44-0000-4000-8000-00000000000b"
            part_sid_x = "f5000005-6666-4666-8666-666666666666"
            self._mk_cowork(
                cowork_acct,
                raw_aud_part_same,
                part_sid_x,
                "Audit Partial Same",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446000000,
            )
            self._mk_cowork(
                cowork_3p_acct,
                raw_aud_part_same,
                "",
                "Audit Partial Same",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446999000,
                audit_sid=part_sid_x,
            )
            m_aud_part_same = resolve_claude_desktop_session_by_title(
                "Audit Partial Same - Claude",
                page_url=f"app://localhost/cowork/local_{raw_aud_part_same}",
                home=home,
                wsl=False,
                env=env,
            )
            assert m_aud_part_same is not None
            self.assertEqual(m_aud_part_same.session_id, part_sid_x)
            self.assertEqual(m_aud_part_same.cwd, canon_repo)
            self.assertTrue(m_aud_part_same.cold_start_prior_eligible)

            raw_aud_part_diff = "5555ee55-0000-4000-8000-00000000000c"
            part_sid_y = "f6000006-6666-4666-8666-666666666666"
            self._mk_cowork(
                cowork_acct,
                raw_aud_part_diff,
                part_sid_x,
                "Audit Partial Diff",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446000000,
            )
            self._mk_cowork(
                cowork_3p_acct,
                raw_aud_part_diff,
                "",
                "Audit Partial Diff",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446999000,
                audit_sid=part_sid_y,
            )
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Audit Partial Diff - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_aud_part_diff}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

            raw_aud_part_miss = "5555ee66-0000-4000-8000-00000000000d"
            self._mk_cowork(
                cowork_acct,
                raw_aud_part_miss,
                part_sid_x,
                "Audit Partial Missing",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446000000,
            )
            sdir_part_miss = self._mk_cowork(
                cowork_3p_acct,
                raw_aud_part_miss,
                "",
                "Audit Partial Missing",
                folders=[str(repo)],
                folder_kinds=["local"],
                last_activity=1795446999000,
                audit_sid=None,
            )
            self.assertFalse((sdir_part_miss / "audit.jsonl").exists())
            self.assertIsNone(
                resolve_claude_desktop_session_by_title(
                    "Audit Partial Missing - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_aud_part_miss}",
                    home=home,
                    wsl=False,
                    env=env,
                )
            )

    def test_round1_stage2_delayed_read_respects_snapshot_prior_eligibility(self) -> None:
        from agent_voice_input.llm_common import AsrContext
        from agent_voice_input.daemon_pipeline import _Stage1State, _build_refine_kwargs
        from agent_voice_input.platform_common import ForegroundWindow
        from agent_voice_input.refiner_core import (
            attach_single_hop_context,
            build_refiner_request_blocks,
        )
        from agent_voice_input.workspace_claude import resolve_claude_desktop_session_by_title

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            repo = home / "repos" / "stage2-interleave"
            repo.mkdir(parents=True)
            cowork_acct = (
                self._claude_app_root(home, "Claude") / "local-agent-mode-sessions" / "org1" / "acct1"
            )
            cowork_acct.mkdir(parents=True)
            env = {"HOME": str(home), "USERPROFILE": str(home), "WSL_DISTRO_NAME": "", "WSL_INTEROP": ""}
            now = time.time()
            canon_repo = _expected_norm_path(repo)
            cfg = Config(refiner=RefinerConfig(cold_start_fallback="auto", include_git_status=False))

            _write_claude_jsonl(
                home,
                str(repo),
                "cli-stage2-interleave-prior",
                _make_rich_turns("InterleaveStage2Secret", pairs=2, pad_chars=1000),
                mtime=now - 30,
            )

            raw_sid = "6666ffff-0000-4000-8000-000000000001"
            cli_sid = "f6000001-6666-4666-8666-666666666666"
            tracker = SessionTracker(home_dir=home, proc_root=None, env=env, cold_start_fallback="auto")
            try:
                # Utterance 1: local + remote -> snapshot is NOT prior-eligible (same cwd retained).
                self._mk_cowork(
                    cowork_acct,
                    raw_sid,
                    cli_sid,
                    "Interleave Cowork",
                    folders=[str(repo), "/cloud/shared-drive"],
                    folder_kinds=["local", "remote"],
                    meta_mtime=now + 1,
                )
                m1 = resolve_claude_desktop_session_by_title(
                    "Interleave Cowork - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_sid}",
                    home=home,
                    wsl=False,
                    env=env,
                )
                assert m1 is not None
                self.assertEqual((m1.cwd, m1.cold_start_prior_eligible), (canon_repo, False))
                snap1 = tracker.sync_ide_session(m1, include_git_info=False)
                self.assertFalse(snap1.cold_start_prior_eligible)
                self.assertFalse(snap1.prior_hotwords_used)

                # Utterance 2: same SID & same cwd upgrades to pure local -> attaches prior on shared state.
                self._mk_cowork(
                    cowork_acct,
                    raw_sid,
                    cli_sid,
                    "Interleave Cowork",
                    folders=[str(repo)],
                    folder_kinds=["local"],
                    meta_mtime=now + 2,
                )
                m2 = resolve_claude_desktop_session_by_title(
                    "Interleave Cowork - Claude",
                    page_url=f"app://localhost/cowork/local_{raw_sid}",
                    home=home,
                    wsl=False,
                    env=env,
                )
                assert m2 is not None
                self.assertEqual((m2.cwd, m2.cold_start_prior_eligible), (canon_repo, True))
                snap2 = tracker.sync_ide_session(m2, include_git_info=False)
                self.assertTrue(snap2.cold_start_prior_eligible)
                self.assertTrue(snap2.prior_hotwords_used)
                st_shared = tracker.get_state(snap2.session_key)
                assert st_shared is not None
                self.assertTrue(st_shared.cold_start_prior_eligible)
                self.assertIn("InterleaveStage2SecretController", st_shared.cold_start_prior_chunk)

                win = ForegroundWindow(title="Interleave Cowork - Claude", process="Claude", bundle_id="com.anthropic.claudefordesktop")
                t0 = time.monotonic()
                st1 = _Stage1State(t_total0=t0, win=win, snap=snap1, eff_mode="agent", workspace_cwd=snap1.match.cwd)
                st2 = _Stage1State(t_total0=t0, win=win, snap=snap2, eff_mode="agent", workspace_cwd=snap2.match.cwd)

                # Delayed Stage 2 build for Utterance 1 MUST NOT inject <prior_session_reference> (both normal & isolated).
                for iso in (False, True):
                    kw1 = _build_refine_kwargs(st1, tracker=tracker, isolate_refiner_session=iso)
                    blocks1, _ = build_refiner_request_blocks(
                        cfg,
                        "draft one",
                        session_key=kw1["session_key"],
                        tracker=kw1["tracker"],
                        workspace_cwd=kw1["workspace_cwd"],
                        mode=kw1["mode"],
                    )
                    self.assertFalse(
                        any(b.startswith("<prior_session_reference") for b in blocks1),
                        f"iso={iso}",
                    )
                    self.assertFalse(
                        any("InterleaveStage2SecretController" in b for b in blocks1),
                        f"iso={iso}",
                    )

                # Single-hop context attachment with snap1 eligibility MUST also omit prior.
                sh_ctx1 = attach_single_hop_context(
                    cfg,
                    AsrContext(),
                    tracker=tracker,
                    session_key=snap1.state_key,
                    mode="agent",
                    workspace_cwd=snap1.match.cwd,
                    allow_prior=snap1.cold_start_prior_eligible,
                )
                self.assertFalse(
                    any(b.startswith("<prior_session_reference") for b in sh_ctx1.context_blocks)
                )

                # Utterance 2 Stage 2 build MUST still receive the attached prior cleanly.
                kw2 = _build_refine_kwargs(st2, tracker=tracker)
                blocks2, _ = build_refiner_request_blocks(
                    cfg,
                    "draft two",
                    session_key=kw2["session_key"],
                    tracker=kw2["tracker"],
                    workspace_cwd=kw2["workspace_cwd"],
                    mode=kw2["mode"],
                )
                self.assertTrue(blocks2 and blocks2[0].startswith("<prior_session_reference"))
                self.assertIn("InterleaveStage2SecretController", blocks2[0])

                # Reverse check: subsequent downgrade on shared state also blocks an earlier eligible snapshot.
                snap3 = tracker.sync_ide_session(m1, include_git_info=False)
                self.assertFalse(snap3.cold_start_prior_eligible)
                kw2_after_down = _build_refine_kwargs(st2, tracker=tracker)
                blocks2_after, _ = build_refiner_request_blocks(
                    cfg,
                    "draft two late",
                    session_key=kw2_after_down["session_key"],
                    tracker=kw2_after_down["tracker"],
                    workspace_cwd=kw2_after_down["workspace_cwd"],
                    mode=kw2_after_down["mode"],
                )
                self.assertFalse(
                    any(b.startswith("<prior_session_reference") for b in blocks2_after)
                )
            finally:
                tracker.close()


class TestA1PriorScanEarlyExitAndRetryBackoff(unittest.TestCase):
    def test_agy_cold_repo_batch_veto_before_transcript_resolve_and_single_open_head(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            real_repo = Path(td) / "work" / "cold-target-repo"
            other_repo = Path(td) / "work" / "other-unrelated-repo"
            real_repo.mkdir(parents=True)
            other_repo.mkdir(parents=True)
            has_symlink = os.name != "nt"
            alias_link = Path(td) / "work" / "alias-cold-link"
            if has_symlink:
                alias_link.symlink_to(real_repo)
            now = time.time()

            broot = home / ".gemini" / "antigravity-cli" / "brain"
            broot.mkdir(parents=True)

            # 20 other-repo dirs recorded in DB (must be vetoed BEFORE _resolve_agy_prior_transcript!)
            other_cids = [f"11000000-0000-4000-8000-{i:012d}" for i in range(20)]
            other_uri = json.dumps([other_repo.resolve().as_uri()])
            db_rows: list[tuple[str, str, str, int, str, str]] = []
            for cid in other_cids:
                _write_agy_jsonl(
                    home, str(other_repo), cid, _make_rich_turns("OtherRepo", pairs=2, pad_chars=300), mtime=now - 50
                )
                db_rows.append((cid, other_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""))

            # 1 reverse-symlink DB-matched dir (POSIX only; DB stores symlink URI, queried via real_repo; transcript has NO cwd)
            cid_rev = "22000000-0000-4000-8000-000000000001"
            if has_symlink:
                rev_logs = broot / cid_rev / ".system_generated" / "logs"
                rev_logs.mkdir(parents=True)
                rev_tp = rev_logs / "transcript_full.jsonl"
                rev_lines = [
                    json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "RevSymlinkPrompt " + "a" * 600}),
                    json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "RevSymlinkReply " + "b" * 600}),
                ]
                rev_tp.write_text("\n".join(rev_lines) + "\n", encoding="utf-8")
                os.utime(rev_tp, (now - 10, now - 10))
                db_rows.append((cid_rev, json.dumps([f"file://{alias_link}"]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""))

            # 10 unindexed no_cwd dirs with USER_EXPLICIT + MODEL + giant lines 3..8 (must stop at MODEL!)
            no_cwd_cids = [f"33000000-0000-4000-8000-{i:012d}" for i in range(10)]
            giant_payload = "X" * 32768
            for idx, cid in enumerate(no_cwd_cids):
                logs = broot / cid / ".system_generated" / "logs"
                logs.mkdir(parents=True)
                tp = logs / "transcript.jsonl"
                lines = [
                    json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Hello without cwd"}),
                    json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Short reply"}),
                    json.dumps({"source": "MODEL", "type": "GENERIC", "content": giant_payload}),
                    json.dumps({"source": "MODEL", "type": "GENERIC", "content": giant_payload}),
                ]
                tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.utime(tp, (now - 30 - idx, now - 30 - idx))

            # 1 unindexed subagent dir
            cid_sub = "44000000-0000-4000-8000-000000000001"
            _write_agy_jsonl(home, str(real_repo), cid_sub, [("user", "sub")], mtime=now - 5, subagent=True)

            # 1 unindexed valid root where USER_EXPLICIT comes FIRST, SYSTEM Working Directory SECOND, MODEL THIRD
            cid_sys_after_user = "55000000-0000-4000-8000-000000000001"
            sys_logs = broot / cid_sys_after_user / ".system_generated" / "logs"
            sys_logs.mkdir(parents=True)
            sys_tp = sys_logs / "transcript_full.jsonl"
            sys_lines = [
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "UserFirstTurn " + "u" * 600}),
                json.dumps(
                    {
                        "source": "SYSTEM",
                        "type": "SYSTEM_MESSAGE",
                        "content": f"Command Working Directory: {real_repo.resolve()}",
                    }
                ),
                json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "ModelAfterSys " + "m" * 600}),
                json.dumps({"source": "MODEL", "type": "GENERIC", "content": giant_payload}),
            ]
            sys_tp.write_text("\n".join(sys_lines) + "\n", encoding="utf-8")
            os.utime(sys_tp, (now - 4, now - 4))

            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)", db_rows)
            conn.commit()
            conn.close()

            resolved_cids: list[str] = []
            orig_resolve = rp_mod._resolve_agy_prior_transcript

            def _spy_resolve(h: Path, cid: str, *, wsl: bool = False) -> str:
                resolved_cids.append(cid.lower())
                return orig_resolve(h, cid, wsl=wsl)

            budget = rp_mod._PriorScanBudget(max_scan_sec=3.0)
            with patch.object(rp_mod, "_resolve_agy_prior_transcript", side_effect=_spy_resolve):
                cands = rp_mod._discover_agy_prior_meta(
                    str(real_repo), home, wsl=False, goal=5, budget=budget, file_cache=None
                )
            self.assertFalse(budget.incomplete)
            expected_cids = {cid_rev, cid_sys_after_user} if has_symlink else {cid_sys_after_user}
            self.assertEqual({c["session_id"] for c in cands}, expected_cids)
            # None of the 20 DB-vetoed other-repo directories were resolved on disk
            self.assertTrue(set(other_cids).isdisjoint(set(resolved_cids)))
            # Giant lines 3..4 (64 KiB * 10 = 640 KiB) were NOT read because head check stopped at MODEL
            self.assertLess(budget.meta_bytes, 32768)

            # With unified mtime-desc ordering after batch DB veto, goal=1 selects the newest valid
            # candidate (cid_sys_after_user, mtime now-4) over older alias row (cid_rev, now-10)
            # while still never resolving DB-vetoed other-repo directories.
            resolved_cids.clear()
            budget_p1 = rp_mod._PriorScanBudget(max_scan_sec=3.0)
            with patch.object(rp_mod, "_resolve_agy_prior_transcript", side_effect=_spy_resolve):
                cands_p1 = rp_mod._discover_agy_prior_meta(
                    str(real_repo), home, wsl=False, goal=1, budget=budget_p1, file_cache=None
                )
            self.assertFalse(budget_p1.incomplete)
            self.assertEqual([c["session_id"] for c in cands_p1], [cid_sys_after_user])
            self.assertTrue(set(other_cids).isdisjoint(set(resolved_cids)))

            # Direct unit check of _read_agy_prior_head_meta edge branches:
            # blank/invalid JSON, direct cwd field, oversized line head check, OSError
            edge_tp = Path(td) / "edge.jsonl"
            edge_tp.write_text(
                "\nnot-json\n[1,2,3]\n"
                + json.dumps({"source": "USER_EXPLICIT", "content": "hi", "cwd": str(real_repo)})
                + "\n"
                + json.dumps({"source": "MODEL", "content": giant_payload})
                + "\n",
                encoding="utf-8",
            )
            b_edge = [0]
            is_sub_e, cwd_e = rp_mod._read_agy_prior_head_meta(edge_tp, bytes_out=b_edge)
            self.assertFalse(is_sub_e)
            self.assertEqual(cwd_e, _expected_norm_path(real_repo, resolve=False))
            self.assertLess(b_edge[0], 1024)

            orig_rbl = rp_mod._read_bounded_line
            exceeded_seen: list[bool] = []

            def _small_rbl(f: Any, max_bytes: int = 128, **kw: Any) -> tuple[bytes, bool]:
                line, exc = orig_rbl(f, 128, **kw)
                if line or exc:
                    exceeded_seen.append(exc)
                return line, exc

            over_tp = Path(td) / "oversized_sub.jsonl"
            over_line = json.dumps({"source": "USER_EXPLICIT", "content": "[agy-run] " + "z" * 400}) + "\n"
            over_tp.write_text(over_line, encoding="utf-8")
            over_bytes = [0]
            with patch.object(rp_mod, "_read_bounded_line", side_effect=_small_rbl):
                is_sub_o, _ = rp_mod._read_agy_prior_head_meta(over_tp, bytes_out=over_bytes)
            self.assertTrue(is_sub_o)
            self.assertIn(True, exceeded_seen)
            self.assertGreaterEqual(over_bytes[0], len(over_line.encode("utf-8")))

            exceeded_seen.clear()
            over_sys_tp = Path(td) / "oversized_sys.jsonl"
            over_sys_tp.write_text(
                json.dumps(
                    {"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "<subagent_reminder> " + "z" * 400}
                )
                + "\n",
                encoding="utf-8",
            )
            with patch.object(rp_mod, "_read_bounded_line", side_effect=_small_rbl):
                is_sub_os, _ = rp_mod._read_agy_prior_head_meta(over_sys_tp)
            self.assertTrue(is_sub_os)
            self.assertIn(True, exceeded_seen)

            # Oversized MODEL line after USER_EXPLICIT stops reading before a later SYSTEM cwd line
            exceeded_seen.clear()
            over_model_tp = Path(td) / "oversized_model.jsonl"
            over_model_tp.write_text(
                json.dumps({"source": "USER_EXPLICIT", "content": "regular user turn"})
                + "\n"
                + json.dumps({"source": "MODEL", "content": "M" * 400})
                + "\n"
                + json.dumps(
                    {
                        "source": "SYSTEM",
                        "type": "SYSTEM_MESSAGE",
                        "content": f"Command Working Directory: {real_repo.resolve()}",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            with patch.object(rp_mod, "_read_bounded_line", side_effect=_small_rbl):
                is_sub_om, cwd_om = rp_mod._read_agy_prior_head_meta(over_model_tp)
            self.assertFalse(is_sub_om)
            self.assertEqual(cwd_om, "")
            self.assertIn(True, exceeded_seen)

            # Deadline cut during head check marks incomplete and MUST NOT cache deterministic no_cwd
            from agent_voice_input.session_ctx import _PriorFileFingerprintCache

            cut_cache = _PriorFileFingerprintCache(max_entries=64)
            cut_cid = "66000000-0000-4000-8000-000000000001"
            cut_logs = broot / cut_cid / ".system_generated" / "logs"
            cut_logs.mkdir(parents=True)
            cut_tp = cut_logs / "transcript.jsonl"
            cut_tp.write_text(
                json.dumps({"source": "USER_EXPLICIT", "content": "cut mid-head"}) + "\n",
                encoding="utf-8",
            )
            cut_clock = {"t": 0.0}
            orig_head = rp_mod._read_agy_prior_head_meta

            def _expire_in_head(p: Any, *a: Any, **kw: Any) -> tuple[bool, str]:
                cut_clock["t"] = 10.0
                return orig_head(p, *a, **kw)

            with (
                patch.object(rp_mod.time, "monotonic", side_effect=lambda: cut_clock["t"]),
                patch.object(rp_mod, "_read_agy_prior_head_meta", side_effect=_expire_in_head),
            ):
                b_cut = rp_mod._PriorScanBudget(max_scan_sec=1.0)
                _ = rp_mod._scan_agy_brain_disk_for_prior(
                    str(real_repo),
                    home,
                    wsl=False,
                    goal=2,
                    budget=b_cut,
                    file_cache=cut_cache,
                    db_status="absent",
                    seen_cids=set(),
                )
            self.assertTrue(b_cut.incomplete)
            self.assertEqual(len(cut_cache), 0)

            io_errs: list[bool] = []
            is_sub_m, cwd_m = rp_mod._read_agy_prior_head_meta(Path(td) / "missing.jsonl", io_err_out=io_errs)
            self.assertEqual((is_sub_m, cwd_m, io_errs), (False, "", [True]))

    def test_prior_retry_exponential_backoff_local_and_remote_and_reset(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "proj"
            repo.mkdir(parents=True)
            now = time.time()

            cur_sid = "66666666-1111-4111-8111-111111111111"
            cur_path = _write_claude_jsonl(home, str(repo), cur_sid, [("user", "turn 1")], mtime=now - 2)
            match = SessionMatch(
                cli="claude",
                session_id=cur_sid,
                jsonl_path=str(cur_path),
                cwd=str(repo),
                matched_by="title_tag",
            )

            clock = {"t": 1000.0}
            tracker = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            try:
                self.assertEqual(tracker.prior_retry_cooldown_sec, 5.0)
                expected_delays = [5.0, 20.0, 80.0, 300.0, 300.0]

                # 1) Local path exponential backoff: 5s -> 20s -> 80s -> 300s (capped)
                def _inc_disc(*_a: Any, status_out: list[str] | None = None, **_kw: Any) -> list[dict[str, Any]]:
                    if status_out is not None:
                        status_out.append("scan_incomplete")
                    return []

                with (
                    patch.object(sc.time, "monotonic", side_effect=lambda: clock["t"]),
                    patch.object(sc, "discover_cli_prior_sessions", side_effect=_inc_disc) as spy_disc,
                    patch.object(sc, "discover_antigravity_ide_prior_sessions", return_value=[]),
                ):
                    for idx, exp_delay in enumerate(expected_delays, start=1):
                        tracker.sync_session(match, include_git_info=False)
                        st = tracker._states[match.state_key]
                        self.assertTrue(st.cold_start_prior_needs_retry)
                        self.assertEqual(st.cold_start_prior_retry_count, idx)
                        self.assertAlmostEqual(st.cold_start_prior_retry_after - clock["t"], exp_delay, places=3)
                        self.assertEqual(spy_disc.call_count, idx)

                        # Mid-cooldown call MUST NOT trigger re-discovery
                        clock["t"] += exp_delay - 1.0
                        tracker.sync_session(match, include_git_info=False)
                        self.assertEqual(spy_disc.call_count, idx)

                        # Advance past retry_after for next retry
                        clock["t"] += 2.0

                # Recovery to complete resets retry_count and needs_retry
                def _ok_disc(*_a: Any, status_out: list[str] | None = None, **_kw: Any) -> list[dict[str, Any]]:
                    if status_out is not None:
                        status_out.append("complete")
                    return []

                with (
                    patch.object(sc.time, "monotonic", side_effect=lambda: clock["t"]),
                    patch.object(sc, "discover_cli_prior_sessions", side_effect=_ok_disc),
                    patch.object(sc, "discover_antigravity_ide_prior_sessions", return_value=[]),
                ):
                    tracker.sync_session(match, include_git_info=False)
                    st = tracker._states[match.state_key]
                    self.assertFalse(st.cold_start_prior_needs_retry)
                    self.assertEqual(st.cold_start_prior_retry_count, 0)
                    self.assertEqual(st.cold_start_prior_retry_after, 0.0)

                # 2) Remote path exponential backoff + ETag preserved while cooling + reset on complete
                hcfg = sc.RemoteHostConfig(name="devbox", ssh_target="devbox")
                rem_sid = "77777777-2222-4222-8222-222222222222"
                base_resp = {
                    "ok": True,
                    "v": 2,
                    "cli": "claude",
                    "session_id": rem_sid,
                    "cwd": "/srv/proj",
                    "etag": "etag-keep-me",
                    "turns": [("user", "t1")],
                    "prior_turns": [],
                    "prior_hotwords": [],
                    "prior_scan_status": "scan_incomplete",
                }
                with patch.object(sc.time, "monotonic", side_effect=lambda: clock["t"]):
                    for idx, exp_delay in enumerate(expected_delays, start=1):
                        rem_st = tracker._apply_remote_probe_response(
                            hcfg, dict(base_resp), req_max_chars=200_000, cold_start_fallback="auto"
                        )
                        self.assertIsNotNone(rem_st)
                        assert rem_st is not None
                        self.assertTrue(rem_st.cold_start_prior_needs_retry)
                        self.assertEqual(rem_st.cold_start_prior_retry_count, idx)
                        self.assertAlmostEqual(rem_st.cold_start_prior_retry_after - clock["t"], exp_delay, places=3)

                        # While cooling, _build_remote_req_and_key MUST preserve etag (no 5s ETag thrash!)
                        clock["t"] += exp_delay - 1.0
                        req_cool, _ = tracker._build_remote_req_and_key(
                            hcfg,
                            effective_title=f"claude [#{rem_sid[:8]}] [@devbox]",
                            cwd_hint="/srv/proj",
                            include_git_info=False,
                            max_chars=200_000,
                            cold_start_fallback="auto",
                        )
                        self.assertEqual(req_cool.get("etag"), "etag-keep-me")

                        # Once cooldown elapses, etag is cleared to allow bounded retry
                        clock["t"] += 2.0
                        req_due, _ = tracker._build_remote_req_and_key(
                            hcfg,
                            effective_title=f"claude [#{rem_sid[:8]}] [@devbox]",
                            cwd_hint="/srv/proj",
                            include_git_info=False,
                            max_chars=200_000,
                            cold_start_fallback="auto",
                        )
                        self.assertEqual(req_due.get("etag"), "")

                    ok_resp = dict(base_resp, prior_scan_status="complete")
                    rem_ok = tracker._apply_remote_probe_response(
                        hcfg, ok_resp, req_max_chars=200_000, cold_start_fallback="auto"
                    )
                    assert rem_ok is not None
                    self.assertFalse(rem_ok.cold_start_prior_needs_retry)
                    self.assertEqual(rem_ok.cold_start_prior_retry_count, 0)
                    self.assertEqual(rem_ok.cold_start_prior_retry_after, 0.0)

                    # 3) cooldown == 0.0 keeps immediate retry semantics
                    tracker.prior_retry_cooldown_sec = 0.0
                    self.assertEqual(tracker._next_prior_retry_after(3), clock["t"])

                    # 4) transient_error keeps fixed short cooldown (does not exponentially escalate)
                    tracker.prior_retry_cooldown_sec = 5.0
                    tr_resp = dict(base_resp, session_id="88888888-2222-4222-8222-222222222222", prior_scan_status="transient_error")
                    for _ in range(3):
                        st_tr = tracker._apply_remote_probe_response(
                            hcfg, dict(tr_resp), req_max_chars=200_000, cold_start_fallback="auto"
                        )
                        assert st_tr is not None
                        self.assertTrue(st_tr.cold_start_prior_needs_retry)
                        self.assertEqual(st_tr.cold_start_prior_retry_count, 0)
                        self.assertAlmostEqual(st_tr.cold_start_prior_retry_after - clock["t"], 5.0, places=3)
                        clock["t"] += 6.0
            finally:
                tracker.close()

    def test_remote_cooldown_suppresses_prior_rescan_on_active_etag_changes(self) -> None:
        from agent_voice_input import remote_ssh as rssh
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = home / "active-proj"
            repo.mkdir(parents=True)
            now = time.time()

            sid = "99991111-2222-4333-8444-555555555555"
            jpath = _write_claude_jsonl(home, str(repo), sid, [("user", "turn 1")], mtime=now - 5)

            clock = {"t": 2000.0}
            tracker = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            hcfg = sc.RemoteHostConfig(name="devbox", ssh_target="devbox")
            scan_calls = {"n": 0}

            def _incomplete_prior(*_a: Any, status_out: list[str] | None = None, **_kw: Any) -> list[dict[str, Any]]:
                scan_calls["n"] += 1
                if status_out is not None:
                    status_out.append("scan_incomplete")
                return []

            def _fake_resolve(*_a: Any, **_kw: Any) -> tuple[dict[str, Any], str]:
                return (
                    {
                        "cli": "claude",
                        "session_id": sid,
                        "jsonl_path": str(jpath),
                        "cwd": str(repo),
                        "matched_by": "title_tag",
                    },
                    "",
                )

            def _wire_probe(req: dict[str, Any]) -> dict[str, Any]:
                # Run through real gzip packing + remote_ssh.decode_probe_stdout schema validation!
                raw = rp_mod.run_probe(req, home_dir=home)
                decoded = rssh.decode_probe_stdout(rp_mod.pack_probe_stdout(raw))
                self.assertIsNotNone(decoded)
                assert decoded is not None
                return decoded

            try:
                with (
                    patch.object(sc.time, "monotonic", side_effect=lambda: clock["t"]),
                    patch.object(rp_mod, "_resolve_remote_session", side_effect=_fake_resolve),
                    patch.object(rp_mod, "discover_cli_prior_sessions", side_effect=_incomplete_prior),
                ):
                    # t=0s: initial probe scans prior -> scan_incomplete, backoff=5s (retry_count=1)
                    req0, _ = tracker._build_remote_req_and_key(
                        hcfg,
                        effective_title=f"claude [#{sid[:8]}] [@devbox]",
                        cwd_hint=str(repo),
                        include_git_info=False,
                        max_chars=200_000,
                        cold_start_fallback="auto",
                    )
                    resp0 = _wire_probe(req0)
                    self.assertEqual(resp0.get("prior_scan_status"), "scan_incomplete")
                    st0 = tracker._apply_remote_probe_response(
                        hcfg, resp0, req_max_chars=200_000, cold_start_fallback="auto"
                    )
                    assert st0 is not None
                    self.assertEqual(scan_calls["n"], 1)
                    self.assertEqual(st0.cold_start_prior_retry_count, 1)
                    first_retry_after = st0.cold_start_prior_retry_after
                    self.assertAlmostEqual(first_retry_after - clock["t"], 5.0, places=3)

                    # t=1s: tilde title hint `~/active-proj` MUST NOT break client cooldown (M2-R2)
                    clock["t"] += 1.0
                    req1, _ = tracker._build_remote_req_and_key(
                        hcfg,
                        effective_title=f"claude [#{sid[:8]}] [@devbox]",
                        cwd_hint="~/active-proj",
                        include_git_info=False,
                        max_chars=200_000,
                        cold_start_fallback="auto",
                    )
                    self.assertEqual(req1.get("prior_skip_session_id"), sid)
                    self.assertTrue(bool(req1.get("etag")))
                    resp1 = _wire_probe(req1)
                    self.assertTrue(resp1.get("not_modified"))
                    tracker._apply_remote_probe_response(
                        hcfg, resp1, req_max_chars=200_000, cold_start_fallback="auto"
                    )
                    self.assertEqual(scan_calls["n"], 1)

                    # t=2s & t=3s: active session appends new turns (ETag changes twice while cooling!)
                    # Full wire decode MUST preserve prior_scan_status=="skipped", sync turns,
                    # skip prior scan, and keep retry_count/retry_after intact (M2-R1).
                    for step, msg in ((2, "turn 2 active"), (3, "turn 3 active")):
                        clock["t"] += 1.0
                        with open(jpath, "a", encoding="utf-8") as fh:
                            fh.write(
                                json.dumps(
                                    {
                                        "type": "user",
                                        "sessionId": sid,
                                        "cwd": str(repo),
                                        "isSidechain": False,
                                        "message": {"role": "user", "content": msg},
                                    }
                                )
                                + "\n"
                            )
                        req_act, _ = tracker._build_remote_req_and_key(
                            hcfg,
                            effective_title=f"claude [#{sid[:8]}] [@devbox]",
                            cwd_hint="~/active-proj",
                            include_git_info=False,
                            max_chars=200_000,
                            cold_start_fallback="auto",
                        )
                        self.assertEqual(req_act.get("prior_skip_session_id"), sid)
                        resp_act = _wire_probe(req_act)
                        self.assertFalse(resp_act.get("not_modified"))
                        self.assertEqual(resp_act.get("prior_scan_status"), "skipped")
                        st_act = tracker._apply_remote_probe_response(
                            hcfg, resp_act, req_max_chars=200_000, cold_start_fallback="auto"
                        )
                        assert st_act is not None
                        self.assertEqual(len(st_act.clean_turns), step)
                        self.assertEqual(scan_calls["n"], 1)
                        self.assertTrue(st_act.cold_start_prior_needs_retry)
                        self.assertFalse(st_act.cold_start_prior_hotwords_checked)
                        self.assertEqual(st_act.cold_start_prior_retry_count, 1)
                        self.assertEqual(st_act.cold_start_prior_retry_after, first_retry_after)

                    # Also verify no-ETag probe while cooling still suppresses remote prior scan
                    req_no_etag = dict(req_act, etag="")
                    resp_ne = _wire_probe(req_no_etag)
                    self.assertEqual(resp_ne.get("prior_scan_status"), "skipped")
                    self.assertEqual(scan_calls["n"], 1)

                    # t=5.5s: cooldown elapsed -> clears etag & prior_skip_session_id, retries once & backs off to 20s
                    clock["t"] = first_retry_after + 0.5
                    req_due, _ = tracker._build_remote_req_and_key(
                        hcfg,
                        effective_title=f"claude [#{sid[:8]}] [@devbox]",
                        cwd_hint="~/active-proj",
                        include_git_info=False,
                        max_chars=200_000,
                        cold_start_fallback="auto",
                    )
                    self.assertEqual(req_due.get("etag"), "")
                    self.assertEqual(req_due.get("prior_skip_session_id"), "")
                    resp_due = _wire_probe(req_due)
                    self.assertEqual(resp_due.get("prior_scan_status"), "scan_incomplete")
                    st_due = tracker._apply_remote_probe_response(
                        hcfg, resp_due, req_max_chars=200_000, cold_start_fallback="auto"
                    )
                    assert st_due is not None
                    self.assertEqual(scan_calls["n"], 2)
                    self.assertEqual(st_due.cold_start_prior_retry_count, 2)
                    self.assertAlmostEqual(st_due.cold_start_prior_retry_after - clock["t"], 20.0, places=3)

                    # S4: same-turn prefetch returning scan_incomplete keeps identical cache_key so
                    # immediate sync reuses the prefetched result without launching a second SSH!
                    sid_s4 = "99992222-2222-4333-8444-555555555555"
                    _, key_before = tracker._build_remote_req_and_key(
                        hcfg,
                        effective_title=f"claude [#{sid_s4[:8]}] [@devbox]",
                        cwd_hint="~/active-proj",
                        include_git_info=False,
                        max_chars=200_000,
                        cold_start_fallback="auto",
                    )
                    tracker._apply_remote_probe_response(
                        hcfg,
                        {
                            "ok": True,
                            "v": 2,
                            "cli": "claude",
                            "session_id": sid_s4,
                            "cwd": str(repo),
                            "etag": "e-s4",
                            "turns": [("user", "t1")],
                            "prior_turns": [],
                            "prior_hotwords": [],
                            "prior_scan_status": "scan_incomplete",
                        },
                        req_max_chars=200_000,
                        cold_start_fallback="auto",
                    )
                    _, key_cooling = tracker._build_remote_req_and_key(
                        hcfg,
                        effective_title=f"claude [#{sid_s4[:8]}] [@devbox]",
                        cwd_hint="~/active-proj",
                        include_git_info=False,
                        max_chars=200_000,
                        cold_start_fallback="auto",
                    )
                    self.assertEqual(key_before, key_cooling)
                    clock["t"] += 6.0
                    _, key_due = tracker._build_remote_req_and_key(
                        hcfg,
                        effective_title=f"claude [#{sid_s4[:8]}] [@devbox]",
                        cwd_hint="~/active-proj",
                        include_git_info=False,
                        max_chars=200_000,
                        cold_start_fallback="auto",
                    )
                    self.assertNotEqual(key_before, key_due)
            finally:
                tracker.close()

    def test_empty_prior_retry_backoff_clears_on_repo_switch_local_and_remote(self) -> None:
        from agent_voice_input import session_ctx as sc

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = Path(td) / "work" / "repo-a"
            repo_b = Path(td) / "work" / "repo-b"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            now = time.time()

            cur_sid = "aa112233-1111-4111-8111-111111111111"
            cur_path = _write_claude_jsonl(home, str(repo_a), cur_sid, [("user", "turn 1")], mtime=now - 5)
            match_a = SessionMatch(
                cli="claude", session_id=cur_sid, jsonl_path=str(cur_path), cwd=str(repo_a), matched_by="title_tag"
            )
            match_b = SessionMatch(
                cli="claude", session_id=cur_sid, jsonl_path=str(cur_path), cwd=str(repo_b), matched_by="title_tag"
            )

            clock = {"t": 3000.0}
            tracker = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            try:
                # 1) Local: 4 empty scan_incomplete failures on repo_a reach 300s backoff (cold_start_prior_cwd is "")
                def _inc_disc(*_a: Any, status_out: list[str] | None = None, **_kw: Any) -> list[dict[str, Any]]:
                    if status_out is not None:
                        status_out.append("scan_incomplete")
                    return []

                with (
                    patch.object(sc.time, "monotonic", side_effect=lambda: clock["t"]),
                    patch.object(sc, "discover_cli_prior_sessions", side_effect=_inc_disc) as spy_disc,
                    patch.object(sc, "discover_antigravity_ide_prior_sessions", return_value=[]),
                ):
                    for exp_delay in (5.0, 20.0, 80.0, 300.0):
                        tracker.sync_session(match_a, include_git_info=False)
                        clock["t"] += exp_delay + 1.0
                    st_a = tracker._states[match_a.state_key]
                    self.assertEqual(st_a.cold_start_prior_cwd, "")
                    self.assertEqual(st_a.cold_start_prior_retry_count, 4)
                    # Backtrack clock to 1s after the 4th failure so repo_a is deep in 300s cooldown
                    clock["t"] -= 300.0
                    self.assertGreater(st_a.cold_start_prior_retry_after, clock["t"] + 200.0)
                    self.assertEqual(spy_disc.call_count, 4)

                # Switch same session to repo_b 1s later (e.g. IDE/desktop cwd update) -> MUST clear repo_a's 300s backoff and scan repo_b immediately!
                def _ok_b(*_a: Any, status_out: list[str] | None = None, **_kw: Any) -> list[dict[str, Any]]:
                    if status_out is not None:
                        status_out.append("complete")
                    return []

                with (
                    patch.object(sc.time, "monotonic", side_effect=lambda: clock["t"]),
                    patch.object(sc, "discover_cli_prior_sessions", side_effect=_ok_b) as spy_b,
                    patch.object(sc, "discover_antigravity_ide_prior_sessions", return_value=[]),
                ):
                    tracker.sync_ide_session(match_b, include_git_info=False)
                    self.assertEqual(spy_b.call_count, 1)
                    st_b = tracker._states[match_b.state_key]
                    self.assertFalse(st_b.cold_start_prior_needs_retry)
                    self.assertEqual(st_b.cold_start_prior_retry_count, 0)
                    self.assertEqual(st_b.cold_start_prior_retry_cwd, "")

                # 2) Remote: 4 empty scan_incomplete on /srv/a, then not_modified updates cwd to /srv/b -> clears backoff
                hcfg = sc.RemoteHostConfig(name="devbox", ssh_target="devbox")
                rem_sid = "bb112233-2222-4222-8222-222222222222"
                resp_a = {
                    "ok": True,
                    "v": 2,
                    "cli": "claude",
                    "session_id": rem_sid,
                    "cwd": "/srv/a",
                    "etag": "e-a",
                    "turns": [("user", "t1")],
                    "prior_turns": [],
                    "prior_hotwords": [],
                    "prior_scan_status": "scan_incomplete",
                }
                with patch.object(sc.time, "monotonic", side_effect=lambda: clock["t"]):
                    for _ in range(4):
                        st_ra = tracker._apply_remote_probe_response(
                            hcfg, dict(resp_a), req_max_chars=200_000, cold_start_fallback="auto"
                        )
                    assert st_ra is not None
                    self.assertEqual(st_ra.cold_start_prior_retry_count, 4)
                    self.assertEqual(st_ra.cold_start_prior_retry_cwd, "/srv/a")

                    # cwd_hint for /srv/b immediately breaks cooldown in _build_remote_req_and_key
                    req_b, _ = tracker._build_remote_req_and_key(
                        hcfg,
                        effective_title=f"claude [#{rem_sid[:8]}] [@devbox]",
                        cwd_hint="/srv/b",
                        include_git_info=False,
                        max_chars=200_000,
                        cold_start_fallback="auto",
                    )
                    self.assertEqual(req_b.get("etag"), "")
                    self.assertEqual(req_b.get("prior_skip_session_id"), "")

                    # not_modified reporting new cwd /srv/b immediately clears old /srv/a backoff AND stale ETag (M3-R1)
                    nm_b = {
                        "ok": True,
                        "v": 2,
                        "not_modified": True,
                        "cli": "claude",
                        "session_id": rem_sid,
                        "cwd": "/srv/b",
                        "etag": "e-a",
                    }
                    st_rb = tracker._apply_remote_probe_response(
                        hcfg, nm_b, req_max_chars=200_000, cold_start_fallback="auto"
                    )
                    assert st_rb is not None
                    self.assertFalse(st_rb.cold_start_prior_needs_retry)
                    self.assertEqual(st_rb.cold_start_prior_retry_count, 0)
                    self.assertEqual(st_rb.cold_start_prior_retry_after, 0.0)
                    self.assertEqual(st_rb.cold_start_prior_retry_cwd, "")
                    self.assertEqual(st_rb.remote_etag, "")
                    # Next request without cwd_hint sends empty etag so /srv/b priors are scanned!
                    req_after_nm, _ = tracker._build_remote_req_and_key(
                        hcfg,
                        effective_title=f"claude [#{rem_sid[:8]}] [@devbox]",
                        cwd_hint="",
                        include_git_info=False,
                        max_chars=200_000,
                        cold_start_fallback="auto",
                    )
                    self.assertEqual(req_after_nm.get("etag"), "")

                    # Live run_probe: unchanged ETag with no cwd_hint while cooling on repo_a,
                    # when remote hit cwd switches to repo_b -> bypasses not_modified & scans repo_b priors!
                    sid_sw = "bb112233-3333-4333-8333-333333333333"
                    sw_jpath = _write_claude_jsonl(home, str(repo_a), sid_sw, [("user", "turn 1")], mtime=now - 5)
                    sw_etag = rp_mod._file_etag(str(sw_jpath))
                    sw_scans: list[str] = []

                    def _sw_prior(cwd_arg: str, *_a: Any, status_out: list[str] | None = None, **_kw: Any):
                        sw_scans.append(cwd_arg)
                        if status_out is not None:
                            status_out.append("complete")
                        return []

                    with (
                        patch.object(
                            rp_mod,
                            "_resolve_remote_session",
                            return_value=(
                                {
                                    "cli": "claude",
                                    "session_id": sid_sw,
                                    "jsonl_path": str(sw_jpath),
                                    "cwd": str(repo_b),
                                    "matched_by": "title_tag",
                                },
                                "",
                            ),
                        ),
                        patch.object(rp_mod, "discover_cli_prior_sessions", side_effect=_sw_prior),
                    ):
                        resp_sw = rp_mod.run_probe(
                            {
                                "v": 2,
                                "token": sid_sw[:8],
                                "etag": sw_etag,
                                "session_key_hint": f"claude:{sid_sw}",
                                "include_git": False,
                                "cold_start_fallback": "auto",
                                "prior_skip_session_id": sid_sw,
                                "prior_skip_cwd": str(repo_a),
                            },
                            home_dir=home,
                        )
                    self.assertFalse(resp_sw.get("not_modified"))
                    self.assertEqual(resp_sw.get("prior_scan_status"), "complete")
                    self.assertEqual(sw_scans, [_expected_norm_path(repo_b, resolve=False)])
            finally:
                tracker.close()

    def test_agy_stale_slim_cache_never_bypasses_target_cwd_check(self) -> None:
        from agent_voice_input.session_ctx import _PriorFileFingerprintCache

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = Path(td) / "work" / "repo-alpha"
            repo_b = Path(td) / "work" / "repo-beta"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            now = time.time()

            # Unindexed AGY transcript explicitly belonging to repo_a
            cid = "cc112233-3333-4333-8333-333333333333"
            _write_agy_jsonl(
                home,
                str(repo_a),
                cid,
                _make_rich_turns("AlphaOnlySecretToken", pairs=2, pad_chars=600),
                mtime=now - 10,
            )

            fcache = _PriorFileFingerprintCache(max_entries=256, slim_reserve=32)
            # 1) Populate slim cache under repo_a (file fingerprint unchanged afterwards)
            res_a = rp_mod.discover_cli_prior_sessions_with_status(str(repo_a), home=home, file_cache=fcache)
            self.assertEqual(res_a.status, "complete")
            self.assertEqual([c["session_id"] for c in res_a.candidates], [cid])

            # 2) DB later maps that exact unchanged transcript to repo_b
            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                (cid, json.dumps([repo_b.resolve().as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
            )
            conn.commit()
            conn.close()

            # 3) Warm-cache query for repo_b MUST match cold-cache result: reject cross-repo leakage!
            res_b_warm = rp_mod.discover_cli_prior_sessions_with_status(str(repo_b), home=home, file_cache=fcache)
            res_b_cold = rp_mod.discover_cli_prior_sessions_with_status(str(repo_b), home=home, file_cache=None)
            self.assertEqual(res_b_warm.status, "complete")
            self.assertEqual(res_b_warm.candidates, [])
            self.assertEqual(res_b_cold.candidates, [])

    def test_agy_system_only_cwd_rejects_cross_repo_db_remap_cold_and_warm(self) -> None:
        from agent_voice_input.session_ctx import _PriorFileFingerprintCache

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_a = Path(td) / "work" / "repo-alpha-sys"
            repo_b = Path(td) / "work" / "repo-beta-sys"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            broot = home / ".gemini" / "antigravity-cli" / "brain"
            now = time.time()

            # 1) SYSTEM-only cwd transcript (NO top-level JSON "cwd" field) belonging to repo_a
            cid_sys = "dd112233-3333-4333-8333-333333333331"
            sys_logs = broot / cid_sys / ".system_generated" / "logs"
            sys_logs.mkdir(parents=True)
            sys_tp = sys_logs / "transcript_full.jsonl"
            sys_tp.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "source": "SYSTEM",
                                "type": "SYSTEM_MESSAGE",
                                "content": f"Command Working Directory: {repo_a.resolve()}",
                            }
                        ),
                        json.dumps(
                            {
                                "source": "USER_EXPLICIT",
                                "type": "USER_INPUT",
                                "content": "AlphaSystemOnlySecret " + "a" * 650,
                            }
                        ),
                        json.dumps(
                            {
                                "source": "MODEL",
                                "type": "PLANNER_RESPONSE",
                                "content": "AlphaSystemReply " + "b" * 650,
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(sys_tp, (now - 10, now - 10))

            fcache = _PriorFileFingerprintCache(max_entries=256, slim_reserve=32)
            # Populate warm cache under repo_a first
            res_a = rp_mod.discover_cli_prior_sessions_with_status(
                str(repo_a), home=home, file_cache=fcache
            )
            self.assertEqual(res_a.status, "complete")
            self.assertEqual([c["session_id"] for c in res_a.candidates], [cid_sys])
            self.assertIn("AlphaSystemOnlySecret", str(res_a.candidates[0]))

            # 2) DB later maps that unchanged SYSTEM-only transcript to repo_b, plus:
            #    - cid_no_cwd: zero in-transcript cwd evidence -> DB fallback MUST still accept it for repo_b
            #    - cid_user_quote: USER_EXPLICIT quotes repo_a Command Working Directory -> untrusted, DB wins
            cid_no_cwd = "dd112233-3333-4333-8333-333333333332"
            nc_logs = broot / cid_no_cwd / ".system_generated" / "logs"
            nc_logs.mkdir(parents=True)
            nc_tp = nc_logs / "transcript_full.jsonl"
            nc_tp.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "source": "USER_EXPLICIT",
                                "type": "USER_INPUT",
                                "content": "BetaNoCwdPrompt " + "c" * 650,
                            }
                        ),
                        json.dumps(
                            {
                                "source": "MODEL",
                                "type": "PLANNER_RESPONSE",
                                "content": "BetaNoCwdReply " + "d" * 650,
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(nc_tp, (now - 20, now - 20))

            cid_user_quote = "dd112233-3333-4333-8333-333333333333"
            uq_logs = broot / cid_user_quote / ".system_generated" / "logs"
            uq_logs.mkdir(parents=True)
            uq_tp = uq_logs / "transcript_full.jsonl"
            uq_tp.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "source": "USER_EXPLICIT",
                                "type": "USER_INPUT",
                                "content": f"Command Working Directory: {repo_a.resolve()}\nBetaQuotedPrompt " + "e" * 650,
                            }
                        ),
                        json.dumps(
                            {
                                "source": "MODEL",
                                "type": "PLANNER_RESPONSE",
                                "content": "BetaQuotedReply " + "f" * 650,
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(uq_tp, (now - 30, now - 30))

            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            repo_b_uri = json.dumps([repo_b.resolve().as_uri()])
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (cid_sys, repo_b_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
                    (cid_no_cwd, repo_b_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
                    (cid_user_quote, repo_b_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
                ],
            )
            conn.commit()
            conn.close()

            # Both warm-cache and cold-cache queries for repo_b MUST reject cid_sys while accepting
            # cid_no_cwd and cid_user_quote (DB fallback when file has no trusted cwd evidence).
            res_b_warm = rp_mod.discover_cli_prior_sessions_with_status(
                str(repo_b), home=home, file_cache=fcache
            )
            res_b_cold = rp_mod.discover_cli_prior_sessions_with_status(
                str(repo_b), home=home, file_cache=None
            )
            self.assertEqual(res_b_warm.status, "complete")
            self.assertEqual(res_b_cold.status, "complete")
            self.assertEqual([c["session_id"] for c in res_b_warm.candidates], [cid_no_cwd, cid_user_quote])
            self.assertEqual([c["session_id"] for c in res_b_cold.candidates], [cid_no_cwd, cid_user_quote])
            self.assertNotIn("AlphaSystemOnlySecret", str(res_b_warm.candidates))
            self.assertNotIn("AlphaSystemOnlySecret", str(res_b_cold.candidates))

    @unittest.skipIf(os.name == "nt", "POSIX symlink alias resolution only")
    def test_agy_reverse_symlink_short_aliases_do_not_starve_newer_valid_disk_prior(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            real_repo = Path(td) / "work" / "real-target-repo"
            real_repo.mkdir(parents=True)
            alias_link = Path(td) / "work" / "alias-target-link"
            alias_link.symlink_to(real_repo)
            broot = home / ".gemini" / "antigravity-cli" / "brain"
            broot.mkdir(parents=True)
            now = time.time()

            # 14 short (<1000-char) sessions stored in DB under symlink URI (missed by SQL LIKE,
            # recovered by batch CID lookup into extra_matched_cwds)
            db_rows: list[tuple[str, str, str, int, str, str]] = []
            alias_uri = json.dumps([f"file://{alias_link}"])
            for idx in range(14):
                cid = f"ee000000-0000-4000-8000-{idx:012d}"
                logs = broot / cid / ".system_generated" / "logs"
                logs.mkdir(parents=True)
                tp = logs / "transcript_full.jsonl"
                tp.write_text(
                    "\n".join(
                        [
                            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": f"short {idx}"}),
                            json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "ok"}),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                os.utime(tp, (now - 100 - idx, now - 100 - idx))
                db_rows.append((cid, alias_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""))

            # 1 newer unindexed valid (>=1000-char) disk session for real_repo
            cid_valid = "ff000000-0000-4000-8000-000000000001"
            _write_agy_jsonl(
                home,
                str(real_repo),
                cid_valid,
                _make_rich_turns("NewerValidDiskPrior", pairs=2, pad_chars=650),
                mtime=now - 5,
            )

            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            conn.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)", db_rows)
            conn.commit()
            conn.close()

            res = rp_mod.discover_cli_prior_sessions_with_status(
                str(real_repo), home=home, file_cache=None
            )
            self.assertEqual(res.status, "complete")
            self.assertEqual([c["session_id"] for c in res.candidates], [cid_valid])
            self.assertIn("NewerValidDiskPrior", str(res.candidates[0]))

    def test_agy_wsl_slow_mount_cwd_rejects_db_remap_without_slow_mount_io(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo_b = Path(td) / "work" / "repo-beta-wsl"
            repo_b.mkdir(parents=True)
            broot = home / ".gemini" / "antigravity-cli" / "brain"
            now = time.time()

            # Both independent "cwd" and SYSTEM-only "/mnt/d/..." transcripts mapped by DB to repo_b
            cid_field = "aa110000-0000-4000-8000-000000000001"
            cid_sys = "aa110000-0000-4000-8000-000000000002"
            for cid, head_rec in (
                (cid_field, {"source": "USER_EXPLICIT", "type": "USER_INPUT", "cwd": "/mnt/d/repo-alpha", "content": "WslFieldSecret " + "a" * 650}),
                (cid_sys, {"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "Command Working Directory: /mnt/d/repo-alpha"}),
            ):
                logs = broot / cid / ".system_generated" / "logs"
                logs.mkdir(parents=True)
                tp = logs / "transcript_full.jsonl"
                lines = [json.dumps(head_rec)]
                if cid == cid_sys:
                    lines.append(json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "WslSysSecret " + "b" * 650}))
                lines.append(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "WslReply " + "c" * 650}))
                tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.utime(tp, (now - 10, now - 10))

            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            repo_b_uri = json.dumps([repo_b.resolve().as_uri()])
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (cid_field, repo_b_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
                    (cid_sys, repo_b_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
                ],
            )
            conn.commit()
            conn.close()

            orig_realpath = rp_mod.os.path.realpath

            def _forbid_mnt_realpath(p: Any) -> str:
                if str(p).startswith("/mnt/"):
                    raise AssertionError(f"must not call realpath on WSL slow mount: {p}")
                return orig_realpath(p)

            with patch.object(rp_mod.os.path, "realpath", side_effect=_forbid_mnt_realpath):
                res = rp_mod.discover_cli_prior_sessions_with_status(
                    str(repo_b), home=home, wsl=True, file_cache=None
                )
            self.assertEqual(res.status, "complete")
            self.assertEqual(res.candidates, [])

    def test_agy_windows_drive_system_cwd_rejects_cross_repo_db_remap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            broot = home / ".gemini" / "antigravity-cli" / "brain"
            now = time.time()

            cid_conflict = "bb110000-0000-4000-8000-000000000001"
            cid_match = "bb110000-0000-4000-8000-000000000002"
            for cid, win_dir, token in (
                (cid_conflict, r"D:\work\repo-alpha", "WinAlphaSecret"),
                (cid_match, r"D:\work\repo-beta", "WinBetaValid"),
            ):
                logs = broot / cid / ".system_generated" / "logs"
                logs.mkdir(parents=True)
                tp = logs / "transcript_full.jsonl"
                tp.write_text(
                    "\n".join(
                        [
                            json.dumps(
                                {
                                    "source": "SYSTEM",
                                    "type": "SYSTEM_MESSAGE",
                                    "content": f"Command Working Directory: {win_dir}",
                                }
                            ),
                            json.dumps(
                                {
                                    "source": "USER_EXPLICIT",
                                    "type": "USER_INPUT",
                                    "content": f"{token} " + "a" * 650,
                                }
                            ),
                            json.dumps(
                                {
                                    "source": "MODEL",
                                    "type": "PLANNER_RESPONSE",
                                    "content": "WinReply " + "b" * 650,
                                }
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                os.utime(tp, (now - 10, now - 10))

            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            beta_uri = json.dumps(["file:///D:/work/repo-beta"])
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (cid_conflict, beta_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
                    (cid_match, beta_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", ""),
                ],
            )
            conn.commit()
            conn.close()

            res = rp_mod.discover_cli_prior_sessions_with_status(
                r"D:\work\repo-beta", home=home, wsl=False, file_cache=None
            )
            self.assertEqual(res.status, "complete")
            self.assertEqual([c["session_id"] for c in res.candidates], [cid_match])
            self.assertNotIn("WinAlphaSecret", str(res.candidates))

    def test_agy_db_head_check_timeout_marks_scan_incomplete_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            repo = Path(td) / "work" / "repo-head-timeout"
            repo.mkdir(parents=True)
            rt.mkdir(parents=True)
            now = time.time()

            cids = [
                "cc110000-0000-4000-8000-000000000001",
                "cc110000-0000-4000-8000-000000000002",
            ]
            for idx, cid in enumerate(cids):
                _write_agy_jsonl(
                    home,
                    str(repo),
                    cid,
                    _make_rich_turns(f"HeadTimeoutValid{idx}", pairs=2, pad_chars=650),
                    mtime=now - 10 - idx,
                )

            db_path = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT)"
            )
            repo_uri = json.dumps([repo.resolve().as_uri()])
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                [(cid, repo_uri, "", 0, "CORTEX_TRAJECTORY_SOURCE_CLI", "") for cid in cids],
            )
            conn.commit()
            conn.close()

            orig_head = rp_mod._read_agy_prior_head_meta
            timed_out_once = [False]

            def _timeout_first_head(*args: Any, **kwargs: Any) -> tuple[bool, str]:
                if not timed_out_once[0]:
                    timed_out_once[0] = True
                    inc = kwargs.get("incomplete_out")
                    if inc is not None:
                        inc.append(True)
                    return False, ""
                return orig_head(*args, **kwargs)

            tracker = SessionTracker(home_dir=home, runtime_dir=rt, env={"HOME": str(home)}, proc_root=None)
            try:
                st1: list[str] = []
                with patch.object(rp_mod, "_read_agy_prior_head_meta", side_effect=_timeout_first_head):
                    found1 = tracker._get_prior_candidates_cached(
                        str(repo), status_out=st1, deadline=time.monotonic() + 5.0
                    )
                self.assertEqual(st1, ["scan_incomplete"])
                self.assertEqual(found1, [])
                self.assertEqual(len(tracker._prior_cache), 0)

                # Recovery query must NOT serve a poisoned empty cache entry and must find both rows
                st2: list[str] = []
                found2 = tracker._get_prior_candidates_cached(
                    str(repo), status_out=st2, deadline=time.monotonic() + 5.0
                )
                self.assertEqual(st2, ["complete"])
                self.assertEqual({c["session_id"] for c in found2}, set(cids))
            finally:
                tracker.close()

    def test_agy_ide_db_full_skips_legacy_brain_scan_when_all_roots_have_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "work" / "ide-fast-repo"
            repo.mkdir(parents=True)
            now = time.time()

            ide_root = home / ".gemini" / "antigravity"
            broot = ide_root / "brain"
            broot.mkdir(parents=True)

            db_cids = [f"aa000000-0000-4000-8000-{i:012d}" for i in range(3)]
            for idx, cid in enumerate(db_cids):
                logs = broot / cid / ".system_generated" / "logs"
                logs.mkdir(parents=True)
                tp = logs / "transcript_full.jsonl"
                lines = []
                for role, text in _make_rich_turns(f"IdeDbFast{idx}", pairs=2, pad_chars=500):
                    src = "USER_EXPLICIT" if role == "user" else "MODEL"
                    typ = "USER_INPUT" if role == "user" else "PLANNER_RESPONSE"
                    lines.append(json.dumps({"source": src, "type": typ, "content": text}))
                tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.utime(tp, (now - 10 - idx, now - 10 - idx))

            db_path = ide_root / "conversation_summaries.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT, workspace_uris TEXT, parent_conversation_id TEXT, "
                "nesting_depth INTEGER, source TEXT, agent_name TEXT, last_modified_time INTEGER)"
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (cid, json.dumps([repo.resolve().as_uri()]), "", 0, "CORTEX_TRAJECTORY_SOURCE_IDE", "", int(now - 10 - i))
                    for i, cid in enumerate(db_cids)
                ],
            )
            conn.commit()
            conn.close()

            orig_scandir = os.scandir
            scanned_roots: list[str] = []

            def _spy_scandir(path: Any):
                scanned_roots.append(os.path.realpath(str(path)))
                return orig_scandir(path)

            # All active roots have DB and DB fills max_keep=2 -> legacy brain/ scandir MUST be skipped
            st1: list[str] = []
            with patch("agent_voice_input.workspace_agy.os.scandir", side_effect=_spy_scandir):
                res1 = discover_antigravity_ide_prior_sessions(
                    str(repo), home=home, wsl=False, max_keep=2, status_out=st1, env={}
                )
            self.assertEqual(st1, ["complete"])
            self.assertEqual(len(res1), 2)
            self.assertNotIn(os.path.realpath(str(broot)), scanned_roots)

            # Add a second root without a DB (legacy antigravity-ide/brain/) -> Step 2 MUST still scan it
            legacy_broot = home / ".gemini" / "antigravity-ide" / "brain"
            legacy_broot.mkdir(parents=True)
            scanned_roots.clear()
            st2: list[str] = []
            with patch("agent_voice_input.workspace_agy.os.scandir", side_effect=_spy_scandir):
                res2 = discover_antigravity_ide_prior_sessions(
                    str(repo), home=home, wsl=False, max_keep=2, status_out=st2, env={}
                )
            self.assertEqual(st2, ["complete"])
            self.assertEqual(len(res2), 2)
            self.assertIn(os.path.realpath(str(legacy_broot)), scanned_roots)

    def test_session_tracker_fingerprint_cache_avoids_codex_thrashing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            target_repo = Path(td) / "work" / "target-codex"
            other_repo = Path(td) / "work" / "other-codex"
            target_repo.mkdir(parents=True)
            other_repo.mkdir(parents=True)
            now = time.time()

            # 80 non-matching Codex rollouts (> legacy 48-slot meta cap, well within new 2048-slot cap)
            for i in range(80):
                _write_codex_jsonl(
                    home,
                    str(other_repo),
                    f"codex-other-{i:03d}",
                    [("user", "other repo turn")],
                    date_path="2026/12/01",
                    mtime=now - 10 - i,
                    source="cli",
                )

            tracker = SessionTracker(home_dir=home, runtime_dir=Path(td) / "rt", proc_root=Path(td) / "no_proc")
            try:
                with patch.object(
                    rp_mod, "_read_codex_root_meta", wraps=rp_mod._read_codex_root_meta
                ) as spy_codex:
                    st1: list[str] = []
                    _ = tracker._get_prior_candidates_cached(str(target_repo), status_out=st1)
                    self.assertEqual(st1, ["complete"])
                    self.assertEqual(spy_codex.call_count, 80)

                    # Evict 60s _prior_cache while keeping SessionTracker._prior_file_cache intact
                    tracker._prior_cache.clear()
                    spy_codex.reset_mock()

                    st2: list[str] = []
                    _ = tracker._get_prior_candidates_cached(str(target_repo), status_out=st2)
                    self.assertEqual(st2, ["complete"])
                    self.assertEqual(spy_codex.call_count, 0)
            finally:
                tracker.close()

    def test_v0306_darwin_explicit_title_ps_timeout_fail_closed(self) -> None:
        """macOS explicit title liveness fails closed on ps timeout/failure while preserving dead fallthrough & remote SSH."""
        from agent_voice_input import session_discovery as sdisc

        sc = sctx_mod

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt_dir = Path(td) / "rt"
            repo = Path(td) / "work" / "proj-a"
            repo.mkdir(parents=True)
            now = time.time()
            sid_stale = "019c1111-1111-7111-8111-111111111111"
            sid_other = "019c2222-2222-7222-8222-222222222222"
            stale_path = _write_codex_jsonl(
                home,
                str(repo),
                sid_stale,
                [("user", "stale codex turn")],
                date_path="2026/12/01",
                mtime=now - 120,
                source="cli",
            )
            other_path = _write_codex_jsonl(
                home,
                str(repo),
                sid_other,
                [("user", "other terminal codex turn")],
                date_path="2026/12/01",
                mtime=now - 5,
                source="cli",
            )
            stale_cand = SessionMatch(
                cli="codex",
                session_id=sid_stale,
                jsonl_path=str(stale_path),
                cwd=str(repo),
                matched_by="title_uuid",
                jsonl_mtime=now - 120,
            )
            other_cand = SessionMatch(
                cli="codex",
                session_id=sid_other,
                jsonl_path=str(other_path),
                cwd=str(repo),
                matched_by="darwin_ps",
                jsonl_mtime=now - 5,
            )
            empty_tmux = sc.TmuxServerSnapshot()
            orig_is_dir = Path.is_dir

            def _fake_is_dir(p: Path) -> bool:
                if p == Path("/proc"):
                    return False
                return orig_is_dir(p)

            tracker = SessionTracker(
                home_dir=home,
                runtime_dir=rt_dir,
                proc_root=Path("/proc"),
                env={"HOME": str(home)},
            )
            try:
                with (
                    patch.object(sc.sys, "platform", "darwin"),
                    patch.object(sc._os_compat, "is_wsl_or_posix_host", return_value=True),
                    patch.object(sdisc._os_compat, "is_wsl_or_posix_host", return_value=True),
                    patch.object(Path, "is_dir", _fake_is_dir),
                    patch.object(tracker, "_probe_tmux", return_value=empty_tmux),
                    patch.object(tracker, "_find_tty_ssh_target", return_value=None),
                    patch.object(tracker, "_scan_darwin_live_non_tmux_sessions", return_value=[other_cand]),
                ):
                    # 1) ps -t TimeoutExpired / OSError / non-(0,1) empty error -> indeterminate & fail-closed (no fallthrough)
                    for ps_effect in (
                        subprocess.TimeoutExpired(cmd=["ps"], timeout=1.0),
                        OSError("ps unavailable"),
                        lambda *_a, **_kw: subprocess.CompletedProcess(["ps"], returncode=2, stdout=b"", stderr=b""),
                    ):
                        with (
                            patch.object(sdisc.subprocess, "run", side_effect=ps_effect),
                            patch.object(sc, "_list_tty_processes_detailed", sdisc._list_tty_processes_detailed),
                        ):
                            st: list[str] = []
                            sdisc._list_tty_processes_detailed("/dev/ttys905", None, probe_status_out=st)
                            self.assertEqual(st, ["failed"])
                            self.assertEqual(
                                tracker._darwin_check_unhooked_session_liveness(
                                    stale_cand, empty_tmux, norm_tty="/dev/ttys905"
                                ),
                                "indeterminate",
                            )
                            resolved = tracker.resolve_session(
                                window_title=f"codex | {sid_stale}",
                                window_cwd=str(repo),
                                window_tty="/dev/ttys905",
                                allow_unscoped_fallback=False,
                            )
                            self.assertIsNone(resolved)

                    # 1b) Ghostty real shape: non-zero shell window_pid + valid tty + ps -t timeout +
                    # ps -p window_pid returns shell on same tty -> probe_status=["partial"], liveness="indeterminate",
                    # and resolve_session returns None (never triggers stale_hint_fallthrough onto another session).
                    ps_t_calls = [0]

                    def _ghostty_ps_run(cmd, *_a, **_kw):
                        if "-t" in cmd:
                            ps_t_calls[0] += 1
                            if ps_t_calls[0] == 1:
                                raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0)
                            # Even if TTY ps recovers on a subsequent call showing another codex on same TTY,
                            # fail-closed indeterminate must prevent stale_hint_fallthrough from reaching it.
                            return subprocess.CompletedProcess(
                                cmd,
                                returncode=0,
                                stdout=(
                                    b"5555 5000 Ss ttys905 00:10 -zsh\n"
                                    b"5556 5555 S+ ttys905 00:05 codex\n"
                                ),
                                stderr=b"",
                            )
                        if "-p" in cmd and "5555" in cmd:
                            return subprocess.CompletedProcess(
                                cmd,
                                returncode=0,
                                stdout=b"5555 5000 Ss ttys905 00:10 -zsh\n",
                                stderr=b"",
                            )
                        if "-p" in cmd and "5556" in cmd:
                            return subprocess.CompletedProcess(
                                cmd,
                                returncode=0,
                                stdout=b"5556 5555 S+ ttys905 00:05 codex\n",
                                stderr=b"",
                            )
                        return subprocess.CompletedProcess(cmd, returncode=1, stdout=b"", stderr=b"")

                    with (
                        patch.object(sdisc.subprocess, "run", side_effect=_ghostty_ps_run),
                        patch.object(sc, "_list_tty_processes_detailed", sdisc._list_tty_processes_detailed),
                        patch.object(
                            sc,
                            "_query_pids_codex_rollout_paths_status",
                            return_value=({sc._safe_realpath(str(other_path))}, True),
                        ),
                        patch.object(
                            sc,
                            "_query_pids_codex_rollout_paths",
                            return_value={sc._safe_realpath(str(other_path))},
                        ),
                    ):
                        st_partial: list[str] = []
                        ps_t_calls[0] = 0
                        sdisc._list_tty_processes_detailed(
                            "/dev/ttys905", None, window_pid=5555, probe_status_out=st_partial
                        )
                        self.assertEqual(st_partial, ["partial"])

                        ps_t_calls[0] = 0
                        self.assertEqual(
                            tracker._darwin_check_unhooked_session_liveness(
                                stale_cand, empty_tmux, norm_tty="/dev/ttys905", window_pid=5555
                            ),
                            "indeterminate",
                        )

                        ps_t_calls[0] = 0
                        resolved_ghostty = tracker.resolve_session(
                            window_title=f"codex | {sid_stale}",
                            window_cwd=str(repo),
                            window_tty="/dev/ttys905",
                            window_pid=5555,
                            window_process="Ghostty",
                            bundle_id="com.mitchellh.ghostty",
                            allow_unscoped_fallback=False,
                        )
                        self.assertIsNone(resolved_ghostty)

                        # Partial single-PID fallback hitting a *different* codex rollout on the same TTY
                        # still cannot falsify the entire TTY -> returns "indeterminate" (not "dead").
                        ps_t_calls[0] = 0
                        self.assertEqual(
                            tracker._darwin_check_unhooked_session_liveness(
                                stale_cand, empty_tmux, norm_tty="/dev/ttys905", window_pid=5556
                            ),
                            "indeterminate",
                        )

                    # Partial single-PID fallback hitting a same-CLI process (e.g. `codex resume B`)
                    # when lsof fails / FDs are unobservable (rollouts_ok=False) and stale mtime is
                    # recent MUST return "indeterminate" and resolve_session() MUST return None.
                    sid_recent_stale = "019c3333-3333-7333-8333-333333333333"
                    recent_stale_path = _write_codex_jsonl(
                        home,
                        str(repo),
                        sid_recent_stale,
                        [("user", "recent stale codex turn")],
                        date_path="2026/12/01",
                        mtime=now - 1,
                        source="cli",
                    )
                    recent_stale_cand = sc.SessionMatch(
                        cli="codex",
                        session_id=sid_recent_stale,
                        jsonl_path=str(recent_stale_path),
                        cwd=str(repo),
                        matched_by="title_uuid",
                        jsonl_mtime=now - 1,
                    )
                    with (
                        patch.object(sdisc.subprocess, "run", side_effect=_ghostty_ps_run),
                        patch.object(sc, "_list_tty_processes_detailed", sdisc._list_tty_processes_detailed),
                        patch.object(
                            sc,
                            "_query_pids_codex_rollout_paths_status",
                            return_value=([], False),
                        ),
                    ):
                        ps_t_calls[0] = 0
                        self.assertEqual(
                            tracker._darwin_check_unhooked_session_liveness(
                                recent_stale_cand, empty_tmux, norm_tty="/dev/ttys905", window_pid=5556
                            ),
                            "indeterminate",
                        )
                        ps_t_calls[0] = 0
                        self.assertIsNone(
                            tracker.resolve_session(
                                window_title=f"codex | {sid_recent_stale}",
                                window_cwd=str(repo),
                                window_tty="/dev/ttys905",
                                window_pid=5556,
                                window_process="Ghostty",
                                bundle_id="com.mitchellh.ghostty",
                                allow_unscoped_fallback=False,
                            )
                        )

                    # Same partial positive-identity guard for Claude (plain `claude` without FD/argv
                    # identity -> indeterminate; explicit `--resume <sid>` -> live) and AGY (no lock
                    # evidence -> indeterminate; matching presence lock -> live).
                    sid_claude = "cccccccc-4444-4444-8444-444444444444"
                    claude_cand = sc.SessionMatch(
                        cli="claude",
                        session_id=sid_claude,
                        jsonl_path="",
                        cwd=str(repo),
                        matched_by="title_uuid",
                        jsonl_mtime=now - 1,
                    )
                    sid_agy = "dddddddd-5555-4555-8555-555555555555"
                    agy_cand = sc.SessionMatch(
                        cli="agy",
                        session_id=sid_agy,
                        jsonl_path="",
                        cwd=str(repo),
                        matched_by="title_uuid",
                        jsonl_mtime=now - 1,
                    )

                    def _partial_cli_ps_run(cmd, *_a, **_kw):
                        if "-t" in cmd:
                            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0)
                        if "-p" in cmd and "5560" in cmd:
                            return subprocess.CompletedProcess(
                                cmd, returncode=0, stdout=b"5560 5555 S+ ttys905 00:05 claude\n", stderr=b""
                            )
                        if "-p" in cmd and "5561" in cmd:
                            return subprocess.CompletedProcess(
                                cmd,
                                returncode=0,
                                stdout=f"5561 5555 S+ ttys905 00:05 claude --resume {sid_claude}\n".encode(),
                                stderr=b"",
                            )
                        if "-p" in cmd and "5562" in cmd:
                            return subprocess.CompletedProcess(
                                cmd, returncode=0, stdout=b"5562 5555 S+ ttys905 00:05 agy\n", stderr=b""
                            )
                        return subprocess.CompletedProcess(cmd, returncode=1, stdout=b"", stderr=b"")

                    with (
                        patch.object(sdisc.subprocess, "run", side_effect=_partial_cli_ps_run),
                        patch.object(sc, "_list_tty_processes_detailed", sdisc._list_tty_processes_detailed),
                        patch.object(sc, "_query_pids_open_files_and_cwds", return_value=({}, {})),
                    ):
                        self.assertEqual(
                            tracker._darwin_check_unhooked_session_liveness(
                                claude_cand, empty_tmux, norm_tty="/dev/ttys905", window_pid=5560
                            ),
                            "indeterminate",
                        )
                        self.assertEqual(
                            tracker._darwin_check_unhooked_session_liveness(
                                claude_cand, empty_tmux, norm_tty="/dev/ttys905", window_pid=5561
                            ),
                            "live",
                        )
                        self.assertEqual(
                            tracker._darwin_check_unhooked_session_liveness(
                                agy_cand, empty_tmux, norm_tty="/dev/ttys905", window_pid=5562
                            ),
                            "indeterminate",
                        )
                    agy_lock = home / ".gemini" / "antigravity" / "presence" / f"{sid_agy}.lock"
                    agy_lock.parent.mkdir(parents=True, exist_ok=True)
                    agy_lock.write_text("", encoding="utf-8")
                    with (
                        patch.object(sdisc.subprocess, "run", side_effect=_partial_cli_ps_run),
                        patch.object(sc, "_list_tty_processes_detailed", sdisc._list_tty_processes_detailed),
                        patch.object(
                            sc,
                            "_query_pids_open_files_and_cwds",
                            return_value=({5562: [str(agy_lock)]}, {}),
                        ),
                    ):
                        self.assertEqual(
                            tracker._darwin_check_unhooked_session_liveness(
                                agy_cand, empty_tmux, norm_tty="/dev/ttys905", window_pid=5562
                            ),
                            "live",
                        )

                    # Positive evidence: when ps -t times out ("partial") but ps -p window_pid directly
                    # matches the target codex process with its rollout open, liveness still returns "live".
                    with (
                        patch.object(sdisc.subprocess, "run", side_effect=_ghostty_ps_run),
                        patch.object(sc, "_list_tty_processes_detailed", sdisc._list_tty_processes_detailed),
                        patch.object(
                            sc,
                            "_query_pids_codex_rollout_paths_status",
                            return_value=({sc._safe_realpath(str(stale_path))}, True),
                        ),
                    ):
                        ps_t_calls[0] = 0
                        self.assertEqual(
                            tracker._darwin_check_unhooked_session_liveness(
                                stale_cand, empty_tmux, norm_tty="/dev/ttys905", window_pid=5556
                            ),
                            "live",
                        )

                    # 2) No norm_tty + _list_darwin_user_ps_rows returns None -> indeterminate & fail-closed
                    with (
                        patch.object(tracker, "_list_darwin_user_ps_rows", return_value=None),
                        patch.object(tracker, "_detect_window_or_tmux_remote_fg", return_value=(False, None)),
                    ):
                        self.assertEqual(
                            tracker._darwin_check_unhooked_session_liveness(stale_cand, empty_tmux),
                            "indeterminate",
                        )
                        hint = sc.parse_window_title_hint(f"codex | {sid_stale}")
                        rctx_no_tty = sc._ResolveCtx(
                            window_title=f"codex | {sid_stale}",
                            window_process="Ghostty",
                            bundle_id="com.mitchellh.ghostty",
                            document="",
                            rt_dirs=[rt_dir],
                            norm_tty="",
                            window_pid=0,
                            allow_unscoped_fallback=False,
                            norm_cwd=str(repo),
                            hint=hint,
                            tmux_snap=empty_tmux,
                            has_proc=False,
                            is_real_proc=False,
                            is_real_darwin=True,
                            claimed_claude={},
                            all_tmux_pids=set(),
                            darwin_ptys_probed=True,
                            darwin_win_tab_ttys={"/dev/ttys905"},
                        )
                        done_nt, res_nt = tracker._resolve_explicit_title_hint(
                            rctx_no_tty, early_tty_is_tmux_client=False
                        )
                        self.assertTrue(done_nt)
                        self.assertIsNone(res_nt)
                        self.assertFalse(rctx_no_tty.stale_hint_fallthrough)

                    # 2b) Top-level resolve_session on macOS with non-zero window_pid, empty window_tty,
                    # explicit title hitting historical disk_hit, and _list_darwin_user_ps_rows timing out
                    # (None -> darwin_win_tab_ttys stays empty): must still enter three-state check and fail-closed.
                    with (
                        patch.object(sc, "ps_proc_info", return_value=None),
                        patch.object(tracker, "_list_darwin_user_ps_rows", return_value=None),
                    ):
                        for allow_unscoped in (False, True):
                            resolved_no_tty_pid = tracker.resolve_session(
                                window_title=f"codex | {sid_stale}",
                                window_cwd=str(repo),
                                window_tty="",
                                window_pid=4242,
                                window_process="iTerm2",
                                bundle_id="com.googlecode.iterm2",
                                allow_unscoped_fallback=allow_unscoped,
                            )
                            self.assertIsNone(resolved_no_tty_pid)

                    # 3) ps -t succeeds with empty process list (rc=1 or rc=0) -> dead & triggers stale_hint_fallthrough
                    for ok_rc in (1, 0):
                        with (
                            patch.object(
                                sdisc.subprocess,
                                "run",
                                return_value=subprocess.CompletedProcess(["ps"], returncode=ok_rc, stdout=b"", stderr=b""),
                            ),
                            patch.object(sc, "_list_tty_processes_detailed", sdisc._list_tty_processes_detailed),
                        ):
                            st_ok: list[str] = []
                            sdisc._list_tty_processes_detailed("/dev/ttys905", None, probe_status_out=st_ok)
                            self.assertEqual(st_ok, ["ok"])
                            self.assertEqual(
                                tracker._darwin_check_unhooked_session_liveness(
                                    stale_cand, empty_tmux, norm_tty="/dev/ttys905"
                                ),
                                "dead",
                            )
                            hint = sc.parse_window_title_hint(f"codex | {sid_stale}")
                            rctx_dead = sc._ResolveCtx(
                                window_title=f"codex | {sid_stale}",
                                window_process="Ghostty",
                                bundle_id="com.mitchellh.ghostty",
                                document="",
                                rt_dirs=[rt_dir],
                                norm_tty="/dev/ttys905",
                                window_pid=0,
                                allow_unscoped_fallback=False,
                                norm_cwd=str(repo),
                                hint=hint,
                                tmux_snap=empty_tmux,
                                has_proc=False,
                                is_real_proc=False,
                                is_real_darwin=True,
                                claimed_claude={},
                                all_tmux_pids=set(),
                                darwin_ptys_probed=True,
                            )
                            done_d, res_d = tracker._resolve_explicit_title_hint(
                                rctx_dead, early_tty_is_tmux_client=False
                            )
                            self.assertFalse(done_d)
                            self.assertIsNone(res_d)
                            self.assertTrue(rctx_dead.stale_hint_fallthrough)

                    # 4) indeterminate + _detect_window_or_tmux_remote_fg hit -> routes remote SSH instead of swallowing
                    rem_match = SessionMatch(
                        cli="remote",
                        session_id="pending-devbox",
                        jsonl_path="",
                        cwd="/srv/app",
                        matched_by="remote_ssh",
                        origin="remote",
                        host_name="devbox",
                    )
                    with (
                        patch.object(
                            sdisc.subprocess,
                            "run",
                            side_effect=subprocess.TimeoutExpired(cmd=["ps"], timeout=1.0),
                        ),
                        patch.object(sc, "_list_tty_processes_detailed", sdisc._list_tty_processes_detailed),
                        patch.object(tracker, "_detect_window_or_tmux_remote_fg", return_value=(True, rem_match)),
                    ):
                        resolved_rem = tracker.resolve_session(
                            window_title=f"codex | {sid_stale}",
                            window_cwd=str(repo),
                            window_tty="/dev/ttys905",
                            allow_unscoped_fallback=False,
                        )
                        self.assertIs(resolved_rem, rem_match)

                    # 5) Legacy return_value mock (does not populate probe_status_out) preserves compat "live";
                    #    internal TypeError inside _list_tty_processes_detailed must NOT be swallowed.
                    with patch.object(
                        sc,
                        "_list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ):
                        self.assertEqual(
                            tracker._darwin_check_unhooked_session_liveness(
                                stale_cand, empty_tmux, norm_tty="/dev/ttys905"
                            ),
                            "live",
                        )

                    buggy_calls = 0

                    def _buggy_tty_mock(
                        norm_tty: str,
                        proc_root: Path | None = None,
                        *,
                        window_pid: int = 0,
                        probe_status_out: list[str] | None = None,
                    ):
                        nonlocal buggy_calls
                        buggy_calls += 1
                        raise TypeError("internal bug must propagate")

                    with patch.object(sc, "_list_tty_processes_detailed", new=_buggy_tty_mock):
                        with self.assertRaisesRegex(TypeError, "internal bug must propagate"):
                            tracker._darwin_check_unhooked_session_liveness(
                                stale_cand, empty_tmux, norm_tty="/dev/ttys905"
                            )
                    self.assertEqual(buggy_calls, 1)
            finally:
                tracker.close()


if __name__ == "__main__":
    unittest.main()
