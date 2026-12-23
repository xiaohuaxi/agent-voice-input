"""Hermetic offline unit tests for Wave 2 Stage 2A:
extract_corpus.py incremental & B1 extensions, review_state.py, and review_cycle.py.

Every test runs in an isolated TemporaryDirectory with patched HOME / AGENT_VOICE_INPUT_HOME /
CODEX_HOME / CLAUDE_CONFIG_DIR / XDG_CACHE_HOME / AGENT_VOICE_INPUT_AGY_HOME so real user
directories are never read or modified.
"""
from __future__ import annotations

import ctypes
import datetime
import errno
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_REPO_SRC = _REPO_ROOT / "src"
_SKILL_SCRIPTS = _REPO_ROOT / ".agents" / "skills" / "manage-hotwords" / "scripts"
for _p in (str(_REPO_SRC), str(_SKILL_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent_voice_input import _os_compat  # noqa: E402
from agent_voice_input import hotwords as hw  # noqa: E402
from agent_voice_input import hotwords_edit as hwe  # noqa: E402
from tests._win_test_helpers import (  # noqa: E402
    assert_private_dir_mode,
    assert_private_file_mode,
    harden_private_path,
    inspect_windows_ntfs_acl,
)
import extract_corpus as ec  # noqa: E402
import review_cycle as rc  # noqa: E402
import review_state as rs  # noqa: E402


def _make_isolated_env(root: Path, *, symlink_hotwords: bool = False) -> tuple[dict[str, str], dict[str, Path]]:
    home = root / "home"
    app_home = root / "app_home"
    claude_home = root / "claude_home"
    codex_home = root / "codex_home"
    agy_home = root / "agy_home"
    cache_home = root / "cache_home"
    for d in (home, app_home, claude_home, codex_home, agy_home, cache_home):
        d.mkdir(parents=True, mode=0o700, exist_ok=True)
    if symlink_hotwords:
        real_hw = root / "harness_hotwords"
        real_hw.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            os.symlink(real_hw, app_home / "hotwords")
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                (app_home / "hotwords").mkdir(parents=True, mode=0o700, exist_ok=True)
            else:
                raise
        hw_dir = app_home / "hotwords"
    else:
        hw_dir = app_home / "hotwords"
        hw_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    tr_dir = app_home / "transcripts"
    tr_dir.mkdir(parents=True, mode=0o700, exist_ok=True)

    env = {
        "HOME": str(home),
        **({"USERPROFILE": str(home)} if os.name == "nt" else {}),
        "AGENT_VOICE_INPUT_HOME": str(app_home),
        "CLAUDE_CONFIG_DIR": str(claude_home),
        "CODEX_HOME": str(codex_home),
        "AGENT_VOICE_INPUT_AGY_HOME": str(agy_home),
        "XDG_CACHE_HOME": str(cache_home),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    }
    paths = {
        "home": home,
        "app_home": app_home,
        "hw_dir": hw_dir,
        "personal": hw_dir / "personal.txt",
        "suppress": hw_dir / "suppress.txt",
        "review": app_home / "hotwords-review.json",
        "transcripts": tr_dir,
        "claude": claude_home,
        "codex": codex_home,
        "agy": agy_home,
        "cache": cache_home,
    }
    return env, paths


def _write_agy_fixture(
    agy_home: Path,
    sessions: list[dict],
) -> None:
    db_path = agy_home / "conversation_summaries.db"
    brain_dir = agy_home / "brain"
    brain_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries ("
            "conversation_id TEXT, nesting_depth INTEGER, parent_conversation_id TEXT, "
            "agent_name TEXT, workspace_uris TEXT, last_modified_time TEXT)"
        )
        for s in sessions:
            cid = s["cid"]
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
                (
                    cid,
                    s.get("depth", 0),
                    s.get("parent_id", ""),
                    s.get("agent_name", ""),
                    json.dumps([s.get("workspace", "/Users/dev/repos/demo-proj")]),
                    s.get("lmt", "2026-11-29T12:00:00+00:00"),
                ),
            )
            log_dir = brain_dir / cid / ".system_generated" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            lines = [json.dumps(ev, ensure_ascii=False) for ev in s.get("events", [])]
            (log_dir / "transcript.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
            if s.get("full_events"):
                flines = [json.dumps(ev, ensure_ascii=False) for ev in s["full_events"]]
                (log_dir / "transcript_full.jsonl").write_text("\n".join(flines) + "\n", encoding="utf-8")
        con.commit()
    finally:
        con.close()


def _write_codex_fixture(codex_home: Path, sid: str, turns: list[tuple[str, str, str]], *, cwd: str = "/Users/dev/repos/demo-proj") -> Path:
    sess_dir = codex_home / "sessions" / "2026" / "11" / "29"
    sess_dir.mkdir(parents=True, exist_ok=True)
    p = sess_dir / f"rollout-{sid}.jsonl"
    rows = [
        {
            "type": "session_meta",
            "timestamp": turns[0][1] if turns else "2026-11-29T10:00:00Z",
            "payload": {"id": sid, "source": "cli", "cwd": cwd, "timestamp": turns[0][1] if turns else "2026-11-29T10:00:00Z"},
        }
    ]
    for role, ts, text in turns:
        if role == "user":
            rows.append({
                "type": "event_msg",
                "timestamp": ts,
                "payload": {"type": "user_message", "message": text},
            })
        else:
            rows.append({
                "type": "response_item",
                "timestamp": ts,
                "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]},
            })
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return p


def _write_claude_fixture(claude_home: Path, sid: str, turns: list[tuple[str, str, str]], *, proj_dir_name: str = "-Users-dev-repos-demo-proj") -> Path:
    pdir = claude_home / "projects" / proj_dir_name
    pdir.mkdir(parents=True, exist_ok=True)
    p = pdir / f"{sid}.jsonl"
    rows = []
    for role, ts, text in turns:
        rows.append({
            "type": role,
            "timestamp": ts,
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
        })
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return p


def _write_transcripts_fixture(tr_dir: Path, ym: str, rows: list[dict]) -> Path:
    p = tr_dir / f"{ym}.jsonl"
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return p


class TestExtractCorpusIncremental(unittest.TestCase):
    def test_three_sources_since_until_dirty_loop_filter_and_last_substantive_assistant(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            known_hw = [f"KnownTerm{i:02d}" for i in range(30)]
            dirty_loop_text = "、".join(known_hw)

            # Transcripts: 1 out-of-window, 1 refiner_fallback, 1 Bailian dirty loop, 1 single-hop (draft=None), 1 valid 14-field
            _write_transcripts_fixture(paths["transcripts"], "2026-11", [
                {
                    "ts": "2026-11-26T08:00:00+08:00",
                    "mode": "agent", "agent": "agy", "agent_session_id": "s-old",
                    "draft": "旧记录", "final": "旧记录", "refiner_fallback": False,
                },
                {
                    "ts": "2026-11-29T10:00:00+08:00",
                    "mode": "agent", "agent": "agy", "agent_session_id": "s-fb",
                    "draft": "回退记录", "final": "回退记录", "refiner_fallback": True,
                },
                {
                    "ts": "2026-11-29T10:05:00+08:00",
                    "mode": "general", "id": "rec-dirty",
                    "draft": dirty_loop_text, "final": dirty_loop_text, "refiner_fallback": False,
                },
                {
                    "ts": "2026-11-29T10:10:00+08:00",
                    "mode": "general", "id": "rec-single-hop",
                    "draft": None, "final": "我在测试单跳模式的 QuarkEngine 接口", "refiner_fallback": False,
                    "asr_provider": "gemini", "asr_model": "gemini-3.5",
                },
                {
                    "ts": "2026-11-29T11:00:00+08:00",
                    "mode": "agent", "id": "rec-valid-1",
                    "agent": "agy", "agent_session_id": "agy-s1", "project": "demo-proj",
                    "draft": "我们把 AI 立秋 改成核心能力", "final": "我们把 AI native 改成核心能力",
                    "refiner_fallback": False, "asr_provider": "dashscope", "asr_model": "qwen3-asr-flash",
                },
            ])

            # AGY session: 2 pre-window turns (readonly_context) + 1 in-window turn with progress-only reply followed by substantive reply
            _write_agy_fixture(paths["agy"], [
                {
                    "cid": "agy-s1",
                    "lmt": "2026-11-29T05:00:00Z",
                    "events": [
                        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-27T01:00:00Z", "content": "<USER_REQUEST>前序轮次一讨论 Zephyr</USER_REQUEST>"},
                        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-27T01:00:10Z", "content": "收到前序一。"},
                        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-27T02:00:00Z", "content": "<USER_REQUEST>前序轮次二提到预远端</USER_REQUEST>"},
                        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-27T02:00:10Z", "content": "收到前序二。"},
                        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-29T03:01:00Z", "content": "<USER_REQUEST>我们把 AI native 改成核心能力</USER_REQUEST>"},
                        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-29T03:01:05Z", "content": "我先查一下代码。"},
                        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-29T03:01:20Z", "content": "已完成架构分析：AI native 方案将复用现有契约并避免双份实现。"},
                        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-29T03:01:25Z", "content": "已派出后台子任务检查测试。"},
                    ],
                },
                # Subagent must be excluded
                {
                    "cid": "agy-sub",
                    "depth": 1,
                    "parent_id": "agy-s1",
                    "lmt": "2026-11-29T05:00:00Z",
                    "events": [
                        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-29T03:02:00Z", "content": "<USER_REQUEST>SubagentSecretTerm</USER_REQUEST>"},
                    ],
                },
            ])

            _write_codex_fixture(paths["codex"], "codex-s1", [
                ("user", "2026-11-29T04:00:00Z", "在 Codex 里排查 QuarkEngine 延迟问题"),
                ("assistant", "2026-11-29T04:00:05Z", "Let me check the logs first."),
                ("assistant", "2026-11-29T04:00:30Z", "已定位 QuarkEngine 延迟根因是锁等待。"),
            ])
            _write_claude_fixture(paths["claude"], "claude-s1", [
                ("user", "2026-11-29T04:30:00Z", "帮我复核 Claude 里的 Zephyr 配置"),
                ("assistant", "2026-11-29T04:30:20Z", "已经确认 Zephyr 配置字段完整。"),
            ])

            out_json = root / "work_out" / "local.json"
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(ec.resolve_agy_home(), paths["agy"])
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    rc_code = ec.main([
                        "--collect-local",
                        "--host-label", "mac",
                        "--since", "2026-11-28T00:00:00+08:00",
                        "--until", "2026-11-29T23:59:59+08:00",
                        "--out-file", str(out_json),
                    ])
                self.assertEqual(rc_code, 0)

            payload = json.loads(out_json.read_text(encoding="utf-8"))
            assert_private_file_mode(self, out_json, 0o600, allow_inherited_from_private_parent=True)
            for sname in ("transcripts", "claude", "codex", "agy"):
                self.assertEqual(payload["sources"][sname]["status"], "ok")

            # Dirty Bailian loop filtered even without personal_terms via structural detector; verify also with known_terms
            self.assertTrue(ec.is_asr_hotword_loop_dirty(dirty_loop_text, known_hw))
            tr_evs = payload["transcripts"]["review_events"]
            self.assertEqual(len(tr_evs), 2)  # single-hop + valid-1 (old, fallback, dirty loop excluded!)
            sh_ev = next(e for e in tr_evs if e["record_id"] == "rec-single-hop")
            self.assertIsNone(sh_ev["draft"])
            self.assertIn("QuarkEngine", sh_ev["final"])

            # AGY captured 2 readonly_context turns + 1 in-window turn, picking substantive reply over trailing progress msg!
            agy_evs = payload["agy"]["review_events"]
            ro_evs = [e for e in agy_evs if e["readonly_context"]]
            in_evs = [e for e in agy_evs if e["in_window"]]
            self.assertEqual(len(ro_evs), 2)
            self.assertEqual(len(in_evs), 1)
            self.assertIn("AI native 方案将复用现有契约", in_evs[0]["last_assistant_reply"])
            self.assertNotIn("已派出后台子任务", in_evs[0]["last_assistant_reply"])

            # Legacy CLI mode (--days without --since/--until) still produces Markdown reports cleanly
            legacy_out = root / "legacy_md"
            with mock.patch.dict(os.environ, env, clear=True):
                buf2 = io.StringIO()
                with mock.patch("sys.stdout", buf2):
                    rc_leg = ec.main(["--days", "30", "--host-label", "mac", "--output-dir", str(legacy_out)])
                self.assertEqual(rc_leg, 0)
            self.assertTrue((legacy_out / "corpus_summary.md").is_file())
            self.assertTrue((legacy_out / "terms_english_mixed.json").is_file())

    def test_source_status_absent_and_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            # Create brain/ without conversation_summaries.db -> agy status must be "error"
            (paths["agy"] / "brain").mkdir(parents=True, exist_ok=True)
            # Remove transcripts dir -> transcripts status must be "absent"
            paths["transcripts"].rmdir()
            with mock.patch.dict(os.environ, env, clear=True):
                payload = ec.collect_local(
                    host="wsl2", days=7,
                    transcripts_dir=paths["transcripts"],
                    eval_runs_dir=paths["cache"] / "eval-runs",
                    include_eval_runs=False, no_agent_sessions=False,
                    exclude_patterns=(), archive_patterns=(),
                )
            self.assertEqual(payload["sources"]["transcripts"]["status"], "absent")
            self.assertEqual(payload["sources"]["agy"]["status"], "error")
            self.assertEqual(payload["sources"]["codex"]["status"], "absent")
            self.assertEqual(payload["sources"]["claude"]["status"], "absent")


class TestDedupB1AndVerify(unittest.TestCase):
    def test_tier1_cross_host_dedup_user_revert_tier2_and_b1_turn_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Claude Code <- 考拉德\nCodex\n", encoding="utf-8")

            # Mac has transcripts (incl. cross-host SSH dictation targeting WSL2 codex session + user_revert + existing alias hit + Tier 2 same-host)
            _write_transcripts_fixture(paths["transcripts"], "2026-11", [
                # 1. Cross-host Tier 1 substring match: Mac transcript -> WSL2 codex session 'ssh-sess-1'
                {
                    "ts": "2026-11-29T10:00:00Z", "id": "tr-ssh-1",
                    "mode": "agent", "agent": "codex", "agent_session_id": "ssh-sess-1",
                    "draft": "请检查 AI 立秋 架构实现",
                    "final": "请检查 AI native 架构实现",
                    "refiner_fallback": False,
                },
                # 2. Cross-host Tier 1 user_revert: long sentence >=20 chars where user manually reverted Refiner change
                {
                    "ts": "2026-11-29T10:05:00Z", "id": "tr-revert-1",
                    "mode": "agent", "agent": "codex", "agent_session_id": "ssh-sess-1",
                    "draft": "我们在测试本地静态并发场景下如何保持高吞吐与低延迟响应能力",
                    "final": "我们在测试本地竞态并发场景下如何保持高吞吐与低延迟响应能力",
                    "refiner_fallback": False,
                },
                # 3. Existing alias self-excitation: '考拉德 -> Claude Code' is ALREADY in personal.txt
                {
                    "ts": "2026-11-29T10:15:00Z", "id": "tr-existing-alias",
                    "mode": "general",
                    "draft": "今天继续用 考拉德 跑单测",
                    "final": "今天继续用 Claude Code 跑单测",
                    "refiner_fallback": False,
                },
                # 4. Tier 2 same-host match (no agent_session_id, >=12 chars, unique within [-2m, +10m])
                {
                    "ts": "2026-11-29T11:00:00Z", "id": "tr-tier2-mac",
                    "mode": "agent",
                    "draft": "本地核查 Zephyr 流水线状态与日志输出",
                    "final": "本地核查 Zephyr 流水线状态与日志输出",
                    "refiner_fallback": False,
                },
            ])

            # Local Mac claude session for Tier 2 same-host matching + consecutive correction turns for B1 ±2 turn_id dedup
            _write_claude_fixture(paths["claude"], "mac-claude-1", [
                ("user", "2026-11-29T11:01:00Z", "本地核查 Zephyr 流水线状态与日志输出"),
                ("assistant", "2026-11-29T11:01:15Z", "好的，Zephyr 流水线当前绿色通过，顺便提及纯助手术语 HelperOnlyTerm。"),
                ("user", "2026-11-29T11:02:00Z", "刚才说错了，不是预远端，而是 Argon 模块"),
                ("assistant", "2026-11-29T11:02:20Z", "明白，对齐一下语音：你刚才说的预远端确认是指 Argon 模块。"),
                ("user", "2026-11-29T11:03:00Z", "不对，是 Zephyr 不是塞菲尔"),
                ("assistant", "2026-11-29T11:03:15Z", "已确认是 Zephyr。"),
            ])

            # Remote WSL2 corpus JSON (read-only collect on another host, never writes remote review state)
            remote_root = root / "remote_wsl2"
            rem_env, rem_paths = _make_isolated_env(remote_root)
            _write_codex_fixture(rem_paths["codex"], "ssh-sess-1", [
                # Turn 0 contains Mac transcript 1 as substring + extra hand-typed text
                ("user", "2026-11-29T10:02:00Z", "先看下目录：请检查 AI native 架构实现，另外看 NeonCore"),
                ("assistant", "2026-11-29T10:02:20Z", "正在检查 AI native 与 NeonCore。"),
                # Turn 1 reverts '本地竞态' back to '本地静态' (user_revert!)
                ("user", "2026-11-29T10:06:00Z", "我们在测试本地静态并发场景下如何保持高吞吐与低延迟响应能力"),
                ("assistant", "2026-11-29T10:06:20Z", "已收到本地静态并发场景需求。"),
            ])
            remote_json = root / "remote_pkg" / "wsl2.json"
            with mock.patch.dict(os.environ, rem_env, clear=True):
                buf_r = io.StringIO()
                with mock.patch("sys.stdout", buf_r):
                    self.assertEqual(
                        ec.main([
                            "--collect-local", "--host-label", "wsl2",
                            "--since", "2026-11-28T00:00:00Z", "--until", "2026-11-29T23:59:59Z",
                            "--out-file", str(remote_json),
                        ]),
                        0,
                    )
            self.assertFalse(rem_paths["review"].exists())

            work_dir = root / "review_work"
            with mock.patch.dict(os.environ, env, clear=True):
                prep = rc.run_prepare(
                    host_label="mac",
                    merge_json_paths=[remote_json],
                    since_ts="2026-11-28T00:00:00Z",
                    until_ts="2026-11-29T23:59:59Z",
                    work_dir=work_dir,
                )
            self.assertTrue(prep["ok"])
            # prepare MUST NOT create or mutate hotwords-review.json
            self.assertFalse(paths["review"].exists())

            dstats = prep["dedup_stats"]
            self.assertEqual(dstats["tier1_substring_matches"], 1)
            self.assertEqual(dstats["tier1_user_revert_matches"], 1)
            self.assertEqual(dstats["tier2_matches"], 1)
            self.assertGreaterEqual(dstats["existing_alias_hits"], 1)

            manifest = json.loads((work_dir / "manifest.json").read_text(encoding="utf-8"))
            events_idx = json.loads((work_dir / "events_index.json").read_text(encoding="utf-8"))

            # Verify cross-host paired event merges mac + wsl2 into 1 logical event
            ssh_ev = next(e for e in events_idx.values() if "NeonCore" in (e.get("text") or ""))
            self.assertEqual(ssh_ev["hosts"], ["mac", "wsl2"])
            self.assertEqual(ssh_ev["sources"], ["codex", "transcripts"])

            # Verify user_revert detected on the reverted turn
            rev_ev = next(e for e in events_idx.values() if e.get("user_revert"))
            self.assertTrue(rev_ev["revert_diffs"])

            # Verify B1 session-level turn_id dedup: consecutive triggered turns do NOT emit duplicate ASST(last) for same turn_id
            batch_txt = (work_dir / "batch_001.txt").read_text(encoding="utf-8")
            self.assertEqual(batch_txt.count("ASST(last): 好的，Zephyr 流水线当前绿色通过"), 1)
            self.assertEqual(batch_txt.count("ASST(last): 明白，对齐一下语音"), 1)

            # Verify expand-turns deduplicates repeated turn_id inputs
            t0_id = next(e["turn_id"] for e in events_idx.values() if e["source"] == "claude" and e["turn_seq"] == 0)
            exp = rc.run_expand_turns(work_dir, [t0_id, t0_id, "missing#t99"])
            self.assertEqual(len(exp["expanded"]), 1)
            self.assertEqual(exp["missing"], ["missing#t99"])

            # Now test `verify` hard checks!
            corr_ev_id = next(e["event_id"] for e in events_idx.values() if "不是预远端" in (e.get("text") or ""))
            t0_ev_id = next(e["event_id"] for e in events_idx.values() if e["turn_id"] == t0_id)
            exist_ev_id = next(e["event_id"] for e in events_idx.values() if "考拉德" in str(e.get("draft") or ""))

            cand_file = work_dir / "ai_cands.json"
            cand_file.write_text(
                json.dumps({
                    "batch_id": "batch_001",
                    "candidates": [
                        # Valid strong add_term (verbatim in user text, multi-session / draft_final_diff)
                        {
                            "op": "add_term", "canonical": "AI native", "tier_hint": "pinned",
                            "reason_codes": ["draft_final_diff", "semantic_domain_term"],
                            "cited_event_ids": [ssh_ev["event_id"]],
                        },
                        # Valid strong add_alias via user self-correction chain ('预远端' -> 'Argon')
                        {
                            "op": "add_alias", "canonical": "Argon", "wrong": "预远端",
                            "reason_codes": ["user_correction"],
                            "cited_event_ids": [corr_ev_id],
                        },
                        # REJECTED: assistant-only overflow term ('HelperOnlyTerm' never spoken by user!)
                        {
                            "op": "add_term", "canonical": "HelperOnlyTerm",
                            "reason_codes": ["semantic_domain_term"],
                            "cited_event_ids": [t0_ev_id],
                        },
                        # REJECTED: forbidden free-text 'reason' field
                        {
                            "op": "add_term", "canonical": "NeonCore",
                            "reason": "AI free text must be rejected",
                            "reason_codes": ["semantic_domain_term"],
                            "cited_event_ids": [ssh_ev["event_id"]],
                        },
                        # REJECTED: non-whitelisted reason_code
                        {
                            "op": "add_term", "canonical": "NeonCore",
                            "reason_codes": ["made_up_reason"],
                            "cited_event_ids": [ssh_ev["event_id"]],
                        },
                        # REJECTED: existing alias self-excitation ('考拉德 -> Claude Code')
                        {
                            "op": "add_alias", "canonical": "Claude Code", "wrong": "考拉德",
                            "reason_codes": ["draft_final_diff"],
                            "cited_event_ids": [exist_ev_id],
                        },
                        # DEMOTED TO WATCHLIST: single-day draft->final add_alias with user_revert counter-evidence!
                        {
                            "op": "add_alias", "canonical": "本地竞态", "wrong": "本地静态",
                            "reason_codes": ["draft_final_diff"],
                            "cited_event_ids": [rev_ev["event_id"]],
                        },
                    ],
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, env, clear=True):
                ver = rc.run_verify(
                    manifest_path=Path(prep["manifest_file"]),
                    candidate_paths=[cand_file],
                )
            self.assertTrue(ver["ok"])
            self.assertEqual(ver["proposal_count"], 2)  # AI native + Argon<-预远端
            self.assertEqual(ver["watchlist_update_count"], 1)  # 本地竞态<-本地静态 demoted with revert_refs
            self.assertEqual(ver["rejected_count"], 4)

            vdata = json.loads(Path(ver["verified_file"]).read_text(encoding="utf-8"))
            rej_reasons = {r["reason"] for r in vdata["rejected_candidates"]}
            self.assertIn("canonical_not_verbatim_in_user_text", rej_reasons)
            self.assertIn("forbidden_freetext_reason", rej_reasons)
            self.assertIn("invalid_reason_codes", rej_reasons)
            self.assertIn("existing_alias_self_excitation", rej_reasons)
            # Revert counter-evidence attached on demoted watchlist entry
            wl_item = vdata["watchlist_updates"][0]
            self.assertEqual(wl_item["canonical"], "本地竞态")
            self.assertTrue(wl_item["revert_refs"])
            # Exact 6-provider projection diff computed
            self.assertEqual(len(vdata["validation"]["baseline_diff"]["stage1"]), 6)

    def test_b1_batch_sizing_25k_to_35k_splits_cleanly(self) -> None:
        # Build 4 sessions of ~12K chars each -> should pack into 2 batches each <= 35K chars at session boundaries
        personal_table = hw.parse_hotwords_text("Codex\n")
        evs = []
        for s_i in range(4):
            for t_i in range(6):
                evs.append({
                    "event_kind": "session_turn",
                    "host": "mac", "source": "agy", "agent": "agy",
                    "raw_session_id": f"sess-{s_i}", "session_id": f"agy:mac:sess-{s_i}",
                    "turn_seq": t_i, "turn_id": f"agy:mac:sess-{s_i}#t{t_i}",
                    "stable_event_id": f"sess-{s_i}#t{t_i}",
                    "ts_iso": f"2026-11-29T10:{s_i:02d}:{t_i:02d}+00:00",
                    "ts_precision": "exact", "ymd": "2026-11-29", "project": "demo",
                    "text": f"测试批次切分内容 session {s_i} turn {t_i} " + ("热词语料" * 450),
                    "raw_text": f"测试批次切分内容 session {s_i} turn {t_i} " + ("热词语料" * 450),
                    "last_assistant_reply": "", "user_correction_signals": [], "assistant_echo_signals": [],
                    "readonly_context": False, "in_window": True,
                })
        logical, ro, _ = rc.deduplicate_and_align_events(
            [{"host": "mac", "transcripts": {"review_events": []}, "agy": {"review_events": evs}}],
            personal_table=personal_table,
            seen_events={},
        )
        batches, _ = rc.build_b1_batches(logical, ro, min_chars=25_000, target_chars=30_000, max_chars=35_000)
        self.assertGreaterEqual(len(batches), 2)
        for b in batches:
            self.assertLessEqual(b["chars"], 35_000)
            self.assertGreater(b["est_tokens"], 0)


class TestReviewStateFailClosedAndBounds(unittest.TestCase):
    def test_missing_corrupt_reset_corrupt_schema_symlink_and_size_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p = root / "hotwords-review.json"

            # 1. Missing -> empty v1 state
            st, existed = rs.load_review_state(p)
            self.assertFalse(existed)
            self.assertEqual(st["schema_version"], 1)

            # 2. Corrupt JSON -> fail-closed by default, no .corrupt file left behind; --reset-corrupt rebuilds
            p.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(rs.ReviewStateCorruptError):
                rs.load_review_state(p, reset_corrupt=False)
            self.assertEqual(list(root.glob("*.corrupt*")), [])
            st_reset, existed_reset = rs.load_review_state(p, reset_corrupt=True)
            self.assertTrue(existed_reset)
            self.assertEqual(st_reset["schema_version"], 1)

            # 3. Unsupported schema_version (2, 0, True) -> ALWAYS fail-closed even with reset_corrupt=True!
            for bad_sv in (2, 0, True, "1"):
                p.write_text(json.dumps({"schema_version": bad_sv}), encoding="utf-8")
                with self.assertRaises(rs.ReviewStateSchemaError):
                    rs.load_review_state(p, reset_corrupt=True)

            # 4. Forbidden free-text reason on disk -> fail-closed
            bad_privacy = rs.empty_review_state()
            bad_privacy["watchlist"]["term:1234567890ab"] = {
                "kind": "term", "canonical": "Foo", "wrong": "",
                "first_seen": "2026-11-29", "last_seen": "2026-11-29",
                "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"],
                "reason_codes": ["semantic_domain_term"], "evidence_refs": [], "revert_refs": [],
                "deferred_at": None, "deferred_until": None,
                "reason": "free text forbidden!",
            }
            p.write_text(json.dumps(bad_privacy), encoding="utf-8")
            with self.assertRaises(rs.ReviewStateCorruptError):
                rs.load_review_state(p, reset_corrupt=False)

            # 5. Symlink target -> ALWAYS fail-closed on read and write
            real_target = root / "real.json"
            real_target.write_text(json.dumps(rs.empty_review_state()), encoding="utf-8")
            sym_p = root / "sym-review.json"
            can_symlink = True
            try:
                os.symlink(real_target, sym_p)
            except OSError as exc:
                if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                    can_symlink = False
                else:
                    raise
            if can_symlink:
                with self.assertRaises(rs.ReviewStateError):
                    rs.load_review_state(sym_p, reset_corrupt=True)
                with self.assertRaises(rs.ReviewStateError):
                    rs.atomic_write_review_state(sym_p, rs.empty_review_state())

            # 6. Watchlist key immune to '|' collision + 400 cap protects active defers + seen_events 45d TTL & 20K cap
            k1 = rs.make_watchlist_key("alias", "a|b", "c")
            k2 = rs.make_watchlist_key("alias", "a", "b|c")
            self.assertNotEqual(k1, k2)

            seen_old = {
                "2026-09-01": ["aaaaaaaaaaaa"],  # >45d -> evicted
                "2026-11-10": [f"{i:012x}" for i in range(15_000)],
                "2026-11-29": [f"f{i:011x}" for i in range(6_000)],  # protected 3-day window!
            }
            merged_seen, warns = rs.merge_and_prune_seen_events(seen_old, {}, today_ymd="2026-11-30")
            self.assertNotIn("2026-09-01", merged_seen)
            self.assertEqual(len(merged_seen["2026-11-29"]), 6_000)  # protected window untouched
            self.assertEqual(sum(len(v) for v in merged_seen.values()), rs.SEEN_EVENTS_MAX_TOTAL)
            self.assertTrue(warns)

            # Watchlist cap 400 protects deferred items over 405 ordinary items
            wl: dict = {}
            d_key = rs.upsert_watchlist_entry(
                wl, kind="term", canonical="DeferredGold", days=["2026-11-01"],
                deferred_at="2026-11-20", deferred_until="2026-12-04", today_ymd="2026-11-30",
            )
            for i in range(405):
                rs.upsert_watchlist_entry(
                    wl, kind="term", canonical=f"Ordinary{i:03d}", days=["2026-11-29"], today_ymd="2026-11-30",
                )
            pruned_wl = rs.reconcile_and_prune_watchlist(
                wl, hw.parse_hotwords_text(""), hw.parse_suppress_text(""), today_ymd="2026-11-30",
            )
            self.assertEqual(len(pruned_wl), rs.WATCHLIST_MAX_ITEMS)
            self.assertIn(d_key, pruned_wl)


class TestConcurrencyCrashRecoveryAndFullLoop(unittest.TestCase):
    def test_real_subprocess_directory_lock_serialization_and_no_lockfiles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root, symlink_hotwords=True)
            paths["personal"].write_text("Alpha\n", encoding="utf-8")

            # Child 1 holds outer <app_home> -> inner realpath(hotwords/) lock for 0.6s,
            # while Child 2 concurrently attempts hw.add_hotwords (acquires hotwords/ lock)
            # and Child 3 attempts app_home_lock. Verify strict ordering without deadlock or lost edits.
            marker_ready = root / "lock_ready"
            marker_c2_entering = root / "child2_entering"
            events_log = root / "lock_events.jsonl"
            child1_code = f"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, {str(_REPO_SRC)!r})
sys.path.insert(0, {str(_SKILL_SCRIPTS)!r})
import review_state as rs
from agent_voice_input import hotwords_edit as hwe
app_home = Path({str(paths['app_home'])!r})
p_path = Path({str(paths['personal'])!r})
c2_marker = Path({str(marker_c2_entering)!r})
with rs.review_and_hotwords_lock(app_home, p_path):
    Path({str(marker_ready)!r}).write_text("ready")
    with open({str(events_log)!r}, "a") as f:
        f.write(json.dumps({{"who": "child1_acquired", "t": time.monotonic()}}) + "\\n")
    old_b = p_path.read_bytes()
    hwe.replace_hotwords_file_if_unchanged(p_path, old_b, old_b.decode() + "FromChild1\\n", already_locked=True)
    dl = time.monotonic() + 5.0
    while not c2_marker.exists() and time.monotonic() < dl:
        time.sleep(0.005)
    time.sleep(0.05)
    with open({str(events_log)!r}, "a") as f:
        f.write(json.dumps({{"who": "child1_releasing", "t": time.monotonic()}}) + "\\n")
"""
            child2_code = f"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, {str(_REPO_SRC)!r})
from agent_voice_input import hotwords_edit as hwe
p_path = Path({str(paths['personal'])!r})
Path({str(marker_c2_entering)!r}).write_text("entering")
hwe.add_hotwords(p_path, ["FromChild2"])
with open({str(events_log)!r}, "a") as f:
    f.write(json.dumps({{"who": "child2_done", "t": time.monotonic()}}) + "\\n")
"""
            p1 = subprocess.Popen([sys.executable, "-c", child1_code], env=env)
            deadline = time.monotonic() + 5.0
            while not marker_ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker_ready.exists(), "child1 failed to acquire lock in time")

            p2 = subprocess.Popen([sys.executable, "-c", child2_code], env=env)
            self.assertEqual(p1.wait(timeout=10), 0)
            self.assertEqual(p2.wait(timeout=10), 0)

            # Both writes survived (zero lost updates), child2 completed strictly after child1 released!
            final_terms = hw.load_hotwords_table(paths["personal"], env=env, use_cache=False).terms
            self.assertIn("FromChild1", final_terms)
            self.assertIn("FromChild2", final_terms)
            ev_rows = [json.loads(ln) for ln in events_log.read_text().splitlines() if ln.strip()]
            t_rel = next(r["t"] for r in ev_rows if r["who"] == "child1_releasing")
            t_c2 = next(r["t"] for r in ev_rows if r["who"] == "child2_done")
            self.assertGreaterEqual(t_c2, t_rel)

            # Zero .lock files anywhere in app_home or real hotwords target on POSIX
            # (Windows acquire_dir_lock uses a sidecar .dir.lock file).
            if os.name != "nt":
                self.assertEqual(list(root.rglob("*.lock")), [])

            # Same-inode lock path (app_home == hotwords dir) must not self-deadlock
            same_dir = root / "same_inode"
            same_dir.mkdir(mode=0o700)
            with rs.review_and_hotwords_lock(same_dir, same_dir / "personal.txt", env=env):
                pass

    def test_multi_night_dreaming_four_state_apply_crash_recovery_and_defer_repropose(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("!PinOne\nExistingTerm\nOldStale\n", encoding="utf-8")
            initial_personal_bytes = paths["personal"].read_bytes()

            # Night 1 Dreaming verified delta
            v1_path = root / "v1.json"
            v1_path.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "window": {"from_ts": "2026-11-28T00:00:00+00:00", "to_ts": "2026-11-29T00:00:00+00:00", "hosts": ["mac"], "sources_covered": ["mac:agy"], "sources_incomplete": []},
                "verified_cursors": {"mac:agy": "2026-11-29T00:00:00+00:00"},
                "seen_events_delta": {"2026-11-28": ["111111111111"]},
                "proposal_items": [
                    {"op": "add_term", "canonical": "AlphaNew", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term", "multi_day"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": ["agy:mac:2026-11-28:aaaaaaaa"], "revert_refs": [], "independent_events": 2},
                    {"op": "add_alias", "canonical": "ExistingTerm", "wrong": "误听形一", "tier_hint": "aliased", "reason_codes": ["user_correction"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": ["agy:mac:2026-11-28:bbbbbbbb"], "revert_refs": [], "independent_events": 1},
                    {"op": "add_term", "canonical": "DeferMe", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": ["agy:mac:2026-11-28:cccccccc"], "revert_refs": [], "independent_events": 2},
                    {"op": "add_term", "canonical": "KeepPending", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": ["agy:mac:2026-11-28:dddddddd"], "revert_refs": [], "independent_events": 2},
                    {"op": "remove_term", "canonical": "OldStale", "wrong": "", "tier_hint": "plain", "reason_codes": ["budget_pressure_dormant"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 1},
                ],
                "watchlist_updates": [],
            }, ensure_ascii=False), encoding="utf-8")

            day1 = datetime.datetime(2026, 11, 29, 4, 0, tzinfo=datetime.timezone.utc)
            with mock.patch.dict(os.environ, env, clear=True):
                buf_cd = io.StringIO()
                with mock.patch("sys.stdout", buf_cd):
                    # Call CLI main to verify stdout privacy red line (zero terms printed!)
                    with mock.patch("review_state.utc_now", return_value=day1):
                        rc_cd = rc.main(["commit-dreaming", "--verified", str(v1_path)])
                self.assertEqual(rc_cd, 0)
            stdout_cd = buf_cd.getvalue()
            for secret_term in ("AlphaNew", "误听形一", "DeferMe", "KeepPending", "OldStale"):
                self.assertNotIn(secret_term, stdout_cd)
            # commit-dreaming MUST NOT touch personal.txt or create suppress.txt
            self.assertEqual(paths["personal"].read_bytes(), initial_personal_bytes)
            self.assertFalse(paths["suppress"].exists())

            st1, _ = rs.load_review_state(paths["review"])
            prop_id_n1 = st1["pending_proposal"]["proposal_id"]
            self.assertEqual(len(st1["pending_proposal"]["items"]), 5)

            # Night 2 Dreaming: merges into same proposal_id, adds a mutually exclusive conflict on OldStale (remove_term vs pin)
            v2_path = root / "v2.json"
            v2_path.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "window": {"from_ts": "2026-11-29T00:00:00+00:00", "to_ts": "2026-11-30T00:00:00+00:00", "hosts": ["mac", "wsl2"], "sources_covered": ["mac:agy", "wsl2:codex"], "sources_incomplete": []},
                "verified_cursors": {"mac:agy": "2026-11-30T00:00:00+00:00", "wsl2:codex": "2026-11-30T00:00:00+00:00"},
                "seen_events_delta": {"2026-11-29": ["222222222222"]},
                "proposal_items": [
                    {"op": "add_term", "canonical": "AlphaNew", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term", "cross_host"], "days": ["2026-11-29"], "hosts": ["wsl2"], "sources": ["codex"], "evidence_refs": ["codex:wsl2:2026-11-29:eeeeeeee"], "revert_refs": [], "independent_events": 1},
                    {"op": "pin", "canonical": "OldStale", "wrong": "", "tier_hint": "pinned", "reason_codes": ["user_correction"], "days": ["2026-11-29"], "hosts": ["wsl2"], "sources": ["codex"], "evidence_refs": [], "revert_refs": [], "independent_events": 1},
                    {"op": "unpin", "canonical": "PinOne", "wrong": "", "tier_hint": "plain", "reason_codes": ["budget_pressure_dormant"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 1},
                    {"op": "pin", "canonical": "PinOne", "wrong": "", "tier_hint": "pinned", "reason_codes": ["user_correction"], "days": ["2026-11-29"], "hosts": ["wsl2"], "sources": ["codex"], "evidence_refs": [], "revert_refs": [], "independent_events": 1},
                ],
                "watchlist_updates": [],
            }, ensure_ascii=False), encoding="utf-8")

            day2 = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)
            with mock.patch.dict(os.environ, env, clear=True):
                rc.run_commit_dreaming(verified_path=v2_path, now=day2)
            st2, _ = rs.load_review_state(paths["review"])
            self.assertEqual(st2["pending_proposal"]["proposal_id"], prop_id_n1)
            alpha_it = next(i for i in st2["pending_proposal"]["items"] if i["canonical"] == "AlphaNew")
            self.assertEqual(alpha_it["days"], ["2026-11-28", "2026-11-29"])
            self.assertEqual(alpha_it["hosts"], ["mac", "wsl2"])
            oldstale_items = [i for i in st2["pending_proposal"]["items"] if i["canonical"] == "OldStale"]
            self.assertEqual({i["op"] for i in oldstale_items}, {"remove_term", "pin"})
            self.assertTrue(all(i.get("conflict") is True for i in oldstale_items))

            # Verify side-by-side mutually exclusive ops preservation via real merge_pending_proposals calls
            dummy_p = hw.parse_hotwords_text("BetaTerm\n")
            conflict_prop, _ = rs.merge_pending_proposals(
                None,
                [
                    {"op": "remove_term", "canonical": "BetaTerm", "wrong": "", "reason_codes": ["budget_pressure_dormant"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": []},
                    {"op": "add_term", "canonical": "BetaTerm", "wrong": "", "tier_hint": "pinned", "reason_codes": ["user_correction"], "days": ["2026-11-30"], "hosts": ["wsl2"], "sources": ["codex"], "evidence_refs": [], "revert_refs": []},
                ],
                window_info={}, personal_table=dummy_p, suppress_table=None, watchlist={}, now_dt=day2, today_ymd="2026-11-30",
            )
            assert conflict_prop is not None
            self.assertEqual({i["op"] for i in conflict_prop["items"]}, {"remove_term", "pin"})
            self.assertTrue(all(i.get("conflict") is True for i in conflict_prop["items"]))

            # Existing proposal has remove_term on BetaTerm; night 2 proposes add_alias + reposition -> all marked conflict
            conflict_prop2, _ = rs.merge_pending_proposals(
                {"proposal_id": "keep-id", "created_at": "2026-11-29T00:00:00+00:00", "updated_at": "2026-11-29T00:00:00+00:00", "window": {}, "items": [
                    {"id": "p1", "op": "remove_term", "canonical": "BetaTerm", "wrong": "", "tier_hint": "plain", "reason_codes": ["budget_pressure_dormant"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 1, "first_proposed_at": "2026-11-29T00:00:00+00:00"},
                ]},
                [
                    {"op": "add_alias", "canonical": "BetaTerm", "wrong": "贝塔误听", "reason_codes": ["user_correction"], "days": ["2026-11-30"], "hosts": ["wsl2"], "sources": ["codex"], "evidence_refs": [], "revert_refs": []},
                    {"op": "reposition", "canonical": "BetaTerm", "wrong": "", "reason_codes": ["budget_pressure_dormant"], "days": ["2026-11-30"], "hosts": ["wsl2"], "sources": ["codex"], "evidence_refs": [], "revert_refs": []},
                ],
                window_info={}, personal_table=dummy_p, suppress_table=None, watchlist={}, now_dt=day2, today_ymd="2026-11-30",
            )
            assert conflict_prop2 is not None
            self.assertEqual(conflict_prop2["proposal_id"], "keep-id")
            self.assertEqual({i["op"] for i in conflict_prop2["items"]}, {"remove_term", "add_alias", "reposition"})
            self.assertTrue(all(i.get("conflict") is True for i in conflict_prop2["items"]))

            # show-pending live reconciliation & deterministic Chinese rendering
            with mock.patch.dict(os.environ, env, clear=True):
                pending_view = rc.run_show_pending()
            self.assertTrue(pending_view["has_pending"])
            self.assertEqual(len(pending_view["validation"]["baseline_diff"]["stage1"]), 6)
            by_canon = {i["canonical"]: i for i in pending_view["items"]}
            self.assertIn("跨多台主机语料复现", by_canon["AlphaNew"]["rendered_reason"])

            # Inject failure in Step 2 (suppress.txt write raises ENOSPC) after Step 1 (personal.txt) succeeds!
            decisions = {
                "decisions": {
                    by_canon["AlphaNew"]["id"]: "accept",
                    by_canon["ExistingTerm"]["id"]: "reject",  # targeted alias suppress: ExistingTerm <- 误听形一
                    by_canon["DeferMe"]["id"]: "defer",
                    by_canon["KeepPending"]["id"]: "undecided",
                }
            }
            real_replace = hwe.replace_hotwords_file_if_unchanged

            def _fail_on_suppress(target, *a, **kw):
                if Path(target).name == "suppress.txt":
                    raise OSError(errno.ENOSPC, "No space left on device")
                return real_replace(target, *a, **kw)

            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(rc, "replace_hotwords_file_if_unchanged", side_effect=_fail_on_suppress):
                    with self.assertRaises(OSError):
                        rc.run_apply(decisions_payload=decisions, now=day2)

            # Verify partial crash state: personal.txt has AlphaNew, suppress.txt does NOT exist, review state still has pending
            self.assertIn("AlphaNew", paths["personal"].read_text(encoding="utf-8"))
            self.assertFalse(paths["suppress"].exists())
            st_mid, _ = rs.load_review_state(paths["review"])
            self.assertTrue(any(i["canonical"] == "AlphaNew" for i in st_mid["pending_proposal"]["items"]))

            # Retry SAME apply after transient failure clears -> idempotent reconciliation skips AlphaNew, writes suppress.txt, updates review state!
            with mock.patch.dict(os.environ, env, clear=True):
                res_apply = rc.run_apply(decisions_payload=decisions, now=day2)
            self.assertTrue(res_apply["ok"])
            self.assertFalse(res_apply["applied_personal"])  # AlphaNew already present on disk!
            self.assertTrue(res_apply["applied_suppress"])
            self.assertIn(by_canon["AlphaNew"]["id"], res_apply["skipped_already_applied"])
            self.assertEqual(paths["personal"].read_text(encoding="utf-8").count("AlphaNew"), 1)
            self.assertIn("ExistingTerm <- 误听形一", paths["suppress"].read_text(encoding="utf-8"))

            st_post, _ = rs.load_review_state(paths["review"])
            # KeepPending stays in pending_proposal; AlphaNew stamped in term_first_known; DeferMe in watchlist with 14d cooldown
            rem_canons = [i["canonical"] for i in st_post["pending_proposal"]["items"]]
            self.assertIn("KeepPending", rem_canons)
            self.assertNotIn("AlphaNew", rem_canons)
            self.assertNotIn("DeferMe", rem_canons)
            self.assertEqual(st_post["term_first_known"]["alphanew"], "2026-11-30")
            defer_key = rs.make_watchlist_key("term", "DeferMe")
            self.assertEqual(st_post["watchlist"][defer_key]["deferred_at"], "2026-11-30")
            self.assertEqual(st_post["watchlist"][defer_key]["deferred_until"], "2026-12-14")

            # Verify defer cooldown gating:
            # 1) Before deferred_until (2026-12-10) -> blocked even with new day
            self.assertFalse(rs.can_repropose_deferred(
                {**st_post["watchlist"][defer_key], "days": ["2026-11-28", "2026-12-05"]}, today_ymd="2026-12-10"
            ))
            # 2) After deferred_until (2026-12-16) WITHOUT new day > deferred_at -> STILL blocked!
            self.assertFalse(rs.can_repropose_deferred(
                st_post["watchlist"][defer_key], today_ymd="2026-12-16"
            ))
            # 3) After deferred_until (2026-12-16) WITH new independent day > deferred_at -> re-proposed!
            v3_path = root / "v3.json"
            v3_path.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "window": {"from_ts": "2026-12-15T00:00:00+00:00", "to_ts": "2026-12-16T00:00:00+00:00", "hosts": ["mac"], "sources_covered": ["mac:agy"], "sources_incomplete": []},
                "verified_cursors": {"mac:agy": "2026-12-16T00:00:00+00:00"},
                "seen_events_delta": {"2026-12-15": ["333333333333"]},
                "proposal_items": [
                    {"op": "add_term", "canonical": "DeferMe", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term", "multi_day"], "days": ["2026-12-15"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": ["agy:mac:2026-12-15:99999999"], "revert_refs": [], "independent_events": 2},
                ],
                "watchlist_updates": [],
            }, ensure_ascii=False), encoding="utf-8")
            day_after_defer = datetime.datetime(2026, 12, 16, 4, 0, tzinfo=datetime.timezone.utc)
            with mock.patch.dict(os.environ, env, clear=True):
                rc.run_commit_dreaming(verified_path=v3_path, now=day_after_defer)
            st_reprop, _ = rs.load_review_state(paths["review"])
            self.assertIn("DeferMe", [i["canonical"] for i in st_reprop["pending_proposal"]["items"]])

            # Concurrent external edit detection on apply
            with mock.patch.dict(os.environ, env, clear=True):
                view_before = rc.run_show_pending()
                kp_id = next(i["id"] for i in view_before["items"] if i["canonical"] == "KeepPending")
                paths["personal"].write_text(paths["personal"].read_text(encoding="utf-8") + "ExternalManual\n", encoding="utf-8")
                with self.assertRaises(hwe.HotwordsConcurrentEditError):
                    rc.run_apply(decisions_payload={
                        "decisions": {kp_id: "accept"},
                        "expected_personal_sha256": view_before["personal_sha256"],
                    })


class TestDormantScanGuardrails(unittest.TestCase):
    def test_three_guardrails_and_coverage_gap_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text(
                "!PinnedOld\n"
                "KeepForever # keep 重要专名\n"
                "张明 # 家人\n"
                "NewTermRecent\n"
                "ActiveByAlias <- 别名命中\n"
                "TrueDormantOld\n",
                encoding="utf-8",
            )
            # Seed term_first_known: all old (100 days ago) except NewTermRecent (20 days ago)
            state = rs.empty_review_state()
            state["term_first_known"] = {
                "pinnedold": "2026-08-01",
                "keepforever": "2026-08-01",
                "张明": "2026-08-01",
                "newtermrecent": "2026-11-10",
                "activebyalias": "2026-08-01",
                "truedormantold": "2026-08-01",
            }
            rs.atomic_write_review_state(paths["review"], state)

            # One clean transcript hitting ActiveByAlias via alias, plus one Bailian dirty loop listing TrueDormantOld (must NOT count!)
            dirty_loop = "、".join(["TrueDormantOld"] + [f"PadTerm{i:02d}" for i in range(40)])
            _write_transcripts_fixture(paths["transcripts"], "2026-11", [
                {"ts": "2026-11-25T10:00:00Z", "mode": "general", "draft": "测试 别名命中 功能", "final": "测试 别名命中 功能"},
                {"ts": "2026-11-26T10:00:00Z", "mode": "general", "draft": dirty_loop, "final": dirty_loop},
            ])

            with mock.patch.dict(os.environ, env, clear=True):
                res = rc.run_dormant_scan(days=90, min_age_days=60, host_label="mac", today_override="2026-11-30")

            self.assertFalse(res["coverage_insufficient"])
            self.assertEqual(res["counts"]["active"], 1)  # ActiveByAlias
            self.assertEqual([x["term"] for x in res["protected_new"]], ["NewTermRecent"])
            self.assertEqual([x["term"] for x in res["protected_keep"]], ["KeepForever"])
            self.assertEqual([x["term"] for x in res["confirm_only_pinned"]], ["PinnedOld"])
            self.assertEqual(res["confirm_only_pinned"][0]["suggested_action"], "confirm_only")
            self.assertEqual([x["term"] for x in res["confirm_only_personal_life"]], ["张明"])
            self.assertEqual(res["confirm_only_personal_life"][0]["suggested_action"], "confirm_only")
            self.assertEqual([x["term"] for x in res["dormant_candidates"]], ["TrueDormantOld"])
            self.assertEqual(res["dormant_candidates"][0]["suggested_action"], "reposition_or_remove")

            # Missing expected host 'wsl2' -> coverage_insufficient downgrades dormant candidate to hold!
            with mock.patch.dict(os.environ, env, clear=True):
                res_gap = rc.run_dormant_scan(
                    days=90, min_age_days=60, host_label="mac",
                    expected_hosts=["mac", "wsl2"], today_override="2026-11-30",
                )
            self.assertTrue(res_gap["coverage_insufficient"])
            self.assertIn("missing_host:wsl2", res_gap["coverage_gaps"])
            self.assertEqual(res_gap["dormant_candidates"][0]["suggested_action"], "insufficient_coverage_hold")


class TestEdgeCasesAndStrictGates(unittest.TestCase):
    def test_suppress_unreadable_fail_closed_and_unverified_batch_blocks_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\n", encoding="utf-8")
            # Symlink suppress.txt -> fail-closed across prepare / show-pending / commit-dreaming
            ext = root / "ext_sup.txt"
            ext.write_text("Noise\n", encoding="utf-8")
            can_symlink = True
            try:
                os.symlink(ext, paths["suppress"])
            except OSError as exc:
                if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                    can_symlink = False
                else:
                    raise
            if can_symlink:
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(rs.ReviewStateError):
                        rc.run_prepare(host_label="mac", work_dir=root / "w1")
                    with self.assertRaises(rs.ReviewStateError):
                        rc.run_show_pending()

                # Replace with valid suppress.txt, break AGY DB (status="error") so agy cursor never advances
                paths["suppress"].unlink()
            paths["suppress"].write_text("BlockedTerm\n", encoding="utf-8")
            (paths["agy"] / "brain").mkdir(parents=True, exist_ok=True)  # missing sqlite db -> status="error"
            _write_transcripts_fixture(paths["transcripts"], "2026-11", [
                {"ts": "2026-11-29T10:00:00Z", "id": "tr-1", "mode": "general", "draft": "测试 BlockedTerm 与 SafeTerm", "final": "测试 BlockedTerm 与 SafeTerm"},
                {"ts": "2026-11-30T10:00:00Z", "id": "tr-2", "mode": "general", "draft": "再次测试 SafeTerm", "final": "再次测试 SafeTerm"},
            ])
            w2 = root / "w2"
            with mock.patch.dict(os.environ, env, clear=True):
                prep = rc.run_prepare(
                    host_label="mac",
                    since_ts="2026-11-28T00:00:00Z",
                    until_ts="2026-11-30T23:59:59Z",
                    work_dir=w2,
                )
            manifest = json.loads((w2 / "manifest.json").read_text(encoding="utf-8"))
            self.assertIn("mac:agy", manifest["window"]["sources_incomplete"])
            self.assertNotIn("mac:agy", manifest["proposed_cursors"])
            self.assertIn("mac:transcripts", manifest["proposed_cursors"])

            # Verify with missing batch_id -> unverified_batches non-empty -> commit-dreaming refuses!
            cands_unver = w2 / "cands_missing_batch.json"
            cands_unver.write_text(json.dumps({"candidates": []}), encoding="utf-8")
            with mock.patch.dict(os.environ, env, clear=True):
                v_un = rc.run_verify(manifest_path=Path(prep["manifest_file"]), candidate_paths=[cands_unver])
                self.assertFalse(v_un["ok"])
                self.assertEqual(v_un["unverified_batches"], ["batch_001"])
                self.assertEqual(v_un["verified_sources"], [])
                with self.assertRaises(rs.ReviewStateError):
                    rc.run_commit_dreaming(verified_path=Path(v_un["verified_file"]))

            # Now verify properly with batch_001 + suppressed candidate rejected
            eids = list(json.loads((w2 / "events_index.json").read_text(encoding="utf-8")).keys())
            cands_ok = w2 / "cands_ok.json"
            cands_ok.write_text(json.dumps({
                "batch_id": "batch_001",
                "candidates": [
                    {"op": "add_term", "canonical": "BlockedTerm", "reason_codes": ["semantic_domain_term"], "cited_event_ids": eids},
                    {"op": "add_term", "canonical": "SafeTerm", "reason_codes": ["semantic_domain_term"], "cited_event_ids": eids},
                ],
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, env, clear=True):
                v_ok = rc.run_verify(manifest_path=Path(prep["manifest_file"]), candidate_paths=[cands_ok])
                self.assertTrue(v_ok["ok"])
                self.assertEqual(v_ok["proposal_count"], 1)
                self.assertEqual(v_ok["rejected_count"], 1)
                self.assertEqual(v_ok["verified_sources"], ["mac:transcripts"])

                # Manual interactive cancel -> writes nothing, advances no cursor
                res_cancel = rc.run_apply(
                    decisions_payload={"decisions": {"p1": "undecided"}, "cancel": True},
                    verified_path=Path(v_ok["verified_file"]),
                )
                self.assertTrue(res_cancel["cancelled"])
                self.assertFalse(paths["review"].exists())

                # Manual interactive apply -> updates personal.txt, advances cursor, sets term_first_known
                res_manual = rc.run_apply(
                    decisions_payload={"decisions": {"p1": "accept"}},
                    verified_path=Path(v_ok["verified_file"]),
                )
                self.assertTrue(res_manual["applied_personal"])
                st_m, _ = rs.load_review_state(paths["review"])
                self.assertIn("mac:transcripts", st_m["cursors"])
                self.assertNotIn("mac:agy", st_m["cursors"])
                self.assertIn("safeterm", st_m["term_first_known"])

    def test_tier2_same_host_isolation_and_ambiguous_uncertain_match(self) -> None:
        personal_table = hw.parse_hotwords_text("")
        # Transcript on mac WITHOUT raw_session_id must NOT pair with wsl2 turn, and ambiguous mac turns -> uncertain_match
        hosts_data = [
            {
                "host": "mac",
                "transcripts": {
                    "review_events": [
                        {
                            "event_kind": "transcript", "host": "mac", "source": "transcripts",
                            "stable_event_id": "t-cross", "ts_iso": "2026-11-29T10:00:00+00:00",
                            "ts_precision": "exact", "ymd": "2026-11-29", "mode": "agent", "agent": "",
                            "raw_session_id": "", "session_id": "tr:mac:2026-11-29:agent", "project": "voice:agent",
                            "draft": "这是一句跨主机无会话标的独立语音测试", "final": "这是一句跨主机无会话标的独立语音测试",
                            "text": "这是一句跨主机无会话标的独立语音测试",
                        },
                        {
                            "event_kind": "transcript", "host": "mac", "source": "transcripts",
                            "stable_event_id": "t-ambig", "ts_iso": "2026-11-29T11:00:00+00:00",
                            "ts_precision": "exact", "ymd": "2026-11-29", "mode": "agent", "agent": "",
                            "raw_session_id": "", "session_id": "tr:mac:2026-11-29:agent", "project": "voice:agent",
                            "draft": "这是一句本机重复出现的模糊测试语句", "final": "这是一句本机重复出现的模糊测试语句",
                            "text": "这是一句本机重复出现的模糊测试语句",
                        },
                    ],
                },
                "codex": {
                    "review_events": [
                        {
                            "event_kind": "session_turn", "host": "mac", "source": "codex", "agent": "codex",
                            "raw_session_id": "m1", "session_id": "codex:mac:m1", "turn_seq": 0, "turn_id": "codex:mac:m1#t0",
                            "stable_event_id": "m1#t0", "ts_iso": "2026-11-29T11:01:00+00:00", "ts_precision": "exact",
                            "ymd": "2026-11-29", "project": "p", "text": "这是一句本机重复出现的模糊测试语句",
                            "raw_text": "这是一句本机重复出现的模糊测试语句", "last_assistant_reply": "",
                            "user_correction_signals": [], "assistant_echo_signals": [], "readonly_context": False, "in_window": True,
                        },
                        {
                            "event_kind": "session_turn", "host": "mac", "source": "codex", "agent": "codex",
                            "raw_session_id": "m2", "session_id": "codex:mac:m2", "turn_seq": 0, "turn_id": "codex:mac:m2#t0",
                            "stable_event_id": "m2#t0", "ts_iso": "2026-11-29T11:02:00+00:00", "ts_precision": "exact",
                            "ymd": "2026-11-29", "project": "p", "text": "这是一句本机重复出现的模糊测试语句",
                            "raw_text": "这是一句本机重复出现的模糊测试语句", "last_assistant_reply": "",
                            "user_correction_signals": [], "assistant_echo_signals": [], "readonly_context": False, "in_window": True,
                        },
                    ],
                },
            },
            {
                "host": "wsl2",
                "transcripts": {"review_events": []},
                "codex": {
                    "review_events": [
                        {
                            "event_kind": "session_turn", "host": "wsl2", "source": "codex", "agent": "codex",
                            "raw_session_id": "w1", "session_id": "codex:wsl2:w1", "turn_seq": 0, "turn_id": "codex:wsl2:w1#t0",
                            "stable_event_id": "w1#t0", "ts_iso": "2026-11-29T10:01:00+00:00", "ts_precision": "exact",
                            "ymd": "2026-11-29", "project": "p", "text": "这是一句跨主机无会话标的独立语音测试",
                            "raw_text": "这是一句跨主机无会话标的独立语音测试", "last_assistant_reply": "",
                            "user_correction_signals": [], "assistant_echo_signals": [], "readonly_context": False, "in_window": True,
                        },
                    ],
                },
            },
        ]
        logical, _, dstats = rc.deduplicate_and_align_events(hosts_data, personal_table=personal_table, seen_events={})
        self.assertEqual(dstats["tier2_matches"], 0)
        self.assertEqual(dstats["uncertain_matches"], 1)
        self.assertEqual(len(logical), 5)  # none force-merged
        ambig = next(e for e in logical if e["event_kind"] == "transcript" and "模糊测试" in e["text"])
        self.assertTrue(ambig["uncertain_match"])

    def test_proposal_40_cap_overflow_watchlist_decay_partial_diff_and_seen_overflow(self) -> None:
        now_dt = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)
        # 1. Pending proposal 40-item cap demotes 5 overflow items into watchlist
        items_45 = [
            {
                "op": "add_term", "canonical": f"OverflowTerm{i:02d}", "wrong": "",
                "tier_hint": "plain", "reason_codes": ["semantic_domain_term"],
                "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"],
                "evidence_refs": [f"agy:mac:2026-11-29:{i:08x}"], "revert_refs": [],
                "independent_events": 100 - i,
            }
            for i in range(45)
        ]
        wl: dict = {}
        prop, wl = rs.merge_pending_proposals(
            None, items_45, window_info={}, personal_table=hw.parse_hotwords_text(""),
            suppress_table=None, watchlist=wl, now_dt=now_dt, today_ymd="2026-11-30",
        )
        assert prop is not None
        self.assertEqual(len(prop["items"]), rs.PENDING_PROPOSAL_MAX_ITEMS)
        self.assertEqual(len(wl), 5)

        # 2. Watchlist 60-day decay drops weak old entry but keeps strong (>=3 days) and active defer
        wl_decay: dict = {}
        k_weak = rs.upsert_watchlist_entry(wl_decay, kind="term", canonical="OldWeak", days=["2026-09-01"], today_ymd="2026-11-30")
        k_strong = rs.upsert_watchlist_entry(wl_decay, kind="term", canonical="OldStrong", days=["2026-08-20", "2026-08-25", "2026-09-01"], today_ymd="2026-11-30")
        k_def = rs.upsert_watchlist_entry(wl_decay, kind="term", canonical="OldDeferred", days=["2026-09-01"], deferred_at="2026-11-20", deferred_until="2026-12-04", today_ymd="2026-11-30")
        pruned = rs.reconcile_and_prune_watchlist(wl_decay, hw.parse_hotwords_text(""), hw.parse_suppress_text(""), today_ymd="2026-11-30")
        self.assertNotIn(k_weak, pruned)
        self.assertIn(k_strong, pruned)
        self.assertIn(k_def, pruned)

        # 3. Protected recent seen_events exceeding 20,000 hard cap raises SeenEventsOverflowError
        huge_recent = {"2026-11-30": [f"{i:012x}" for i in range(rs.SEEN_EVENTS_MAX_TOTAL + 1)]}
        with self.assertRaises(rs.SeenEventsOverflowError):
            rs.merge_and_prune_seen_events({}, huge_recent, today_ymd="2026-11-30")

        # 4. Partial selection recomputes subset projection diff accurately
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("BaseTerm\n", encoding="utf-8")
            st = rs.empty_review_state(now=now_dt)
            st["pending_proposal"] = {
                "proposal_id": "sub-1", "created_at": "2026-11-30T00:00:00+00:00", "updated_at": "2026-11-30T00:00:00+00:00",
                "window": {"from_ts": "2026-11-29T00:00:00+00:00", "to_ts": "2026-11-30T00:00:00+00:00", "hosts": ["mac"], "sources_covered": ["mac:agy"], "sources_incomplete": []},
                "items": [
                    {"id": "p1", "op": "add_term", "canonical": "OnlySelected", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                    {"id": "p2", "op": "add_term", "canonical": "NotSelected", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                ],
            }
            rs.atomic_write_review_state(paths["review"], st)
            with mock.patch.dict(os.environ, env, clear=True):
                # Human show-pending renders cleanly
                buf_sp = io.StringIO()
                with mock.patch("sys.stdout", buf_sp):
                    self.assertEqual(rc.main(["show-pending"]), 0)
                self.assertIn("待审热词提案 sub-1", buf_sp.getvalue())

                # Apply ONLY p1 -> subset projection diff includes OnlySelected and NOT NotSelected
                res_sub = rc.run_apply(decisions_payload={"decisions": {"p1": "accept", "p2": "undecided"}}, now=now_dt)
                s2_in = res_sub["validation"]["baseline_diff"]["stage2"]["newly_kept"]
                self.assertEqual(s2_in, ["OnlySelected"])
                self.assertEqual(res_sub["remaining_pending_count"], 1)


class TestColdReviewP1Regressions(unittest.TestCase):
    def test_p1_1_apply_verified_blocks_disk_pending_proposal_id_and_monotonic_ids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("BaseTerm\n", encoding="utf-8")
            now_dt = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)

            # Seed existing pending_proposal with p1, p2
            st = rs.empty_review_state(now=now_dt)
            st["pending_proposal"] = {
                "proposal_id": "prop-disk-1",
                "created_at": "2026-11-29T04:00:00+00:00",
                "updated_at": "2026-11-29T04:00:00+00:00",
                "next_item_seq": 3,
                "window": {"from_ts": "2026-11-28T00:00:00+00:00", "to_ts": "2026-11-29T00:00:00+00:00", "hosts": ["mac"], "sources_covered": ["mac:agy"], "sources_incomplete": []},
                "items": [
                    {"id": "p1", "op": "add_term", "canonical": "DiskTermOne", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-29T04:00:00+00:00"},
                    {"id": "p2", "op": "add_term", "canonical": "DiskTermTwo", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-29T04:00:00+00:00"},
                ],
            }
            rs.atomic_write_review_state(paths["review"], st)

            # 1. Passing --verified when disk already has pending_proposal MUST be rejected (no cross-targeting!)
            v_manual = root / "manual_v.json"
            v_manual.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "window": {}, "verified_cursors": {}, "seen_events_delta": {},
                "proposal_items": [
                    {"op": "add_term", "canonical": "ManualTerm", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2},
                ],
                "watchlist_updates": [],
            }), encoding="utf-8")
            with self.assertRaises(rs.ReviewStateError):
                rc.run_apply(
                    decisions_payload={"decisions": {"p1": "accept"}},
                    verified_path=v_manual,
                    now=now_dt,
                    env=env,
                )
            self.assertNotIn("DiskTermOne", paths["personal"].read_text(encoding="utf-8"))

            # 2. Stale proposal_id in decisions payload -> HotwordsConcurrentEditError
            with self.assertRaises(hwe.HotwordsConcurrentEditError):
                rc.run_apply(
                    decisions_payload={"proposal_id": "prop-stale", "decisions": {"p1": "accept"}},
                    now=now_dt,
                    env=env,
                )

            # 3. Lock-time item identity change (p1 swapped to a different term concurrently) -> HotwordsConcurrentEditError
            real_load_for_commit = rc._load_review_state_for_commit
            call_count = [0]

            def _swap_p1_inside_lock(rpath, **kw):
                call_count[0] += 1
                state_ret, existed_ret = real_load_for_commit(rpath, **kw)
                if call_count[0] >= 2:
                    mutated = json.loads(json.dumps(state_ret))
                    mutated["pending_proposal"]["items"][0]["canonical"] = "HijackedOtherTerm"
                    return mutated, existed_ret
                return state_ret, existed_ret

            with mock.patch.object(rc, "_load_review_state_for_commit", side_effect=_swap_p1_inside_lock):
                with self.assertRaises(hwe.HotwordsConcurrentEditError):
                    rc.run_apply(
                        decisions_payload={"proposal_id": "prop-disk-1", "decisions": {"p1": "accept"}},
                        now=now_dt,
                        env=env,
                    )

            # 4. Monotonic _next_item_id: consume p1, then merge a new item -> MUST mint p3 (never reuse p1!)
            rc.run_apply(
                decisions_payload={"proposal_id": "prop-disk-1", "decisions": {"p1": "accept", "p2": "undecided"}},
                now=now_dt,
                env=env,
            )
            st_after_p1, _ = rs.load_review_state(paths["review"])
            self.assertEqual([i["id"] for i in st_after_p1["pending_proposal"]["items"]], ["p2"])
            self.assertEqual(st_after_p1["pending_proposal"]["next_item_seq"], 3)

            merged_prop, _ = rs.merge_pending_proposals(
                st_after_p1["pending_proposal"],
                [{"op": "add_term", "canonical": "BrandNewTerm", "wrong": "", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-30"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": []}],
                window_info={}, personal_table=hw.load_hotwords_table(paths["personal"], env=env, use_cache=False),
                suppress_table=None, watchlist={}, now_dt=now_dt, today_ymd="2026-11-30",
            )
            assert merged_prop is not None
            self.assertEqual([i["id"] for i in merged_prop["items"]], ["p2", "p3"])
            self.assertEqual(merged_prop["next_item_seq"], 4)

    def test_p1_2_failed_verified_delta_rejected_and_intra_batch_5_alias_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\n", encoding="utf-8")

            # 1. commit-dreaming and apply refuse ok=False or projection_ok=False
            for bad_flags in ({"ok": False, "projection_ok": True}, {"ok": True, "projection_ok": False}):
                bad_v = root / f"bad_{bad_flags['ok']}_{bad_flags['projection_ok']}.json"
                bad_v.write_text(json.dumps({
                    "schema_version": 1, **bad_flags, "unverified_batches": [],
                    "window": {}, "verified_cursors": {"mac:agy": "2026-11-30T00:00:00+00:00"},
                    "seen_events_delta": {}, "proposal_items": [], "watchlist_updates": [],
                }), encoding="utf-8")
                with self.assertRaises(rs.ReviewStateError):
                    rc.run_commit_dreaming(verified_path=bad_v, env=env)
                with self.assertRaises(rs.ReviewStateError):
                    rc.run_apply(decisions_payload={"decisions": {}}, verified_path=bad_v, env=env)
            self.assertFalse(paths["review"].exists())

            # 2. Single verify batch proposing 6 aliases for Codex -> first 5 accepted, 6th individually rejected!
            work_dir = root / "work_6al"
            work_dir.mkdir(mode=0o700)
            wrongs = ["考代克斯", "扣代克斯", "科代克斯", "口代克斯", "卡代克斯", "库代克斯"]
            ev_idx = {}
            for i, w in enumerate(wrongs):
                ev_idx[f"e{i+1}"] = {
                    "event_id": f"e{i+1}", "batch_id": "batch_001", "event_kind": "session_turn",
                    "host": "mac", "source": "agy", "hosts": ["mac"], "sources": ["agy"],
                    "host_sources": [["mac", "agy"]], "ymd": "2026-11-29", "session_id": "agy:mac:s1",
                    "turn_seq": i, "evidence_ref": f"agy:mac:2026-11-29:{i:08x}",
                    "submitted_user": f"不是{w}，是 Codex", "text": f"不是{w}，是 Codex",
                    "transcript_pairs": [], "user_correction_signals": ["不是"], "assistant_echo_signals": [],
                }
            ev_idx_p = work_dir / "events_index.json"
            ev_idx_p.write_text(json.dumps(ev_idx, ensure_ascii=False), encoding="utf-8")
            man_p = work_dir / "manifest.json"
            man_p.write_text(json.dumps({
                "schema_version": 1, "work_dir": str(work_dir), "events_index_file": str(ev_idx_p),
                "window": {"from_ts": "2026-11-28T00:00:00+00:00", "to_ts": "2026-11-29T23:59:59+00:00"},
                "sources_status": {"mac:agy": {"status": "ok"}},
                "proposed_cursors": {"mac:agy": "2026-11-29T23:59:59+00:00"},
                "seen_events_delta": {},
                "batches": [{"batch_id": "batch_001", "touched_sources": ["mac:agy"]}],
            }), encoding="utf-8")
            cands_p = work_dir / "cands.json"
            cands_p.write_text(json.dumps({
                "batch_id": "batch_001",
                "candidates": [
                    {
                        "op": "add_alias", "canonical": "Codex", "wrong": w,
                        "reason_codes": ["user_correction"], "cited_event_ids": [f"e{i+1}"],
                    }
                    for i, w in enumerate(wrongs)
                ],
            }, ensure_ascii=False), encoding="utf-8")

            ver = rc.run_verify(manifest_path=man_p, candidate_paths=[cands_p], env=env)
            self.assertTrue(ver["ok"])
            self.assertTrue(ver["projection_ok"])
            self.assertEqual(ver["proposal_count"], hw.MAX_HOTWORD_ALIASES)
            self.assertEqual(ver["rejected_count"], 1)
            vdata = json.loads(Path(ver["verified_file"]).read_text(encoding="utf-8"))
            self.assertEqual(vdata["rejected_candidates"][0]["reason"], "alias_limit_exceeded")
            self.assertEqual(vdata["rejected_candidates"][0]["wrong"], wrongs[5])

    def test_p1_3_remote_window_validation_cursor_cap_and_no_cartesian_touched_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\n", encoding="utf-8")

            # Seed existing cursor for wsl2:codex at 2026-11-28T12:00:00+00:00 -> required_since = 2026-11-26T12:00:00+00:00
            st = rs.empty_review_state()
            st["cursors"]["wsl2:codex"] = "2026-11-28T12:00:00+00:00"
            st["cursors"]["mac:transcripts"] = "2026-11-28T12:00:00+00:00"
            rs.atomic_write_review_state(paths["review"], st)

            # Mac has 1 transcript paired across hosts with WSL2 codex session
            _write_transcripts_fixture(paths["transcripts"], "2026-11", [
                {
                    "ts": "2026-11-29T10:00:00Z", "id": "tr-mac-1",
                    "mode": "agent", "agent": "codex", "agent_session_id": "ssh-cart",
                    "draft": "验证 跨主机笛卡尔积 修复", "final": "验证 跨主机笛卡尔积 修复",
                    "refiner_fallback": False,
                },
            ])

            # Case A: Remote JSON with window gap (since_ts = 2026-11-29T00:00:00Z > required 2026-11-26T12:00:00Z)
            rem_gap = root / "wsl2_gap.json"
            rem_gap.write_text(json.dumps({
                "host": "wsl2",
                "window": {"since_ts": "2026-11-29T00:00:00+00:00", "until_ts": "2026-11-29T18:00:00+00:00"},
                "sources": {"codex": {"status": "ok"}, "transcripts": {"status": "absent"}, "claude": {"status": "absent"}, "agy": {"status": "absent"}},
                "codex": {"status": "ok", "review_events": []},
                "transcripts": {"status": "absent", "review_events": []},
            }), encoding="utf-8")
            prep_gap = rc.run_prepare(
                host_label="mac",
                merge_json_paths=[rem_gap],
                until_ts="2026-11-29T23:59:59+00:00",
                work_dir=root / "w_gap",
                env=env,
            )
            man_gap = json.loads(Path(prep_gap["manifest_file"]).read_text(encoding="utf-8"))
            self.assertIn("wsl2:codex", man_gap["window"]["sources_incomplete"])
            self.assertNotIn("wsl2:codex", man_gap["proposed_cursors"])

            # Case B: Remote JSON covers required_since, ends EARLIER than local_until (18:00 < 23:59:59),
            # and pairs cross-host with Mac transcript -> cursor capped at 18:00 & zero phantom sources!
            rem_ok = root / "wsl2_ok.json"
            rem_ok.write_text(json.dumps({
                "host": "wsl2",
                "window": {"since_ts": "2026-11-26T00:00:00+00:00", "until_ts": "2026-11-29T18:00:00+00:00"},
                "sources": {"codex": {"status": "ok"}, "transcripts": {"status": "absent"}, "claude": {"status": "absent"}, "agy": {"status": "absent"}},
                "codex": {
                    "status": "ok",
                    "review_events": [
                        {
                            "event_kind": "session_turn", "host": "wsl2", "source": "codex", "agent": "codex",
                            "raw_session_id": "ssh-cart", "session_id": "codex:wsl2:ssh-cart",
                            "turn_seq": 0, "turn_id": "codex:wsl2:ssh-cart#t0", "stable_event_id": "ssh-cart#t0",
                            "ts_iso": "2026-11-29T10:01:00+00:00", "ts_precision": "exact", "ymd": "2026-11-29",
                            "project": "demo", "text": "验证 跨主机笛卡尔积 修复", "raw_text": "验证 跨主机笛卡尔积 修复",
                            "last_assistant_reply": "", "user_correction_signals": [], "assistant_echo_signals": [],
                            "readonly_context": False, "in_window": True,
                        },
                        # Stale event older than cursor - 48h must be filtered out!
                        {
                            "event_kind": "session_turn", "host": "wsl2", "source": "codex", "agent": "codex",
                            "raw_session_id": "old-sess", "session_id": "codex:wsl2:old-sess",
                            "turn_seq": 0, "turn_id": "codex:wsl2:old-sess#t0", "stable_event_id": "old-sess#t0",
                            "ts_iso": "2026-11-26T01:00:00+00:00", "ts_precision": "exact", "ymd": "2026-11-26",
                            "project": "demo", "text": "超过回退窗口的旧事件应当被过滤", "raw_text": "超过回退窗口的旧事件应当被过滤",
                            "last_assistant_reply": "", "user_correction_signals": [], "assistant_echo_signals": [],
                            "readonly_context": False, "in_window": True,
                        },
                    ],
                },
                "transcripts": {"status": "absent", "review_events": []},
            }, ensure_ascii=False), encoding="utf-8")
            prep_ok = rc.run_prepare(
                host_label="mac",
                merge_json_paths=[rem_ok],
                until_ts="2026-11-29T23:59:59+00:00",
                work_dir=root / "w_ok",
                env=env,
            )
            man_ok = json.loads(Path(prep_ok["manifest_file"]).read_text(encoding="utf-8"))
            self.assertEqual(man_ok["proposed_cursors"]["wsl2:codex"], "2026-11-29T18:00:00+00:00")
            self.assertEqual(man_ok["proposed_cursors"]["mac:transcripts"], "2026-11-29T23:59:59+00:00")
            self.assertEqual(man_ok["event_count"], 1)  # stale remote event filtered out
            touched = man_ok["batches"][0]["touched_sources"]
            self.assertEqual(touched, ["mac:transcripts", "wsl2:codex"])
            self.assertNotIn("mac:codex", touched)
            self.assertNotIn("wsl2:transcripts", touched)

    def test_p1_4_chain_a_no_cross_stitch_verified_votes_and_full_index_revert(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\n", encoding="utf-8")
            work_dir = root / "work_p14"
            work_dir.mkdir(mode=0o700)

            ev_idx = {
                # 1. Multi-transcript logical event where '错形甲' is in pair 1 (draft==final) and '规范词乙' in pair 2 -> MUST REJECT!
                "e_stitch": {
                    "event_id": "e_stitch", "batch_id": "batch_001", "event_kind": "session_turn",
                    "host": "mac", "source": "codex", "hosts": ["mac"], "sources": ["codex", "transcripts"],
                    "ymd": "2026-11-28", "session_id": "codex:mac:s1", "turn_seq": 0,
                    "evidence_ref": "codex:mac:2026-11-28:11111111",
                    "draft": "错形甲 正常 / 别的词", "final": "错形甲 正常 / 规范词乙",
                    "transcript_pairs": [
                        {"draft": "错形甲 正常", "final": "错形甲 正常", "host": "mac"},
                        {"draft": "别的词", "final": "规范词乙", "host": "mac"},
                    ],
                    "submitted_user": "错形甲 正常 规范词乙", "text": "错形甲 正常 规范词乙",
                    "user_correction_signals": [], "assistant_echo_signals": [],
                },
                # 2. Single-day genuine draft->final diff (no user_correction_signals!)
                "e_d1": {
                    "event_id": "e_d1", "batch_id": "batch_001", "event_kind": "transcript",
                    "host": "mac", "source": "transcripts", "hosts": ["mac"], "sources": ["transcripts"],
                    "ymd": "2026-11-28", "session_id": "tr:mac:2026-11-28",
                    "evidence_ref": "tr:mac:2026-11-28:22222222",
                    "draft": "请运行 帕尔斯 引擎", "final": "请运行 Pulse 引擎",
                    "transcript_pairs": [{"draft": "请运行 帕尔斯 引擎", "final": "请运行 Pulse 引擎", "host": "mac"}],
                    "text": "请运行 Pulse 引擎", "user_correction_signals": [], "assistant_echo_signals": [],
                },
                # 3. Unrelated day-2 event that does NOT contain 帕尔斯/Pulse (AI tries to pad days!)
                "e_pad_d2": {
                    "event_id": "e_pad_d2", "batch_id": "batch_001", "event_kind": "transcript",
                    "host": "mac", "source": "transcripts", "hosts": ["mac"], "sources": ["transcripts"],
                    "ymd": "2026-11-29", "session_id": "tr:mac:2026-11-29",
                    "evidence_ref": "tr:mac:2026-11-29:33333333",
                    "draft": "今天天气不错", "final": "今天天气不错",
                    "transcript_pairs": [{"draft": "今天天气不错", "final": "今天天气不错", "host": "mac"}],
                    "text": "今天天气不错", "user_correction_signals": [], "assistant_echo_signals": [],
                },
                # 4 & 5. Two-day genuine alias diff for '静态分析 <- 竞态分析', PLUS un-cited revert event e_uncited_rev!
                "e_rev_d1": {
                    "event_id": "e_rev_d1", "batch_id": "batch_001", "event_kind": "transcript",
                    "host": "mac", "source": "transcripts", "hosts": ["mac"], "sources": ["transcripts"],
                    "ymd": "2026-11-28", "session_id": "tr:mac:2026-11-28",
                    "evidence_ref": "tr:mac:2026-11-28:44444444",
                    "draft": "开启 竞态分析 工具", "final": "开启 静态分析 工具",
                    "transcript_pairs": [{"draft": "开启 竞态分析 工具", "final": "开启 静态分析 工具", "host": "mac"}],
                    "text": "开启 静态分析 工具", "user_correction_signals": [], "assistant_echo_signals": [],
                },
                "e_rev_d2": {
                    "event_id": "e_rev_d2", "batch_id": "batch_001", "event_kind": "transcript",
                    "host": "mac", "source": "transcripts", "hosts": ["mac"], "sources": ["transcripts"],
                    "ymd": "2026-11-29", "session_id": "tr:mac:2026-11-29",
                    "evidence_ref": "tr:mac:2026-11-29:55555555",
                    "draft": "继续 竞态分析 检查", "final": "继续 静态分析 检查",
                    "transcript_pairs": [{"draft": "继续 竞态分析 检查", "final": "继续 静态分析 检查", "host": "mac"}],
                    "text": "继续 静态分析 检查", "user_correction_signals": [], "assistant_echo_signals": [],
                },
                "e_uncited_rev": {
                    "event_id": "e_uncited_rev", "batch_id": "batch_001", "event_kind": "session_turn",
                    "host": "mac", "source": "codex", "hosts": ["mac"], "sources": ["codex", "transcripts"],
                    "ymd": "2026-11-29", "session_id": "codex:mac:s2",
                    "evidence_ref": "codex:mac:2026-11-29:66666666",
                    "user_revert": True, "revert_diffs": [("静态分析", "竞态分析")],
                    "submitted_user": "我原本就要用竞态分析检查并发问题", "text": "我原本就要用竞态分析检查并发问题",
                    "transcript_pairs": [], "user_correction_signals": [], "assistant_echo_signals": [],
                },
            }
            ev_idx_p = work_dir / "events_index.json"
            ev_idx_p.write_text(json.dumps(ev_idx, ensure_ascii=False), encoding="utf-8")
            man_p = work_dir / "manifest.json"
            man_p.write_text(json.dumps({
                "schema_version": 1, "work_dir": str(work_dir), "events_index_file": str(ev_idx_p),
                "window": {"from_ts": "2026-11-28T00:00:00+00:00", "to_ts": "2026-11-29T23:59:59+00:00"},
                "sources_status": {"mac:transcripts": {"status": "ok"}},
                "proposed_cursors": {"mac:transcripts": "2026-11-29T23:59:59+00:00"},
                "seen_events_delta": {},
                "batches": [{"batch_id": "batch_001", "touched_sources": ["mac:transcripts"]}],
            }), encoding="utf-8")
            cands_p = work_dir / "cands.json"
            cands_p.write_text(json.dumps({
                "batch_id": "batch_001",
                "candidates": [
                    # Cross-segment stitched pair -> MUST be rejected!
                    {"op": "add_alias", "canonical": "规范词乙", "wrong": "错形甲", "reason_codes": ["draft_final_diff"], "cited_event_ids": ["e_stitch"]},
                    # Single-day alias with forged user_correction + padded non-matching day-2 event -> MUST demote to watchlist with 1 day only!
                    {"op": "add_alias", "canonical": "Pulse", "wrong": "帕尔斯", "reason_codes": ["user_correction", "draft_final_diff"], "cited_event_ids": ["e_d1", "e_pad_d2"]},
                    # Two-day alias where AI deliberately omits e_uncited_rev -> MUST still detect revert_refs & demote to watchlist!
                    {"op": "add_alias", "canonical": "静态分析", "wrong": "竞态分析", "reason_codes": ["draft_final_diff"], "cited_event_ids": ["e_rev_d1", "e_rev_d2"]},
                ],
            }, ensure_ascii=False), encoding="utf-8")

            ver = rc.run_verify(manifest_path=man_p, candidate_paths=[cands_p], env=env)
            self.assertTrue(ver["ok"])
            self.assertEqual(ver["proposal_count"], 0)
            self.assertEqual(ver["rejected_count"], 1)
            self.assertEqual(ver["watchlist_update_count"], 2)
            vdata = json.loads(Path(ver["verified_file"]).read_text(encoding="utf-8"))
            self.assertEqual(vdata["rejected_candidates"][0]["reason"], "alias_correction_chain_not_verified")
            wl_by_canon = {w["canonical"]: w for w in vdata["watchlist_updates"]}
            # Pulse: forged user_correction stripped, padded day-2 NOT counted!
            self.assertEqual(wl_by_canon["Pulse"]["days"], ["2026-11-28"])
            self.assertNotIn("user_correction", wl_by_canon["Pulse"]["reason_codes"])
            # 静态分析: un-cited revert captured from full events_index -> demoted!
            self.assertEqual(wl_by_canon["静态分析"]["revert_refs"], ["codex:mac:2026-11-29:66666666"])
            self.assertIn("user_revert", wl_by_canon["静态分析"]["reason_codes"])

    def test_p1_5_cross_night_watchlist_promotion_and_historical_revert_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\n", encoding="utf-8")
            day1 = datetime.datetime(2026, 11, 29, 4, 0, tzinfo=datetime.timezone.utc)
            day2 = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)

            # Night 1: single-day weak alias 'Quark <- 夸克误听' -> watchlist; plus reverted alias 'BadAlias <- 坏误听' with revert_refs
            v1 = root / "n1.json"
            v1.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "window": {"from_ts": "2026-11-28T00:00:00+00:00", "to_ts": "2026-11-29T00:00:00+00:00", "hosts": ["mac"], "sources_covered": ["mac:agy"], "sources_incomplete": []},
                "verified_cursors": {"mac:agy": "2026-11-29T00:00:00+00:00"},
                "seen_events_delta": {},
                "proposal_items": [],
                "watchlist_updates": [
                    {"kind": "alias", "op": "add_alias", "canonical": "Quark", "wrong": "夸克误听", "reason_codes": ["draft_final_diff"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["transcripts"], "evidence_refs": ["tr:mac:2026-11-28:11111111"], "revert_refs": []},
                    {"kind": "alias", "op": "add_alias", "canonical": "BadAlias", "wrong": "坏误听形", "reason_codes": ["draft_final_diff", "user_revert"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["transcripts"], "evidence_refs": ["tr:mac:2026-11-28:22222222"], "revert_refs": ["codex:mac:2026-11-28:99999999"]},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            res1 = rc.run_commit_dreaming(verified_path=v1, now=day1, env=env)
            self.assertEqual(res1["pending_count"], 0)
            self.assertEqual(res1["watchlist_count"], 2)

            # Night 2: another single-day observation of 'Quark <- 夸克误听' (accumulates 2 days -> PROMOTES!),
            # AND a strong proposal_item for 'BadAlias <- 坏误听形' (no new revert, but historical revert_refs in watchlist -> BLOCKED!)
            v2 = root / "n2.json"
            v2.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "window": {"from_ts": "2026-11-29T00:00:00+00:00", "to_ts": "2026-11-30T00:00:00+00:00", "hosts": ["mac"], "sources_covered": ["mac:agy"], "sources_incomplete": []},
                "verified_cursors": {"mac:agy": "2026-11-30T00:00:00+00:00"},
                "seen_events_delta": {},
                "proposal_items": [
                    {"op": "add_alias", "canonical": "BadAlias", "wrong": "坏误听形", "tier_hint": "aliased", "reason_codes": ["draft_final_diff", "multi_day"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["transcripts"], "evidence_refs": ["tr:mac:2026-11-29:33333333"], "revert_refs": [], "independent_events": 2},
                ],
                "watchlist_updates": [
                    {"kind": "alias", "op": "add_alias", "canonical": "Quark", "wrong": "夸克误听", "reason_codes": ["draft_final_diff"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["transcripts"], "evidence_refs": ["tr:mac:2026-11-29:44444444"], "revert_refs": []},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            res2 = rc.run_commit_dreaming(verified_path=v2, now=day2, env=env)
            self.assertEqual(res2["pending_count"], 1)
            st2, _ = rs.load_review_state(paths["review"])
            pending_canons = [(i["op"], i["canonical"], i["wrong"]) for i in st2["pending_proposal"]["items"]]
            self.assertEqual(pending_canons, [("add_alias", "Quark", "夸克误听")])
            self.assertEqual(st2["pending_proposal"]["items"][0]["days"], ["2026-11-28", "2026-11-29"])

    def test_p1_6_maintenance_ops_reject_no_suppress_and_defer_survives_reconcile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("!PinnedA\nPlainB\nPlainC\nWithAlias <- 旧误听\n", encoding="utf-8")
            now_dt = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)

            st = rs.empty_review_state(now=now_dt)
            st["pending_proposal"] = {
                "proposal_id": "maint-1",
                "created_at": "2026-11-30T00:00:00+00:00",
                "updated_at": "2026-11-30T00:00:00+00:00",
                "next_item_seq": 6,
                "window": {},
                "items": [
                    {"id": "p1", "op": "pin", "canonical": "PlainB", "wrong": "", "tier_hint": "pinned", "reason_codes": ["multi_day"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 1, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                    {"id": "p2", "op": "unpin", "canonical": "PinnedA", "wrong": "", "tier_hint": "plain", "reason_codes": ["budget_pressure_dormant"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 1, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                    {"id": "p3", "op": "remove_term", "canonical": "PlainC", "wrong": "", "tier_hint": "plain", "reason_codes": ["budget_pressure_dormant"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 1, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                    {"id": "p4", "op": "remove_alias", "canonical": "WithAlias", "wrong": "旧误听", "tier_hint": "plain", "reason_codes": ["user_revert"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 1, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                    {"id": "p5", "op": "reposition", "canonical": "PlainC", "wrong": "", "tier_hint": "plain", "reason_codes": ["budget_pressure_dormant"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 1, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                ],
            }
            rs.atomic_write_review_state(paths["review"], st)

            # Reject unpin/remove_term/remove_alias/reposition -> NEVER writes suppress.txt!
            # Defer pin PlainB -> MUST survive reconcile_and_prune_watchlist with kind="pin"!
            res = rc.run_apply(
                decisions_payload={"decisions": {"p1": "defer", "p2": "reject", "p3": "reject", "p4": "reject", "p5": "reject"}},
                now=now_dt,
                env=env,
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["applied_suppress"])
            self.assertFalse(paths["suppress"].exists())
            st_post, _ = rs.load_review_state(paths["review"])
            pin_key = rs.make_watchlist_key("pin", "PlainB")
            self.assertIn(pin_key, st_post["watchlist"])
            self.assertEqual(st_post["watchlist"][pin_key]["kind"], "pin")
            self.assertEqual(st_post["watchlist"][pin_key]["deferred_until"], "2026-12-14")

    def test_p1_7_claude_dual_mirror_dedup_and_uncertain_match_vote_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\n", encoding="utf-8")

            # 1. Claude projects/ AND history.jsonl contain the exact same user message -> emit ONCE in review_events!
            _write_claude_fixture(paths["claude"], "c-dup-1", [
                ("user", "2026-11-29T10:00:00Z", "测试 Claude 双源镜像去重逻辑 ZetaTerm"),
                ("assistant", "2026-11-29T10:00:10Z", "收到 ZetaTerm。"),
            ])
            (paths["claude"] / "history.jsonl").write_text(
                json.dumps({
                    "sessionId": "c-dup-1",
                    "timestamp": int(datetime.datetime(2026, 11, 29, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000),
                    "project": "/Users/dev/repos/demo-proj",
                    "display": "测试 Claude 双源镜像去重逻辑 ZetaTerm",
                }, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            payload = ec.collect_local(
                host="mac", days=7, transcripts_dir=paths["transcripts"],
                eval_runs_dir=paths["cache"] / "eval-runs", include_eval_runs=False,
                no_agent_sessions=False, exclude_patterns=(), archive_patterns=(),
                since_ts="2026-11-28T00:00:00Z", until_ts="2026-11-29T23:59:59Z",
                env=env,
            )
            cl_in_win = [e for e in payload["claude"]["review_events"] if e.get("in_window")]
            self.assertEqual(len(cl_in_win), 1)

            # 2. verify caps uncertain_match transcript + same-host same-day session turn as 1 vote (does NOT promote!)
            work_dir = root / "work_unc"
            work_dir.mkdir(mode=0o700)
            ev_idx = {
                "e_tr": {
                    "event_id": "e_tr", "batch_id": "batch_001", "event_kind": "transcript",
                    "host": "mac", "source": "transcripts", "hosts": ["mac"], "sources": ["transcripts"],
                    "ymd": "2026-11-29", "ts_iso": "2026-11-29T10:00:00+00:00", "ts_precision": "exact",
                    "session_id": "tr:mac:2026-11-29", "uncertain_match": True,
                    "evidence_ref": "tr:mac:2026-11-29:11111111",
                    "draft": "单日模糊匹配词 ZetaTerm", "final": "单日模糊匹配词 ZetaTerm",
                    "transcript_pairs": [{"draft": "单日模糊匹配词 ZetaTerm", "final": "单日模糊匹配词 ZetaTerm", "host": "mac"}],
                    "text": "单日模糊匹配词 ZetaTerm", "user_correction_signals": [], "assistant_echo_signals": [],
                },
                "e_sess": {
                    "event_id": "e_sess", "batch_id": "batch_001", "event_kind": "session_turn",
                    "host": "mac", "source": "claude", "hosts": ["mac"], "sources": ["claude"],
                    "ymd": "2026-11-29", "ts_iso": "2026-11-29T10:01:00+00:00", "ts_precision": "exact",
                    "session_id": "claude:mac:c1", "uncertain_match": False,
                    "evidence_ref": "claude:mac:2026-11-29:22222222",
                    "submitted_user": "单日模糊匹配词 ZetaTerm", "text": "单日模糊匹配词 ZetaTerm",
                    "transcript_pairs": [], "user_correction_signals": [], "assistant_echo_signals": [],
                },
            }
            ev_idx_p = work_dir / "events_index.json"
            ev_idx_p.write_text(json.dumps(ev_idx, ensure_ascii=False), encoding="utf-8")
            man_p = work_dir / "manifest.json"
            man_p.write_text(json.dumps({
                "schema_version": 1, "work_dir": str(work_dir), "events_index_file": str(ev_idx_p),
                "window": {"from_ts": "2026-11-28T00:00:00+00:00", "to_ts": "2026-11-29T23:59:59+00:00"},
                "sources_status": {"mac:claude": {"status": "ok"}},
                "proposed_cursors": {"mac:claude": "2026-11-29T23:59:59+00:00"},
                "seen_events_delta": {},
                "batches": [{"batch_id": "batch_001", "touched_sources": ["mac:claude"]}],
            }), encoding="utf-8")
            cands_p = work_dir / "cands.json"
            cands_p.write_text(json.dumps({
                "batch_id": "batch_001",
                "candidates": [
                    {"op": "add_term", "canonical": "ZetaTerm", "reason_codes": ["semantic_domain_term"], "cited_event_ids": ["e_tr", "e_sess"]},
                ],
            }), encoding="utf-8")
            ver = rc.run_verify(manifest_path=man_p, candidate_paths=[cands_p], env=env)
            self.assertEqual(ver["proposal_count"], 0)
            self.assertEqual(ver["watchlist_update_count"], 1)
            vdata = json.loads(Path(ver["verified_file"]).read_text(encoding="utf-8"))
            self.assertEqual(vdata["watchlist_updates"][0]["independent_events"], 1)

    def test_p1_8_dormant_zero_coverage_min_age_and_verify_dormant_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text(
                "!PinnedOld\nKeepTerm # keep\nYoungTerm\nRealDormant\n",
                encoding="utf-8",
            )
            st = rs.empty_review_state()
            st["term_first_known"] = {
                "pinnedold": "2026-08-01",
                "keepterm": "2026-08-01",
                "youngterm": "2026-11-10",
                "realdormant": "2026-08-01",
            }
            rs.atomic_write_review_state(paths["review"], st)

            # 1. Zero usable sources / zero corpus -> coverage_insufficient=True -> hold!
            paths["transcripts"].rmdir()
            res_empty = rc.run_dormant_scan(days=90, min_age_days=60, host_label="mac", today_override="2026-11-30", env=env)
            self.assertTrue(res_empty["coverage_insufficient"])
            self.assertIn("no_ok_sources", res_empty["coverage_gaps"])
            self.assertEqual(res_empty["dormant_candidates"][0]["suggested_action"], "insufficient_coverage_hold")

            # 2. min_age_days < 30 rejected by API and CLI
            with self.assertRaises(ValueError):
                rc.run_dormant_scan(days=90, min_age_days=15, host_label="mac", env=env)
            with mock.patch.dict(os.environ, env, clear=True):
                err_buf = io.StringIO()
                with mock.patch("sys.stderr", err_buf):
                    self.assertEqual(rc.main(["dormant-scan", "--min-age-days", "10"]), 2)

            # 3. verify enforces # keep, <60d, and ! pinned guardrails on budget_pressure_dormant remove_term
            work_dir = root / "work_dorm_guard"
            work_dir.mkdir(mode=0o700)
            ev_idx_p = work_dir / "events_index.json"
            ev_idx_p.write_text("{}", encoding="utf-8")
            man_p = work_dir / "manifest.json"
            man_p.write_text(json.dumps({
                "schema_version": 1, "work_dir": str(work_dir), "events_index_file": str(ev_idx_p),
                "window": {"from_ts": "2026-11-29T00:00:00+00:00", "to_ts": "2026-11-30T00:00:00+00:00"},
                "sources_status": {}, "proposed_cursors": {}, "seen_events_delta": {}, "batches": [],
            }), encoding="utf-8")
            cands_p = work_dir / "cands.json"
            cands_p.write_text(json.dumps({
                "candidates": [
                    {"op": "remove_term", "canonical": "KeepTerm", "reason_codes": ["budget_pressure_dormant"]},
                    {"op": "remove_term", "canonical": "YoungTerm", "reason_codes": ["budget_pressure_dormant"]},
                    {"op": "remove_term", "canonical": "PinnedOld", "reason_codes": ["budget_pressure_dormant"]},
                    {"op": "remove_term", "canonical": "RealDormant", "reason_codes": ["budget_pressure_dormant"]},
                ],
            }), encoding="utf-8")
            ver = rc.run_verify(manifest_path=man_p, candidate_paths=[cands_p], env=env)
            self.assertEqual(ver["proposal_count"], 1)
            self.assertEqual(ver["rejected_count"], 3)
            vdata = json.loads(Path(ver["verified_file"]).read_text(encoding="utf-8"))
            self.assertEqual([p["canonical"] for p in vdata["proposal_items"]], ["RealDormant"])
            self.assertEqual(
                {r["reason"] for r in vdata["rejected_candidates"]},
                {"protected_by_inline_keep", "protected_by_new_term_age", "pinned_term_cannot_auto_remove"},
            )

    def test_p1_9_apply_dry_run_suppress_none_and_idempotent_half_write_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("BaseTerm\n", encoding="utf-8")
            now_dt = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)
            st = rs.empty_review_state(now=now_dt)
            st["pending_proposal"] = {
                "proposal_id": "dry-1",
                "created_at": "2026-11-30T00:00:00+00:00",
                "updated_at": "2026-11-30T00:00:00+00:00",
                "next_item_seq": 3,
                "window": {},
                "items": [
                    {"id": "p1", "op": "add_term", "canonical": "GoodNew", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                    {"id": "p2", "op": "add_term", "canonical": "RejectNew", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                ],
            }
            rs.atomic_write_review_state(paths["review"], st)

            view = rc.run_show_pending(env=env)
            self.assertIsNone(view["suppress_sha256"])

            # 1. --dry-run previews exact 6-provider diff AND returns expected/target sha256 without modifying disk
            dec_payload = {
                "proposal_id": view["proposal_id"],
                "expected_personal_sha256": view["personal_sha256"],
                "expected_suppress_sha256": view["suppress_sha256"],  # explicit None!
                "decisions": {"p1": "accept", "p2": "reject"},
            }
            dry = rc.run_apply(decisions_payload=dec_payload, dry_run=True, now=now_dt, env=env)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertTrue(dry["personal_would_change"])
            self.assertTrue(dry["suppress_would_change"])
            self.assertEqual(dry["expected_personal_sha256"], view["personal_sha256"])
            self.assertIsNone(dry["expected_suppress_sha256"])
            self.assertNotEqual(dry["target_personal_sha256"], dry["expected_personal_sha256"])
            self.assertIsNotNone(dry["target_suppress_sha256"])
            self.assertEqual(len(dry["validation"]["baseline_diff"]["stage1"]), 6)
            self.assertEqual(paths["personal"].read_text(encoding="utf-8"), "BaseTerm\n")
            self.assertFalse(paths["suppress"].exists())

            dec_with_targets = {
                **dec_payload,
                "target_personal_sha256": dry["target_personal_sha256"],
                "target_suppress_sha256": dry["target_suppress_sha256"],
            }

            # 2. Concurrently created suppress.txt caught by explicit expected_suppress_sha256: None
            paths["suppress"].write_text("OtherBlocked\n", encoding="utf-8")
            with self.assertRaises(hwe.HotwordsConcurrentEditError):
                rc.run_apply(decisions_payload=dec_with_targets, now=now_dt, env=env)
            paths["suppress"].unlink()

            # 3. Half-write retry WITH expected + target hashes from --dry-run: Step 1 writes personal.txt,
            #    Step 2 fails, then retry with EXACT same dec_with_targets succeeds idempotently!
            real_replace = hwe.replace_hotwords_file_if_unchanged

            def _fail_step2(target, *a, **kw):
                if Path(target).name == "suppress.txt":
                    raise OSError(errno.ENOSPC, "disk full")
                return real_replace(target, *a, **kw)

            with mock.patch.object(rc, "replace_hotwords_file_if_unchanged", side_effect=_fail_step2):
                with self.assertRaises(OSError):
                    rc.run_apply(decisions_payload=dec_with_targets, now=now_dt, env=env)

            # External unrelated edit on top of half-write MUST still fail!
            saved_half_p = paths["personal"].read_text(encoding="utf-8")
            paths["personal"].write_text(saved_half_p + "ManualIntruder\n", encoding="utf-8")
            with self.assertRaises(hwe.HotwordsConcurrentEditError):
                rc.run_apply(decisions_payload=dec_with_targets, now=now_dt, env=env)

            # Restore exact half-written personal.txt -> retry with target hashes succeeds!
            paths["personal"].write_text(saved_half_p, encoding="utf-8")
            res_retry = rc.run_apply(decisions_payload=dec_with_targets, now=now_dt, env=env)
            self.assertTrue(res_retry["ok"])
            self.assertFalse(res_retry["applied_personal"])
            self.assertTrue(res_retry["applied_suppress"])
            self.assertIn("RejectNew", paths["suppress"].read_text(encoding="utf-8"))


class TestColdReviewP2Regressions(unittest.TestCase):
    def test_p2_1_utc_plus_8_cross_month_transcripts_and_p2_2_seen_post_pairing_tier1_imprecise(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            # P2-1: UTC 2026-10-31T23:30:00Z == 2026-11-01T07:30:00+08:00 stored in 2026-11.jsonl!
            _write_transcripts_fixture(paths["transcripts"], "2026-11", [
                {
                    "ts": "2026-11-01T07:30:00+08:00", "id": "tr-cross-month",
                    "mode": "general", "draft": "跨月边界测试 CrossMonthTerm", "final": "跨月边界测试 CrossMonthTerm",
                    "refiner_fallback": False,
                },
            ])
            payload = ec.collect_local(
                host="mac", days=2, transcripts_dir=paths["transcripts"],
                eval_runs_dir=paths["cache"] / "eval-runs", include_eval_runs=False,
                no_agent_sessions=True, exclude_patterns=(), archive_patterns=(),
                since_ts="2026-10-31T20:00:00Z", until_ts="2026-10-31T23:59:59Z",
                env=env,
            )
            self.assertEqual(len(payload["transcripts"]["review_events"]), 1)
            self.assertEqual(payload["transcripts"]["review_events"][0]["record_id"], "tr-cross-month")

            # P2-2: seen_events post-pairing filter + Tier 1 imprecise timestamp -> uncertain_match
            tr_ev = {
                "event_kind": "transcript", "host": "mac", "source": "transcripts",
                "stable_event_id": "tr-pair-1", "ts_iso": "2026-11-29T10:00:00+00:00",
                "ts_precision": "exact", "ymd": "2026-11-29", "mode": "agent", "agent": "codex",
                "raw_session_id": "s-pair", "session_id": "tr:mac:2026-11-29", "project": "voice:agent",
                "draft": "验证 先配对后过滤 新到达会话", "final": "验证 先配对后过滤 新到达会话",
                "text": "验证 先配对后过滤 新到达会话",
            }
            sess_ev = {
                "event_kind": "session_turn", "host": "mac", "source": "codex", "agent": "codex",
                "raw_session_id": "s-pair", "session_id": "codex:mac:s-pair",
                "turn_seq": 0, "turn_id": "codex:mac:s-pair#t0", "stable_event_id": "s-pair#t0",
                "ts_iso": "2026-11-29T10:01:00+00:00", "ts_precision": "exact", "ymd": "2026-11-29",
                "project": "demo", "text": "验证 先配对后过滤 新到达会话", "raw_text": "验证 先配对后过滤 新到达会话",
                "last_assistant_reply": "", "user_correction_signals": [], "assistant_echo_signals": [],
                "readonly_context": False, "in_window": True,
            }
            tr_hash = rs.make_event_hash("mac", "transcripts", "tr-pair-1")
            sess_hash = rs.make_event_hash("mac", "codex", "s-pair#t0")
            # Only transcript was seen previously; session arrived newly -> paired event MUST NOT be dropped!
            l_one_seen, _, _ = rc.deduplicate_and_align_events(
                [{"host": "mac", "transcripts": {"review_events": [tr_ev]}, "codex": {"review_events": [sess_ev]}}],
                personal_table=hw.parse_hotwords_text(""),
                seen_events={"2026-11-29": [tr_hash]},
            )
            self.assertEqual(len(l_one_seen), 1)
            # Both sides already seen -> dropped!
            l_both_seen, _, _ = rc.deduplicate_and_align_events(
                [{"host": "mac", "transcripts": {"review_events": [tr_ev]}, "codex": {"review_events": [sess_ev]}}],
                personal_table=hw.parse_hotwords_text(""),
                seen_events={"2026-11-29": [tr_hash, sess_hash]},
            )
            self.assertEqual(len(l_both_seen), 0)

            # Tier 1 with date-only precision session turn -> NOT force-merged; marked uncertain_match!
            sess_date = {**sess_ev, "ts_precision": "date"}
            l_imp, _, d_imp = rc.deduplicate_and_align_events(
                [{"host": "mac", "transcripts": {"review_events": [tr_ev]}, "codex": {"review_events": [sess_date]}}],
                personal_table=hw.parse_hotwords_text(""),
                seen_events={},
            )
            self.assertEqual(d_imp["tier1_exact_matches"], 0)
            self.assertEqual(d_imp["uncertain_matches"], 1)
            self.assertEqual(len(l_imp), 2)

    def test_p2_3_foreign_suppress_p2_4_out_guard_and_reset_corrupt_cold_rescan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("BaseTerm\n", encoding="utf-8")
            foreign_sup_dir = root / "foreign_sup_dir"
            foreign_sup_dir.mkdir(mode=0o700)
            foreign_sup = foreign_sup_dir / "suppress.txt"
            now_dt = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)

            # P2-3: apply with foreign --suppress-path acquires its own dir lock cleanly
            st = rs.empty_review_state(now=now_dt)
            st["pending_proposal"] = {
                "proposal_id": "for-1", "created_at": "2026-11-30T00:00:00+00:00", "updated_at": "2026-11-30T00:00:00+00:00",
                "next_item_seq": 2, "window": {},
                "items": [{"id": "p1", "op": "add_term", "canonical": "ForeignRej", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-30T00:00:00+00:00"}],
            }
            rs.atomic_write_review_state(paths["review"], st)
            res = rc.run_apply(
                decisions_payload={"decisions": {"p1": "reject"}},
                suppress_path=foreign_sup,
                now=now_dt,
                env=env,
            )
            self.assertTrue(res["applied_suppress"])
            self.assertIn("ForeignRej", foreign_sup.read_text(encoding="utf-8"))

            # P2-4a: verify --out inside forbidden repo root rejected
            prep = rc.run_prepare(host_label="mac", work_dir=root / "w_p24", env=env)
            cands = root / "w_p24" / "c.json"
            cands.write_text(json.dumps({"candidates": []}), encoding="utf-8")
            with self.assertRaises((ValueError, rs.ReviewStateError)):
                rc.run_verify(
                    manifest_path=Path(prep["manifest_file"]),
                    candidate_paths=[cands],
                    out_path=_REPO_ROOT / "should_never_write.json",
                    env=env,
                )

            # P2-4b: --reset-corrupt commit refuses narrow verified_delta without reset_corrupt_cold_rescan=True,
            #        and succeeds with full 30-day prepare --reset-corrupt -> verify!
            paths["review"].write_text("{corrupt_json", encoding="utf-8")
            narrow_v = root / "narrow_v.json"
            narrow_v.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "reset_corrupt_cold_rescan": False, "window": {}, "verified_cursors": {},
                "seen_events_delta": {}, "proposal_items": [], "watchlist_updates": [],
            }), encoding="utf-8")
            with self.assertRaises(rs.ReviewStateCorruptError):
                rc.run_commit_dreaming(verified_path=narrow_v, reset_corrupt=True, env=env)

            cold_prep = rc.run_prepare(host_label="mac", reset_corrupt=True, work_dir=root / "w_cold", env=env)
            cold_cands = root / "w_cold" / "c.json"
            cold_cands.write_text(json.dumps({"candidates": []}), encoding="utf-8")
            cold_ver = rc.run_verify(manifest_path=Path(cold_prep["manifest_file"]), candidate_paths=[cold_cands], env=env)
            cold_res = rc.run_commit_dreaming(verified_path=Path(cold_ver["verified_file"]), reset_corrupt=True, env=env)
            self.assertTrue(cold_res["ok"])
            st_rebuilt, existed = rs.load_review_state(paths["review"])
            self.assertTrue(existed)
            self.assertEqual(st_rebuilt["schema_version"], 1)

    def test_p2_5_env_passthrough_raw_seq_and_p2_6_asst_agent20dyn_deduped_dormant_hits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\nEnvHitTerm\n", encoding="utf-8")
            st = rs.empty_review_state()
            st["term_first_known"] = {"codex": "2026-08-01", "envhitterm": "2026-08-01"}
            rs.atomic_write_review_state(paths["review"], st)

            # P2-5: raw_u_seq stability when a Bailian dirty loop precedes a valid turn
            known_hw = [f"LoopWord{i:02d}" for i in range(30)]
            dirty_line = "、".join(known_hw)
            _write_codex_fixture(paths["codex"], "seq-sess", [
                ("user", "2026-11-29T09:59:00Z", dirty_line),
                ("user", "2026-11-29T10:00:00Z", "核对 EnvHitTerm 环境变量透传与去重计数"),
                ("assistant", "2026-11-29T10:00:05Z", "我先查一下。"),
            ])
            _write_transcripts_fixture(paths["transcripts"], "2026-11", [
                {
                    "ts": "2026-11-29T09:59:30Z", "id": "tr-env-1",
                    "mode": "agent", "agent": "codex", "agent_session_id": "seq-sess",
                    "draft": "核对 EnvHitTerm 环境变量透传与去重计数", "final": "核对 EnvHitTerm 环境变量透传与去重计数",
                    "refiner_fallback": False,
                },
            ])

            # Call run_prepare & run_dormant_scan passing env=env WITHOUT patching os.environ!
            prep = rc.run_prepare(
                host_label="mac",
                since_ts="2026-11-28T00:00:00Z",
                until_ts="2026-11-29T23:59:59Z",
                work_dir=root / "w_env",
                env=env,
            )
            self.assertEqual(prep["event_count"], 1)
            ev_idx = json.loads((root / "w_env" / "events_index.json").read_text(encoding="utf-8"))
            only_ev = next(iter(ev_idx.values()))
            # raw_u_seq = 1 (dirty turn was 0) so stable_event_id uses #u1, not #u0
            self.assertIn("EnvHitTerm", only_ev["text"])
            self.assertEqual(only_ev["last_assistant_reply"], "")  # P2-6: progress-only reply returns ""

            # Verify _pick_last_substantive_assistant returns "" on progress-only replies
            self.assertEqual(ec._pick_last_substantive_assistant(["我先查一下。", "好的，马上看。"]), "")

            # P2-6: dormant-scan counts paired transcript + session turn as hits == 1 (deduped!)
            dorm = rc.run_dormant_scan(days=90, min_age_days=60, host_label="mac", today_override="2026-11-30", env=env)
            self.assertEqual(dorm["counts"]["active"], 1)
            self.assertEqual(dorm["corpus_texts_scanned"], 1)

            # P2-6: _check_dormant_trigger checks agent_20dyn AND ignores intentional removed_terms_low
            fake_val = {
                "stage2": {"kept": 10, "max_items": 100, "used_chars": 100, "max_chars": 2000},
                "baseline_diff": {
                    "stage1": [
                        {"provider": "dashscope", "general": {"newly_dropped": []}, "agent_20dyn": {"newly_dropped": ["PushedOut"]}},
                    ]
                },
            }
            trig, reasons = rc._check_dormant_trigger(fake_val)
            self.assertTrue(trig)
            self.assertTrue(any("agent_newly_dropped_personal" in r for r in reasons))
            trig_rm, _ = rc._check_dormant_trigger(fake_val, removed_terms_low={"pushedout"})
            self.assertFalse(trig_rm)

            # P2-6: oversized single session split overlap omits duplicate ASST(last)
            big_evs = []
            for ti in range(4):
                big_evs.append({
                    "event_kind": "session_turn", "host": "mac", "source": "agy", "agent": "agy",
                    "raw_session_id": "huge-s", "session_id": "agy:mac:huge-s",
                    "turn_seq": ti, "turn_id": f"agy:mac:huge-s#t{ti}", "stable_event_id": f"huge-s#t{ti}",
                    "ts_iso": f"2026-11-29T10:0{ti}:00+00:00", "ts_precision": "exact", "ymd": "2026-11-29",
                    "project": "demo", "text": f"不对，不是错词{ti} " + ("长句填充内容" * 80),
                    "raw_text": f"不对，不是错词{ti} " + ("长句填充内容" * 80),
                    "last_assistant_reply": f"实质回复编号{ti}：已确认修正结论。",
                    "user_correction_signals": ["不对"], "assistant_echo_signals": [],
                    "readonly_context": False, "in_window": True,
                })
            l_big, ro_big, _ = rc.deduplicate_and_align_events(
                [{"host": "mac", "transcripts": {"review_events": []}, "agy": {"review_events": big_evs}}],
                personal_table=hw.parse_hotwords_text(""), seen_events={},
            )
            batches_big, _ = rc.build_b1_batches(l_big, ro_big, min_chars=500, target_chars=900, max_chars=1200)
            self.assertGreaterEqual(len(batches_big), 2)
            # In batch 2+, the overlap prefix (before the batch's own turns) must not duplicate ASST(last) of batch 1
            for idx_b in range(1, len(batches_big)):
                b_txt = batches_big[idx_b]["text"]
                # Count occurrences of previous batch's last assistant reply across overlap
                self.assertEqual(b_txt.count("实质回复编号0：已确认修正结论。"), 0)


class TestColdReviewR2Regressions(unittest.TestCase):
    def test_r2_1_cross_midnight_uncertain_transcript_no_nameerror_and_single_day(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\n", encoding="utf-8")
            work_dir = root / "work_mid"
            work_dir.mkdir(mode=0o700)

            # Transcript at 23:59Z (day 28) + same-host session at 00:01Z (day 29): delta=+120s <= TIER2_AFTER_SECS!
            ev_idx = {
                "e_mid_tr": {
                    "event_id": "e_mid_tr", "batch_id": "batch_001", "event_kind": "transcript",
                    "host": "mac", "source": "transcripts", "hosts": ["mac"], "sources": ["transcripts"],
                    "ymd": "2026-11-28", "ts_iso": "2026-11-28T23:59:00+00:00", "ts_precision": "exact",
                    "session_id": "tr:mac:2026-11-28", "uncertain_match": True,
                    "evidence_ref": "tr:mac:2026-11-28:aaaaaaaa",
                    "draft": "跨午夜测试词 MidnightTerm", "final": "跨午夜测试词 MidnightTerm",
                    "transcript_pairs": [{"draft": "跨午夜测试词 MidnightTerm", "final": "跨午夜测试词 MidnightTerm", "host": "mac"}],
                    "text": "跨午夜测试词 MidnightTerm", "user_correction_signals": [], "assistant_echo_signals": [],
                },
                "e_mid_sess": {
                    "event_id": "e_mid_sess", "batch_id": "batch_001", "event_kind": "session_turn",
                    "host": "mac", "source": "claude", "hosts": ["mac"], "sources": ["claude"],
                    "ymd": "2026-11-29", "ts_iso": "2026-11-29T00:01:00+00:00", "ts_precision": "exact",
                    "session_id": "claude:mac:s1", "uncertain_match": False,
                    "evidence_ref": "claude:mac:2026-11-29:bbbbbbbb",
                    "submitted_user": "跨午夜测试词 MidnightTerm", "text": "跨午夜测试词 MidnightTerm",
                    "transcript_pairs": [], "user_correction_signals": [], "assistant_echo_signals": [],
                },
            }
            ev_idx_p = work_dir / "events_index.json"
            ev_idx_p.write_text(json.dumps(ev_idx, ensure_ascii=False), encoding="utf-8")
            man_p = work_dir / "manifest.json"
            man_p.write_text(json.dumps({
                "schema_version": 1, "work_dir": str(work_dir), "events_index_file": str(ev_idx_p),
                "window": {"from_ts": "2026-11-28T00:00:00+00:00", "to_ts": "2026-11-29T23:59:59+00:00"},
                "sources_status": {"mac:claude": {"status": "ok"}},
                "proposed_cursors": {"mac:claude": "2026-11-29T23:59:59+00:00"},
                "seen_events_delta": {},
                "batches": [{"batch_id": "batch_001", "touched_sources": ["mac:claude"]}],
            }), encoding="utf-8")
            cands_p = work_dir / "cands.json"
            cands_p.write_text(json.dumps({
                "batch_id": "batch_001",
                "candidates": [
                    {"op": "add_term", "canonical": "MidnightTerm", "reason_codes": ["semantic_domain_term"], "cited_event_ids": ["e_mid_tr", "e_mid_sess"]},
                ],
            }), encoding="utf-8")

            ver = rc.run_verify(manifest_path=man_p, candidate_paths=[cands_p], env=env)
            self.assertTrue(ver["ok"])
            self.assertEqual(ver["proposal_count"], 0)
            self.assertEqual(ver["watchlist_update_count"], 1)
            wl_up = json.loads(Path(ver["verified_file"]).read_text(encoding="utf-8"))["watchlist_updates"][0]
            self.assertEqual(wl_up["days"], ["2026-11-29"])
            self.assertEqual(wl_up["evidence_refs"], ["claude:mac:2026-11-29:bbbbbbbb"])
            self.assertEqual(wl_up["independent_events"], 1)

    def test_r2_2_remove_term_and_comma_suppress_half_write_retry_and_r2_3_app_home_suppress_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            # No trailing newline on personal.txt, and comma-separated multi-alias suppress.txt!
            paths["personal"].write_text("KeepBase\nRemoveMe", encoding="utf-8")
            paths["suppress"].write_text("Codex <- 扣代克斯, 科代克斯", encoding="utf-8")
            now_dt = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)

            st = rs.empty_review_state(now=now_dt)
            st["pending_proposal"] = {
                "proposal_id": "rm-comma-1",
                "created_at": "2026-11-30T00:00:00+00:00",
                "updated_at": "2026-11-30T00:00:00+00:00",
                "next_item_seq": 3,
                "window": {},
                "items": [
                    {"id": "p1", "op": "remove_term", "canonical": "RemoveMe", "wrong": "", "tier_hint": "plain", "reason_codes": ["budget_pressure_dormant"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 1, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                    {"id": "p2", "op": "add_alias", "canonical": "Codex", "wrong": "卡代克斯", "tier_hint": "aliased", "reason_codes": ["draft_final_diff"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                ],
            }
            rs.atomic_write_review_state(paths["review"], st)

            # 1. Run --dry-run to get exact expected + target sha256 for BOTH personal (remove_term) & suppress (comma alias)
            dry = rc.run_apply(
                decisions_payload={"proposal_id": "rm-comma-1", "decisions": {"p1": "accept", "p2": "reject"}},
                dry_run=True, now=now_dt, env=env,
            )
            self.assertTrue(dry["ok"])
            dec_retry = {
                "proposal_id": "rm-comma-1",
                "expected_personal_sha256": dry["expected_personal_sha256"],
                "expected_suppress_sha256": dry["expected_suppress_sha256"],
                "target_personal_sha256": dry["target_personal_sha256"],
                "target_suppress_sha256": dry["target_suppress_sha256"],
                "decisions": {"p1": "accept", "p2": "reject"},
            }

            # Crash AFTER Step 1 (personal.txt remove_term) AND Step 2 (suppress.txt comma alias append), before Step 3!
            with mock.patch.object(rs, "atomic_write_review_state", side_effect=OSError(errno.ENOSPC, "disk full")):
                with self.assertRaises(OSError):
                    rc.run_apply(decisions_payload=dec_retry, now=now_dt, env=env)
            self.assertNotIn("RemoveMe", paths["personal"].read_text(encoding="utf-8"))
            self.assertIn("卡代克斯", paths["suppress"].read_text(encoding="utf-8"))

            # Retry with EXACT same dec_retry -> both target hashes match -> commits Step 3 idempotently!
            res = rc.run_apply(decisions_payload=dec_retry, now=now_dt, env=env)
            self.assertTrue(res["ok"])
            self.assertFalse(res["applied_personal"])
            self.assertFalse(res["applied_suppress"])
            self.assertEqual(res["remaining_pending_count"], 0)

            # 2. R2-3: --suppress-path directly inside <app_home> root MUST NOT self-deadlock on flock!
            app_home_sup = paths["app_home"] / "suppress.txt"
            st2 = rs.empty_review_state(now=now_dt)
            st2["pending_proposal"] = {
                "proposal_id": "lock-root-1",
                "created_at": "2026-11-30T00:00:00+00:00",
                "updated_at": "2026-11-30T00:00:00+00:00",
                "next_item_seq": 2,
                "window": {},
                "items": [
                    {"id": "p1", "op": "add_term", "canonical": "RootSupRej", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                ],
            }
            rs.atomic_write_review_state(paths["review"], st2)
            res_root = rc.run_apply(
                decisions_payload={"proposal_id": "lock-root-1", "decisions": {"p1": "reject"}},
                suppress_path=app_home_sup,
                now=now_dt,
                env=env,
            )
            self.assertTrue(res_root["applied_suppress"])
            self.assertIn("RootSupRej", app_home_sup.read_text(encoding="utf-8"))

    def test_r2_4_chain_a_punctuation_cooccurrence_rejected_and_chain_b_only_user_corr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\n", encoding="utf-8")
            work_dir = root / "work_r24"
            work_dir.mkdir(mode=0o700)

            ev_idx = {
                # Punctuation-only diff where both 错词甲 and 规范词乙 co-occur unchanged -> Chain A MUST reject!
                "e_punct": {
                    "event_id": "e_punct", "batch_id": "batch_001", "event_kind": "transcript",
                    "host": "mac", "source": "transcripts", "hosts": ["mac"], "sources": ["transcripts"],
                    "ymd": "2026-11-29", "session_id": "tr:mac:2026-11-29",
                    "evidence_ref": "tr:mac:2026-11-29:11111111",
                    "draft": "今天讨论 错词甲 和 规范词乙", "final": "今天讨论 错词甲 和 规范词乙。",
                    "transcript_pairs": [{"draft": "今天讨论 错词甲 和 规范词乙", "final": "今天讨论 错词甲 和 规范词乙。", "host": "mac"}],
                    "text": "今天讨论 错词甲 和 规范词乙。", "user_correction_signals": [], "assistant_echo_signals": [],
                },
                # Single-day Chain A hit whose turn happens to carry an unrelated user_correction_signal ("不对"),
                # while submitted_user does NOT contain 误听帕 -> NOT Chain B -> MUST demote to watchlist!
                "e_chain_a_only": {
                    "event_id": "e_chain_a_only", "batch_id": "batch_001", "event_kind": "session_turn",
                    "host": "mac", "source": "codex", "hosts": ["mac"], "sources": ["codex", "transcripts"],
                    "ymd": "2026-11-29", "session_id": "codex:mac:s1", "turn_seq": 0,
                    "evidence_ref": "codex:mac:2026-11-29:22222222",
                    "draft": "不对，重启 误听帕 服务", "final": "不对，重启 Pulse 服务",
                    "transcript_pairs": [{"draft": "不对，重启 误听帕 服务", "final": "不对，重启 Pulse 服务", "host": "mac"}],
                    "submitted_user": "不对，重启 Pulse 服务", "text": "不对，重启 Pulse 服务",
                    "user_correction_signals": ["不对"], "assistant_echo_signals": [],
                },
            }
            ev_idx_p = work_dir / "events_index.json"
            ev_idx_p.write_text(json.dumps(ev_idx, ensure_ascii=False), encoding="utf-8")
            man_p = work_dir / "manifest.json"
            man_p.write_text(json.dumps({
                "schema_version": 1, "work_dir": str(work_dir), "events_index_file": str(ev_idx_p),
                "window": {"from_ts": "2026-11-29T00:00:00+00:00", "to_ts": "2026-11-29T23:59:59+00:00"},
                "sources_status": {"mac:transcripts": {"status": "ok"}},
                "proposed_cursors": {"mac:transcripts": "2026-11-29T23:59:59+00:00"},
                "seen_events_delta": {},
                "batches": [{"batch_id": "batch_001", "touched_sources": ["mac:transcripts"]}],
            }), encoding="utf-8")
            cands_p = work_dir / "cands.json"
            cands_p.write_text(json.dumps({
                "batch_id": "batch_001",
                "candidates": [
                    {"op": "add_alias", "canonical": "规范词乙", "wrong": "错词甲", "reason_codes": ["draft_final_diff"], "cited_event_ids": ["e_punct"]},
                    {"op": "add_alias", "canonical": "Pulse", "wrong": "误听帕", "reason_codes": ["user_correction", "draft_final_diff"], "cited_event_ids": ["e_chain_a_only"]},
                ],
            }, ensure_ascii=False), encoding="utf-8")

            ver = rc.run_verify(manifest_path=man_p, candidate_paths=[cands_p], env=env)
            self.assertEqual(ver["proposal_count"], 0)
            self.assertEqual(ver["rejected_count"], 1)
            self.assertEqual(ver["watchlist_update_count"], 1)
            vdata = json.loads(Path(ver["verified_file"]).read_text(encoding="utf-8"))
            self.assertEqual(vdata["rejected_candidates"][0]["reason"], "alias_correction_chain_not_verified")
            self.assertNotIn("user_correction", vdata["watchlist_updates"][0]["reason_codes"])

    def test_r2_5_lock_tier_hint_check_and_cross_night_watchlist_5_alias_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            # Codex already has 4 aliases -> only 1 more alias slot remains!
            paths["personal"].write_text("Codex <- 别名一, 别名二, 别名三, 别名四\n", encoding="utf-8")
            day1 = datetime.datetime(2026, 11, 29, 4, 0, tzinfo=datetime.timezone.utc)
            day2 = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)

            # 1. Cross-night watchlist promotion respects MAX_HOTWORD_ALIASES (5):
            #    2 aliases reach 2 days on night 2 -> only 1 promotes into pending_proposal, 2nd stays in watchlist!
            v1 = root / "al_n1.json"
            v1.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "window": {}, "verified_cursors": {}, "seen_events_delta": {}, "proposal_items": [],
                "watchlist_updates": [
                    {"kind": "alias", "op": "add_alias", "canonical": "Codex", "wrong": "别名五号", "reason_codes": ["draft_final_diff"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["transcripts"], "evidence_refs": ["tr:mac:2026-11-28:11111111"], "revert_refs": []},
                    {"kind": "alias", "op": "add_alias", "canonical": "Codex", "wrong": "别名六号", "reason_codes": ["draft_final_diff"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["transcripts"], "evidence_refs": ["tr:mac:2026-11-28:22222222"], "revert_refs": []},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            rc.run_commit_dreaming(verified_path=v1, now=day1, env=env)

            v2 = root / "al_n2.json"
            v2.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "window": {}, "verified_cursors": {}, "seen_events_delta": {}, "proposal_items": [],
                "watchlist_updates": [
                    {"kind": "alias", "op": "add_alias", "canonical": "Codex", "wrong": "别名五号", "reason_codes": ["draft_final_diff"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["transcripts"], "evidence_refs": ["tr:mac:2026-11-29:33333333"], "revert_refs": []},
                    {"kind": "alias", "op": "add_alias", "canonical": "Codex", "wrong": "别名六号", "reason_codes": ["draft_final_diff"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["transcripts"], "evidence_refs": ["tr:mac:2026-11-29:44444444"], "revert_refs": []},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            res2 = rc.run_commit_dreaming(verified_path=v2, now=day2, env=env)
            self.assertEqual(res2["pending_count"], 1)

            # 2. Lock-time tier_hint upgrade (plain -> pinned) raises HotwordsConcurrentEditError
            st_th = rs.empty_review_state(now=day2)
            st_th["pending_proposal"] = {
                "proposal_id": "th-1", "created_at": "2026-11-30T00:00:00+00:00", "updated_at": "2026-11-30T00:00:00+00:00",
                "next_item_seq": 2, "window": {},
                "items": [{"id": "p1", "op": "add_term", "canonical": "TierTerm", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-30T00:00:00+00:00"}],
            }
            rs.atomic_write_review_state(paths["review"], st_th)

            real_load = rc._load_review_state_for_commit
            cnt = [0]

            def _upgrade_tier_in_lock(rpath, **kw):
                cnt[0] += 1
                s, ex = real_load(rpath, **kw)
                if cnt[0] >= 2:
                    mut = json.loads(json.dumps(s))
                    mut["pending_proposal"]["items"][0]["tier_hint"] = "pinned"
                    return mut, ex
                return s, ex

            with mock.patch.object(rc, "_load_review_state_for_commit", side_effect=_upgrade_tier_in_lock):
                with self.assertRaises(hwe.HotwordsConcurrentEditError):
                    rc.run_apply(
                        decisions_payload={"proposal_id": "th-1", "decisions": {"p1": "accept"}},
                        now=day2, env=env,
                    )

    def test_r2_6_claude_project_logs_keep_repeated_utterance_across_days_and_r2_7_remote_and_cold_span(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\nDormantOld\n", encoding="utf-8")

            # R2-6: Identical utterance on Day 1 and Day 2 in Claude projects/ MUST both be emitted,
            # while identical mirror row in history.jsonl MUST still be deduped!
            _write_claude_fixture(paths["claude"], "c-day1", [
                ("user", "2026-11-28T10:00:00Z", "帮我跑一下 QuarkEngine 回归测试"),
            ])
            _write_claude_fixture(paths["claude"], "c-day2", [
                ("user", "2026-11-29T10:00:00Z", "帮我跑一下 QuarkEngine 回归测试"),
            ])
            (paths["claude"] / "history.jsonl").write_text(
                json.dumps({
                    "sessionId": "c-day2",
                    "timestamp": int(datetime.datetime(2026, 11, 29, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000),
                    "project": "/Users/dev/repos/demo-proj",
                    "display": "帮我跑一下 QuarkEngine 回归测试",
                }, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            payload = ec.collect_local(
                host="mac", days=7, transcripts_dir=paths["transcripts"],
                eval_runs_dir=paths["cache"] / "eval-runs", include_eval_runs=False,
                no_agent_sessions=False, exclude_patterns=(), archive_patterns=(),
                since_ts="2026-11-28T00:00:00Z", until_ts="2026-11-29T23:59:59Z",
                env=env,
            )
            cl_evs = [e for e in payload["claude"]["review_events"] if e.get("in_window")]
            self.assertEqual(len(cl_evs), 2)
            self.assertEqual(sorted(e["ymd"] for e in cl_evs), ["2026-11-28", "2026-11-29"])

            # R2-7a: Remote legacy payload with status="ok" but missing 'review_events' -> sources_incomplete, no cursor advance
            rem_legacy = root / "rem_legacy.json"
            rem_legacy.write_text(json.dumps({
                "host": "wsl2",
                "window": {"since_ts": "2026-10-25T00:00:00+00:00", "until_ts": "2026-11-29T23:59:59+00:00"},
                "sources": {"codex": {"status": "ok"}, "transcripts": {"status": "absent"}, "claude": {"status": "absent"}, "agy": {"status": "absent"}},
                "codex": {"status": "ok", "utterances": []},  # NO review_events!
            }), encoding="utf-8")
            prep_leg = rc.run_prepare(
                host_label="mac",
                merge_json_paths=[rem_legacy],
                until_ts="2026-11-29T23:59:59+00:00",
                work_dir=root / "w_leg",
                env=env,
            )
            man_leg = json.loads(Path(prep_leg["manifest_file"]).read_text(encoding="utf-8"))
            self.assertIn("wsl2:codex", man_leg["window"]["sources_incomplete"])
            self.assertNotIn("wsl2:codex", man_leg["proposed_cursors"])

            # R2-7b: dormant-scan flags remote short window as remote_window_too_short -> coverage_insufficient=True
            st = rs.empty_review_state()
            st["term_first_known"] = {"codex": "2026-08-01", "dormantold": "2026-08-01"}
            st["cursors"] = {"mac:claude": "2026-11-29T00:00:00+00:00"}  # only 1 local source has cursor!
            rs.atomic_write_review_state(paths["review"], st)

            rem_short = root / "rem_short.json"
            rem_short.write_text(json.dumps({
                "host": "wsl2",
                "window": {"since_ts": "2026-11-20T00:00:00+00:00", "until_ts": "2026-11-29T23:59:59+00:00"},
                "sources": {"codex": {"status": "ok"}},
                "codex": {"status": "ok", "review_events": []},
            }), encoding="utf-8")
            dorm = rc.run_dormant_scan(
                days=90, min_age_days=60, host_label="mac",
                merge_json_paths=[rem_short], today_override="2026-11-30", env=env,
            )
            self.assertTrue(dorm["coverage_insufficient"])
            self.assertIn("remote_window_too_short:wsl2", dorm["coverage_gaps"])
            self.assertEqual(dorm["dormant_candidates"][0]["suggested_action"], "insufficient_coverage_hold")

            # R2-7c: reset_corrupt_cold_rescan is False when one local source only scanned 2d (recent cursor)
            prep_partial = rc.run_prepare(
                host_label="mac",
                reset_corrupt=True,
                until_ts="2026-11-29T23:59:59+00:00",
                work_dir=root / "w_part_cold",
                env=env,
            )
            man_part = json.loads(Path(prep_partial["manifest_file"]).read_text(encoding="utf-8"))
            self.assertFalse(man_part["reset_corrupt_cold_rescan"])


class TestColdReviewR3Regressions(unittest.TestCase):
    def test_r3_1_chain_a_3tuple_unpack_and_two_independent_edits_rejected(self) -> None:
        # Genuine replacement where canonical also appears elsewhere -> 3-tuple diff unpacks & accepts!
        self.assertTrue(
            rc._pair_replaces_wrong_with_canonical(
                "AI 立秋", "AI native",
                "先看 AI native，再改 AI 立秋 架构",
                "先看 AI native，再改 AI native 架构",
            )
        )
        # Two independent word-level replacements in the same sentence:
        # 错词甲 -> 正确词丁 AND 旧词丙 -> 规范词乙 -> cross-pairing (错词甲, 规范词乙) MUST be rejected!
        self.assertFalse(
            rc._pair_replaces_wrong_with_canonical(
                "错词甲", "规范词乙",
                "今天把 错词甲 改掉，还有 旧词丙 也要改",
                "今天把 正确词丁 改掉，还有 规范词乙 也要改",
            )
        )
        # Same-span replacement from the same sentence IS accepted!
        self.assertTrue(
            rc._pair_replaces_wrong_with_canonical(
                "错词甲", "正确词丁",
                "今天把 错词甲 改掉，还有 旧词丙 也要改",
                "今天把 正确词丁 改掉，还有 规范词乙 也要改",
            )
        )

    def test_r3_2_utf8_bom_half_write_retry_byte_exact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_bytes(b"\xef\xbb\xbfKeepBase\n")
            paths["suppress"].write_bytes(b"\xef\xbb\xbfOldSup\n")
            now_dt = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)

            st = rs.empty_review_state(now=now_dt)
            st["pending_proposal"] = {
                "proposal_id": "bom-1",
                "created_at": "2026-11-30T00:00:00+00:00",
                "updated_at": "2026-11-30T00:00:00+00:00",
                "next_item_seq": 3,
                "window": {},
                "items": [
                    {"id": "p1", "op": "add_term", "canonical": "BomAdded", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                    {"id": "p2", "op": "add_term", "canonical": "BomRejected", "wrong": "", "tier_hint": "plain", "reason_codes": ["semantic_domain_term"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": [], "revert_refs": [], "independent_events": 2, "first_proposed_at": "2026-11-30T00:00:00+00:00"},
                ],
            }
            rs.atomic_write_review_state(paths["review"], st)

            dry = rc.run_apply(
                decisions_payload={"proposal_id": "bom-1", "decisions": {"p1": "accept", "p2": "reject"}},
                dry_run=True, now=now_dt, env=env,
            )
            dec_bom = {
                "proposal_id": "bom-1",
                "expected_personal_sha256": dry["expected_personal_sha256"],
                "expected_suppress_sha256": dry["expected_suppress_sha256"],
                "target_personal_sha256": dry["target_personal_sha256"],
                "target_suppress_sha256": dry["target_suppress_sha256"],
                "decisions": {"p1": "accept", "p2": "reject"},
            }
            # Crash after Step 1 & Step 2 on UTF-8 BOM files, before Step 3!
            with mock.patch.object(rs, "atomic_write_review_state", side_effect=OSError(errno.ENOSPC, "disk full")):
                with self.assertRaises(OSError):
                    rc.run_apply(decisions_payload=dec_bom, now=now_dt, env=env)
            self.assertTrue(paths["personal"].read_bytes().startswith(b"\xef\xbb\xbf"))
            self.assertTrue(paths["suppress"].read_bytes().startswith(b"\xef\xbb\xbf"))

            # Retry with exact dec_bom succeeds without rewriting BOM files!
            res = rc.run_apply(decisions_payload=dec_bom, now=now_dt, env=env)
            self.assertTrue(res["ok"])
            self.assertFalse(res["applied_personal"])
            self.assertFalse(res["applied_suppress"])
            self.assertEqual(res["remaining_pending_count"], 0)

    def test_r3_3_commit_dreaming_4_plus_1_pending_plus_1_incoming_overflows_to_watchlist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            # 4 existing aliases on Codex
            paths["personal"].write_text("Codex <- 别名一, 别名二, 别名三, 别名四\n", encoding="utf-8")
            day1 = datetime.datetime(2026, 11, 29, 4, 0, tzinfo=datetime.timezone.utc)
            day2 = datetime.datetime(2026, 11, 30, 4, 0, tzinfo=datetime.timezone.utc)

            # Night 1: 1 strong alias enters pending_proposal (4 + 1 = 5 -> full!)
            v1 = root / "inc_n1.json"
            v1.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "window": {}, "verified_cursors": {}, "seen_events_delta": {}, "watchlist_updates": [],
                "proposal_items": [
                    {"op": "add_alias", "canonical": "Codex", "wrong": "昨夜五号", "tier_hint": "aliased", "reason_codes": ["user_correction"], "days": ["2026-11-28"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": ["agy:mac:2026-11-28:11111111"], "revert_refs": [], "independent_events": 1},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            rc.run_commit_dreaming(verified_path=v1, now=day1, env=env)

            # Night 2: another strong incoming alias for Codex (4 + 1 + 1 = 6) -> MUST NOT enter pending_proposal, flows to watchlist!
            v2 = root / "inc_n2.json"
            v2.write_text(json.dumps({
                "schema_version": 1, "ok": True, "projection_ok": True, "unverified_batches": [],
                "window": {}, "verified_cursors": {}, "seen_events_delta": {}, "watchlist_updates": [],
                "proposal_items": [
                    {"op": "add_alias", "canonical": "Codex", "wrong": "今夜六号", "tier_hint": "aliased", "reason_codes": ["user_correction"], "days": ["2026-11-29"], "hosts": ["mac"], "sources": ["agy"], "evidence_refs": ["agy:mac:2026-11-29:22222222"], "revert_refs": [], "independent_events": 1},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            res2 = rc.run_commit_dreaming(verified_path=v2, now=day2, env=env)
            self.assertEqual(res2["pending_count"], 1)
            st2, _ = rs.load_review_state(paths["review"])
            self.assertEqual([i["wrong"] for i in st2["pending_proposal"]["items"]], ["昨夜五号"])
            wl_key6 = rs.make_watchlist_key("alias", "Codex", "今夜六号")
            self.assertIn(wl_key6, st2["watchlist"])

    def test_r3_4_history_only_claude_keeps_repeated_days_and_r3_5_dormant_stale_remote_until(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("Codex\nDormantOld\n", encoding="utf-8")

            # R3-4: Pure history.jsonl (NO projects/ dir!) with identical sentence across two different days -> BOTH kept!
            ts_d1 = int(datetime.datetime(2026, 11, 28, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)
            ts_d2 = int(datetime.datetime(2026, 11, 29, 10, 0, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)
            (paths["claude"] / "history.jsonl").write_text(
                "\n".join([
                    json.dumps({"sessionId": "h1", "timestamp": ts_d1, "project": "/Users/dev/repos/demo-proj", "display": "纯历史文件隔日同句复现测试"}, ensure_ascii=False),
                    json.dumps({"sessionId": "h2", "timestamp": ts_d2, "project": "/Users/dev/repos/demo-proj", "display": "纯历史文件隔日同句复现测试"}, ensure_ascii=False),
                ]) + "\n",
                encoding="utf-8",
            )
            payload = ec.collect_local(
                host="mac", days=7, transcripts_dir=paths["transcripts"],
                eval_runs_dir=paths["cache"] / "eval-runs", include_eval_runs=False,
                no_agent_sessions=False, exclude_patterns=(), archive_patterns=(),
                since_ts="2026-11-28T00:00:00Z", until_ts="2026-11-29T23:59:59Z",
                env=env,
            )
            cl_evs = [e for e in payload["claude"]["review_events"] if e.get("in_window")]
            self.assertEqual(len(cl_evs), 2)
            self.assertEqual(sorted(e["ymd"] for e in cl_evs), ["2026-11-28", "2026-11-29"])

            # R3-5: dormant-scan flags stale remote bundle (starts early enough, but ends 10 days before until_dt!)
            st = rs.empty_review_state()
            st["term_first_known"] = {"codex": "2026-08-01", "dormantold": "2026-08-01"}
            rs.atomic_write_review_state(paths["review"], st)
            rem_stale = root / "rem_stale.json"
            rem_stale.write_text(json.dumps({
                "host": "wsl2",
                "window": {"since_ts": "2026-08-25T00:00:00+00:00", "until_ts": "2026-11-20T00:00:00+00:00"},
                "sources": {"codex": {"status": "ok"}},
                "codex": {"status": "ok", "review_events": []},
            }), encoding="utf-8")
            dorm = rc.run_dormant_scan(
                days=90, min_age_days=60, host_label="mac",
                merge_json_paths=[rem_stale], today_override="2026-11-30", env=env,
            )
            self.assertTrue(dorm["coverage_insufficient"])
            self.assertIn("remote_window_too_short:wsl2", dorm["coverage_gaps"])
            self.assertEqual(dorm["dormant_candidates"][0]["suggested_action"], "insufficient_coverage_hold")


class TestLocalNotePreference(unittest.TestCase):
    def test_validate_local_note_compat_bounds_and_item_level_rejection(self) -> None:
        # Backward compatible: legacy state without local_note validates cleanly
        st = rs.empty_review_state()
        self.assertNotIn("local_note", st)
        self.assertEqual(rs.validate_review_state_dict(st), st)

        # Valid top-level local_note (including \n and \t) passes
        st_ok = dict(st, local_note="本端 mac\n\t默认经 SSH wsl 汇总 wsl2")
        self.assertEqual(rs.validate_review_state_dict(st_ok)["local_note"], "本端 mac\n\t默认经 SSH wsl 汇总 wsl2")

        # Explicit null, non-string, ASCII/C1 control chars, or >500 chars -> ReviewStateCorruptError
        with self.assertRaises(rs.ReviewStateCorruptError):
            rs.validate_review_state_dict(dict(st, local_note=None))
        with self.assertRaises(rs.ReviewStateCorruptError):
            rs.validate_review_state_dict(dict(st, local_note=["bad"]))
        with self.assertRaises(rs.ReviewStateCorruptError):
            rs.validate_review_state_dict(dict(st, local_note="abc\x00def"))
        with self.assertRaises(rs.ReviewStateCorruptError):
            rs.validate_review_state_dict(dict(st, local_note="abc\x0bdef"))
        with self.assertRaises(rs.ReviewStateCorruptError):
            rs.validate_review_state_dict(dict(st, local_note="abc\u0085def"))
        with self.assertRaises(rs.ReviewStateCorruptError):
            rs.validate_review_state_dict(dict(st, local_note="a" * (rs.LOCAL_NOTE_MAX_CHARS + 1)))

        # Item-level local_note is strictly forbidden in watchlist & pending_proposal
        bad_wl = rs.empty_review_state()
        bad_wl["watchlist"]["term:1234567890ab"] = {
            "kind": "term",
            "canonical": "Ghostty",
            "wrong": "",
            "first_seen": "2026-11-29",
            "last_seen": "2026-11-29",
            "days": ["2026-11-29"],
            "hosts": ["mac"],
            "sources": ["agy"],
            "reason_codes": ["semantic_domain_term"],
            "evidence_refs": ["agy:mac:2026-11-29:11111111"],
            "revert_refs": [],
            "deferred_at": None,
            "deferred_until": None,
            "local_note": "leaked item text",
        }
        with self.assertRaises(rs.ReviewStateCorruptError):
            rs.validate_review_state_dict(bad_wl)

        bad_pp = rs.empty_review_state()
        bad_pp["pending_proposal"] = {
            "proposal_id": "20261129-040000-abcd",
            "created_at": "2026-11-29T04:00:00+00:00",
            "updated_at": "2026-11-29T04:00:00+00:00",
            "next_item_seq": 2,
            "window": {},
            "items": [{
                "id": "p1",
                "op": "add_term",
                "canonical": "Ghostty",
                "wrong": "",
                "tier_hint": "plain",
                "reason_codes": ["semantic_domain_term"],
                "days": ["2026-11-29"],
                "hosts": ["mac"],
                "sources": ["agy"],
                "evidence_refs": ["agy:mac:2026-11-29:11111111"],
                "revert_refs": [],
                "independent_events": 1,
                "first_proposed_at": "2026-11-29T04:00:00+00:00",
                "local_note": "leaked proposal text",
            }],
        }
        with self.assertRaises(rs.ReviewStateCorruptError):
            rs.validate_review_state_dict(bad_pp)

        # Nested pending_proposal.window carrying local_note is also rejected, while term_first_known['note'] stays valid
        bad_win = rs.empty_review_state()
        bad_win["pending_proposal"] = {
            "proposal_id": "20261129-040000-abcd",
            "created_at": "2026-11-29T04:00:00+00:00",
            "updated_at": "2026-11-29T04:00:00+00:00",
            "next_item_seq": 1,
            "window": {"hosts": ["mac"], "local_note": "nested leak"},
            "items": [],
        }
        with self.assertRaises(rs.ReviewStateCorruptError):
            rs.validate_review_state_dict(bad_win)

        ok_tfk = rs.empty_review_state()
        ok_tfk["term_first_known"]["note"] = "2026-11-29"
        self.assertEqual(rs.validate_review_state_dict(ok_tfk)["term_first_known"]["note"], "2026-11-29")

        # Candidate JSON carrying local_note (either on an item or on the top-level envelope) is rejected by verify
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("!Codex\n", encoding="utf-8")
            work_dir = root / "work"
            work_dir.mkdir(mode=0o700)
            ev_path = work_dir / "events_index.json"
            ev_path.write_text(json.dumps({
                "E0001": {
                    "event_id": "E0001",
                    "stable_event_id": "ev-1",
                    "host": "mac",
                    "source": "agy",
                    "ts": "2026-11-29T10:00:00+00:00",
                    "date": "2026-11-29",
                    "session_id": "s1",
                    "turn_seq": 1,
                    "submitted_user": "我想用 Ghostty 终端",
                    "text": "我想用 Ghostty 终端",
                }
            }, ensure_ascii=False), encoding="utf-8")
            manifest_path = work_dir / "manifest.json"
            manifest_path.write_text(json.dumps({
                "schema_version": 1,
                "work_dir": str(work_dir),
                "events_index_file": str(ev_path),
                "batches": [{"batch_id": "batch_001", "event_ids": ["E0001"], "touched_sources": ["mac:agy"]}],
                "sources_status": {"mac:agy": {"status": "ok"}},
                "proposed_cursors": {"mac:agy": "2026-11-29T10:00:00+00:00"},
                "seen_events_delta": {"2026-11-29": ["aabbccddeeff"]},
                "window": {"from_ts": "2026-11-28T00:00:00+00:00", "to_ts": "2026-11-29T10:00:00+00:00", "hosts": ["mac"]},
            }, ensure_ascii=False), encoding="utf-8")
            cand_path = work_dir / "candidates.json"
            cand_path.write_text(json.dumps({
                "batches_completed": ["batch_001"],
                "candidates": [{
                    "op": "add_term",
                    "canonical": "Ghostty",
                    "wrong": "",
                    "tier_hint": "plain",
                    "reason_codes": ["semantic_domain_term"],
                    "cited_event_ids": ["E0001"],
                    "local_note": "forbidden on candidate",
                }],
            }, ensure_ascii=False), encoding="utf-8")
            ver = rc.run_verify(manifest_path=manifest_path, candidate_paths=[cand_path], env=env)
            vdata = json.loads(Path(ver["verified_file"]).read_text(encoding="utf-8"))
            self.assertEqual(len(vdata["proposal_items"]), 0)
            self.assertEqual(len(vdata["rejected_candidates"]), 1)
            self.assertEqual(vdata["rejected_candidates"][0]["reason"], "forbidden_freetext_reason")

            bad_env_cand = work_dir / "candidates_bad_envelope.json"
            bad_env_cand.write_text(json.dumps({
                "batches_completed": ["batch_001"],
                "local_note": "forbidden on envelope",
                "candidates": [],
            }, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(rs.ReviewStateCorruptError):
                rc.run_verify(manifest_path=manifest_path, candidate_paths=[bad_env_cand], env=env)

    def test_set_note_stdin_lifecycle_redaction_control_chars_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("!Codex\n", encoding="utf-8")

            # Clearing when review state does not exist is a no-op (does not create empty state)
            clr0 = rc.run_set_note(clear=True, env=env)
            self.assertTrue(clr0["ok"])
            self.assertFalse(clr0["written"])
            self.assertFalse(paths["review"].exists())

            # Setting note via --note-stdin initializes state atomically with 0600 mode and redacts secrets
            fake_secret = "Bearer " + "x" * 24
            with mock.patch.dict(os.environ, env, clear=True):
                out_buf = io.StringIO()
                with (
                    mock.patch("sys.stdin", io.StringIO(f"  本端 mac，汇总 wsl2 ({fake_secret})\n")),
                    mock.patch("sys.stdout", out_buf),
                ):
                    self.assertEqual(rc.main(["set-note", "--note-stdin", "--json"]), 0)
                res = json.loads(out_buf.getvalue())
            self.assertTrue(res["ok"])
            self.assertTrue(res["written"])
            self.assertFalse(res["cleared"])
            self.assertNotIn("x" * 24, res["local_note"])
            self.assertIn("[REDACTED]", res["local_note"])
            self.assertTrue(paths["review"].is_file())
            assert_private_file_mode(self, paths["review"], 0o600, allow_inherited_from_private_parent=True)
            saved_note = res["local_note"]

            # show-pending passes local_note through in both JSON and human output
            pending_json = rc.run_show_pending(env=env)
            self.assertEqual(pending_json["local_note"], saved_note)
            with mock.patch.dict(os.environ, env, clear=True):
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    self.assertEqual(rc.main(["show-pending"]), 0)
                self.assertIn("[本机偏好]", buf.getvalue())
                self.assertIn("本端 mac，汇总 wsl2", buf.getvalue())

            # Reject oversized, vertical-tab-only (\x0b), and C1 (\u0085) notes without clearing prior note
            for bad_note in ("z" * (rs.LOCAL_NOTE_MAX_CHARS + 1), "\x0b", "mac\u0085wsl"):
                with mock.patch.dict(os.environ, env, clear=True):
                    err_buf = io.StringIO()
                    with (
                        mock.patch("sys.stdin", io.StringIO(bad_note)),
                        mock.patch("sys.stderr", err_buf),
                    ):
                        self.assertEqual(rc.main(["set-note", "--note-stdin"]), 2)
                self.assertEqual(rc.run_show_pending(env=env)["local_note"], saved_note)

            # Clear removes local_note without losing other fields
            clr1 = rc.run_set_note(clear=True, env=env)
            self.assertTrue(clr1["ok"])
            self.assertTrue(clr1["written"])
            self.assertTrue(clr1["cleared"])
            on_disk = json.loads(paths["review"].read_text(encoding="utf-8"))
            self.assertNotIn("local_note", on_disk)
            self.assertEqual(rc.run_show_pending(env=env)["local_note"], "")

            # Corrupt state -> set-note fails closed & error warns about discarding local_note
            paths["review"].write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(rs.ReviewStateCorruptError) as ctx:
                rc.run_set_note(note="should fail", env=env)
            self.assertIn("local_note", str(ctx.exception))
            self.assertNotIn("losslessly", str(ctx.exception))

    def test_commit_dreaming_apply_and_concurrent_interleave_preserve_latest_local_note(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, paths = _make_isolated_env(root)
            paths["personal"].write_text("!Codex\n", encoding="utf-8")
            initial_note = "本端 mac，默认经 SSH wsl 汇总 wsl2（唯一哨兵标记_7391）"
            rc.run_set_note(note=initial_note, env=env)

            day1 = datetime.datetime(2026, 11, 29, 4, 0, 0, tzinfo=datetime.timezone.utc)
            v_path = root / "verified.json"
            v_path.write_text(json.dumps({
                "schema_version": 1,
                "ok": True,
                "projection_ok": True,
                "unverified_batches": [],
                "completed_batches": ["batch_001"],
                "window": {
                    "from_ts": "2026-11-28T00:00:00+00:00",
                    "to_ts": "2026-11-29T04:00:00+00:00",
                    "hosts": ["mac"],
                    "sources_covered": ["mac:agy"],
                    "sources_incomplete": [],
                },
                "verified_cursors": {"mac:agy": "2026-11-29T04:00:00+00:00"},
                "seen_events_delta": {"2026-11-29": ["aabbccddeeff"]},
                "proposal_items": [{
                    "op": "add_term",
                    "canonical": "Ghostty",
                    "wrong": "",
                    "tier_hint": "plain",
                    "reason_codes": ["semantic_domain_term", "multi_day"],
                    "days": ["2026-11-28", "2026-11-29"],
                    "hosts": ["mac"],
                    "sources": ["agy"],
                    "evidence_refs": ["agy:mac:2026-11-28:11111111", "agy:mac:2026-11-29:22222222"],
                    "revert_refs": [],
                    "independent_events": 2,
                }],
                "watchlist_updates": [],
                "rejected_candidates": [],
            }, ensure_ascii=False), encoding="utf-8")

            # commit-dreaming preserves local_note on disk AND never emits it to stdout
            with mock.patch.dict(os.environ, env, clear=True):
                out_buf = io.StringIO()
                with mock.patch("sys.stdout", out_buf):
                    self.assertEqual(rc.main(["commit-dreaming", "--verified", str(v_path)]), 0)
                dream_stdout = out_buf.getvalue()
                self.assertNotIn("唯一哨兵标记_7391", dream_stdout)
                self.assertNotIn("local_note", dream_stdout)

            after_dream = json.loads(paths["review"].read_text(encoding="utf-8"))
            self.assertEqual(after_dream.get("local_note"), initial_note)

            # Interleave: update local_note AFTER apply's lock-free read but BEFORE its locked commit
            pending_view = rc.run_show_pending(env=env)
            self.assertTrue(pending_view["has_pending"])
            self.assertEqual(pending_view["local_note"], initial_note)

            updated_note = "本端 mac，并发更新后的最新偏好（哨兵_9942）"
            real_lock = rs.review_and_hotwords_lock
            interleaved = {"done": False}

            def _interleaving_lock(*args, **kwargs):
                if not interleaved["done"]:
                    interleaved["done"] = True
                    rc.run_set_note(note=updated_note, env=env)
                return real_lock(*args, **kwargs)

            with mock.patch.object(rs, "review_and_hotwords_lock", side_effect=_interleaving_lock):
                apply_res = rc.run_apply(
                    decisions_payload={
                        "proposal_id": pending_view["proposal_id"],
                        "expected_personal_sha256": pending_view["personal_sha256"],
                        "expected_suppress_sha256": pending_view["suppress_sha256"],
                        "decisions": {"p1": "accept"},
                    },
                    now=day1,
                    env=env,
                )
            self.assertTrue(apply_res["ok"])
            self.assertTrue(interleaved["done"])
            after_apply = json.loads(paths["review"].read_text(encoding="utf-8"))
            self.assertEqual(after_apply.get("local_note"), updated_note)

            # apply --verified with half-write retry after concurrent set-note also preserves latest note
            v2_path = root / "verified2.json"
            v2_path.write_text(json.dumps({
                "schema_version": 1,
                "ok": True,
                "projection_ok": True,
                "unverified_batches": [],
                "completed_batches": ["batch_002"],
                "window": {
                    "from_ts": "2026-11-29T04:00:00+00:00",
                    "to_ts": "2026-11-30T04:00:00+00:00",
                    "hosts": ["mac"],
                    "sources_covered": ["mac:agy"],
                    "sources_incomplete": [],
                },
                "verified_cursors": {"mac:agy": "2026-11-30T04:00:00+00:00"},
                "seen_events_delta": {"2026-11-30": ["112233445566"]},
                "proposal_items": [{
                    "op": "add_term",
                    "canonical": "Worktree",
                    "wrong": "",
                    "tier_hint": "plain",
                    "reason_codes": ["semantic_domain_term", "multi_day"],
                    "days": ["2026-11-29", "2026-11-30"],
                    "hosts": ["mac"],
                    "sources": ["agy"],
                    "evidence_refs": ["agy:mac:2026-11-29:33333333", "agy:mac:2026-11-30:44444444"],
                    "revert_refs": [],
                    "independent_events": 2,
                }],
                "watchlist_updates": [],
                "rejected_candidates": [],
            }, ensure_ascii=False), encoding="utf-8")

            dry = rc.run_apply(
                decisions_payload={"decisions": {"p1": "accept"}},
                verified_path=v2_path,
                dry_run=True,
                now=day1 + datetime.timedelta(days=1),
                env=env,
            )
            self.assertTrue(dry["ok"])
            # Simulate exact half-write: personal.txt already written to target bytes, then concurrent set-note before retry
            retry_note = "本端 mac，半写重试期间更新的偏好（哨兵_5518）"
            rc.run_set_note(note=retry_note, env=env)
            cur_p_text = paths["personal"].read_text(encoding="utf-8")
            half_p_text = rc.apply_ops_to_personal_text(
                cur_p_text,
                [json.loads(v2_path.read_text(encoding="utf-8"))["proposal_items"][0]],
            )
            paths["personal"].write_text(half_p_text, encoding="utf-8")
            self.assertEqual(
                rc.hashlib.sha256(paths["personal"].read_bytes()).hexdigest(),
                dry["target_personal_sha256"],
            )
            apply_v2 = rc.run_apply(
                decisions_payload={
                    "expected_personal_sha256": dry["expected_personal_sha256"],
                    "expected_suppress_sha256": dry["expected_suppress_sha256"],
                    "target_personal_sha256": dry["target_personal_sha256"],
                    "target_suppress_sha256": dry["target_suppress_sha256"],
                    "decisions": {"p1": "accept"},
                },
                verified_path=v2_path,
                now=day1 + datetime.timedelta(days=1),
                env=env,
            )
            self.assertTrue(apply_v2["ok"])
            self.assertFalse(apply_v2["applied_personal"])
            after_v2 = json.loads(paths["review"].read_text(encoding="utf-8"))
            self.assertEqual(after_v2.get("local_note"), retry_note)

    def test_extract_corpus_default_dir_existing_parent_and_private_write_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env, _paths = _make_isolated_env(root)
            iso_tmp = root / "iso_tmp"
            iso_tmp.mkdir(mode=0o700)
            harden_private_path(iso_tmp, is_dir=True)
            env_with_tmp = {**env, "TMPDIR": str(iso_tmp), "TEMP": str(iso_tmp), "TMP": str(iso_tmp)}

            # 1. Default output directory (explicit=None, no --out-file / --output-dir): works without os.getuid()
            with (
                mock.patch.dict(os.environ, env_with_tmp, clear=True),
                mock.patch.object(ec.tempfile, "tempdir", None),
            ):
                buf_def = io.StringIO()
                with mock.patch("sys.stdout", buf_def):
                    rc_def = ec.main([
                        "--collect-local",
                        "--host-label", "win-default",
                        "--since", "2026-11-28T00:00:00Z",
                        "--until", "2026-11-29T23:59:59Z",
                    ])
                self.assertEqual(rc_def, 0)
            created_dirs = [p for p in iso_tmp.iterdir() if p.is_dir() and p.name.startswith("avi-hotwords-corpus-")]
            self.assertEqual(len(created_dirs), 1)
            default_dir = created_dirs[0]
            default_json = default_dir / "local_corpus.json"
            self.assertTrue(default_json.is_file())
            assert_private_dir_mode(self, default_dir, 0o700)
            assert_private_file_mode(self, default_json, 0o600)

            # 2. --out-file inside an ALREADY-EXISTING private parent directory: works without os.getuid()
            existing_parent = root / "existing_private_parent"
            existing_parent.mkdir(mode=0o700)
            harden_private_path(existing_parent, is_dir=True)
            existing_out = existing_parent / "local_existing.json"
            with mock.patch.dict(os.environ, env_with_tmp, clear=True):
                buf_ex = io.StringIO()
                with mock.patch("sys.stdout", buf_ex):
                    rc_ex = ec.main([
                        "--collect-local",
                        "--host-label", "win-existing",
                        "--since", "2026-11-28T00:00:00Z",
                        "--until", "2026-11-29T23:59:59Z",
                        "--out-file", str(existing_out),
                    ])
                self.assertEqual(rc_ex, 0)
            self.assertTrue(existing_out.is_file())
            assert_private_file_mode(self, existing_out, 0o600)

            # 3. _write_private_exclusive hardens ACL BEFORE writing bytes and unlinks on chmod_private failure
            events: list[tuple[str, int]] = []
            orig_write = os.write

            def _spy_chmod(p: Path, mode: int = 0o600, *, is_dir: bool | None = None) -> None:
                del mode, is_dir
                events.append(("chmod_private", Path(p).stat().st_size))

            def _spy_write(fd: int, buf: object) -> int:
                events.append(("write", len(bytes(buf))))  # type: ignore[arg-type]
                return orig_write(fd, buf)  # type: ignore[arg-type]

            excl_ok = existing_parent / "excl_ok.json"
            with (
                mock.patch.object(ec, "hasattr", create=True, side_effect=lambda obj, name: False if (obj is ec.os and name == "fchmod") else hasattr(obj, name)),
                mock.patch.object(ec._os_compat, "chmod_private", side_effect=_spy_chmod),
                mock.patch.object(ec.os, "write", side_effect=_spy_write),
            ):
                ec._write_private_exclusive(excl_ok, '{"ok": true}\n')
            self.assertGreaterEqual(len(events), 2)
            self.assertEqual(events[0], ("chmod_private", 0))
            self.assertEqual(events[1][0], "write")

            excl_fail = existing_parent / "excl_fail.json"
            with (
                mock.patch.object(ec, "hasattr", create=True, side_effect=lambda obj, name: False if (obj is ec.os and name == "fchmod") else hasattr(obj, name)),
                mock.patch.object(ec._os_compat, "chmod_private", side_effect=PermissionError("acl fail")),
            ):
                with self.assertRaises(PermissionError):
                    ec._write_private_exclusive(excl_fail, '{"secret": true}\n')
            self.assertFalse(excl_fail.exists())

            # 4. review_state.atomic_write_review_state (Windows path): creation-time private fd runs BEFORE write & replace
            state_dir = root / "state_win"
            state_file = state_dir / "hotwords-review.json"
            st1 = rs.empty_review_state()
            st1["local_note"] = "original-v1"
            rs.atomic_write_review_state(state_file, st1)
            assert_private_dir_mode(self, state_dir, 0o700)
            assert_private_file_mode(self, state_file, 0o600)

            st2 = rs.empty_review_state()
            st2["local_note"] = "should-not-replace"
            rs_events: list[tuple[str, str]] = []

            def _rs_spy_win_create(p: Path | str) -> int:
                rs_events.append(("win32_create_private", Path(p).name))
                raise PermissionError("win acl failed")

            with (
                mock.patch.object(rs._os_compat, "is_windows", return_value=True),
                mock.patch.object(rs._os_compat, "_win32_create_private_file_fd", side_effect=_rs_spy_win_create),
            ):
                with self.assertRaises(PermissionError):
                    rs.atomic_write_review_state(state_file, st2)
            self.assertEqual(len(rs_events), 1)
            self.assertEqual(rs_events[0][0], "win32_create_private")
            self.assertTrue(rs_events[0][1].startswith(".hotwords-review.json."))
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["local_note"], "original-v1")
            self.assertEqual([p.name for p in state_dir.iterdir()], ["hotwords-review.json"])

    def test_prepare_out_file_rejects_shared_existing_parent_without_mutating_acl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shared_parent = root / "shared_parent"
            shared_parent.mkdir(mode=0o700)
            out_target = shared_parent / "local_corpus.json"

            if os.name == "nt":
                harden_private_path(shared_parent, is_dir=True)
                self.assertTrue(_os_compat.is_private_path(shared_parent))
                sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
                icacls_exe = Path(sysroot) / "System32" / "icacls.exe"
                icacls_cmd = str(icacls_exe) if icacls_exe.is_file() else "icacls"
                subprocess.run(
                    [icacls_cmd, str(shared_parent), "/grant", "*S-1-5-11:(OI)(CI)R"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=20.0,
                    check=True,
                )
                before_acl = inspect_windows_ntfs_acl(shared_parent)
                self.assertIn("S-1-5-11", {r["sid"] for r in before_acl["rules"]})
                self.assertFalse(_os_compat.is_private_path(shared_parent))
                with self.assertRaisesRegex(ValueError, "refusing shared or non-exclusive parent directory"):
                    ec._prepare_out_file(out_target, ())
                self.assertFalse(out_target.exists())
                after_acl = inspect_windows_ntfs_acl(shared_parent)
                self.assertEqual(after_acl["sddl"], before_acl["sddl"])
                self.assertEqual(after_acl["rules"], before_acl["rules"])
            else:
                os.chmod(shared_parent, 0o755)
                self.assertFalse(_os_compat.is_private_path(shared_parent))
                with self.assertRaisesRegex(ValueError, "refusing shared or non-exclusive parent directory"):
                    ec._prepare_out_file(out_target, ())
                self.assertFalse(out_target.exists())
                self.assertEqual(stat.S_IMODE(shared_parent.stat().st_mode), 0o755)
                os.chmod(shared_parent, 0o700)
                self.assertTrue(_os_compat.is_private_path(shared_parent))
                self.assertFalse(_os_compat.is_private_path(shared_parent, expected_uid=os.getuid() + 1))
                link_dir = root / "parent_link"
                os.symlink(shared_parent, link_dir)
                self.assertFalse(_os_compat.is_private_path(link_dir))
                self.assertFalse(_os_compat.is_private_path(root / "does_not_exist"))

    def test_is_private_path_mocked_win32_dacl_matrix(self) -> None:
        class _FakeAclSizeInfo(ctypes.Structure):
            _fields_ = [
                ("AceCount", ctypes.c_uint32),
                ("AclBytesInUse", ctypes.c_uint32),
                ("AclBytesFree", ctypes.c_uint32),
            ]

        def _make_dacl_api(
            *,
            user_sid: str = "S-1-5-21-1000-2000-3000-1001",
            owner_sid: str = "S-1-5-21-1000-2000-3000-1001",
            aces: list[tuple[int, int, str | None]] | None = None,
            get_named_rc: int = 0,
            sd_val: int = 0x5000,
            dacl_val: int = 0x6000,
            open_token_ok: int = 1,
            get_acl_info_ok: int = 1,
            get_ace_fail_idx: int | None = None,
            short_hdr_idx: int | None = None,
            fail_sid_ptrs: set[int] | None = None,
        ) -> tuple[_os_compat._Win32SecurityApi, dict[str, list[object]]]:
            if aces is None:
                aces = [
                    (0, 20, "S-1-5-18"),
                    (0, 20, "S-1-5-32-544"),
                    (0, 20, user_sid),
                    (1, 20, "S-1-5-11"),
                ]
            state: dict[str, list[object]] = {"set_calls": [], "freed": []}
            sid_map: dict[int, str] = {0x1001: user_sid, 0x2001: owner_sid}
            hdr_map: dict[int, bytes] = {}
            ace_ptrs: list[int] = []
            for idx, (ace_type, ace_size, ace_sid) in enumerate(aces):
                base_ptr = 0x7000 + idx * 0x100
                ace_ptrs.append(base_ptr)
                hdr_map[base_ptr] = (
                    b"\x00\x00"
                    if short_hdr_idx == idx
                    else struct.pack("<BBH", ace_type, 0, ace_size)
                )
                if ace_sid is not None:
                    sid_map[base_ptr + 8] = ace_sid
            str_ptrs: dict[int, str] = {}
            next_str = [0x9000]
            last_err = [0]
            bad_ptrs = fail_sid_ptrs or set()

            def _open_token(_proc: Any, _acc: int, out_h: Any) -> int:
                if not open_token_ok:
                    last_err[0] = 5
                    return 0
                out_h._obj.value = 0x3001
                return 1

            def _get_tok_info(_h: Any, info_cls: int, buf: Any, size: int, ret_len: Any) -> int:
                ptr_sz = ctypes.sizeof(ctypes.c_void_p)
                if buf is None:
                    ret_len._obj.value = ptr_sz
                    last_err[0] = 122
                    return 0
                ctypes.c_void_p.from_buffer(buf).value = 0x1001 if info_cls in (1, 4) else 0
                ret_len._obj.value = ptr_sz
                return 1

            def _conv_sid(sid_ptr: Any, out_str: Any) -> int:
                raw = int(sid_ptr.value if hasattr(sid_ptr, "value") else sid_ptr)
                if raw in bad_ptrs or raw not in sid_map:
                    last_err[0] = 87
                    return 0
                sp = next_str[0]
                next_str[0] += 8
                str_ptrs[sp] = sid_map[raw]
                out_str._obj.value = sp
                return 1

            def _get_named(_p: str, _ot: int, _si: int, out_o: Any, _g: Any, out_d: Any, _s: Any, out_sd: Any) -> int:
                if out_o is not None:
                    out_o._obj.value = 0x2001 if get_named_rc == 0 else 0
                if out_d is not None:
                    out_d._obj.value = dacl_val if get_named_rc == 0 else 0
                if out_sd is not None:
                    out_sd._obj.value = sd_val
                return get_named_rc

            def _get_acl_info(_dacl: Any, out_info: Any, _sz: int, _cls: int) -> int:
                if not get_acl_info_ok:
                    return 0
                out_info._obj.AceCount = len(ace_ptrs)
                return 1

            def _get_ace(_dacl: Any, idx: int, out_ace: Any) -> int:
                if get_ace_fail_idx == idx:
                    return 0
                out_ace._obj.value = ace_ptrs[idx]
                return 1

            api = _os_compat._Win32SecurityApi(
                get_current_process=lambda: 0xFFFF,
                open_process_token=_open_token,
                get_token_information=_get_tok_info,
                convert_sid_to_string_sid=_conv_sid,
                convert_string_sd_to_sd=lambda *a: 0,
                get_sd_dacl=lambda *a: 0,
                get_named_security_info=_get_named,
                set_named_security_info=lambda *a: state["set_calls"].append(a) or 0,
                close_handle=lambda _h: 1,
                local_free=lambda p: state["freed"].append(p) or 0,
                get_last_error=lambda: last_err[0],
                set_last_error=lambda v: last_err.__setitem__(0, v),
                c_int=ctypes.c_int,
                c_uint32=ctypes.c_uint32,
                c_void_p=ctypes.c_void_p,
                create_string_buffer=ctypes.create_string_buffer,
                sizeof=ctypes.sizeof,
                byref=ctypes.byref,
                wstring_at=lambda p: str_ptrs[p],
                get_acl_information=_get_acl_info,
                get_ace=_get_ace,
                acl_size_info_cls=_FakeAclSizeInfo,
                string_at=lambda ptr, _n: hdr_map[int(ptr)],
            )
            return api, state

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parent_dir = root / "existing_win_parent"
            parent_dir.mkdir(mode=0o700)
            target = parent_dir / "corpus.json"

            with mock.patch.object(_os_compat, "is_windows", return_value=True):
                # 1. Valid private DACL (owner + SY + BA + optional DENY ACE) passes without ACL writes
                api_ok, st_ok = _make_dacl_api()
                with mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api_ok):
                    self.assertTrue(_os_compat.is_private_path(parent_dir))
                    self.assertEqual(ec._prepare_out_file(target, ()), target)
                self.assertEqual(st_ok["set_calls"], [])
                self.assertIn(0x5000, st_ok["freed"])

                # 2. Shared DACL granting Authenticated Users (S-1-5-11) fails closed with 0 ACL writes
                api_shared, st_shared = _make_dacl_api(
                    aces=[
                        (0, 20, "S-1-5-18"),
                        (0, 20, "S-1-5-32-544"),
                        (0, 20, "S-1-5-21-1000-2000-3000-1001"),
                        (0, 20, "S-1-5-11"),
                    ]
                )
                with mock.patch.object(_os_compat, "_load_win32_security_api", return_value=api_shared):
                    self.assertFalse(_os_compat.is_private_path(parent_dir))
                    with self.assertRaisesRegex(ValueError, "refusing shared or non-exclusive parent directory"):
                        ec._prepare_out_file(target, ())
                self.assertEqual(st_shared["set_calls"], [])

                # 3. Fail-closed edge cases (NULL DACL, GetNamedSecurityInfo error w/ NULL SD, foreign owner,
                #    ConvertSid errors, GetAclInformation/GetAce errors, short header, unknown ACE type, short ACE size, token error)
                bad_cases = [
                    _make_dacl_api(dacl_val=0)[0],
                    _make_dacl_api(get_named_rc=5, sd_val=0)[0],
                    _make_dacl_api(owner_sid="S-1-5-21-9999-9999-9999-500")[0],
                    _make_dacl_api(fail_sid_ptrs={0x2001})[0],
                    _make_dacl_api(get_acl_info_ok=0)[0],
                    _make_dacl_api(get_ace_fail_idx=0)[0],
                    _make_dacl_api(short_hdr_idx=0)[0],
                    _make_dacl_api(aces=[(9, 20, "S-1-5-18")])[0],
                    _make_dacl_api(aces=[(0, 8, "S-1-5-18")])[0],
                    _make_dacl_api(aces=[(0, 20, None)])[0],
                    _make_dacl_api(open_token_ok=0)[0],
                ]
                for idx, bad_api in enumerate(bad_cases):
                    with mock.patch.object(_os_compat, "_load_win32_security_api", return_value=bad_api):
                        self.assertFalse(_os_compat.is_private_path(parent_dir), f"bad_case[{idx}] must fail closed")

                # 4. Missing path and Windows reparse-point junction fail closed
                self.assertFalse(_os_compat.is_private_path(root / "missing_win_dir"))
                fake_junc = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_reparse_tag=0xA0000003)
                with mock.patch.object(_os_compat.os, "lstat", return_value=fake_junc):
                    self.assertFalse(_os_compat.is_private_path(parent_dir))
                with mock.patch.object(ec.os, "lstat", return_value=fake_junc):
                    with self.assertRaisesRegex(ValueError, "refusing symlink parent directory"):
                        ec._prepare_out_file(target, ())

    def test_validate_candidate_texts_private_tempdir_files_and_error_cleanup(self) -> None:
        observed_dirs: list[Path] = []
        base_text = "Claude Code <- 考拉德\r\nCodex\r\n"
        cand_text = "Claude Code <- 考拉德\r\nCodex\r\nAntigravity\r\n"
        sup_text = "IgnoredTerm <- 误听\r\n"

        def _spy_validate(
            cand_p: Path,
            *,
            baseline: Path | None = None,
            suppress: Path | None = None,
        ) -> dict[str, object]:
            self.assertIsNotNone(baseline)
            self.assertIsNotNone(suppress)
            assert baseline is not None and suppress is not None
            tmp_dir = cand_p.parent
            observed_dirs.append(tmp_dir)
            self.assertEqual(baseline.parent, tmp_dir)
            self.assertEqual(suppress.parent, tmp_dir)
            assert_private_dir_mode(self, tmp_dir, 0o700)
            assert_private_file_mode(self, baseline, 0o600)
            assert_private_file_mode(self, cand_p, 0o600)
            assert_private_file_mode(self, suppress, 0o600)
            self.assertEqual(baseline.read_bytes(), base_text.encode("utf-8"))
            self.assertEqual(cand_p.read_bytes(), cand_text.encode("utf-8"))
            self.assertEqual(suppress.read_bytes(), sup_text.encode("utf-8"))
            return {"ok": True}

        with mock.patch.object(rc.vh, "validate_candidate", side_effect=_spy_validate):
            res = rc._validate_candidate_texts(
                baseline_personal_text=base_text,
                candidate_personal_text=cand_text,
                candidate_suppress_text=sup_text,
            )
        self.assertEqual(res, {"ok": True})
        self.assertEqual(len(observed_dirs), 1)
        self.assertFalse(observed_dirs[0].exists())

        # Optional suppress=None path still enforces private dir + 2 private files and cleans up
        no_sup_dirs: list[Path] = []

        def _spy_validate_no_sup(
            cand_p: Path,
            *,
            baseline: Path | None = None,
            suppress: Path | None = None,
        ) -> dict[str, object]:
            assert baseline is not None
            self.assertIsNone(suppress)
            tmp_dir = cand_p.parent
            no_sup_dirs.append(tmp_dir)
            assert_private_dir_mode(self, tmp_dir, 0o700)
            assert_private_file_mode(self, baseline, 0o600)
            assert_private_file_mode(self, cand_p, 0o600)
            return {"ok": True, "no_sup": True}

        with mock.patch.object(rc.vh, "validate_candidate", side_effect=_spy_validate_no_sup):
            res2 = rc._validate_candidate_texts(
                baseline_personal_text=base_text,
                candidate_personal_text=cand_text,
                candidate_suppress_text=None,
            )
        self.assertEqual(res2, {"ok": True, "no_sup": True})
        self.assertEqual(len(no_sup_dirs), 1)
        self.assertFalse(no_sup_dirs[0].exists())

        # Exception during validate_candidate still removes the temporary directory and files
        err_dirs: list[Path] = []

        def _spy_validate_boom(
            cand_p: Path,
            *,
            baseline: Path | None = None,
            suppress: Path | None = None,
        ) -> dict[str, object]:
            assert baseline is not None and suppress is not None
            err_dirs.append(cand_p.parent)
            assert_private_dir_mode(self, cand_p.parent, 0o700)
            assert_private_file_mode(self, cand_p, 0o600)
            raise RuntimeError("simulated validate failure")

        with mock.patch.object(rc.vh, "validate_candidate", side_effect=_spy_validate_boom):
            with self.assertRaisesRegex(RuntimeError, "simulated validate failure"):
                rc._validate_candidate_texts(
                    baseline_personal_text=base_text,
                    candidate_personal_text=cand_text,
                    candidate_suppress_text=sup_text,
                )
        self.assertEqual(len(err_dirs), 1)
        self.assertFalse(err_dirs[0].exists())


if __name__ == "__main__":
    unittest.main()
