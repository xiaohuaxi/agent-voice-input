"""Offline unit tests for .agents/skills/voice-eval/scripts/eval_recordings.py."""
from __future__ import annotations

import array
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input.asr_providers import AsrResult  # noqa: E402
from agent_voice_input.audio_proc import pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.refiner_core import RefinerResult, build_refiner_request_blocks  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.workspace_ctx import SessionMatch  # noqa: E402
from tests._win_test_helpers import (  # noqa: E402
    assert_private_dir_mode,
    assert_private_file_mode,
    harden_private_path,
)


def _load_eval_module():
    script_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "eval_recordings.py"
    if not script_path.is_file() and not (REPO_ROOT / ".agents").exists():
        return None
    spec = importlib.util.spec_from_file_location("eval_recordings_mod", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


EVAL = _load_eval_module()


def setUpModule() -> None:
    if EVAL is None:
        raise unittest.SkipTest("repo-only .agents/skills/voice-eval is pruned from sdist")


def _make_isolated_env(home: Path, **extra: str) -> dict[str, str]:
    """Build a whitelist-isolated environment (safe for clear=True on POSIX and native Windows)."""
    env: dict[str, str] = {}
    for key in ("PATH", "SystemRoot", "COMSPEC", "TEMP", "TMP", "PATHEXT", "WINDIR"):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    if os.name == "nt":
        drive, tail = os.path.splitdrive(str(home))
        if drive:
            env["HOMEDRIVE"] = drive
            env["HOMEPATH"] = tail or "\\"
    env.update(extra)
    return env


def _make_voiced_wav(duration_sec: float = 3.0, freq_hz: float = 220.0) -> bytes:
    n = int(16000 * duration_sec)
    samples = array.array(
        "h",
        (int(6000 * math.sin(2.0 * math.pi * freq_hz * i / 16000.0)) for i in range(n)),
    )
    return pack_pcm16_mono_wav(samples, sample_rate=16000)


class PointInTimeTruncationTests(unittest.TestCase):
    def test_agy_truncation_excludes_self_and_future_turns_while_capturing_submitted_ref(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "transcript_full.jsonl"
            dst = root / "out" / "trunc.jsonl"
            records = [
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-18T02:00:00Z",
                    "content": "<USER_REQUEST>先看一下 refiner.py 的缓存逻辑</USER_REQUEST>",
                },
                {
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-18T02:00:10Z",
                    "content": "已检查 SessionTracker 与 build_refiner_request_blocks。",
                },
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-11-18T02:01:05Z",
                    "content": "<USER_REQUEST>SECRET_LEAK_SELF_UTTERANCE 顺便改一下超时</USER_REQUEST>",
                },
                {
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-18T02:01:20Z",
                    "content": "FUTURE_ASSISTANT_LEAK 已修改超时配置。",
                },
            ]
            src.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")

            # Utterance recorded from 02:00:30Z (cutoff) to 02:01:03Z (stop)
            cutoff_ts = EVAL.extract_jsonl_record_ts({"ts": "2026-11-18T02:00:30Z"})
            stop_ts = EVAL.extract_jsonl_record_ts({"ts": "2026-11-18T02:01:03Z"})
            assert cutoff_ts is not None and stop_ts is not None

            kept_n, submitted_ref, submitted_ts = EVAL.truncate_session_jsonl_point_in_time(
                src,
                cli="agy",
                cutoff_ts=cutoff_ts,
                stop_ts=stop_ts,
                dst_jsonl=dst,
            )
            self.assertEqual(kept_n, 2)
            assert_private_file_mode(self, dst, 0o600, allow_inherited_from_private_parent=True)
            self.assertEqual(submitted_ref, "SECRET_LEAK_SELF_UTTERANCE 顺便改一下超时")
            self.assertIsNotNone(submitted_ts)

            tracker = SessionTracker(home_dir=root, runtime_dir=root / "rt", proc_root=root / "no_proc", env={})
            snap = tracker.sync_session(
                match=SessionMatch(cli="agy", session_id="s1", jsonl_path=str(dst), cwd="", matched_by="test")
            )
            assert snap is not None
            self.assertEqual(len(snap.clean_turns), 2)
            joined = "\n".join(t for _, t in snap.clean_turns)
            self.assertIn("refiner.py", joined)
            self.assertNotIn("SECRET_LEAK_SELF_UTTERANCE", joined)
            self.assertNotIn("FUTURE_ASSISTANT_LEAK", joined)

    def test_codex_untimestamped_header_kept_but_post_cutoff_untimestamped_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "rollout-test.jsonl"
            dst = root / "trunc.jsonl"
            lines = [
                {"type": "session_meta", "payload": {"id": "cid-1", "source": "cli", "cwd": ""}},
                {
                    "timestamp": "2026-11-18T02:00:05Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "历史问题"}]},
                    },
                },
                {
                    "timestamp": "2026-11-18T02:02:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "UserMessage", "content": [{"type": "text", "text": "当前录音提交稿"}]},
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "item": {"type": "AgentMessage", "content": [{"type": "text", "text": "无时间戳未来回复"}]},
                    },
                },
            ]
            src.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
            cutoff_ts = EVAL.extract_jsonl_record_ts({"ts": "2026-11-18T02:01:30Z"})
            stop_ts = EVAL.extract_jsonl_record_ts({"ts": "2026-11-18T02:01:58Z"})
            kept_n, sub_ref, _ = EVAL.truncate_session_jsonl_point_in_time(
                src, cli="codex", cutoff_ts=cutoff_ts, stop_ts=stop_ts, dst_jsonl=dst
            )
            self.assertEqual(kept_n, 2)
            self.assertEqual(sub_ref, "当前录音提交稿")
            raw_trunc = dst.read_text(encoding="utf-8")
            self.assertNotIn("当前录音提交稿", raw_trunc)
            self.assertNotIn("无时间戳未来回复", raw_trunc)


class MetricsAndReplayTests(unittest.TestCase):
    def test_sample_and_aggregate_metrics_and_redacted_compare(self) -> None:
        m_bad = EVAL.evaluate_sample_metrics(
            "呃那个 To B X 里面的 Lula 模型还有 refiner 点 py 改一下，对，主要就是这些。",
            "To B X 里面的 Lula 模型还有 refiner 点 py 改一下。嗯。对，主要就是这些。",
            session_hotwords=("SessionTracker",),
        )
        self.assertGreaterEqual(m_bad["homophone_error_hits"], 3)
        self.assertGreaterEqual(m_bad["filler_residue_hits"], 2)
        self.assertFalse(m_bad["has_newline"])

        m_good = EVAL.evaluate_sample_metrics(
            "呃那个 To B X 里面的 Lula 模型还有 refiner 点 py 改一下，对，主要就是这些。",
            "把 Codex 里的 Luna 模型和 refiner.py 改一下。\n顺便对齐 SessionTracker。",
            session_hotwords=("SessionTracker",),
        )
        self.assertEqual(m_good["homophone_error_hits"], 0)
        self.assertEqual(m_good["filler_residue_hits"], 0)
        self.assertGreaterEqual(m_good["canonical_tech_hits"], 4)
        self.assertTrue(m_good["has_newline"])

        samples_base = [
            {
                "recording_name": "rec-1.mp3",
                "recording_sha1": "sha_1",
                "ok": True,
                "duration_sec": 5.0,
                "session_tag": "agy#11111111",
                "asr_cached": False,
                "asr_ms": 1200,
                "refine_ms": 1800,
                "is_warm": False,
                "cache_hit_pct": 0.0,
                "asr_draft": "初稿一",
                "refined_text": "SECRET_PROSE_ONE sk-secret123456789",
                "submitted_user_ref": "提交一",
                **m_bad,
            },
            {
                "recording_name": "rec-2.mp3",
                "recording_sha1": "sha_2",
                "ok": True,
                "duration_sec": 25.0,
                "session_tag": "agy#11111111",
                "asr_cached": True,
                "asr_ms": 2400,
                "refine_ms": 2200,
                "is_warm": True,
                "cache_hit_pct": 94.5,
                "asr_draft": "初稿二",
                "refined_text": "SECRET_PROSE_TWO",
                "submitted_user_ref": "提交二",
                **m_bad,
            },
        ]
        samples_cand = [
            {**samples_base[0], "refine_ms": 1500, "refined_text": "CAND_PROSE_ONE", **m_good},
            {**samples_base[1], "refine_ms": 1700, "cache_hit_pct": 96.0, "refined_text": "CAND_PROSE_TWO", **m_good},
        ]
        agg = EVAL.aggregate_run_metrics(samples_base)
        self.assertEqual(agg["valid_samples"], 2)
        self.assertEqual(agg["long_samples"], 1)
        self.assertEqual(agg["warm_cache_hit_pct_p50"], 94.5)

        with tempfile.TemporaryDirectory() as td:
            diff_p = Path(td) / "eval-runs" / "diff_base_vs_cand.md"
            table_md = EVAL.compare_runs(
                {"tag": "base", "samples": samples_base},
                {"tag": "cand", "samples": samples_cand},
                diff_out_path=diff_p,
                redact_fn=lambda s: s.replace("sk-secret123456789", "[REDACTED]"),
                diff_disp="~/.cache/agent-voice-input/eval-runs/diff_base_vs_cand.md",
            )
            self.assertNotIn("SECRET_PROSE", table_md)
            self.assertNotIn("CAND_PROSE", table_md)
            assert_private_file_mode(self, diff_p, 0o600, allow_inherited_from_private_parent=True)
            diff_txt = diff_p.read_text(encoding="utf-8")
            self.assertNotIn("sk-secret123456789", diff_txt)
            self.assertIn("[REDACTED]", diff_txt)

    def test_end_to_end_cli_replay_asr_cache_and_sticky_session_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rec_dir = root / "recordings"
            eval_dir = root / "eval-runs"
            host_rt = root / "host-rt"
            rec_dir.mkdir(parents=True)
            host_rt.mkdir(parents=True)

            sid = "395438e5-0000-4000-8000-000000000001"
            brain_logs = home / ".gemini" / "antigravity-cli" / "brain" / sid / ".system_generated" / "logs"
            brain_logs.mkdir(parents=True)
            cfg_file = home / ".agent-voice-input" / "config.toml"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text('[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "codex"\n', encoding="utf-8")
            hw_dir = home / ".agent-voice-input" / "hotwords"
            hw_dir.mkdir(parents=True)
            (hw_dir / "personal.txt").write_text("!Antigravity <- 反重力\n", encoding="utf-8")

            t0 = 1794967200.0
            transcript = brain_logs / "transcript_full.jsonl"
            transcript.write_text(
                "\n".join(
                    json.dumps(r, ensure_ascii=False)
                    for r in [
                        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": t0 - 60, "content": "查看 SessionTracker"},
                        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": t0 - 50, "content": "SessionTracker 位于 session_ctx.py"},
                        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": t0 + 12, "content": "第一条口述提交稿"},
                        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": t0 + 18, "content": "收到第一条回复"},
                        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": t0 + 42, "content": "第二条口述提交稿"},
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            r1 = rec_dir / "rec-20261118-100010-aaaaaa.wav"
            r2 = rec_dir / "rec-20261118-100040-bbbbbb.wav"
            r1.write_bytes(_make_voiced_wav(4.0))
            r2.write_bytes(_make_voiced_wav(12.0))
            os.utime(r1, (t0 + 10.0, t0 + 10.0))
            os.utime(r2, (t0 + 40.0, t0 + 40.0))

            (host_rt / "diag.jsonl").write_text(
                "\n".join(
                    json.dumps(r)
                    for r in [
                        {"ts": t0 + 11.5, "ok": True, "session_key": f"agy:{sid}", "raw_audio_sec": 4.0, "total_ms": 1500, "ctx_chars": 65},
                        {"ts": t0 + 42.0, "ok": True, "session_key": f"agy:{sid}", "raw_audio_sec": 12.0, "total_ms": 2000, "ctx_chars": 110},
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            asr_calls: list[int] = []
            seen_ctx_Turn_counts: list[tuple[str, int]] = []

            class FakeAsr:
                provider_name = "dashscope"

                def transcribe(self, wav_bytes: bytes, context=None, **kwargs) -> AsrResult:
                    asr_calls.append(len(wav_bytes))
                    idx = len(asr_calls)
                    return AsrResult(
                        text=f"初稿第{idx}条 private_utterance_{idx}",
                        provider="dashscope",
                        model="qwen3-asr-flash",
                        latency_ms=300 * idx,
                    )

            class FakeRefiner:
                provider_name = "codex"

                def __init__(self) -> None:
                    self.calls = 0

                def prepare_session(self, session_key: str) -> None:
                    pass

                def refine(self, asr_res, *, session_key: str = "", tracker=None, vocabulary_hints: str = "", **kwargs) -> RefinerResult:
                    self.calls += 1
                    assert "<vocabulary_hints" in vocabulary_hints and "Antigravity" in vocabulary_hints
                    st = tracker.get_state(session_key) if tracker else None
                    turns_n = len(st.clean_turns) if st else 0
                    seen_ctx_Turn_counts.append((session_key, turns_n))
                    blocks, _ = build_refiner_request_blocks(tracker_cfg, asr_res.text, session_key=session_key, tracker=tracker)
                    joined_ctx = "\n".join(blocks)
                    if self.calls == 1:
                        assert "第一条口述提交稿" not in joined_ctx
                        assert "收到第一条回复" not in joined_ctx
                    else:
                        assert "第一条口述提交稿" in joined_ctx
                        assert "第二条口述提交稿" not in joined_ctx
                    return RefinerResult(
                        text=f"精修第{self.calls}条 SessionTracker",
                        provider="codex",
                        model="gpt-6-luna",
                        latency_ms=400,
                        context_chars=sum(len(b) for b in blocks),
                        context_chunks=len(blocks),
                        input_tokens=2000,
                        cached_input_tokens=0 if self.calls == 1 else 1900,
                        output_tokens=20,
                        reasoning_tokens=0,
                    )

                def close(self) -> None:
                    pass

            tracker_cfg, _ = EVAL.load_config(config_path=cfg_file, home_dir=home, env={"HOME": str(home), "API_KEY_ALI": "sk-fake-ali-key"}, load_default_env_files=False)
            common_args = [
                "--config", str(cfg_file),
                "--home-dir", str(home),
                "--recordings-dir", str(rec_dir),
                "--eval-dir", str(eval_dir),
                "--host-runtime-dir", str(host_rt),
                "--no-git-status",
            ]

            with (
                mock.patch.dict(os.environ, {"HOME": str(home), "API_KEY_ALI": "sk-fake-ali-key"}, clear=False),
                mock.patch.object(EVAL, "create_asr_provider", side_effect=lambda *a, **kw: FakeAsr()),
                mock.patch.object(EVAL, "create_refiner", side_effect=lambda *a, **kw: FakeRefiner()),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                buf1 = io.StringIO()
                with mock.patch("sys.stdout", buf1):
                    rc1 = EVAL.main([*common_args, "--tag", "base_v1"])
                self.assertEqual(rc1, 0)
                self.assertEqual(len(asr_calls), 2)
                # Utterance 1 saw 2 historical turns; utterance 2 saw 4 historical turns on same session_key
                self.assertEqual(seen_ctx_Turn_counts, [(f"agy:{sid}", 2), (f"agy:{sid}", 4)])
                self.assertNotIn("private_utterance", buf1.getvalue())

                # Second run reuses Stage 1 ASR disk cache (0 new ASR calls)
                buf2 = io.StringIO()
                with mock.patch("sys.stdout", buf2):
                    rc2 = EVAL.main([*common_args, "--tag", "cand_v2"])
                self.assertEqual(rc2, 0)
                self.assertEqual(len(asr_calls), 2)

                # Compare mode
                buf3 = io.StringIO()
                with mock.patch("sys.stdout", buf3):
                    rc3 = EVAL.main([*common_args, "--compare", "base_v1", "cand_v2"])
                self.assertEqual(rc3, 0)
                self.assertNotIn("private_utterance", buf3.getvalue())

                # Pure Stage 2 replay via --asr-from reuses frozen base_v1 asr_draft with 0 ASR calls
                buf4 = io.StringIO()
                with mock.patch("sys.stdout", buf4):
                    rc4 = EVAL.main([*common_args, "--tag", "cand_stage2", "--manifest-from", "base_v1", "--asr-from", "base_v1"])
                self.assertEqual(rc4, 0)
                self.assertEqual(len(asr_calls), 2)
                s2_doc = json.loads((eval_dir / "cand_stage2.json").read_text(encoding="utf-8"))
                self.assertEqual(len(s2_doc["samples"]), 2)
                self.assertTrue(all(s["asr_cached"] for s in s2_doc["samples"]))
                self.assertTrue(all("is_single_hop_refined" in s for s in s2_doc["samples"]))

                # Missing --manifest-from exits non-zero instead of silently writing 0-sample run
                with self.assertRaises(SystemExit):
                    EVAL.main([*common_args, "--tag", "bad_mf", "--manifest-from", "nonexistent_manifest"])

            # Refuses placing eval output inside repository
            with self.assertRaises(ValueError):
                EVAL._resolve_eval_dir({}, str(REPO_ROOT))
            with self.assertRaises(ValueError):
                EVAL._resolve_eval_dir({}, str(REPO_ROOT / "sub-eval"))

            # Tight CJK-adjacent homophone errors & canonical Opus/Codex/Luna hits
            m_cjk = EVAL.evaluate_sample_metrics(
                "把那个To B X订阅里的Lula模型和refiner点py改一下，就这一点我再补充一下。",
                "把那个To B X订阅里的Lula模型和refiner点py改一下。就这一点我再补充一下。",
            )
            self.assertGreaterEqual(m_cjk["homophone_error_hits"], 3)
            self.assertGreaterEqual(m_cjk["filler_residue_hits"], 1)
            m_cjk_fixed = EVAL.evaluate_sample_metrics(
                "把那个To B X订阅里的Lula模型和refiner点py改一下，就这一点我再补充一下。",
                "把Codex订阅里的Luna模型、Opus和refiner.py改一下。",
            )
            self.assertEqual(m_cjk_fixed["homophone_error_hits"], 0)
            self.assertEqual(m_cjk_fixed["filler_residue_hits"], 0)
            self.assertGreaterEqual(m_cjk_fixed["canonical_tech_hits"], 4)

            assert_private_dir_mode(self, eval_dir, 0o700)
            for fname in ("asr_cache.json", "base_v1.json", "cand_v2.json", "diff_base_v1_vs_cand_v2.md"):
                fpath = eval_dir / fname
                self.assertTrue(fpath.is_file(), fname)
                assert_private_file_mode(self, fpath, 0o600, allow_inherited_from_private_parent=True)

    def test_v091_single_hop_replay_bypasses_asr_cache_tracks_e2e_backticks_and_paired_retention(self) -> None:
        diag_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "diagnose_live.py"
        diag_spec = importlib.util.spec_from_file_location("diagnose_live_mod", diag_path)
        assert diag_spec is not None and diag_spec.loader is not None
        diag_mod = importlib.util.module_from_spec(diag_spec)
        diag_spec.loader.exec_module(diag_mod)

        # 1. diagnose_live: single_hop_passthrough is NOT flagged as FALLBACK and uses 3300ms threshold
        flags_fast = diag_mod._diagnose_record_flags(
            {
                "ok": True,
                "session_key": "agy:1",
                "refiner_provider": "off",
                "refiner_fallback": "single_hop_passthrough",
                "asr_ms": 2200,
                "refine_ms": 0,
                "input_tokens": 12000,
                "cached_input_tokens": 10000,
                "ctx_chars": 45000,
            },
            is_first_for_session=False,
        )
        self.assertEqual(flags_fast, [])
        flags_slow = diag_mod._diagnose_record_flags(
            {
                "ok": True,
                "session_key": "",
                "refiner_provider": "off",
                "refiner_fallback": "single_hop_passthrough",
                "asr_ms": 6500,
                "refine_ms": 0,
            },
            is_first_for_session=True,
        )
        self.assertIn("NO_SESSION_CTX", flags_slow)
        self.assertIn("ASR_SLOW", flags_slow)
        self.assertTrue(all(not f.startswith("FALLBACK") for f in flags_slow))
        # general mode does NOT warn NO_SESSION_CTX; force_on_single_hop keeps 6000ms single-hop ASR threshold via is_single_hop_refined
        flags_gen_sh = diag_mod._diagnose_record_flags(
            {
                "ok": True,
                "mode": "general",
                "session_key": "",
                "is_single_hop_refined": True,
                "refiner_provider": "openrouter",
                "refiner_fallback": "",
                "asr_ms": 2500,
                "refine_ms": 600,
            },
            is_first_for_session=True,
        )
        self.assertEqual(flags_gen_sh, [])

        # 2. Single-hop replay attaches context_blocks, skips asr_cache.json, records e2e_ms/backtick_hits,
        #    and computes paired char_retention against a two-stage baseline
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rec_dir, eval_dir, host_rt = root / "home", root / "rec", root / "eval", root / "rt"
            rec_dir.mkdir(parents=True)
            host_rt.mkdir(parents=True)
            sid = "395438e5-0000-4000-8000-000000000009"
            brain_logs = home / ".gemini" / "antigravity-cli" / "brain" / sid / ".system_generated" / "logs"
            brain_logs.mkdir(parents=True)
            cfg_file = home / ".agent-voice-input" / "config.toml"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text('[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "off"\n', encoding="utf-8")

            t0 = 1794967200.0
            (brain_logs / "transcript_full.jsonl").write_text(
                "\n".join(
                    json.dumps(r, ensure_ascii=False)
                    for r in [
                        {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": t0 - 60, "content": "看 refiner.py"},
                        {"source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": t0 - 50, "content": "已打开 refiner.py"},
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            r1 = rec_dir / "rec-20261118-100010-111111.wav"
            r2 = rec_dir / "rec-20261118-100040-222222.wav"
            r1.write_bytes(_make_voiced_wav(4.0))
            r2.write_bytes(_make_voiced_wav(12.0))
            os.utime(r1, (t0 + 10.0, t0 + 10.0))
            os.utime(r2, (t0 + 40.0, t0 + 40.0))
            (host_rt / "diag.jsonl").write_text(
                "\n".join(
                    json.dumps(r)
                    for r in [
                        {"ts": t0 + 11.0, "ok": True, "session_key": f"agy:{sid}", "raw_audio_sec": 4.0, "total_ms": 900},
                        {"ts": t0 + 41.0, "ok": True, "session_key": f"agy:{sid}", "raw_audio_sec": 12.0, "total_ms": 950},
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            sh_calls: list[Any] = []

            class FakeSingleHopAsr:
                provider_name = "dashscope"
                single_hop = True

                def transcribe(self, wav_bytes: bytes, context=None, **kw) -> AsrResult:
                    sh_calls.append(context)
                    n = len(sh_calls)
                    return AsrResult(
                        text="把 `refiner.py` 改好" if n == 1 else "直接把 refiner.py 改好就行",
                        provider="dashscope",
                        model="qwen3.8-omni-flash",
                        latency_ms=920 if n == 1 else 860,
                        is_single_hop_refined=True,
                        input_tokens=5000,
                        cached_input_tokens=0 if n == 1 else 4500,
                        output_tokens=10,
                        reasoning_tokens=0,
                        context_chars=sum(len(b) for b in (context.context_blocks if context else ())),
                        context_chunks=len(context.context_blocks if context else ()),
                    )

            common = [
                "--config", str(cfg_file),
                "--home-dir", str(home),
                "--recordings-dir", str(rec_dir),
                "--eval-dir", str(eval_dir),
                "--host-runtime-dir", str(host_rt),
                "--no-git-status",
            ]
            with (
                mock.patch.dict(os.environ, {"HOME": str(home), "API_KEY_ALI": "sk-fake-ali-key"}, clear=False),
                mock.patch.object(EVAL, "create_asr_provider", side_effect=lambda *a, **kw: FakeSingleHopAsr()),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                with mock.patch("sys.stdout", io.StringIO()):
                    EVAL.main([*common, "--asr-model", "qwen3.8-omni-flash", "--tag", "sh_run1"])
                    EVAL.main([*common, "--asr-model", "qwen3.8-omni-flash", "--tag", "sh_run2"])
                # Single-hop MUST NOT reuse asr_cache.json across runs (4 real calls across 2 runs)
                self.assertEqual(len(sh_calls), 4)
                self.assertTrue(all(len(c.context_blocks) >= 1 for c in sh_calls))
                self.assertFalse((eval_dir / "asr_cache.json").exists())

                sh_doc = json.loads((eval_dir / "sh_run1.json").read_text(encoding="utf-8"))
                self.assertIsNone(sh_doc["aggregate"]["char_retention_p50"])
                self.assertEqual(sh_doc["aggregate"]["e2e_ms_p50"], 890.0)
                self.assertEqual(sh_doc["aggregate"]["warm_cache_hit_pct_p50"], 90.0)
                self.assertEqual(sh_doc["aggregate"]["backtick_hits"], 2)
                self.assertEqual(sh_doc["aggregate"]["backtick_samples"], 1)

                # Write synthetic two-stage base with real asr_draft and verify paired retention calculation
                base_two_stage = {
                    "tag": "two_stage_base",
                    "meta": {"asr_provider": "dashscope"},
                    "samples": [
                        {
                            **sh_doc["samples"][0],
                            "used_fallback": "",
                            "asr_ms": 1200,
                            "refine_ms": 1500,
                            "e2e_ms": 2700,
                            "asr_draft": "呃那个把 refiner 点 py 改好一下吧",
                            "asr_chars": 23,
                            "char_retention": 0.6,
                        },
                        {
                            **sh_doc["samples"][1],
                            "used_fallback": "",
                            "asr_ms": 1400,
                            "refine_ms": 1600,
                            "e2e_ms": 3000,
                            "asr_draft": "嗯直接把那个 refiner 点 py 改好就行了",
                            "asr_chars": 25,
                            "char_retention": 0.7,
                        },
                    ],
                }
                cmp_md = EVAL.compare_runs(base_two_stage, sh_doc)
                self.assertIn("Single-hop `char_retention` is computed relative to the paired Stage 1 `asr_draft`", cmp_md)
                self.assertNotIn("| Char retention `final/asr` p50 (all / `>=10s`) | `56.5% / 68.0%` | `- / -` |", cmp_md)

                # Legacy single-hop JSON (where asr_draft duplicated refined_text) still uses paired two-stage draft
                legacy_sh_doc = {
                    **sh_doc,
                    "samples": [{**s, "asr_draft": s["refined_text"], "asr_chars": len(s["refined_text"]), "char_retention": 1.0} for s in sh_doc["samples"]],
                }
                cmp_legacy_md = EVAL.compare_runs(base_two_stage, legacy_sh_doc)
                self.assertNotIn("100.0% / 100.0%", cmp_legacy_md)

                # --asr-from on a single-hop JSON recovers refined_text instead of treating empty asr_draft as empty_asr
                with mock.patch("sys.stdout", io.StringIO()):
                    EVAL.main([*common, "--asr-from", "sh_run1", "--tag", "sh_from_frozen"])
                sh_frozen_doc = json.loads((eval_dir / "sh_from_frozen.json").read_text(encoding="utf-8"))
                self.assertEqual(sh_frozen_doc["aggregate"]["valid_samples"], 2)
                self.assertTrue(all(s["ok"] and s["refined_text"] for s in sh_frozen_doc["samples"]))

                # mode='general' telemetry record MUST NOT fallback-match nearby CLI session history
                r3 = rec_dir / "rec-20261118-100050-333333.wav"
                r3.write_bytes(_make_voiced_wav(4.0))
                os.utime(r3, (t0 + 50.0, t0 + 50.0))
                (host_rt / "diag.jsonl").write_text(
                    "\n".join(
                        json.dumps(r)
                        for r in [
                            {"ts": t0 + 11.0, "ok": True, "session_key": f"agy:{sid}", "raw_audio_sec": 4.0, "total_ms": 900},
                            {"ts": t0 + 41.0, "ok": True, "session_key": f"agy:{sid}", "raw_audio_sec": 12.0, "total_ms": 950},
                            {"ts": t0 + 51.0, "ok": True, "mode": "general", "session_key": "", "raw_audio_sec": 4.0, "total_ms": 800},
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                sh_calls.clear()
                with mock.patch("sys.stdout", io.StringIO()):
                    EVAL.main([*common, "--asr-model", "qwen3.8-omni-flash", "--tag", "sh_with_gen"])
                gen_doc = json.loads((eval_dir / "sh_with_gen.json").read_text(encoding="utf-8"))
                gen_sample = [s for s in gen_doc["samples"] if s["recording_name"] == r3.name][0]
                self.assertEqual(gen_sample["mode"], "general")
                self.assertEqual(gen_sample["session_tag"], "none")
                self.assertEqual(gen_sample["ctx_chunks"], 0)

    def test_v010_asr_cache_slot_isolation_and_manifest_denominator_accuracy(self) -> None:
        # 1. Same (provider, model) with different Doubao slot / mode / API / effort / base_url produce distinct cache keys
        k_default, _ = EVAL.make_asr_cache_key("sha1a", "doubao", "bigmodel", ("Codex",))
        k_turbo, _ = EVAL.make_asr_cache_key(
            "sha1a", "doubao", "bigmodel", ("Codex",), resource_id="volc.bigasr.auc_turbo", doubao_mode="flash"
        )
        k_seed2, _ = EVAL.make_asr_cache_key(
            "sha1a", "doubao", "bigmodel", ("Codex",), resource_id="volc.seedasr.auc", doubao_mode="submit"
        )
        k_submit1, _ = EVAL.make_asr_cache_key(
            "sha1a", "doubao", "bigmodel", ("Codex",), resource_id="volc.bigasr.auc", doubao_mode="submit"
        )
        k_custom_url, _ = EVAL.make_asr_cache_key(
            "sha1a", "doubao", "bigmodel", ("Codex",), base_url="https://custom.example.test/api"
        )
        k_effort, _ = EVAL.make_asr_cache_key(
            "sha1a", "dashscope", "qwen3-asr-flash", ("Codex",), asr_effort="low"
        )
        k_api, _ = EVAL.make_asr_cache_key(
            "sha1a", "dashscope", "qwen3-asr-flash", ("Codex",), asr_api="chat-completions"
        )
        self.assertEqual(len({k_default, k_turbo, k_seed2, k_submit1, k_custom_url}), 5)
        self.assertNotEqual(k_effort, k_api)
        # All slots (including default) use versioned v2 cache key with slot fingerprint to prevent legacy cache collision
        self.assertTrue(k_default.startswith("v2:"))
        self.assertIn(":slot=", k_default)
        self.assertTrue(k_turbo.startswith("v2:"))
        self.assertIn(":slot=", k_turbo)
        # Alias provider name normalizes identically in cache key
        k_volc_alias, _ = EVAL.make_asr_cache_key("sha1a", "volcengine", "bigmodel", ("Codex",))
        self.assertEqual(k_volc_alias, k_default)

        # 2. End-to-end replay: Doubao 1.0 vs Doubao 2.0 slots do NOT collide in asr_cache.json,
        #    and --manifest-from deduplicates identical SHA1s & reports accurate expected/missing denominators
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rec_dir, eval_dir, host_rt = root / "home", root / "rec", root / "eval", root / "rt"
            rec_dir.mkdir(parents=True)
            host_rt.mkdir(parents=True)
            cfg_file = home / ".agent-voice-input" / "config.toml"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text('[asr]\nprovider = "doubao"\n[refiner]\nprovider = "off"\n', encoding="utf-8")

            t0 = 1794967200.0
            r1 = rec_dir / "rec-20261118-100010-111111.wav"
            r2 = rec_dir / "rec-20261118-100020-222222.wav"
            wav1 = _make_voiced_wav(3.0, freq_hz=220.0)
            wav2 = _make_voiced_wav(4.0, freq_hz=330.0)
            r1.write_bytes(wav1)
            r2.write_bytes(wav2)
            os.utime(r1, (t0 + 10.0, t0 + 10.0))
            os.utime(r2, (t0 + 20.0, t0 + 20.0))

            seen_rids: list[str] = []

            def _make_fake_asr(cfg_arg, *_a, **_kw):
                rid = cfg_arg.asr.doubao_resource_id

                class _SlotAsr:
                    provider_name = "doubao"
                    single_hop = False

                    def transcribe(self, _wav: bytes, context=None, **kw) -> AsrResult:
                        seen_rids.append(rid)
                        return AsrResult(text=f"slot-{rid}", provider="doubao", model="bigmodel", latency_ms=100)

                return _SlotAsr()

            common = [
                "--config", str(cfg_file),
                "--home-dir", str(home),
                "--recordings-dir", str(rec_dir),
                "--eval-dir", str(eval_dir),
                "--host-runtime-dir", str(host_rt),
                "--no-git-status",
            ]
            with (
                mock.patch.dict(os.environ, {"HOME": str(home), "DOUBAO_ASR_API_KEY": "db-key-test"}, clear=False),
                mock.patch.object(EVAL, "create_asr_provider", side_effect=_make_fake_asr),
            ):
                with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                    rc1 = EVAL.main([
                        *common, "--tag", "db_v1",
                        "--asr-resource-id", "volc.bigasr.auc_turbo", "--asr-doubao-mode", "flash",
                    ])
                    rc2 = EVAL.main([
                        *common, "--tag", "db_v2",
                        "--asr-resource-id", "volc.seedasr.auc", "--asr-doubao-mode", "submit",
                    ])
                self.assertEqual((rc1, rc2), (0, 0))
                # Both slots ran 2 ASR calls (4 total, zero cross-slot cache collision!)
                self.assertEqual(
                    seen_rids,
                    ["volc.bigasr.auc_turbo", "volc.bigasr.auc_turbo", "volc.seedasr.auc", "volc.seedasr.auc"],
                )

                # Add a duplicate copy of r1 (same SHA1) and verify --manifest-from deduplicates it (2 samples, not 3)
                r1_dup = rec_dir / "rec-20261118-100015-dup111.wav"
                r1_dup.write_bytes(wav1)
                os.utime(r1_dup, (t0 + 15.0, t0 + 15.0))
                with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                    rc_dedup = EVAL.main([
                        *common, "--tag", "db_v1_dedup", "--manifest-from", "db_v1",
                        "--asr-resource-id", "volc.bigasr.auc_turbo", "--asr-doubao-mode", "flash",
                    ])
                self.assertEqual(rc_dedup, 0)
                dedup_doc = json.loads((eval_dir / "db_v1_dedup.json").read_text(encoding="utf-8"))
                self.assertEqual(dedup_doc["aggregate"]["total_recordings"], 2)
                self.assertEqual(dedup_doc["aggregate"]["manifest_expected"], 2)
                self.assertEqual(dedup_doc["aggregate"]["manifest_missing"], 0)
                # Cache WAS reused for the same slot (no extra ASR calls!)
                self.assertEqual(len(seen_rids), 4)

                # Alias --asr-provider volcengine when config has asr.provider="doubao" preserves config doubao_resource_id/doubao_mode!
                cfg_file.write_text(
                    '[asr]\nprovider = "doubao"\ndoubao_resource_id = "volc.seedasr.auc"\ndoubao_mode = "submit"\n'
                    '[refiner]\nprovider = "off"\n',
                    encoding="utf-8",
                )
                with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                    rc_alias = EVAL.main([
                        *common, "--tag", "db_v2_alias", "--manifest-from", "db_v1",
                        "--asr-provider", "volcengine",
                    ])
                self.assertEqual(rc_alias, 0)
                alias_doc = json.loads((eval_dir / "db_v2_alias.json").read_text(encoding="utf-8"))
                self.assertEqual(alias_doc["meta"]["asr_resource_id"], "volc.seedasr.auc")
                self.assertEqual(alias_doc["meta"]["asr_doubao_mode"], "submit")
                # Reused db_v2 cache with 0 extra ASR calls (alias did NOT wipe slot!)
                self.assertEqual(len(seen_rids), 4)

                # Under --limit 5 + --min-duration 3.5 when both manifest files exist on disk (r1=3s filtered, r2=4s kept):
                # missing_on_disk MUST be 0 (not miscounted as missing due to --limit > 0!) and filtered MUST be 1.
                err_filt = io.StringIO()
                with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", err_filt):
                    rc_filt = EVAL.main([
                        *common, "--tag", "db_v2_filt", "--manifest-from", "db_v1",
                        "--limit", "5", "--min-duration", "3.5",
                    ])
                self.assertEqual(rc_filt, 0)
                filt_doc = json.loads((eval_dir / "db_v2_filt.json").read_text(encoding="utf-8"))
                self.assertEqual(filt_doc["meta"]["manifest_missing_on_disk"], 0)
                self.assertEqual(filt_doc["meta"]["manifest_filtered"], 1)
                self.assertIn("missing_on_disk=0, filtered_by_gate_or_duration=1", err_filt.getvalue())

                # Restore plain config for remaining assertions
                cfg_file.write_text('[asr]\nprovider = "doubao"\n[refiner]\nprovider = "off"\n', encoding="utf-8")

                # Respect --limit on --manifest-from without false missing count
                with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                    rc_lim = EVAL.main([
                        *common, "--tag", "db_v1_lim1", "--manifest-from", "db_v1", "--limit", "1",
                        "--asr-resource-id", "volc.bigasr.auc_turbo", "--asr-doubao-mode", "flash",
                    ])
                self.assertEqual(rc_lim, 0)
                lim_doc = json.loads((eval_dir / "db_v1_lim1.json").read_text(encoding="utf-8"))
                self.assertEqual(lim_doc["aggregate"]["manifest_expected"], 1)
                self.assertEqual(lim_doc["aggregate"]["manifest_missing"], 0)

                # Delete r2 from disk -> --manifest-from warns and records accurate 1/2 matched, 1 missing; compare_runs notes partial pairing
                r2.unlink()
                out_part, err_part = io.StringIO(), io.StringIO()
                with mock.patch("sys.stdout", out_part), mock.patch("sys.stderr", err_part):
                    rc_part = EVAL.main([
                        *common, "--tag", "db_v1_partial", "--manifest-from", "db_v1",
                        "--asr-resource-id", "volc.bigasr.auc_turbo", "--asr-doubao-mode", "flash",
                    ])
                self.assertEqual(rc_part, 0)
                self.assertIn("matched 1/2", err_part.getvalue())
                self.assertIn("Manifest aligned", out_part.getvalue())
                part_doc = json.loads((eval_dir / "db_v1_partial.json").read_text(encoding="utf-8"))
                self.assertEqual(part_doc["meta"]["manifest_total"], 2)
                self.assertEqual(part_doc["meta"]["manifest_missing"], 1)
                self.assertEqual(part_doc["aggregate"]["manifest_expected"], 2)
                self.assertEqual(part_doc["aggregate"]["manifest_missing"], 1)

                cmp_part = EVAL.compare_runs(
                    json.loads((eval_dir / "db_v1.json").read_text(encoding="utf-8")),
                    part_doc,
                )
                self.assertIn("paired=`1`, base=`2`, cand=`1`", cmp_part)

                # Deleting all manifest files fails fast using manifest_expected as denominator (0/1 under --limit 1)
                r1.unlink()
                r1_dup.unlink()
                with self.assertRaises(SystemExit) as zero_ctx:
                    with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                        EVAL.main([*common, "--tag", "db_v1_empty", "--manifest-from", "db_v1", "--limit", "1"])
                self.assertIn("matched 0/1", str(zero_ctx.exception))

    def test_asr_cache_isolates_silence_trim_modes_while_preserving_recording_sha1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rec_dir, eval_dir, host_rt = root / "home", root / "rec", root / "eval", root / "rt"
            rec_dir.mkdir(parents=True)
            host_rt.mkdir(parents=True)
            cfg_off = root / "cfg_off.toml"
            cfg_bal = root / "cfg_bal.toml"
            cfg_off.write_text(
                '[audio]\nsilence_trim = "off"\n[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "off"\n',
                encoding="utf-8",
            )
            cfg_bal.write_text(
                '[audio]\nsilence_trim = "balanced"\n[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "off"\n',
                encoding="utf-8",
            )

            # Long-pause recording (~9s) whose gate.wav_bytes differs between silence_trim="off" and "balanced"
            sr = 16000
            speech = [int(5000 * math.sin(2.0 * math.pi * 220.0 * i / sr)) for i in range(2 * sr)]
            long_pause_wav = pack_pcm16_mono_wav(speech + [0] * (5 * sr) + speech, sample_rate=sr)
            rec = rec_dir / "rec-20261126-100000-trim01.wav"
            rec.write_bytes(long_pause_wav)

            seen_lens: list[int] = []

            class _TrimAwareAsr:
                provider_name = "dashscope"
                single_hop = False

                def transcribe(self, wav_bytes: bytes, context=None, **kw) -> AsrResult:
                    seen_lens.append(len(wav_bytes))
                    return AsrResult(
                        text=f"len-{len(wav_bytes)}",
                        provider="dashscope",
                        model="qwen3-asr-flash",
                        latency_ms=80,
                    )

            base_args = [
                "--home-dir", str(home),
                "--recordings-dir", str(rec_dir),
                "--eval-dir", str(eval_dir),
                "--host-runtime-dir", str(host_rt),
                "--no-git-status",
            ]
            with (
                mock.patch.dict(os.environ, {"HOME": str(home), "API_KEY_ALI": "sk-fake-ali-key"}, clear=False),
                mock.patch.object(EVAL, "create_asr_provider", side_effect=lambda *a, **kw: _TrimAwareAsr()),
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                rc_off = EVAL.main(["--config", str(cfg_off), *base_args, "--tag", "trim_off"])
                rc_bal = EVAL.main(["--config", str(cfg_bal), *base_args, "--tag", "trim_bal"])
                rc_bal2 = EVAL.main(["--config", str(cfg_bal), *base_args, "--tag", "trim_bal_cached"])
            self.assertEqual((rc_off, rc_bal, rc_bal2), (0, 0, 0))
            # "off" and "balanced" MUST NOT collide in asr_cache.json, while second "balanced" hits cache
            self.assertEqual(len(seen_lens), 2)
            self.assertLess(seen_lens[1], seen_lens[0])

            doc_off = json.loads((eval_dir / "trim_off.json").read_text(encoding="utf-8"))
            doc_bal = json.loads((eval_dir / "trim_bal.json").read_text(encoding="utf-8"))
            doc_bal2 = json.loads((eval_dir / "trim_bal_cached.json").read_text(encoding="utf-8"))
            self.assertEqual(doc_off["samples"][0]["recording_sha1"], doc_bal["samples"][0]["recording_sha1"])
            self.assertFalse(doc_bal["samples"][0]["asr_cached"])
            self.assertTrue(doc_bal2["samples"][0]["asr_cached"])

    def test_agent_voice_input_home_env_consistent_without_home_dir_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_home = root / "sys_home"
            wrong_app = sys_home / ".agent-voice-input"
            wrong_app.mkdir(parents=True)
            (wrong_app / "config.toml").write_text(
                '[asr]\nprovider = "openai"\nmodel = "wrong-home-model"\n[refiner]\nprovider = "off"\n',
                encoding="utf-8",
            )

            env_app = root / "custom_avi_home"
            rec_dir = env_app / "audio"
            hw_dir = env_app / "hotwords"
            eval_dir = root / "eval_out"
            host_rt = root / "host_rt"
            rec_dir.mkdir(parents=True)
            hw_dir.mkdir(parents=True)
            host_rt.mkdir(parents=True)
            (env_app / "config.toml").write_text(
                '[asr]\nprovider = "dashscope"\nmodel = "qwen3-asr-flash"\n[refiner]\nprovider = "off"\n',
                encoding="utf-8",
            )
            (hw_dir / "personal.txt").write_text("!EnvHomeTerm\n", encoding="utf-8")
            (rec_dir / "rec-20261126-101500-envhome.wav").write_bytes(_make_voiced_wav(2.5))

            seen_cfg_models: list[tuple[str, str]] = []
            seen_hotwords: list[tuple[str, ...]] = []

            class _CaptureAsr:
                provider_name = "dashscope"
                single_hop = False

                def __init__(self, cfg) -> None:
                    seen_cfg_models.append((cfg.asr.provider, cfg.asr.effective_model("dashscope")))

                def transcribe(self, wav_bytes: bytes, context=None, **kw) -> AsrResult:
                    del wav_bytes, kw
                    seen_hotwords.append(tuple(getattr(context, "personal_hotwords", ())))
                    return AsrResult(text="env home ok", provider="dashscope", model="qwen3-asr-flash", latency_ms=40)

            env_patch = _make_isolated_env(
                sys_home,
                AGENT_VOICE_INPUT_HOME=str(env_app),
                DASHSCOPE_API_KEY="sk-ali-env-home-key",
                OPENAI_API_KEY="sk-openai-wrong-key",
            )
            indexed_homes: list[Path] = []
            orig_index_root = EVAL._index_root_sessions

            def _spy_index_root_sessions(home_arg: Path):
                indexed_homes.append(Path(home_arg).resolve())
                return orig_index_root(home_arg)

            with (
                mock.patch.dict(os.environ, env_patch, clear=True),
                mock.patch.object(EVAL, "_index_root_sessions", side_effect=_spy_index_root_sessions),
                mock.patch.object(EVAL, "create_asr_provider", side_effect=lambda cfg, *a, **kw: _CaptureAsr(cfg)),
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                rc = EVAL.main([
                    "--tag", "env_home_only",
                    "--eval-dir", str(eval_dir),
                    "--host-runtime-dir", str(host_rt),
                    "--no-git-status",
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(indexed_homes, [sys_home.resolve()])
            self.assertEqual(seen_cfg_models, [("dashscope", "qwen3-asr-flash")])
            self.assertEqual(seen_hotwords, [("EnvHomeTerm",)])
            doc = json.loads((eval_dir / "env_home_only.json").read_text(encoding="utf-8"))
            self.assertEqual(doc["meta"]["asr_provider"], "dashscope")
            self.assertEqual(doc["meta"]["asr_model"], "qwen3-asr-flash")
            self.assertEqual(len(doc["samples"]), 1)

    def test_bench_refiner_wav_respects_no_hotwords_and_hotwords_file(self) -> None:
        import argparse
        from agent_voice_input.config import Config, RefinerConfig

        bench_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "bench_refiner.py"
        spec = importlib.util.spec_from_file_location("bench_refiner_mod", bench_path)
        assert spec is not None and spec.loader is not None
        bench_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bench_mod)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            host_app = root / "host_avi_home"
            host_hw = host_app / "hotwords" / "personal.txt"
            host_hw.parent.mkdir(parents=True)
            host_hw.write_text("!HostSecretTerm <- 宿主词\n", encoding="utf-8")

            custom_hw = root / "custom_hotwords.txt"
            custom_hw.write_text("!CustomBenchTerm <- 客制词\n", encoding="utf-8")

            sess_file = root / "11111111-2222-3333-4444-555555555555.jsonl"
            sess_file.write_text(
                json.dumps({"type": "user", "message": {"role": "user", "content": "看一下 bench_refiner.py"}}) + "\n",
                encoding="utf-8",
            )
            wav_p = root / "probe.wav"
            wav_p.write_bytes(_make_voiced_wav(2.0))
            rt_dir = root / "rt"
            rt_dir.mkdir()

            snap = SessionTracker(home_dir=root, env={"HOME": str(root)}, runtime_dir=rt_dir, proc_root=rt_dir / "no_proc").sync_session(
                match=SessionMatch(
                    cli="claude",
                    session_id="11111111-2222-3333-4444-555555555555",
                    jsonl_path=str(sess_file),
                    cwd="",
                    matched_by="test",
                )
            )
            assert snap is not None

            captured_asr_hw: list[tuple[str, ...]] = []
            captured_ref_vocab: list[str] = []
            captured_ref_skeys: list[str] = []
            captured_ref_ctx: list[str] = []

            class _StubAsr:
                provider_name = "dashscope"
                single_hop = False

                def transcribe(self, wav_bytes: bytes, context=None, **kw) -> AsrResult:
                    del wav_bytes, kw
                    captured_asr_hw.append(tuple(getattr(context, "personal_hotwords", ())))
                    return AsrResult(text="测试语音", provider="dashscope", model="qwen3-asr-flash", latency_ms=20)

            class _StubRefiner:
                def refine(self, text, **kw) -> RefinerResult:
                    del text
                    captured_ref_vocab.append(str(kw.get("vocabulary_hints") or ""))
                    skey = str(kw.get("session_key") or "")
                    captured_ref_skeys.append(skey)
                    tr = kw.get("tracker")
                    chunks = tr.get_refiner_context(skey)[0] if (tr is not None and skey) else []
                    captured_ref_ctx.append("\n".join(chunks))
                    return RefinerResult(
                        text="测试语音。",
                        provider="codex",
                        model="gpt-5",
                        latency_ms=10,
                        context_chunks=len(chunks),
                        context_chars=sum(len(c) for c in chunks),
                    )

                def close(self) -> None:
                    pass

            base_cfg = Config(refiner=RefinerConfig(provider="codex"))
            env = _make_isolated_env(
                root,
                AGENT_VOICE_INPUT_HOME=str(host_app),
                DASHSCOPE_API_KEY="sk-ali-bench-test",
            )

            def _run_case(*, no_hotwords: bool, hotwords_file: str, snapshot_text: str) -> str:
                args = argparse.Namespace(
                    config="",
                    model="",
                    effort="",
                    max_chars=16000,
                    no_git_status=True,
                    api="",
                    no_hotwords=no_hotwords,
                    hotwords_file=hotwords_file,
                )
                with (
                    mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_StubAsr()),
                    mock.patch.object(bench_mod, "create_refiner", return_value=_StubRefiner()),
                ):
                    return bench_mod._run_wav_benchmark(
                        wav_path=wav_p,
                        providers=["codex"],
                        base_cfg=base_cfg,
                        env=env,
                        home=root,
                        rt_dir=rt_dir,
                        snap=snap,
                        args=args,
                        redact_fn=lambda s: str(s),
                        hotwords_snapshot_text=snapshot_text,
                    )

            # 1. --no-hotwords must NOT leak host personal.txt into WAV pipeline, AND must bind target session
            md1 = _run_case(no_hotwords=True, hotwords_file="", snapshot_text="")
            self.assertEqual(captured_asr_hw[-1], ())
            self.assertEqual(captured_ref_vocab[-1], "")
            self.assertNotIn("HostSecretTerm", captured_ref_vocab[-1])
            self.assertEqual(captured_ref_skeys[-1], snap.match.session_key)
            self.assertIn("看一下 bench_refiner.py", captured_ref_ctx[-1])
            self.assertNotIn("| 0 / 0 |", md1)

            # 2. --hotwords-file snapshot must inject selected entries into WAV pipeline, NOT host personal.txt
            custom_snap = bench_mod._render_hotwords_snapshot(
                bench_mod.load_hotwords_table(custom_hw, env=env, use_cache=False).entries
            )
            md2 = _run_case(no_hotwords=False, hotwords_file=str(custom_hw), snapshot_text=custom_snap)
            self.assertEqual(captured_asr_hw[-1], ("CustomBenchTerm",))
            self.assertIn("CustomBenchTerm (ASR has misheard as: 客制词)", captured_ref_vocab[-1])
            self.assertNotIn("HostSecretTerm", captured_ref_vocab[-1])
            self.assertEqual(captured_ref_skeys[-1], snap.match.session_key)
            self.assertIn("看一下 bench_refiner.py", captured_ref_ctx[-1])
            self.assertNotIn("| 0 / 0 |", md2)

            # 3. End-to-end main(--wav): leaf symlink hotwords file is rejected in BOTH phases (never followed)
            cfg_file = host_app / "config.toml"
            cfg_file.write_text('[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "codex"\n', encoding="utf-8")
            secret_target = root / "secret_target.txt"
            secret_target.write_text("!SymlinkSecretTerm <- 秘词\n", encoding="utf-8")
            leaf_sym = root / "leaf_link_hotwords.txt"
            can_symlink = True
            try:
                leaf_sym.symlink_to(secret_target)
            except OSError as exc:
                if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                    can_symlink = False
                else:
                    raise
            if can_symlink:
                sym_stage1_vocab: list[str] = []
                sym_wav_asr_hw: list[tuple[str, ...]] = []
                sym_wav_ref_vocab: list[str] = []

                class _SymStage1Refiner:
                    def refine(self, text, **kw) -> RefinerResult:
                        del text
                        sym_stage1_vocab.append(str(kw.get("vocabulary_hints") or ""))
                        return RefinerResult(text="ok", provider="codex", model="gpt-5", latency_ms=5)

                    def close(self) -> None:
                        pass

                class _SymWavRefiner:
                    def refine(self, text, **kw) -> RefinerResult:
                        del text
                        sym_wav_ref_vocab.append(str(kw.get("vocabulary_hints") or ""))
                        return RefinerResult(text="ok", provider="codex", model="gpt-5", latency_ms=5)

                    def close(self) -> None:
                        pass

                class _SymWavAsr:
                    provider_name = "dashscope"
                    single_hop = False

                    def transcribe(self, wav_bytes: bytes, context=None, **kw) -> AsrResult:
                        del wav_bytes, kw
                        sym_wav_asr_hw.append(tuple(getattr(context, "personal_hotwords", ())))
                        return AsrResult(text="测试", provider="dashscope", model="qwen3-asr-flash", latency_ms=10)

                sym_refs = iter([_SymStage1Refiner(), _SymWavRefiner()])
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.object(bench_mod, "create_refiner", side_effect=lambda *a, **kw: next(sym_refs)),
                    mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_SymWavAsr()),
                    mock.patch("sys.stdout", io.StringIO()),
                ):
                    rc_sym = bench_mod.main([
                        "--config", str(cfg_file),
                        "--session-file", str(sess_file),
                        "--no-git-status",
                        "--rounds", "1",
                        "--hotwords-file", str(leaf_sym),
                        "--wav", str(wav_p),
                    ])
                self.assertEqual(rc_sym, 0)
                self.assertEqual(sym_stage1_vocab, [""])
                self.assertEqual(sym_wav_asr_hw, [()])
                self.assertEqual(sym_wav_ref_vocab, [""])

            # 4. End-to-end main(--wav): mutating hotwords file between Stage 1 and WAV phase causes ZERO drift
            drift_hw = root / "drift_hotwords.txt"
            drift_hw.write_text("!FrozenTerm <- 冻结词\n", encoding="utf-8")
            drift_stage1_vocab: list[str] = []
            drift_wav_asr_hw: list[tuple[str, ...]] = []
            drift_wav_ref_vocab: list[str] = []

            class _MutatingStage1Refiner:
                def refine(self, text, **kw) -> RefinerResult:
                    del text
                    drift_stage1_vocab.append(str(kw.get("vocabulary_hints") or ""))
                    # Mutate source file after Stage 1 load, before _run_wav_benchmark starts
                    drift_hw.write_text("!MutatedAfterStage1 <- 篡改词\n", encoding="utf-8")
                    return RefinerResult(text="ok", provider="codex", model="gpt-5", latency_ms=5)

                def close(self) -> None:
                    pass

            class _DriftWavRefiner:
                def refine(self, text, **kw) -> RefinerResult:
                    del text
                    drift_wav_ref_vocab.append(str(kw.get("vocabulary_hints") or ""))
                    return RefinerResult(text="ok", provider="codex", model="gpt-5", latency_ms=5)

                def close(self) -> None:
                    pass

            class _DriftWavAsr:
                provider_name = "dashscope"
                single_hop = False

                def transcribe(self, wav_bytes: bytes, context=None, **kw) -> AsrResult:
                    del wav_bytes, kw
                    drift_wav_asr_hw.append(tuple(getattr(context, "personal_hotwords", ())))
                    return AsrResult(text="测试", provider="dashscope", model="qwen3-asr-flash", latency_ms=10)

            drift_refs = iter([_MutatingStage1Refiner(), _DriftWavRefiner()])
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(bench_mod, "create_refiner", side_effect=lambda *a, **kw: next(drift_refs)),
                mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_DriftWavAsr()),
                mock.patch("sys.stdout", io.StringIO()),
            ):
                rc_drift = bench_mod.main([
                    "--config", str(cfg_file),
                    "--session-file", str(sess_file),
                    "--no-git-status",
                    "--rounds", "1",
                    "--hotwords-file", str(drift_hw),
                    "--wav", str(wav_p),
                ])
            self.assertEqual(rc_drift, 0)
            self.assertIn("FrozenTerm (ASR has misheard as: 冻结词)", drift_stage1_vocab[0])
            self.assertEqual(drift_wav_asr_hw, [("FrozenTerm",)])
            self.assertIn("FrozenTerm (ASR has misheard as: 冻结词)", drift_wav_ref_vocab[0])
            self.assertNotIn("MutatedAfterStage1", drift_wav_ref_vocab[0])

    def test_bench_refiner_wav_binds_session_context_for_all_clis_and_fails_closed(self) -> None:
        import argparse
        from agent_voice_input.config import Config, RefinerConfig

        bench_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "bench_refiner.py"
        spec = importlib.util.spec_from_file_location("bench_refiner_bind_mod", bench_path)
        assert spec is not None and spec.loader is not None
        bench_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bench_mod)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            host_app = root / "host_avi_home"
            host_app.mkdir(parents=True)
            wav_p = root / "probe.wav"
            wav_p.write_bytes(_make_voiced_wav(2.0))
            rt_dir = root / "rt"
            rt_dir.mkdir()
            base_cfg = Config(refiner=RefinerConfig(provider="codex"))
            env = _make_isolated_env(
                root,
                AGENT_VOICE_INPUT_HOME=str(host_app),
                DASHSCOPE_API_KEY="sk-ali-bench-bind",
            )
            args = argparse.Namespace(
                config="",
                model="",
                effort="",
                max_chars=16000,
                no_git_status=True,
                api="",
                no_hotwords=True,
                hotwords_file="",
            )

            cases = [
                (
                    "claude",
                    "aaaaaaaa-1111-2222-3333-444444444444",
                    root / "claude_sess.jsonl",
                    json.dumps({"type": "user", "message": {"role": "user", "content": "ClaudeBindCanary42"}}) + "\n",
                    "ClaudeBindCanary42",
                ),
                (
                    "codex",
                    "bbbbbbbb-1111-2222-3333-444444444444",
                    root / "codex_sess.jsonl",
                    json.dumps({
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "CodexBindCanary77"}],
                        },
                    }) + "\n",
                    "CodexBindCanary77",
                ),
                (
                    "agy",
                    "cccccccc-1111-2222-3333-444444444444",
                    root / "agy_sess.jsonl",
                    json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "AgyBindCanary99"}) + "\n",
                    "AgyBindCanary99",
                ),
            ]

            for cli_name, sid, jpath, jcontent, canary in cases:
                jpath.write_text(jcontent, encoding="utf-8")
                init_tr = SessionTracker(home_dir=root, env=env, runtime_dir=rt_dir, proc_root=rt_dir / "no_proc")
                try:
                    snap = init_tr.sync_session(
                        match=SessionMatch(
                            cli=cli_name,
                            session_id=sid,
                            jsonl_path=str(jpath),
                            cwd="",
                            matched_by="test",
                        )
                    )
                finally:
                    init_tr.close()
                assert snap is not None and snap.clean_turns

                seen: list[tuple[str, str]] = []

                class _BindStubAsr:
                    provider_name = "dashscope"
                    single_hop = False

                    def transcribe(self, wav_bytes: bytes, context=None, **kw) -> AsrResult:
                        del wav_bytes, context, kw
                        return AsrResult(text="校验上下文绑定", provider="dashscope", model="qwen3-asr-flash", latency_ms=10)

                class _BindStubRefiner:
                    def refine(self, text, **kw) -> RefinerResult:
                        del text
                        skey = str(kw.get("session_key") or "")
                        tr = kw.get("tracker")
                        chunks = tr.get_refiner_context(skey)[0] if (tr is not None and skey) else []
                        seen.append((skey, "\n".join(chunks)))
                        return RefinerResult(
                            text="校验上下文绑定。",
                            provider="codex",
                            model="gpt-5",
                            latency_ms=10,
                            context_chunks=len(chunks),
                            context_chars=sum(len(c) for c in chunks),
                        )

                    def close(self) -> None:
                        pass

                with (
                    mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_BindStubAsr()),
                    mock.patch.object(bench_mod, "create_refiner", return_value=_BindStubRefiner()),
                ):
                    md = bench_mod._run_wav_benchmark(
                        wav_path=wav_p,
                        providers=["codex"],
                        base_cfg=base_cfg,
                        env=env,
                        home=root,
                        rt_dir=rt_dir,
                        snap=snap,
                        args=args,
                        redact_fn=lambda s: str(s),
                        hotwords_snapshot_text="",
                    )
                self.assertEqual(len(seen), 1, cli_name)
                self.assertEqual(seen[0][0], f"{cli_name}:{sid}", cli_name)
                self.assertIn(canary, seen[0][1], cli_name)
                self.assertNotIn("| 0 / 0 |", md, cli_name)

            # Fail-closed check: if pipeline fails to bind the target session, _run_wav_benchmark raises RuntimeError
            unbound_res = mock.MagicMock()
            unbound_res.gate = None
            unbound_res.session = None
            unbound_res.skipped_reason = ""
            with (
                mock.patch.object(bench_mod, "create_refiner", return_value=mock.MagicMock()),
                mock.patch.object(bench_mod, "run_pipeline_once", return_value=unbound_res),
            ):
                with self.assertRaisesRegex(RuntimeError, "failed to bind target session"):
                    bench_mod._run_wav_benchmark(
                        wav_path=wav_p,
                        providers=["codex"],
                        base_cfg=base_cfg,
                        env=env,
                        home=root,
                        rt_dir=rt_dir,
                        snap=snap,
                        args=args,
                        redact_fn=lambda s: str(s),
                        hotwords_snapshot_text="",
                    )

    def test_bench_refiner_write_private_report_atomic_and_acl_before_write(self) -> None:
        bench_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "bench_refiner.py"
        spec = importlib.util.spec_from_file_location("bench_refiner_atomic_mod", bench_path)
        assert spec is not None and spec.loader is not None
        bench_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bench_mod)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            report_dir = root / "reports"
            target = report_dir / "bench.md"
            bench_mod._write_private_report(target, "original-report-v1\n")
            assert_private_dir_mode(self, report_dir, 0o700)
            assert_private_file_mode(self, target, 0o600)
            self.assertEqual(target.read_text(encoding="utf-8"), "original-report-v1\n")

            # Failure during write (including BaseException / KeyboardInterrupt) preserves original & cleans tmp
            with mock.patch.object(bench_mod.os, "write", side_effect=KeyboardInterrupt("boom")):
                with self.assertRaises(KeyboardInterrupt):
                    bench_mod._write_private_report(target, "corrupted-v2\n")
            self.assertEqual(target.read_text(encoding="utf-8"), "original-report-v1\n")
            self.assertEqual([p.name for p in report_dir.iterdir()], ["bench.md"])

            # Simulated Windows path: private_fs.create_private_exclusive_fd MUST run BEFORE os.write
            from agent_voice_input._vendor.py_zerokit import (
                atomic_io as _zk_atomic_io,
                private_fs as _zk_private_fs,
            )

            events: list[tuple[str, int]] = []
            orig_write = os.write
            orig_create_excl = _zk_private_fs.create_private_exclusive_fd

            def _spy_win_create(p: Path | str) -> int:
                events.append(("create_private_exclusive_fd", 0))
                return orig_create_excl(p)

            def _spy_write(fd: int, buf: object) -> int:
                events.append(("write", len(bytes(buf))))  # type: ignore[arg-type]
                return orig_write(fd, buf)  # type: ignore[arg-type]

            with (
                mock.patch.object(bench_mod._os_compat, "is_windows", return_value=True),
                mock.patch.object(
                    _zk_private_fs, "create_private_exclusive_fd", side_effect=_spy_win_create
                ),
                mock.patch.object(_zk_atomic_io.os, "write", side_effect=_spy_write),
            ):
                bench_mod._write_private_report(target, "updated-v2\n")
            self.assertGreaterEqual(len(events), 2)
            self.assertEqual(events[0], ("create_private_exclusive_fd", 0))
            self.assertEqual(events[1][0], "write")
            self.assertEqual(target.read_text(encoding="utf-8"), "updated-v2\n")
            self.assertEqual([p.name for p in report_dir.iterdir()], ["bench.md"])

            # Failure in create_private_exclusive_fd preserves original target and leaves zero temp files
            with (
                mock.patch.object(bench_mod._os_compat, "is_windows", return_value=True),
                mock.patch.object(
                    _zk_private_fs,
                    "create_private_exclusive_fd",
                    side_effect=PermissionError("acl denied"),
                ),
            ):
                with self.assertRaises(PermissionError):
                    bench_mod._write_private_report(target, "should-not-publish\n")
            self.assertEqual(target.read_text(encoding="utf-8"), "updated-v2\n")
            self.assertEqual([p.name for p in report_dir.iterdir()], ["bench.md"])

    def test_e2e_system_c1_dynamic_timeouts_and_c8b_single_hop_passthrough(self) -> None:
        import subprocess
        from agent_voice_input.cli_ping import DOCTOR_PING_TIMEOUT_SEC
        from agent_voice_input.config import Config, RefinerConfig, RemoteConfig, RemoteHostConfig
        from agent_voice_input.remote_ssh import SSH_DOCTOR_PING_TIMEOUT_SEC

        e2e_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "e2e_system.py"
        spec = importlib.util.spec_from_file_location("e2e_system_mod_test", e2e_path)
        assert spec is not None and spec.loader is not None
        e2e_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(e2e_mod)

        # C1 dynamic budgets scale with platform cold-start probe ceilings + active probes + SSH remotes
        from agent_voice_input import platform_macos as mac_mod
        from agent_voice_input import platform_wsl as wsl_mod

        cfg_two_stage = Config(
            refiner=RefinerConfig(provider="codex"),
            remote=RemoteConfig(
                hosts=(
                    RemoteHostConfig(name="h1", ssh_target="u@h1"),
                    RemoteHostConfig(name="h2", ssh_target="u@h2"),
                )
            ),
        )
        cfg_off = Config(refiner=RefinerConfig(provider="off"), remote=RemoteConfig(hosts=()))

        # macOS offline budget covers compile_mac_shim (180s) + run_mac_shim_self_check (15s) + reserve
        with mock.patch("sys.platform", "darwin"):
            mac_off, mac_ping = e2e_mod._compute_c1_doctor_timeouts(cfg_two_stage)
            mac_off2, mac_ping2 = e2e_mod._compute_c1_doctor_timeouts(cfg_off)
        self.assertGreaterEqual(
            mac_off,
            float(mac_mod.MAC_SHIM_COMPILE_TIMEOUT_SEC) + float(mac_mod.MAC_SHIM_SELF_CHECK_TIMEOUT_SEC),
        )
        self.assertEqual(mac_off2, mac_off)
        self.assertGreaterEqual(
            mac_ping,
            mac_off + 2.0 * DOCTOR_PING_TIMEOUT_SEC + 2.0 * SSH_DOCTOR_PING_TIMEOUT_SEC,
        )
        self.assertAlmostEqual(
            mac_ping - mac_ping2,
            DOCTOR_PING_TIMEOUT_SEC + 2.0 * SSH_DOCTOR_PING_TIMEOUT_SEC,
            places=6,
        )

        # WSL offline budget covers probe_wsl_host() PowerShell -Mode probe (WSL_SHIM_COLD_TIMEOUT_SEC=180s)
        with (
            mock.patch("sys.platform", "linux"),
            mock.patch.object(e2e_mod.platform_wsl, "is_wsl", return_value=True),
        ):
            wsl_off, wsl_ping = e2e_mod._compute_c1_doctor_timeouts(cfg_two_stage)
        self.assertGreaterEqual(wsl_off, float(wsl_mod.WSL_SHIM_COLD_TIMEOUT_SEC))
        self.assertGreaterEqual(
            wsl_ping,
            wsl_off + 2.0 * DOCTOR_PING_TIMEOUT_SEC + 2.0 * SSH_DOCTOR_PING_TIMEOUT_SEC,
        )

        # Plain Linux keeps compact 25s offline baseline
        with (
            mock.patch("sys.platform", "linux"),
            mock.patch.object(e2e_mod.platform_wsl, "is_wsl", return_value=False),
        ):
            lin_off, lin_ping = e2e_mod._compute_c1_doctor_timeouts(cfg_off)
        self.assertEqual(lin_off, 25.0)
        self.assertGreaterEqual(lin_ping, lin_off + float(DOCTOR_PING_TIMEOUT_SEC))

        # C1 subprocess wrapper captures TimeoutExpired gracefully without crashing the suite
        with mock.patch.object(
            e2e_mod.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["doctor"], timeout=1.0, output=b"partial-out", stderr=b"partial-err"),
        ):
            rc, out, err, timed_out = e2e_mod._run_c1_doctor_cmd(["doctor"], env={}, timeout=1.0)
        self.assertIsNone(rc)
        self.assertTrue(timed_out)
        self.assertEqual(out, "partial-out")
        self.assertEqual(err, "partial-err")

        # C8b refiner_fallback validation: two-stage rejects any fallback; single-hop accepts passthrough only
        self.assertIsNone(e2e_mod._check_c8b_refiner_fallback("", expects_stage2=True, single_hop=False))
        self.assertIsNotNone(e2e_mod._check_c8b_refiner_fallback("asr_draft", expects_stage2=True, single_hop=False))
        self.assertIsNotNone(
            e2e_mod._check_c8b_refiner_fallback("single_hop_passthrough", expects_stage2=True, single_hop=True)
        )
        self.assertIsNone(
            e2e_mod._check_c8b_refiner_fallback("single_hop_passthrough", expects_stage2=False, single_hop=True)
        )
        self.assertIsNotNone(
            e2e_mod._check_c8b_refiner_fallback("asr_draft", expects_stage2=False, single_hop=True)
        )
        self.assertIsNotNone(
            e2e_mod._check_c8b_refiner_fallback("", expects_stage2=False, single_hop=True)
        )
        self.assertIsNone(e2e_mod._check_c8b_refiner_fallback("", expects_stage2=False, single_hop=False))
        self.assertIsNotNone(
            e2e_mod._check_c8b_refiner_fallback("asr_draft", expects_stage2=False, single_hop=False)
        )

    def test_e2e_system_c8b_intercept_captures_all_five_refiners_and_restores(self) -> None:
        """MF-02: C8b request-block spy hooks only refiner_core, captures all 5 Stage 2 refiners, and restores cleanly."""
        import threading
        from agent_voice_input import (
            refiner as refiner_mod,
            refiner_agy as refiner_agy_mod,
            refiner_codex_cli as refiner_codex_cli_mod,
            refiner_core as refiner_core_mod,
            refiner_responses as refiner_responses_mod,
        )
        from agent_voice_input.config import Config, CredentialItem, ProviderCredentials, RefinerConfig
        from agent_voice_input.http_transport import HttpResponse

        e2e_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "e2e_system.py"
        spec = importlib.util.spec_from_file_location("e2e_system_c8b_spy_test", e2e_path)
        assert spec is not None and spec.loader is not None
        e2e_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(e2e_mod)

        # Confirm the 4 downstream refiner modules do not carry redundant build_refiner_request_blocks aliases
        for m in (refiner_mod, refiner_responses_mod, refiner_agy_mod, refiner_codex_cli_mod):
            self.assertFalse(hasattr(m, "build_refiner_request_blocks"), msg=f"unexpected alias on {m.__name__}")

        orig_fn = refiner_core_mod.build_refiner_request_blocks
        captured: list[tuple[list[str], str]] = []
        lock = threading.Lock()
        prior_chunk = '<prior_session_reference read_only="true">cold-start demo</prior_session_reference>'
        creds = ProviderCredentials(
            gemini=CredentialItem("dummy-gemini-token", "test"),
            openai=CredentialItem("dummy-openai-token", "test"),
        )

        def _fake_gemini_http(*_a: object, **_kw: object) -> HttpResponse:
            return HttpResponse(200, {}, b'{"candidates":[{"content":{"parts":[{"text":"gemini-ok"}]}}]}')

        def _fake_oai_compat_http(*_a: object, **_kw: object) -> HttpResponse:
            return HttpResponse(200, {}, b'{"choices":[{"message":{"content":"compat-ok"}}]}')

        def _fake_responses_http(*_a: object, **_kw: object) -> HttpResponse:
            return HttpResponse(200, {}, b'{"output_text":"responses-ok"}')

        with e2e_mod._intercept_c8b_refiner_request_blocks(captured, lock):
            self.assertIsNot(refiner_core_mod.build_refiner_request_blocks, orig_fn)

            # 1) GeminiRefiner
            gem = refiner_mod.GeminiRefiner(
                Config(refiner=RefinerConfig(provider="gemini")),
                creds,
                transport=_fake_gemini_http,
                env={},
            )
            gem.refine("draft gemini", unbound_prior_chunk=prior_chunk)

            # 2) OpenAICompatibleRefiner
            compat = refiner_mod.OpenAICompatibleRefiner(
                Config(refiner=RefinerConfig(provider="openai", base_url="https://example.invalid/v1/chat/completions")),
                creds,
                transport=_fake_oai_compat_http,
                env={},
            )
            compat.refine("draft compat", unbound_prior_chunk=prior_chunk)

            # 3) OpenAIResponsesRefiner
            resp_ref = refiner_responses_mod.OpenAIResponsesRefiner(
                Config(refiner=RefinerConfig(provider="openai")),
                creds,
                transport=_fake_responses_http,
                env={},
            )
            resp_ref.refine("draft responses", unbound_prior_chunk=prior_chunk)

            # 4) AgyRefiner (stop right after prepare_refiner_turn without spawning CLI)
            agy_ref = refiner_agy_mod.AgyRefiner(
                Config(refiner=RefinerConfig(provider="agy")),
                creds,
                env={},
            )
            with (
                mock.patch.object(refiner_agy_mod, "inspect_agy_bin", return_value=("/usr/bin/agy", "")),
                mock.patch.object(agy_ref, "_ensure_agent_workdir", side_effect=RuntimeError("stop_after_prepare")),
            ):
                agy_ref.refine("draft agy", unbound_prior_chunk=prior_chunk)

            # 5) CodexCliRefiner (stop right after prepare_refiner_turn without spawning CLI)
            codex_ref = refiner_codex_cli_mod.CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli")),
                creds,
                env={},
            )
            with (
                mock.patch.object(refiner_codex_cli_mod, "inspect_codex_bin", return_value=("/usr/bin/codex", "")),
                mock.patch.object(codex_ref, "_ensure_empty_workdir", side_effect=RuntimeError("stop_after_prepare")),
            ):
                codex_ref.refine("draft codex-cli", unbound_prior_chunk=prior_chunk)

        self.assertIs(refiner_core_mod.build_refiner_request_blocks, orig_fn)
        self.assertEqual(len(captured), 5)
        for idx, tag in enumerate(("draft gemini", "draft compat", "draft responses", "draft agy", "draft codex-cli")):
            blks, final_blk = captured[idx]
            self.assertTrue(any(b.startswith("<prior_session_reference") for b in blks), msg=f"missing prior in {tag}")
            self.assertIn(tag, final_blk)

        # Also restores cleanly if an exception escapes the intercepted block
        with self.assertRaises(RuntimeError):
            with e2e_mod._intercept_c8b_refiner_request_blocks(captured, lock):
                self.assertIsNot(refiner_core_mod.build_refiner_request_blocks, orig_fn)
                raise RuntimeError("boom")
        self.assertIs(refiner_core_mod.build_refiner_request_blocks, orig_fn)

    def test_voice_eval_isolated_chatgpt_oauth_lock_never_copies_refresh_token_or_bills_paid_keys(self) -> None:
        import argparse
        import time
        from agent_voice_input.config import (
            explain_pipeline_selection,
            load_config,
            resolve_credentials,
            select_refiner_provider,
        )
        from agent_voice_input.openai_oauth import REQUIRED_SCOPE, STORE_FILENAME, STORE_VERSION

        e2e_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "e2e_system.py"
        spec_e2e = importlib.util.spec_from_file_location("e2e_system_oauth_guard_test", e2e_path)
        assert spec_e2e is not None and spec_e2e.loader is not None
        e2e_mod = importlib.util.module_from_spec(spec_e2e)
        spec_e2e.loader.exec_module(e2e_mod)

        bench_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "bench_refiner.py"
        spec_bench = importlib.util.spec_from_file_location("bench_refiner_oauth_guard_test", bench_path)
        assert spec_bench is not None and spec_bench.loader is not None
        bench_mod = importlib.util.module_from_spec(spec_bench)
        spec_bench.loader.exec_module(bench_mod)

        # 1. Handwritten line-by-line TOML rewriters are completely removed
        self.assertFalse(hasattr(e2e_mod, "_lock_refiner_provider_in_toml"))
        self.assertFalse(hasattr(bench_mod, "_lock_refiner_provider_in_toml"))
        self.assertFalse(hasattr(bench_mod, "_write_isolated_chatgpt_config"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            host_app = root / "host_app"
            auth_dir = host_app / "auth"
            auth_dir.mkdir(parents=True, mode=0o700)
            harden_private_path(auth_dir, mode=0o700, is_dir=True)
            now = int(time.time())
            store_file = auth_dir / STORE_FILENAME
            store_file.write_text(
                json.dumps(
                    {
                        "version": STORE_VERSION,
                        "active_profile": "default",
                        "profiles": {
                            "default": {
                                "client_id": "oaiapp_host_12345678",
                                "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                                "status": "connected",
                                "access_token": "tok-host-access",
                                "refresh_token": "rt-host-rotatable-secret",
                                "token_type": "Bearer",
                                "scope": f"openid profile email offline_access {REQUIRED_SCOPE}",
                                "expires_at": now + 3600,
                                "earliest_refresh_at": now + 1800,
                                "obtained_at": now,
                                "refreshed_at": now,
                                "account_sub": "sub-host-001",
                                "account_email": "alice@example.com",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            harden_private_path(store_file, mode=0o600, is_dir=False)

            host_env = {
                "HOME": str(root),
                "AGENT_VOICE_INPUT_HOME": str(host_app),
                "DASHSCOPE_API_KEY": "sk-paid-dashscope-1234",
                "DEEPSEEK_API_KEY": "sk-paid-deepseek-1234",
            }

            # Prepare shared WAV benchmark fixtures
            sess_file = root / "22222222-3333-4444-5555-666666666666.jsonl"
            sess_file.write_text(
                json.dumps({"type": "user", "message": {"role": "user", "content": "测试隔离 OAuth"}}) + "\n",
                encoding="utf-8",
            )
            wav_p = root / "probe.wav"
            wav_p.write_bytes(_make_voiced_wav(2.0))
            rt_dir = root / "rt"
            rt_dir.mkdir()
            snap = SessionTracker(
                home_dir=root, env={"HOME": str(root)}, runtime_dir=rt_dir, proc_root=rt_dir / "no_proc"
            ).sync_session(
                match=SessionMatch(
                    cli="claude",
                    session_id="22222222-3333-4444-5555-666666666666",
                    jsonl_path=str(sess_file),
                    cwd="",
                    matched_by="test",
                )
            )
            assert snap is not None

            # 2. All 4 valid host config formats reload cleanly without rewriting host config:
            #    (a) JSON, (b) TOML without trailing newline, (c) quoted key "provider" = "auto",
            #    (d) whitespace table header [ refiner ]
            def _make_variants(asr_model: str) -> tuple[tuple[str, str, str], ...]:
                return (
                    (
                        "json",
                        "config.json",
                        json.dumps(
                            {
                                "asr": {"provider": "dashscope", "model": asr_model},
                                "refiner": {"provider": "auto"},
                            }
                        ),
                    ),
                    (
                        "toml_no_trailing_nl",
                        "config_nonl.toml",
                        f'[asr]\nprovider = "dashscope"\nmodel = "{asr_model}"\n[refiner]\nprovider = "auto"',
                    ),
                    (
                        "toml_quoted_key",
                        "config_quoted.toml",
                        f'[asr]\nprovider = "dashscope"\nmodel = "{asr_model}"\n[refiner]\n"provider" = "auto"\n',
                    ),
                    (
                        "toml_spaced_header",
                        "config_spaced.toml",
                        f'[ asr ]\nprovider = "dashscope"\nmodel = "{asr_model}"\n[ refiner ]\nprovider = "auto"\n',
                    ),
                )

            # 2a. Two-stage ASR: e2e_system blocks & bench_refiner skips; host config untouched, zero paid fallback
            for idx, (label, fname, raw_text) in enumerate(_make_variants("qwen3-asr-flash")):
                cfg_file = root / f"two_stage_{idx}_{fname}"
                cfg_file.write_text(raw_text, encoding="utf-8")
                cfg, _ = load_config(config_path=cfg_file, env=host_env, load_default_env_files=False)
                creds = resolve_credentials(cfg, host_env)
                host_pipe = explain_pipeline_selection(cfg, creds, host_env)
                self.assertEqual(host_pipe["refiner"]["provider"], "chatgpt", label)
                self.assertFalse(host_pipe["refiner"]["bypassed"], label)

                iso_home = root / f"iso_two_stage_{idx}"
                iso_home.mkdir(mode=0o700)
                e2e_env = dict(host_env)
                e2e_env["AGENT_VOICE_INPUT_HOME"] = str(iso_home)
                e2e_env["AGENT_VOICE_INPUT_CONFIG"] = str(cfg_file)
                locked_cfg, doc_extra, block_msg = e2e_mod._prepare_isolated_e2e_refiner_guard(
                    cfg=cfg,
                    creds=creds,
                    host_pipe=host_pipe,
                    e2e_env=e2e_env,
                )
                self.assertIsNotNone(block_msg, label)
                assert block_msg is not None
                self.assertIn("refresh_token", block_msg)
                self.assertIn("chatgpt", block_msg)
                self.assertEqual(locked_cfg.refiner.provider, "chatgpt", label)
                self.assertEqual(doc_extra, ("--refiner", "chatgpt"), label)
                self.assertEqual(e2e_env["AGENT_VOICE_INPUT_CONFIG"], str(cfg_file), label)
                self.assertEqual(cfg_file.read_text(encoding="utf-8"), raw_text, label)
                self.assertFalse((iso_home / "config.toml").exists(), label)
                self.assertFalse((iso_home / "auth" / STORE_FILENAME).exists(), label)
                self.assertEqual(select_refiner_provider(locked_cfg, creds, e2e_env), "chatgpt", label)

                args = argparse.Namespace(
                    config=str(cfg_file),
                    model="",
                    effort="",
                    max_chars=16000,
                    no_git_status=True,
                    api="",
                    no_hotwords=True,
                    hotwords_file="",
                )
                err_buf = io.StringIO()
                with (
                    mock.patch.object(
                        bench_mod,
                        "run_pipeline_once",
                        side_effect=AssertionError("must not call run_pipeline_once or paid providers"),
                    ),
                    mock.patch("sys.stderr", err_buf),
                ):
                    md_out = bench_mod._run_wav_benchmark(
                        wav_path=wav_p,
                        providers=["auto"],
                        base_cfg=cfg,
                        env=host_env,
                        home=root,
                        rt_dir=rt_dir,
                        snap=snap,
                        args=args,
                        redact_fn=lambda s: str(s),
                        hotwords_snapshot_text="",
                    )
                self.assertIn("skipped: no isolated chatgpt oauth", md_out, label)
                self.assertIn("refresh_token", err_buf.getvalue(), label)
                self.assertEqual(cfg_file.read_text(encoding="utf-8"), raw_text, label)

            # 2b. Single-hop ASR bypassing Stage 2: host config preserved verbatim and reloaded cleanly
            #     with CLI --refiner chatgpt override without sliding to paid keys
            for idx, (label, fname, raw_text) in enumerate(_make_variants("qwen3.8-omni-flash")):
                cfg_file = root / f"single_hop_{idx}_{fname}"
                cfg_file.write_text(raw_text, encoding="utf-8")
                cfg, _ = load_config(config_path=cfg_file, env=host_env, load_default_env_files=False)
                creds = resolve_credentials(cfg, host_env)
                host_pipe = explain_pipeline_selection(cfg, creds, host_env)
                self.assertEqual(host_pipe["refiner"]["provider"], "chatgpt", label)
                self.assertTrue(host_pipe["refiner"]["bypassed"], label)

                iso_home = root / f"iso_single_hop_{idx}"
                iso_home.mkdir(mode=0o700)
                e2e_env = dict(host_env)
                e2e_env["AGENT_VOICE_INPUT_HOME"] = str(iso_home)
                e2e_env["AGENT_VOICE_INPUT_CONFIG"] = str(cfg_file)
                locked_cfg, doc_extra, block_msg = e2e_mod._prepare_isolated_e2e_refiner_guard(
                    cfg=cfg,
                    creds=creds,
                    host_pipe=host_pipe,
                    e2e_env=e2e_env,
                )
                self.assertIsNone(block_msg, label)
                self.assertEqual(locked_cfg.refiner.provider, "chatgpt", label)
                self.assertEqual(doc_extra, ("--refiner", "chatgpt"), label)
                self.assertEqual(e2e_env["AGENT_VOICE_INPUT_CONFIG"], str(cfg_file), label)
                self.assertEqual(cfg_file.read_text(encoding="utf-8"), raw_text, label)
                self.assertFalse((iso_home / "config.toml").exists(), label)

                # Simulate `doctor --refiner chatgpt` reloading the untouched host config in isolated env
                reloaded_cfg, _ = load_config(
                    config_path=e2e_env["AGENT_VOICE_INPUT_CONFIG"],
                    env=e2e_env,
                    cli_overrides={"refiner.provider": doc_extra[1]},
                    load_default_env_files=False,
                )
                reloaded_creds = resolve_credentials(reloaded_cfg, e2e_env)
                reloaded_pipe = explain_pipeline_selection(reloaded_cfg, reloaded_creds, e2e_env)
                self.assertEqual(reloaded_cfg.refiner.provider, "chatgpt", label)
                self.assertEqual(reloaded_pipe["refiner"]["provider"], "chatgpt", label)
                self.assertTrue(reloaded_pipe["refiner"]["bypassed"], label)

    def test_e2e_system_c1_doctor_failure_formatting_and_redaction(self) -> None:
        from agent_voice_input.config import redact_secrets

        e2e_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "e2e_system.py"
        spec = importlib.util.spec_from_file_location("e2e_system_c1_diag_test", e2e_path)
        assert spec is not None and spec.loader is not None
        e2e_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(e2e_mod)

        redact_fn = lambda s: redact_secrets(s, {}, extra_secrets=("canary-secret-token-9999",))

        # 1. Multiple FAIL / [FAIL] lines: truncated to limit=3, redacts sk-..., escapes '|', skips Next: footer
        long_reason = "x" * 220
        stdout_multi = "\n".join(
            [
                "[platform]  OK macOS",
                "[asr]       FAIL invalid key sk-live-secret1234567890abcdef | retry needed",
                "[FAIL]      refiner auth header Bearer sk-another9876543210fedcba | check .env",
                f"[ping]      asr(dashscope): FAIL ({long_reason})",
                "[ping]      refiner(codex): FAIL fourth line must be truncated",
                "[daemon]    FAIL fifth line must be truncated",
                "Next: fix the FAIL item(s) above (see Fix:), then re-run 'agent-voice-input doctor --ping'",
            ]
        )
        formatted = e2e_mod._format_c1_failures(stdout_multi, "", redact_fn=redact_fn)
        self.assertNotIn("\n", formatted)
        self.assertNotIn("\r", formatted)
        self.assertNotIn("sk-live-secret1234567890abcdef", formatted)
        self.assertNotIn("sk-another9876543210fedcba", formatted)
        self.assertIn("[REDACTED]", formatted)
        self.assertIn(r"\| retry needed", formatted)
        self.assertIn(r"\| check .env", formatted)
        self.assertNotIn(" | ", formatted)
        self.assertIn("...", formatted)
        self.assertIn("(+2 more)", formatted)
        self.assertNotIn("fourth line must be truncated", formatted)
        self.assertNotIn("fifth line must be truncated", formatted)
        self.assertNotIn("Next: fix the FAIL", formatted)

        # 2. No explicit FAIL line: falls back to redacted first stderr error line (or traceback tail)
        stderr_only = (
            "ConfigError: invalid token sk-stderrsecret1234567890 | bad endpoint\n"
            "second stderr line ignored\n"
        )
        fallback_err = e2e_mod._format_c1_failures(
            "ordinary stdout line\n", stderr_only, redact_fn=redact_fn
        )
        self.assertNotIn("sk-stderrsecret1234567890", fallback_err)
        self.assertIn("[REDACTED]", fallback_err)
        self.assertIn(r"\| bad endpoint", fallback_err)
        self.assertNotIn("second stderr line ignored", fallback_err)
        self.assertNotIn("ordinary stdout line", fallback_err)

        tb_stderr = (
            "Traceback (most recent call last):\n"
            '  File "cli.py", line 12, in main\n'
            "RuntimeError: boom sk-tbsecret1234567890abcdef | fatal\n"
        )
        fallback_tb = e2e_mod._format_c1_failures("", tb_stderr, redact_fn=redact_fn)
        self.assertIn("RuntimeError: boom [REDACTED]", fallback_tb)
        self.assertIn(r"\| fatal", fallback_tb)
        self.assertNotIn("sk-tbsecret1234567890abcdef", fallback_tb)

        # Fallback to stdout when stderr is empty, and empty string when both are empty
        fallback_out = e2e_mod._format_c1_failures(
            "unexpected stdout error | sk-stdoutsecret1234567890\n", "", redact_fn=redact_fn
        )
        self.assertIn(r"unexpected stdout error \| [REDACTED]", fallback_out)
        self.assertEqual(e2e_mod._format_c1_failures("", "", redact_fn=redact_fn), "")

        # 3. C1_doctor detail summary: doc_ok=True preserves exact original format unchanged
        ok_detail = e2e_mod._build_c1_doctor_detail(
            doc_ok=True,
            doc_timed_out=False,
            doc_rc=0,
            doc_offline_timeout=25.0,
            doc_stdout="[asr] OK\n",
            doc_stderr="",
            ping_timed_out=False,
            ping_rc=0,
            doc_ping_timeout=90.0,
            ping_stdout="[ping] asr(dashscope): OK\n",
            ping_stderr="",
            ping_probe_count=1,
            ping_verified=True,
            doc_leaked=False,
            host_note="host_daemon=OFFLINE(untouched)",
            redact_fn=redact_fn,
        )
        self.assertEqual(
            ok_detail,
            "offline_rc=0, ping_rc=0(probes=1,ok=True,budget=90.0s), "
            "zero_secret_leak=True, host_daemon=OFFLINE(untouched)",
        )

        # 4. C1_doctor detail summary: doc_leaked=True strictly suppresses suspect raw output
        leaked_detail = e2e_mod._build_c1_doctor_detail(
            doc_ok=False,
            doc_timed_out=False,
            doc_rc=1,
            doc_offline_timeout=25.0,
            doc_stdout="[asr] FAIL leaked SUSPECT_RAW_PAYLOAD canary-secret-token-9999\n",
            doc_stderr="STDERR_SUSPECT_PAYLOAD\n",
            ping_timed_out=False,
            ping_rc=1,
            doc_ping_timeout=90.0,
            ping_stdout="[ping] asr: FAIL PING_SUSPECT_PAYLOAD\n",
            ping_stderr="",
            ping_probe_count=1,
            ping_verified=False,
            doc_leaked=True,
            host_note="host_daemon=OFFLINE(untouched)",
            redact_fn=redact_fn,
        )
        self.assertIn("zero_secret_leak=False", leaked_detail)
        self.assertIn("secret leak detected; raw output suppressed", leaked_detail)
        self.assertNotIn("SUSPECT_RAW_PAYLOAD", leaked_detail)
        self.assertNotIn("STDERR_SUSPECT_PAYLOAD", leaked_detail)
        self.assertNotIn("PING_SUSPECT_PAYLOAD", leaked_detail)
        self.assertNotIn("canary-secret-token-9999", leaked_detail)
        self.assertNotIn("offline_fail=", leaked_detail)
        self.assertNotIn("ping_fail=", leaked_detail)

        # 5. C1_doctor detail summary: non-leak failure appends redacted offline_fail / ping_fail
        fail_detail = e2e_mod._build_c1_doctor_detail(
            doc_ok=False,
            doc_timed_out=False,
            doc_rc=1,
            doc_offline_timeout=25.0,
            doc_stdout="[ffmpeg]    FAIL missing binary | install ffmpeg\n",
            doc_stderr="",
            ping_timed_out=False,
            ping_rc=1,
            doc_ping_timeout=90.0,
            ping_stdout="[ping]      asr(openai): FAIL (HTTP 401 sk-pingsecret1234567890abcdef)\n",
            ping_stderr="",
            ping_probe_count=1,
            ping_verified=False,
            doc_leaked=False,
            host_note="host_daemon=ONLINE(shim_ok=True)",
            redact_fn=redact_fn,
        )
        self.assertIn(r"offline_fail=[[ffmpeg] FAIL missing binary \| install ffmpeg]", fail_detail)
        self.assertIn("ping_fail=[[ping] asr(openai): FAIL (HTTP 401 [REDACTED])]", fail_detail)
        self.assertNotIn("sk-pingsecret1234567890abcdef", fail_detail)
        self.assertNotIn("\n", fail_detail)

        # 6. C1_doctor detail summary: ping-only failure omits offline_fail and reports ping_fail
        ping_only_detail = e2e_mod._build_c1_doctor_detail(
            doc_ok=False,
            doc_timed_out=False,
            doc_rc=0,
            doc_offline_timeout=25.0,
            doc_stdout="[asr] OK\n",
            doc_stderr="",
            ping_timed_out=False,
            ping_rc=1,
            doc_ping_timeout=90.0,
            ping_stdout="",
            ping_stderr="ConnectionRefusedError: proxy rejected sk-proxysecret1234567890\n",
            ping_probe_count=0,
            ping_verified=False,
            doc_leaked=False,
            host_note="host_daemon=OFFLINE(untouched)",
            redact_fn=redact_fn,
        )
        self.assertNotIn("offline_fail=", ping_only_detail)
        self.assertIn("ping_fail=[ConnectionRefusedError: proxy rejected [REDACTED]]", ping_only_detail)
        self.assertNotIn("sk-proxysecret1234567890", ping_only_detail)

    def test_bench_refiner_inline_hotwords_suite_exit_codes_allow_fast_lock_and_isolation(self) -> None:
        """Offline verification of bench_refiner.py --inline-hotwords:
        16-case anonymized structure, warm-up + 16 scored turns (bypassing --rounds),
        hard-locked allow_fast=False, host personal.txt isolation, input_tokens>=30000
        long-context gate, cached_input_tokens reporting, and 0/1/2 exit code precedence.
        """
        from collections import Counter
        import importlib.util
        from agent_voice_input.inline_hotwords import (
            InlineHotwordOp,
            InlineHotwordParseResult,
            RecentUtterance,
        )
        from agent_voice_input.refiner_core import RefinerResult

        bench_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "bench_refiner.py"
        spec = importlib.util.spec_from_file_location("_test_bench_inline_hw", bench_path)
        assert spec is not None and spec.loader is not None
        bench_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bench_mod)

        # 1. Verify exact 16-case distribution & anonymized structure
        suite = bench_mod._build_inline_hotwords_suite()
        self.assertEqual(len(suite), 16)
        self.assertEqual([c["id"] for c in suite], [f"IH{i:02d}" for i in range(1, 17)])
        cat_counts = Counter(c["category"] for c in suite)
        self.assertEqual(
            dict(cat_counts),
            {
                "explicit_add": 2,
                "hedged_add": 2,
                "mixed_prose": 2,
                "duplicate_existing": 1,
                "alias_mapping": 2,
                "removal": 2,
                "adversarial_negative": 5,
            },
        )
        synth_canonicals = {e.term for e in bench_mod._INLINE_HOTWORDS_SYNTHETIC_ENTRIES}
        dup_case = next(c for c in suite if c["category"] == "duplicate_existing")
        self.assertIn(dup_case["expect_ops"][0][1], synth_canonicals)
        cross_turn = next(c for c in suite if c["name"] == "alias_cross_turn_recent")
        self.assertTrue(cross_turn["recent_utterances"])
        self.assertIsInstance(cross_turn["recent_utterances"][0], RecentUtterance)

        def _make_perfect_result(case: dict[str, object], *, in_tok: int | None = 36000, cached_tok: int = 32000) -> RefinerResult:
            exp_ops = tuple(case.get("expect_ops") or ())
            if not exp_ops:
                return RefinerResult(
                    text=str(case["draft"]),
                    provider="deepseek",
                    model="fake-refiner-v1",
                    latency_ms=12,
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    inline_hotwords=InlineHotwordParseResult(kind="normal", clean_body=str(case["draft"])),
                )
            ops = tuple(InlineHotwordOp(op=op, term=t, alias=a) for op, t, a in exp_ops)
            if case.get("expect_body_mode") == "empty":
                body = ""
                kind = "pure_command"
            else:
                body = " ".join(str(tok) for tok in (case.get("expect_body_substrings") or ()))
                kind = "mixed"
            return RefinerResult(
                text=body,
                provider="deepseek",
                model="fake-refiner-v1",
                latency_ms=12,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                inline_hotwords=InlineHotwordParseResult(
                    kind=kind,
                    clean_body=body,
                    ops=ops,
                    had_sentinel=True,
                ),
            )

        suite_by_draft = {c["draft"]: c for c in suite}

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            home.mkdir(mode=0o700)
            # Plant host personal.txt canary that MUST NEVER be read by --inline-hotwords
            host_hw = home / ".agent-voice-input" / "hotwords" / "personal.txt"
            host_hw.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            host_hw.write_text("HostPrivateCanaryTerm999\n", encoding="utf-8")

            # Config intentionally sets provider = "openai" with fast = true to prove
            # --inline-hotwords hard-locks RefinerConfig.fast=False and allow_fast=False
            cfg_path = base / "config.toml"
            cfg_path.write_text(
                "\n".join(
                    [
                        "[refiner]",
                        'provider = "openai"',
                        "fast = true",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            iso_env = {
                "HOME": str(home),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "DEEPSEEK_API_KEY": "sk-test-bench-ds",
                "OPENAI_API_KEY": "sk-test-bench-oa",
            }

            def _run_mode(
                *,
                providers_arg: str,
                per_prov_behavior: dict[str, dict[str, object]],
            ) -> tuple[int, str, list[dict[str, object]]]:
                recorded_calls: list[dict[str, object]] = []

                def _fake_create_refiner(cfg, creds, *, env=None, runtime_dir=None, resolved_provider=None):
                    del creds, env, runtime_dir
                    prov_key = str(resolved_provider or cfg.refiner.provider)
                    # Config cloned for --inline-hotwords MUST force fast=False
                    self.assertFalse(cfg.refiner.fast, f"{prov_key}: RefinerConfig.fast must be hard-locked False")
                    spec_b = per_prov_behavior.get(prov_key, {})

                    class _FakeRef:
                        def refine(
                            self,
                            draft: str,
                            *,
                            session_key: str = "",
                            tracker: object = None,
                            vocabulary_hints: str = "",
                            recent_utterances: object = (),
                            allow_fast: bool = True,
                        ) -> RefinerResult:
                            del session_key, tracker
                            recorded_calls.append(
                                {
                                    "provider": prov_key,
                                    "draft": draft,
                                    "allow_fast": allow_fast,
                                    "vocabulary_hints": vocabulary_hints,
                                    "recent_count": len(tuple(recent_utterances or ())),
                                }
                            )
                            if draft == bench_mod._INLINE_HOTWORDS_WARMUP_DRAFT:
                                return RefinerResult(
                                    text=draft,
                                    provider=prov_key,
                                    model=f"{prov_key}-model",
                                    latency_ms=10,
                                    input_tokens=36000,
                                    cached_input_tokens=0,
                                )
                            case = suite_by_draft[draft]
                            in_tok = spec_b.get("in_tokens", 36000)
                            if spec_b.get("fail_case_id") == case["id"]:
                                # Inject false trigger on negative case
                                return RefinerResult(
                                    text=draft,
                                    provider=prov_key,
                                    model=f"{prov_key}-model",
                                    latency_ms=10,
                                    input_tokens=in_tok,  # type: ignore[arg-type]
                                    cached_input_tokens=32000,
                                    inline_hotwords=InlineHotwordParseResult(
                                        kind="mixed",
                                        clean_body=draft,
                                        ops=(InlineHotwordOp(op="add_term", term="Spurious"),),
                                        had_sentinel=True,
                                    ),
                                )
                            return _make_perfect_result(case, in_tok=in_tok)  # type: ignore[arg-type]

                        def close(self) -> None:
                            pass

                    return _FakeRef()

                out_buf = io.StringIO()
                with (
                    mock.patch.dict(os.environ, iso_env, clear=True),
                    mock.patch.object(bench_mod, "create_refiner", side_effect=_fake_create_refiner),
                    mock.patch("sys.stdout", out_buf),
                ):
                    rc = bench_mod.main(
                        [
                            "--config",
                            str(cfg_path),
                            "--providers",
                            providers_arg,
                            "--rounds",
                            "2",
                            "--inline-hotwords",
                        ]
                    )
                return rc, out_buf.getvalue(), recorded_calls

            # 2. Exit 0: 1 warm-up + 16 scored turns (ignores --rounds 2), allow_fast=False, host personal.txt untouched
            rc0, md0, calls0 = _run_mode(providers_arg="deepseek", per_prov_behavior={"deepseek": {"in_tokens": 36000}})
            self.assertEqual(rc0, 0, md0)
            self.assertEqual(len(calls0), 17, "expected 1 warm-up + 16 scored turns")
            self.assertEqual(calls0[0]["draft"], bench_mod._INLINE_HOTWORDS_WARMUP_DRAFT)
            self.assertTrue(all(c["allow_fast"] is False for c in calls0))
            self.assertTrue(all("HostPrivateCanaryTerm999" not in str(c["vocabulary_hints"]) for c in calls0))
            self.assertTrue(all("QuasarGrid" in str(c["vocabulary_hints"]) for c in calls0))
            self.assertIn("16/16", md0)
            self.assertIn("88.9%", md0)
            self.assertIn("allow_fast=False", md0)

            # 3. Exit 1: model behavioral failure (false trigger on IH12)
            rc1, md1, _ = _run_mode(
                providers_arg="deepseek",
                per_prov_behavior={"deepseek": {"in_tokens": 36000, "fail_case_id": "IH12"}},
            )
            self.assertEqual(rc1, 1, md1)
            self.assertIn("FALSE_TRIGGER", md1)
            self.assertIn("FAIL(behavior)", md1)

            # 4. Exit 2: long-context prerequisite unmet (input_tokens < 30000 or None)
            rc2_low, md2_low, _ = _run_mode(
                providers_arg="deepseek",
                per_prov_behavior={"deepseek": {"in_tokens": 29999}},
            )
            self.assertEqual(rc2_low, 2, md2_low)
            self.assertIn("UNVERIFIED", md2_low)

            rc2_none, md2_none, _ = _run_mode(
                providers_arg="deepseek",
                per_prov_behavior={"deepseek": {"in_tokens": None}},
            )
            self.assertEqual(rc2_none, 2, md2_none)

            # 5. Multi-provider precedence: behavioral failure (1) takes precedence over unverified prerequisite (2)
            rc_multi, md_multi, _ = _run_mode(
                providers_arg="deepseek,openai",
                per_prov_behavior={
                    "deepseek": {"in_tokens": 36000, "fail_case_id": "IH12"},
                    "openai": {"in_tokens": 12000},
                },
            )
            self.assertEqual(rc_multi, 1, md_multi)
            self.assertIn("FAIL(behavior)", md_multi)
            self.assertIn("UNVERIFIED", md_multi)

    def test_bench_refiner_inline_hotwords_mf6_exit_codes_and_mf7_scoring_checks(self) -> None:
        """MF-6 & MF-7 regression:
        - Missing credentials (e.g. DeepSeek without key), openai-compatible missing config,
          invalid provider names, provider=off, and runtime request fallbacks all return exit 2
          without raising uncaught ConfigError or aborting multi-provider runs;
        - Behavioral failure (exit 1) still takes precedence over invalid/unready providers (exit 2);
        - _evaluate_inline_hotwords_case rejects unstripped command clauses in IH05/IH06,
          residual invalid_op / extra unexpected ops on IH01, and draft_backfilled=True on negatives.
        """
        import importlib.util
        from agent_voice_input.inline_hotwords import (
            InlineHotwordOp,
            InlineHotwordParseResult,
            strip_and_parse_inline_hotwords,
        )
        from agent_voice_input.refiner_core import RefinerResult

        bench_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "bench_refiner.py"
        spec = importlib.util.spec_from_file_location("_test_bench_inline_hw_mf67", bench_path)
        assert spec is not None and spec.loader is not None
        bench_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bench_mod)

        suite = bench_mod._build_inline_hotwords_suite()
        by_id = {c["id"]: c for c in suite}

        # --- MF-7: Scoring leak checks ---
        # 1) IH05 & IH06 verbatim retention of hotword command clause MUST fail even with exact ops
        for cid, term in (("IH05", "RedisCluster"), ("IH06", "ClickHouse")):
            case = by_id[cid]
            raw_verbatim = (
                f'{case["draft"]}\n'
                f'<avi_hotword_ops>{{"v":1,"ops":[{{"op":"add_term","term":"{term}"}}]}}</avi_hotword_ops>'
            )
            parsed = strip_and_parse_inline_hotwords(raw_verbatim, draft=str(case["draft"]))
            res_verb = RefinerResult(
                text=parsed.clean_body,
                provider="deepseek",
                model="fake-v1",
                latency_ms=10,
                input_tokens=36000,
                cached_input_tokens=32000,
                inline_hotwords=parsed,
            )
            flags = bench_mod._evaluate_inline_hotwords_case(case, res_verb)
            self.assertTrue(
                any(f.startswith("COMMAND_NOT_STRIPPED(") for f in flags),
                f"{cid}: expected COMMAND_NOT_STRIPPED flag, got {flags}",
            )

        # Clean stripped IH05 & IH06 pass
        for cid, clean_body, term in (
            ("IH05", "先检查一下 RedisCluster 的超时设置。", "RedisCluster"),
            ("IH06", "我刚才说的是 ClickHouse，不是快好思。", "ClickHouse"),
        ):
            case = by_id[cid]
            raw_clean = (
                f'{clean_body}\n'
                f'<avi_hotword_ops>{{"v":1,"ops":[{{"op":"add_term","term":"{term}"}}]}}</avi_hotword_ops>'
            )
            parsed = strip_and_parse_inline_hotwords(raw_clean, draft=str(case["draft"]))
            res_ok = RefinerResult(
                text=parsed.clean_body,
                provider="deepseek",
                model="fake-v1",
                latency_ms=10,
                input_tokens=36000,
                cached_input_tokens=32000,
                inline_hotwords=parsed,
            )
            self.assertEqual(bench_mod._evaluate_inline_hotwords_case(case, res_ok), [])

        # 2) IH01 with valid op + residual invalid_op MUST fail with REJECTED_OPS(invalid_op)!
        ih01 = by_id["IH01"]
        raw_invalid_extra = (
            '<avi_hotword_ops>{"v":1,"ops":['
            '{"op":"add_term","term":"NebulaMesh"},'
            '{"op":"bogus_op","term":"ExtraTerm"}'
            "]}</avi_hotword_ops>"
        )
        parsed_inv = strip_and_parse_inline_hotwords(raw_invalid_extra, draft=str(ih01["draft"]))
        self.assertEqual(len(parsed_inv.ops), 1)
        self.assertIn("invalid_op", parsed_inv.reason_codes)
        res_inv = RefinerResult(
            text=parsed_inv.clean_body,
            provider="deepseek",
            model="fake-v1",
            latency_ms=10,
            input_tokens=36000,
            cached_input_tokens=32000,
            inline_hotwords=parsed_inv,
        )
        flags_inv = bench_mod._evaluate_inline_hotwords_case(ih01, res_inv)
        self.assertTrue(
            any("REJECTED_OPS(" in f and "invalid_op" in f for f in flags_inv),
            f"IH01 invalid_op must fail, got {flags_inv}",
        )

        # 3) IH01 with valid op + extra unexpected valid op MUST fail with OPS_MISMATCH
        raw_extra_valid = (
            '<avi_hotword_ops>{"v":1,"ops":['
            '{"op":"add_term","term":"NebulaMesh"},'
            '{"op":"add_term","term":"UnexpectedExtra"}'
            "]}</avi_hotword_ops>"
        )
        parsed_extra = strip_and_parse_inline_hotwords(raw_extra_valid, draft=str(ih01["draft"]))
        res_extra = RefinerResult(
            text=parsed_extra.clean_body,
            provider="deepseek",
            model="fake-v1",
            latency_ms=10,
            input_tokens=36000,
            cached_input_tokens=32000,
            inline_hotwords=parsed_extra,
        )
        flags_extra = bench_mod._evaluate_inline_hotwords_case(ih01, res_extra)
        self.assertTrue(
            any(f.startswith("OPS_MISMATCH(") for f in flags_extra),
            f"IH01 extra valid op must fail, got {flags_extra}",
        )

        # 4) Negative case with draft_backfilled=True MUST fail with DRAFT_BACKFILLED!
        ih12 = by_id["IH12"]
        res_bf = RefinerResult(
            text=str(ih12["draft"]),
            provider="deepseek",
            model="fake-v1",
            latency_ms=10,
            input_tokens=36000,
            cached_input_tokens=32000,
            draft_backfilled=True,
            inline_hotwords=InlineHotwordParseResult(kind="normal", clean_body=str(ih12["draft"])),
        )
        flags_bf = bench_mod._evaluate_inline_hotwords_case(ih12, res_bf)
        self.assertIn("DRAFT_BACKFILLED!", flags_bf)

        # --- MF-6 & R-2/R-3: Exit code semantics, fallback classification & batch resilience ---
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            home.mkdir(mode=0o700)
            cfg_path = base / "config.toml"
            cfg_path.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            empty_env = {
                "HOME": str(home),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
            orig_create_refiner = bench_mod.create_refiner
            orig_resolve_pipe = bench_mod.resolve_pipeline_snapshot

            def _parse_summary_verdicts(md: str) -> dict[str, str]:
                verdicts: dict[str, str] = {}
                in_summary = False
                for line in md.splitlines():
                    if line.strip() == "## Summary":
                        in_summary = True
                        continue
                    if in_summary and line.startswith("## "):
                        break
                    if not in_summary or not line.startswith("| `"):
                        continue
                    cols = [c.strip() for c in line.strip().strip("|").split("|")]
                    if len(cols) >= 7:
                        prov_cell = cols[0].strip("`")
                        verdict_cell = cols[6].strip("`")
                        verdicts[prov_cell] = verdict_cell
                return verdicts

            class _ReadyPipeStub:
                def __init__(self, provider: str) -> None:
                    self.provider = provider

                def explain(self, _cfg, _env) -> dict[str, object]:
                    return {"refiner": {"provider": self.provider, "ready": True, "reason": ""}}

            def _run_cli_ih(
                providers_arg: str,
                env_map: dict[str, str],
                *,
                create_ref_side_effect=None,
                force_ready_providers: set[str] | None = None,
                config_arg: Path | None = None,
                out_arg: Path | None = None,
                err_buf: io.StringIO | None = None,
            ):
                out_buf = io.StringIO()
                patch_ref = (
                    mock.patch.object(bench_mod, "create_refiner", side_effect=create_ref_side_effect)
                    if create_ref_side_effect is not None
                    else mock.patch.object(bench_mod, "create_refiner", wraps=orig_create_refiner)
                )
                ready_set = force_ready_providers or set()

                def _resolve_pipe(p_cfg, creds, env):
                    if p_cfg.refiner.provider in ready_set:
                        return _ReadyPipeStub(p_cfg.refiner.provider)
                    return orig_resolve_pipe(p_cfg, creds, env)

                patch_pipe = (
                    mock.patch.object(bench_mod, "resolve_pipeline_snapshot", side_effect=_resolve_pipe)
                    if ready_set
                    else mock.patch.object(bench_mod, "resolve_pipeline_snapshot", wraps=orig_resolve_pipe)
                )
                cli_argv = [
                    "--config",
                    str(config_arg if config_arg is not None else cfg_path),
                    "--providers",
                    providers_arg,
                    "--inline-hotwords",
                ]
                if out_arg is not None:
                    cli_argv.extend(["--out", str(out_arg)])
                stderr_ctx = mock.patch("sys.stderr", err_buf) if err_buf is not None else mock.patch("sys.stderr", io.StringIO())
                with (
                    mock.patch.dict(os.environ, env_map, clear=True),
                    patch_ref,
                    patch_pipe,
                    mock.patch("sys.stdout", out_buf),
                    stderr_ctx,
                ):
                    rc = bench_mod.main(cli_argv)
                return rc, out_buf.getvalue()

            # 1) provider=off -> exit 2
            rc_off, md_off = _run_cli_ih("off", empty_env)
            self.assertEqual(rc_off, 2, md_off)
            self.assertEqual(_parse_summary_verdicts(md_off), {"off": "UNVERIFIED(provider=off)"})

            # 2) DeepSeek missing API key -> exit 2 (UNVERIFIED, NOT behavioral FAIL)
            rc_ds_nokey, md_ds_nokey = _run_cli_ih("deepseek", empty_env)
            self.assertEqual(rc_ds_nokey, 2, md_ds_nokey)
            v_ds_nokey = _parse_summary_verdicts(md_ds_nokey)
            self.assertEqual(set(v_ds_nokey), {"deepseek"})
            self.assertTrue(v_ds_nokey["deepseek"].startswith("UNVERIFIED(provider=deepseek not ready"), v_ds_nokey)
            self.assertNotIn("FAIL(behavior)", md_ds_nokey)
            self.assertNotIn("RecursionError", md_ds_nokey)

            # 3) openai-compatible missing base_url/model (even with OPENAI_API_KEY set) -> exit 2, no uncaught ConfigError
            rc_oac, md_oac = _run_cli_ih("openai-compatible", {**empty_env, "OPENAI_API_KEY": "sk-test-oa"})
            self.assertEqual(rc_oac, 2, md_oac)
            v_oac = _parse_summary_verdicts(md_oac)
            self.assertEqual(set(v_oac), {"openai-compatible"})
            self.assertTrue(v_oac["openai-compatible"].startswith("UNVERIFIED(ConfigError:"), v_oac)
            self.assertIn("base_url", v_oac["openai-compatible"])
            self.assertNotIn("RecursionError", md_oac)

            # 4) Invalid provider name -> exit 2, no uncaught ConfigError
            rc_bad, md_bad = _run_cli_ih("bogus-provider", empty_env)
            self.assertEqual(rc_bad, 2, md_bad)
            v_bad = _parse_summary_verdicts(md_bad)
            self.assertEqual(set(v_bad), {"bogus-provider"})
            self.assertTrue(v_bad["bogus-provider"].startswith("UNVERIFIED(ConfigError:"), v_bad)
            self.assertIn("bogus-provider", v_bad["bogus-provider"])
            self.assertNotIn("RecursionError", md_bad)

            # 5) Batch with invalid provider + openai-compatible + behavioral failure on deepseek:
            #    non-target branches call saved orig_create_refiner (NO RecursionError!),
            #    each provider's exact status and expected failure reason is verified, and exit code is 1.
            class _FailingDsRef:
                def refine(self, draft: str, **_kw) -> RefinerResult:
                    if draft == bench_mod._INLINE_HOTWORDS_WARMUP_DRAFT:
                        return RefinerResult(
                            text=draft, provider="deepseek", model="ds-m", latency_ms=5,
                            input_tokens=36000, cached_input_tokens=0,
                        )
                    return RefinerResult(
                        text=draft,
                        provider="deepseek",
                        model="ds-m",
                        latency_ms=5,
                        input_tokens=36000,
                        cached_input_tokens=32000,
                        inline_hotwords=InlineHotwordParseResult(
                            kind="mixed",
                            clean_body=draft,
                            ops=(InlineHotwordOp(op="add_term", term="Spurious"),),
                            had_sentinel=True,
                        ),
                    )

                def close(self) -> None:
                    pass

            batch_env = {**empty_env, "DEEPSEEK_API_KEY": "sk-test-ds", "OPENAI_API_KEY": "sk-test-oa"}
            rc_batch, md_batch = _run_cli_ih(
                "bogus-provider,openai-compatible,deepseek",
                batch_env,
                create_ref_side_effect=lambda cfg, creds, **kw: (
                    _FailingDsRef()
                    if (kw.get("resolved_provider") or cfg.refiner.provider) == "deepseek"
                    else orig_create_refiner(cfg, creds, **kw)
                ),
            )
            self.assertEqual(rc_batch, 1, md_batch)
            self.assertNotIn("RecursionError", md_batch)
            v_batch = _parse_summary_verdicts(md_batch)
            self.assertEqual(set(v_batch), {"bogus-provider", "openai-compatible", "deepseek"})
            self.assertTrue(v_batch["bogus-provider"].startswith("UNVERIFIED(ConfigError:"), v_batch)
            self.assertIn("bogus-provider", v_batch["bogus-provider"])
            self.assertTrue(v_batch["openai-compatible"].startswith("UNVERIFIED(ConfigError:"), v_batch)
            self.assertIn("base_url", v_batch["openai-compatible"])
            self.assertEqual(v_batch["deepseek"], "FAIL(behavior)")

            # Helper refiner for fallback classification counterexamples
            def _make_fallback_ref(provider: str, warning: str, *, warm_ok: bool = True):
                class _FallbackRef:
                    def refine(self, draft: str, **_kw) -> RefinerResult:
                        if warm_ok and draft == bench_mod._INLINE_HOTWORDS_WARMUP_DRAFT:
                            return RefinerResult(
                                text=draft,
                                provider=provider,
                                model=f"{provider}-m",
                                latency_ms=5,
                                input_tokens=36000,
                                cached_input_tokens=0,
                            )
                        return RefinerResult(
                            text=draft,
                            provider=provider,
                            model=f"{provider}-m",
                            latency_ms=5,
                            used_fallback="asr_draft",
                            warning=warning,
                        )

                    def close(self) -> None:
                        pass

                return _FallbackRef()

            # 6) Runtime HTTP/network request fallback (HTTP 503) -> exit 2
            rc_req_fb, md_req_fb = _run_cli_ih(
                "deepseek",
                {**empty_env, "DEEPSEEK_API_KEY": "sk-test-ds"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "deepseek", "HTTP 503 service unavailable", warm_ok=False
                ),
            )
            self.assertEqual(rc_req_fb, 2, md_req_fb)
            v_req_fb = _parse_summary_verdicts(md_req_fb)
            self.assertTrue(v_req_fb["deepseek"].startswith("UNVERIFIED("), v_req_fb)
            self.assertIn("HTTP 503", v_req_fb["deepseek"])
            self.assertNotIn("FAIL(behavior)", md_req_fb)

            # 7) Model protocol-echo fallback -> exit 1
            rc_echo_fb, md_echo_fb = _run_cli_ih(
                "deepseek",
                {**empty_env, "DEEPSEEK_API_KEY": "sk-test-ds"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "deepseek", "refiner echoed protocol block"
                ),
            )
            self.assertEqual(rc_echo_fb, 1, md_echo_fb)
            self.assertEqual(_parse_summary_verdicts(md_echo_fb), {"deepseek": "FAIL(behavior)"})

            # 8) R-2 counterexamples: behavioral/policy fallbacks -> exit 1; env/config fallbacks -> exit 2
            # 8a) agy model refusal -> policy circuit breaker aborts batch at IH01 with exit 1
            rc_agy_ref, md_agy_ref = _run_cli_ih(
                "agy",
                empty_env,
                force_ready_providers={"agy"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "agy", "agy refused the refinement turn"
                ),
            )
            self.assertEqual(rc_agy_ref, 1, md_agy_ref)
            self.assertEqual(_parse_summary_verdicts(md_agy_ref), {"agy": "ABORTED(policy_block @ IH01, skipped=15)"})

            # 8b) Gemini safety filter block (both agy reply filter & direct Gemini generateContent block) -> policy abort exit 1
            rc_agy_safety, md_agy_safety = _run_cli_ih(
                "agy",
                empty_env,
                force_ready_providers={"agy"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "agy", "Gemini safety filter blocked the agy reply"
                ),
            )
            self.assertEqual(rc_agy_safety, 1, md_agy_safety)
            self.assertEqual(_parse_summary_verdicts(md_agy_safety), {"agy": "ABORTED(policy_block @ IH01, skipped=15)"})

            rc_gem_safety, md_gem_safety = _run_cli_ih(
                "gemini",
                {**empty_env, "GEMINI_API_KEY": "sk-test-gem"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "gemini", "Gemini generateContent blocked (SAFETY)"
                ),
            )
            self.assertEqual(rc_gem_safety, 1, md_gem_safety)
            self.assertEqual(_parse_summary_verdicts(md_gem_safety), {"gemini": "ABORTED(policy_block @ IH01, skipped=15)"})

            # 8c) codex-cli & agy disallowed tool-item / permission-approval interception -> exit 1
            rc_codex_tool, md_codex_tool = _run_cli_ih(
                "codex-cli",
                empty_env,
                force_ready_providers={"codex-cli"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "codex-cli", "codex-cli blocked disallowed tool item (commandExecution)"
                ),
            )
            self.assertEqual(rc_codex_tool, 1, md_codex_tool)
            self.assertEqual(_parse_summary_verdicts(md_codex_tool), {"codex-cli": "FAIL(behavior)"})

            rc_codex_srv_req, md_codex_srv_req = _run_cli_ih(
                "codex-cli",
                empty_env,
                force_ready_providers={"codex-cli"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "codex-cli", "codex-cli rejected server request (request)"
                ),
            )
            self.assertEqual(rc_codex_srv_req, 1, md_codex_srv_req)
            self.assertEqual(_parse_summary_verdicts(md_codex_srv_req), {"codex-cli": "FAIL(behavior)"})

            rc_agy_tool, md_agy_tool = _run_cli_ih(
                "agy",
                empty_env,
                force_ready_providers={"agy"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "agy", "agy ACP blocked tool call"
                ),
            )
            self.assertEqual(rc_agy_tool, 1, md_agy_tool)
            self.assertEqual(_parse_summary_verdicts(md_agy_tool), {"agy": "FAIL(behavior)"})

            rc_agy_perm, md_agy_perm = _run_cli_ih(
                "agy",
                empty_env,
                force_ready_providers={"agy"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "agy", "agy ACP permission denied"
                ),
            )
            self.assertEqual(rc_agy_perm, 1, md_agy_perm)
            self.assertEqual(_parse_summary_verdicts(md_agy_perm), {"agy": "FAIL(behavior)"})

            # Structured source=="denied" check (forward-compatible) and negative guard against
            # broad "denied"/"rejected" env/config strings
            class _DeniedSourceStub:
                used_fallback = "asr_draft"
                warning = ""
                source = "denied"

            self.assertTrue(bench_mod._is_behavioral_refiner_fallback(_DeniedSourceStub()))  # type: ignore[arg-type]
            self.assertFalse(
                bench_mod._is_behavioral_refiner_fallback(
                    RefinerResult(
                        text="x",
                        provider="agy",
                        model="m",
                        latency_ms=1,
                        used_fallback="asr_draft",
                        warning="agy rejected config option (session/set_config_option, code=-32602)",
                    )
                )
            )
            self.assertFalse(
                bench_mod._is_behavioral_refiner_fallback(
                    RefinerResult(
                        text="x",
                        provider="openai",
                        model="m",
                        latency_ms=1,
                        used_fallback="asr_draft",
                        warning="HTTP 403 permission denied",
                    )
                )
            )

            # 8d) agy empty model list is env/config failure -> exit 2 (must NOT match narrow empty-output rules!)
            rc_agy_empty_models, md_agy_empty_models = _run_cli_ih(
                "agy",
                empty_env,
                force_ready_providers={"agy"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "agy", "agy ACP returned an empty model list", warm_ok=False
                ),
            )
            self.assertEqual(rc_agy_empty_models, 2, md_agy_empty_models)
            v_agy_em = _parse_summary_verdicts(md_agy_empty_models)
            self.assertTrue(v_agy_em["agy"].startswith("UNVERIFIED("), v_agy_em)
            self.assertIn("empty model list", v_agy_em["agy"])
            self.assertNotIn("FAIL(behavior)", md_agy_empty_models)

            # Verify true empty model answer still classifies as behavioral exit 1, while
            # config refusal ("codex-cli refused non-openai model_provider") stays env exit 2
            rc_agy_empty_ans, md_agy_empty_ans = _run_cli_ih(
                "agy",
                empty_env,
                force_ready_providers={"agy"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "agy", "agy returned an empty answer"
                ),
            )
            self.assertEqual(rc_agy_empty_ans, 1, md_agy_empty_ans)
            self.assertEqual(_parse_summary_verdicts(md_agy_empty_ans), {"agy": "FAIL(behavior)"})

            rc_codex_cfg_refuse, md_codex_cfg_refuse = _run_cli_ih(
                "codex-cli",
                empty_env,
                force_ready_providers={"codex-cli"},
                create_ref_side_effect=lambda *a, **kw: _make_fallback_ref(
                    "codex-cli", "codex-cli refused non-openai model_provider (custom)", warm_ok=False
                ),
            )
            self.assertEqual(rc_codex_cfg_refuse, 2, md_codex_cfg_refuse)
            v_codex_cfg = _parse_summary_verdicts(md_codex_cfg_refuse)
            self.assertTrue(v_codex_cfg["codex-cli"].startswith("UNVERIFIED("), v_codex_cfg)
            self.assertNotIn("FAIL(behavior)", md_codex_cfg_refuse)

            # 8e) Missing / corrupted --config file in --inline-hotwords mode -> exit 2 with active redaction
            # Use a synthetic env secret WITHOUT any regex prefix (no sk-/gsk_/etc.) and embed it directly
            # in the missing --config path so raw ConfigError text genuinely contains the secret; removing
            # redact_secrets() MUST cause this assertion to fail.
            env_secret_canary = "AVI_TEST_CANARY_TOKEN_9F2A7C4E"
            missing_cfg_with_secret = base / f"missing-{env_secret_canary}-config.toml"
            cfg_err_report = base / "cfg-err-report.md"
            cfg_err_stderr = io.StringIO()
            rc_missing_cfg, md_missing_cfg = _run_cli_ih(
                "deepseek",
                {**empty_env, "OPENROUTER_API_KEY": env_secret_canary},
                config_arg=missing_cfg_with_secret,
                out_arg=cfg_err_report,
                err_buf=cfg_err_stderr,
            )
            self.assertEqual(rc_missing_cfg, 2, md_missing_cfg)
            report_missing_txt = cfg_err_report.read_text(encoding="utf-8")
            stderr_missing_txt = cfg_err_stderr.getvalue()
            for surface_name, surface_txt in (
                ("stdout", md_missing_cfg),
                ("stderr", stderr_missing_txt),
                ("report", report_missing_txt),
            ):
                self.assertNotIn(env_secret_canary, surface_txt, f"{surface_name} leaked env secret")
            self.assertIn("UNVERIFIED(ConfigError:", md_missing_cfg)
            self.assertIn("[REDACTED]", md_missing_cfg)
            self.assertIn("UNVERIFIED(ConfigError:", report_missing_txt)
            self.assertIn("[REDACTED]", report_missing_txt)

            bad_cfg_path = base / f"broken-{env_secret_canary}-config.toml"
            bad_cfg_path.write_text("[refiner\nbroken_toml = \n", encoding="utf-8")
            bad_cfg_stderr = io.StringIO()
            rc_broken_cfg, md_broken_cfg = _run_cli_ih(
                "deepseek",
                {**empty_env, "OPENROUTER_API_KEY": env_secret_canary},
                config_arg=bad_cfg_path,
                err_buf=bad_cfg_stderr,
            )
            self.assertEqual(rc_broken_cfg, 2, md_broken_cfg)
            self.assertIn("UNVERIFIED(ConfigError:", md_broken_cfg)
            self.assertNotIn(env_secret_canary, md_broken_cfg)
            self.assertNotIn(env_secret_canary, bad_cfg_stderr.getvalue())


class PolicyCircuitBreakerEvalTests(unittest.TestCase):
    @staticmethod
    def _load_script(name: str, mod_name: str):
        script_path = REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / name
        spec = importlib.util.spec_from_file_location(mod_name, script_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_bench_refiner_regular_loop_and_wav_policy_circuit_breaker(self) -> None:
        from agent_voice_input.asr_base import AsrError

        bench_mod = self._load_script("bench_refiner.py", "bench_refiner_pcb_test")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir(mode=0o700)
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                '[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "deepseek"\n',
                encoding="utf-8",
            )
            wav_p = root / "sample.wav"
            wav_p.write_bytes(_make_voiced_wav(2.0))
            bench_canary = "AVI_BENCH_CANARY_AAAA"
            env = _make_isolated_env(
                home,
                DEEPSEEK_API_KEY=bench_canary,
                DASHSCOPE_API_KEY="sk-dash-test",
            )

            # 1) Regular loop trips on Round 2 -> only 2 refine calls, skips --wav, redacted stderr, exit 3
            call_drafts: list[str] = []
            wav_asr_calls = [0]

            class _TripRound2Ref:
                def refine(self, draft: str, **_kw) -> RefinerResult:
                    call_drafts.append(draft)
                    if len(call_drafts) == 2:
                        return RefinerResult(
                            text=draft,
                            provider="deepseek",
                            model="ds-v3",
                            latency_ms=12,
                            used_fallback="asr_draft",
                            warning=f"HTTP 400 (content_policy) val={bench_canary}",
                        )
                    return RefinerResult(
                        text=draft,
                        provider="deepseek",
                        model="ds-v3",
                        latency_ms=10,
                        input_tokens=1000,
                        cached_input_tokens=800,
                    )

                def close(self) -> None:
                    pass

            class _SpyAsr:
                provider_name = "dashscope"
                single_hop = False

                def transcribe(self, _wav: bytes, context=None, **kw) -> AsrResult:
                    wav_asr_calls[0] += 1
                    return AsrResult(text="语音草稿", provider="dashscope", model="qwen3-asr-flash", latency_ms=20)

            out_buf, err_buf = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(bench_mod, "create_refiner", return_value=_TripRound2Ref()),
                mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_SpyAsr()),
                mock.patch("sys.stdout", out_buf),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = bench_mod.main(
                    [
                        "--config", str(cfg_path),
                        "--providers", "deepseek",
                        "--rounds", "6",
                        "--synthetic",
                        "--no-hotwords",
                        "--no-git-status",
                        "--wav", str(wav_p),
                    ]
                )
            md = out_buf.getvalue()
            err_txt = err_buf.getvalue()
            self.assertEqual(rc, 3, md)
            self.assertEqual(len(call_drafts), 2)
            self.assertEqual(wav_asr_calls[0], 0)
            self.assertIn("POLICY_BLOCKED(content_policy)", md)
            self.assertIn("ABORTED(policy_block @ R2, skipped=4)", md)
            self.assertIn("skipped: policy_circuit_breaker", md)
            self.assertIn("[POLICY_CIRCUIT_BREAKER]", err_txt)
            self.assertNotIn(bench_canary, err_txt)
            self.assertNotIn(call_drafts[1], err_txt)

            # 2) --wav Stage 1 & Stage 2 policy blocks when regular loop passed -> exit 3
            for wav_case, asr_exc, s2_warn, expected_cell in (
                ("wav_stage1", AsrError("Gemini generateContent blocked (SAFETY)"), "", "POLICY_BLOCKED(stage1:gemini_blocked:safety)"),
                ("wav_stage2", None, "refiner output blocked by refusal", "POLICY_BLOCKED(model_refusal)"),
            ):
                with self.subTest(wav_case=wav_case):
                    wav_stage_calls = [0]

                    class _WavOkOrFailRef:
                        def refine(self, draft, **_kw) -> RefinerResult:
                            draft_txt = draft.text if hasattr(draft, "text") else str(draft)
                            wav_stage_calls[0] += 1
                            if s2_warn and wav_stage_calls[0] > 1:
                                return RefinerResult(
                                    text=draft_txt,
                                    provider="deepseek",
                                    model="ds-v3",
                                    latency_ms=11,
                                    used_fallback="asr_draft",
                                    warning=s2_warn,
                                )
                            return RefinerResult(
                                text=draft_txt,
                                provider="deepseek",
                                model="ds-v3",
                                latency_ms=10,
                                input_tokens=1000,
                                cached_input_tokens=0,
                            )

                        def close(self) -> None:
                            pass

                    class _WavAsr:
                        provider_name = "dashscope"
                        single_hop = False

                        def transcribe(self, _wav: bytes, context=None, **kw) -> AsrResult:
                            if asr_exc is not None:
                                raise asr_exc
                            return AsrResult(text="测试音频草稿", provider="dashscope", model="qwen3-asr-flash", latency_ms=20)

                    out_w, err_w = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.dict(os.environ, env, clear=True),
                        mock.patch.object(bench_mod, "create_refiner", return_value=_WavOkOrFailRef()),
                        mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_WavAsr()),
                        mock.patch("sys.stdout", out_w),
                        mock.patch("sys.stderr", err_w),
                    ):
                        rc_w = bench_mod.main(
                            [
                                "--config", str(cfg_path),
                                "--providers", "deepseek",
                                "--rounds", "1",
                                "--synthetic",
                                "--no-hotwords",
                                "--no-git-status",
                                "--wav", str(wav_p),
                            ]
                        )
                    self.assertEqual(rc_w, 3, out_w.getvalue())
                    self.assertIn(expected_cell, out_w.getvalue())
                    self.assertIn("[POLICY_CIRCUIT_BREAKER]", err_w.getvalue())

            # 2b) --wav multi-provider Stage 1 ASR policy block MUST NOT replay WAV for remaining providers
            wav_multi_asr_calls = [0]

            class _MultiWavBlockAsr:
                provider_name = "dashscope"
                single_hop = False

                def transcribe(self, _wav: bytes, context=None, **kw) -> AsrResult:
                    wav_multi_asr_calls[0] += 1
                    raise AsrError("dashscope chat/completions blocked (content_filter)")

            class _MultiWavOkRef:
                def refine(self, draft: str, **_kw) -> RefinerResult:
                    return RefinerResult(
                        text=draft, provider="deepseek", model="ds-v3", latency_ms=10,
                        input_tokens=1000, cached_input_tokens=0,
                    )

                def close(self) -> None:
                    pass

            env_multi = _make_isolated_env(
                home,
                DEEPSEEK_API_KEY="sk-multi-ds",
                OPENAI_API_KEY="sk-multi-oai",
                DASHSCOPE_API_KEY="sk-multi-dash",
            )
            out_wm, err_wm = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env_multi, clear=True),
                mock.patch.object(bench_mod, "create_refiner", return_value=_MultiWavOkRef()),
                mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_MultiWavBlockAsr()),
                mock.patch("sys.stdout", out_wm),
                mock.patch("sys.stderr", err_wm),
            ):
                rc_wm = bench_mod.main(
                    [
                        "--config", str(cfg_path),
                        "--providers", "deepseek,openai",
                        "--rounds", "1",
                        "--synthetic",
                        "--no-hotwords",
                        "--no-git-status",
                        "--wav", str(wav_p),
                    ]
                )
            self.assertEqual(rc_wm, 3, out_wm.getvalue())
            self.assertEqual(wav_multi_asr_calls[0], 1)
            self.assertIn("skipped: policy_circuit_breaker(stage1)", out_wm.getvalue())
            self.assertIn("provider=dashscope stage=wav_stage1", err_wm.getvalue())
            self.assertIn("skipped=1", err_wm.getvalue())

            # 2c) Canonical alias deduplication in regular benchmark (codex + chatgpt -> second skipped, 0 calls)
            alias_calls = [0]

            class _AliasBlockRef:
                def refine(self, draft: str, **_kw) -> RefinerResult:
                    alias_calls[0] += 1
                    return RefinerResult(
                        text=draft, provider="chatgpt", model="gpt-5-mini", latency_ms=10,
                        used_fallback="asr_draft", warning="HTTP 400 (content_policy)",
                    )

                def close(self) -> None:
                    pass

            class _ChatgptPipe:
                provider = "chatgpt"
                asr_provider = "dashscope"

                def explain(self, _cfg, _env) -> dict[str, object]:
                    return {"refiner": {"provider": "chatgpt", "ready": True, "reason": ""}}

            out_al, err_al = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env_multi, clear=True),
                mock.patch.object(bench_mod, "create_refiner", return_value=_AliasBlockRef()),
                mock.patch.object(bench_mod, "resolve_pipeline_snapshot", return_value=_ChatgptPipe()),
                mock.patch("sys.stdout", out_al),
                mock.patch("sys.stderr", err_al),
            ):
                rc_al = bench_mod.main(
                    [
                        "--config", str(cfg_path),
                        "--providers", "codex,chatgpt",
                        "--rounds", "2",
                        "--synthetic",
                        "--no-hotwords",
                        "--no-git-status",
                    ]
                )
            self.assertEqual(rc_al, 3, out_al.getvalue())
            self.assertEqual(alias_calls[0], 1)
            self.assertIn("SKIPPED(policy_circuit_breaker)", out_al.getvalue())

            # 3) Negative controls (503, 429, timeout, protocol-echo, forbidden chatgpt.com) MUST NOT abort
            for neg_warn in (
                "HTTP 503 service unavailable",
                "HTTP 429 (rate_limited)",
                "timeout after 30s",
                "refiner echoed protocol block",
                "refusing forbidden chatgpt.com URL",
            ):
                with self.subTest(neg_warn=neg_warn):
                    neg_calls = [0]

                    class _NegRef:
                        def refine(self, draft: str, **_kw) -> RefinerResult:
                            neg_calls[0] += 1
                            if neg_calls[0] == 2:
                                return RefinerResult(
                                    text=draft,
                                    provider="deepseek",
                                    model="ds-v3",
                                    latency_ms=10,
                                    used_fallback="asr_draft",
                                    warning=neg_warn,
                                )
                            return RefinerResult(
                                text=draft, provider="deepseek", model="ds-v3", latency_ms=10,
                                input_tokens=1000, cached_input_tokens=900,
                            )

                        def close(self) -> None:
                            pass

                    out_n, err_n = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.dict(os.environ, env, clear=True),
                        mock.patch.object(bench_mod, "create_refiner", return_value=_NegRef()),
                        mock.patch("sys.stdout", out_n),
                        mock.patch("sys.stderr", err_n),
                    ):
                        rc_n = bench_mod.main(
                            [
                                "--config", str(cfg_path),
                                "--providers", "deepseek",
                                "--rounds", "6",
                                "--synthetic",
                                "--no-hotwords",
                                "--no-git-status",
                            ]
                        )
                    self.assertEqual(rc_n, 0, out_n.getvalue())
                    self.assertEqual(neg_calls[0], 6)
                    self.assertNotIn("[POLICY_CIRCUIT_BREAKER]", err_n.getvalue())
                    self.assertNotIn("ABORTED(policy_block", out_n.getvalue())

    def test_bench_refiner_inline_hotwords_policy_circuit_breaker_warmup_case_and_isolation(self) -> None:
        from agent_voice_input.inline_hotwords import InlineHotwordParseResult

        bench_mod = self._load_script("bench_refiner.py", "bench_refiner_ih_pcb_test")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir(mode=0o700)
            cfg_path = root / "config.toml"
            cfg_path.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            env = _make_isolated_env(home, DEEPSEEK_API_KEY="sk-ih-ds-key")

            class _ReadyPipe:
                def __init__(self, provider: str) -> None:
                    self.provider = provider

                def explain(self, _cfg, _env) -> dict[str, object]:
                    return {"refiner": {"provider": self.provider, "ready": True, "reason": ""}}

            # Case A: Warmup hits policy block -> 0 formal cases executed, exit 1
            warm_calls = [0]

            class _WarmupBlockRef:
                def refine(self, draft: str, **_kw) -> RefinerResult:
                    warm_calls[0] += 1
                    return RefinerResult(
                        text=draft,
                        provider="deepseek",
                        model="ds-v3",
                        latency_ms=8,
                        used_fallback="asr_draft",
                        warning="HTTP 400 (content_policy)",
                    )

                def close(self) -> None:
                    pass

            out_a, err_a = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(bench_mod, "create_refiner", return_value=_WarmupBlockRef()),
                mock.patch("sys.stdout", out_a),
                mock.patch("sys.stderr", err_a),
            ):
                rc_a = bench_mod.main(
                    ["--config", str(cfg_path), "--providers", "deepseek", "--inline-hotwords"]
                )
            self.assertEqual(rc_a, 1, out_a.getvalue())
            self.assertEqual(warm_calls[0], 1)
            self.assertIn("ABORTED(policy_block @ warmup, skipped=16)", out_a.getvalue())
            self.assertIn("[POLICY_CIRCUIT_BREAKER]", err_a.getvalue())

            # Case B: IH02 hits policy block -> only 3 calls (warmup + IH01 + IH02), exit 1
            case2_calls = [0]

            class _Case2BlockRef:
                def refine(self, draft: str, **_kw) -> RefinerResult:
                    case2_calls[0] += 1
                    if case2_calls[0] == 3:
                        return RefinerResult(
                            text=draft,
                            provider="deepseek",
                            model="ds-v3",
                            latency_ms=9,
                            used_fallback="asr_draft",
                            warning="codex-cli blocked by policy (HTTP 400)",
                        )
                    return RefinerResult(
                        text=draft,
                        provider="deepseek",
                        model="ds-v3",
                        latency_ms=9,
                        input_tokens=36000,
                        cached_input_tokens=32000,
                        inline_hotwords=InlineHotwordParseResult(kind="normal", clean_body=draft),
                    )

                def close(self) -> None:
                    pass

            out_b, err_b = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(bench_mod, "create_refiner", return_value=_Case2BlockRef()),
                mock.patch("sys.stdout", out_b),
                mock.patch("sys.stderr", err_b),
            ):
                rc_b = bench_mod.main(
                    ["--config", str(cfg_path), "--providers", "deepseek", "--inline-hotwords"]
                )
            self.assertEqual(rc_b, 1, out_b.getvalue())
            self.assertEqual(case2_calls[0], 3)
            self.assertIn("ABORTED(policy_block @ IH02, skipped=14)", out_b.getvalue())
            self.assertIn("[POLICY_CIRCUIT_BREAKER]", err_b.getvalue())

            # Case C: Multi-provider isolation (agy trips at IH01; deepseek still runs all 17 calls)
            prov_calls: dict[str, int] = {"agy": 0, "deepseek": 0}

            def _make_iso_ref(p_cfg, _creds, **kw):
                pname = kw.get("resolved_provider") or p_cfg.refiner.provider

                class _ProvRef:
                    def refine(self, draft: str, **_rkw) -> RefinerResult:
                        prov_calls[pname] += 1
                        if pname == "agy" and prov_calls[pname] == 2:
                            return RefinerResult(
                                text=draft,
                                provider="agy",
                                model="agy-m",
                                latency_ms=5,
                                used_fallback="asr_draft",
                                warning="agy refused the refinement turn",
                            )
                        return RefinerResult(
                            text=draft,
                            provider=pname,
                            model=f"{pname}-m",
                            latency_ms=5,
                            input_tokens=36000,
                            cached_input_tokens=32000,
                            inline_hotwords=InlineHotwordParseResult(kind="normal", clean_body=draft),
                        )

                    def close(self) -> None:
                        pass

                return _ProvRef()

            out_c, err_c = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(bench_mod, "create_refiner", side_effect=_make_iso_ref),
                mock.patch.object(
                    bench_mod,
                    "resolve_pipeline_snapshot",
                    side_effect=lambda p_cfg, _c, _e: _ReadyPipe(p_cfg.refiner.provider),
                ),
                mock.patch("sys.stdout", out_c),
                mock.patch("sys.stderr", err_c),
            ):
                rc_c = bench_mod.main(
                    ["--config", str(cfg_path), "--providers", "agy,deepseek", "--inline-hotwords"]
                )
            self.assertEqual(rc_c, 1, out_c.getvalue())
            self.assertEqual(prov_calls["agy"], 2)
            self.assertEqual(prov_calls["deepseek"], 17)
            self.assertIn("ABORTED(policy_block @ IH01, skipped=15)", out_c.getvalue())

            # Case D: Alias deduplication in --inline-hotwords (codex + chatgpt -> second skipped, 0 calls)
            alias_ih_calls = [0]

            class _AliasIhRef:
                def refine(self, draft: str, **_rkw) -> RefinerResult:
                    alias_ih_calls[0] += 1
                    return RefinerResult(
                        text=draft,
                        provider="chatgpt",
                        model="gpt-5-mini",
                        latency_ms=5,
                        used_fallback="asr_draft",
                        warning="HTTP 400 (content_policy)",
                    )

                def close(self) -> None:
                    pass

            out_d, err_d = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(bench_mod, "create_refiner", return_value=_AliasIhRef()),
                mock.patch.object(
                    bench_mod,
                    "resolve_pipeline_snapshot",
                    side_effect=lambda _p_cfg, _c, _e: _ReadyPipe("chatgpt"),
                ),
                mock.patch("sys.stdout", out_d),
                mock.patch("sys.stderr", err_d),
            ):
                rc_d = bench_mod.main(
                    ["--config", str(cfg_path), "--providers", "codex,chatgpt", "--inline-hotwords"]
                )
            self.assertEqual(rc_d, 1, out_d.getvalue())
            self.assertEqual(alias_ih_calls[0], 1)
            self.assertIn("SKIPPED(policy_circuit_breaker)", out_d.getvalue())

    def test_eval_recordings_policy_circuit_breaker_stage2_stage1_and_fast_lock(self) -> None:
        from agent_voice_input.asr_base import AsrError

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, rec_dir, eval_dir, host_rt = root / "home", root / "rec", root / "eval", root / "rt"
            rec_dir.mkdir(parents=True)
            host_rt.mkdir(parents=True)
            cfg_file = home / ".agent-voice-input" / "config.toml"
            cfg_file.parent.mkdir(parents=True)
            # Deliberately enable fast = true in a valid config.toml (openai/responses) to verify
            # eval_recordings hard-locks refiner.fast = False even with --refiner-provider deepseek
            cfg_file.write_text(
                '[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "openai"\napi = "responses"\nfast = true\n',
                encoding="utf-8",
            )
            t0 = 1794967200.0
            recs: list[Path] = []
            for idx in range(1, 6):
                rp = rec_dir / f"rec-20261118-1000{idx:02d}-{idx:06d}.wav"
                rp.write_bytes(_make_voiced_wav(2.5, freq_hz=200.0 + idx * 30.0))
                os.utime(rp, (t0 + idx * 10.0, t0 + idx * 10.0))
                recs.append(rp)

            eval_canary = "AVI_EVAL_CANARY_BBBB"
            env = _make_isolated_env(
                home,
                DASHSCOPE_API_KEY="sk-dash-test",
                DEEPSEEK_API_KEY=eval_canary,
                OPENAI_API_KEY="sk-oai-test",
            )
            common = [
                "--config", str(cfg_file),
                "--home-dir", str(home),
                "--recordings-dir", str(rec_dir),
                "--eval-dir", str(eval_dir),
                "--host-runtime-dir", str(host_rt),
                "--refiner-provider", "deepseek",
                "--no-git-status",
                "--no-asr-cache",
            ]

            # 1) Stage 2 trips on recording #2 -> #3-#5 zero calls, fast locked False, 0600 JSON, exit 3, ASR closed
            s2_asr_calls = [0]
            s2_asr_closes = [0]
            s2_ref_calls = [0]
            seen_cfg_fast: list[bool] = []
            seen_allow_fast: list[bool | None] = []
            seen_asr_allow_fast: list[bool] = []

            class _S2Asr:
                provider_name = "dashscope"
                single_hop = False

                def transcribe(self, _wav: bytes, context=None, **kw) -> AsrResult:
                    s2_asr_calls[0] += 1
                    seen_asr_allow_fast.append(bool(getattr(context, "allow_fast", True)))
                    return AsrResult(
                        text=f"机密草稿第{s2_asr_calls[0]}条",
                        provider="dashscope",
                        model="qwen3-asr-flash",
                        latency_ms=40,
                    )

                def close(self) -> None:
                    s2_asr_closes[0] += 1

            def _make_s2_ref(cfg_arg, *_a, **_kw):
                seen_cfg_fast.append(bool(cfg_arg.refiner.fast))

                class _S2Ref:
                    provider_name = "deepseek"

                    def refine(self, asr_res, **rkw) -> RefinerResult:
                        s2_ref_calls[0] += 1
                        seen_allow_fast.append(rkw.get("allow_fast"))
                        if s2_ref_calls[0] == 2:
                            return RefinerResult(
                                text=asr_res.text,
                                provider="deepseek",
                                model="ds-v3",
                                latency_ms=25,
                                used_fallback="asr_draft",
                                warning=f"HTTP 400 (content_policy) leak={eval_canary}",
                            )
                        return RefinerResult(
                            text=f"精修完成{s2_ref_calls[0]}。",
                            provider="deepseek",
                            model="ds-v3",
                            latency_ms=20,
                            input_tokens=500,
                            cached_input_tokens=0,
                        )

                    def close(self) -> None:
                        pass

                return _S2Ref()

            out_s2, err_s2 = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(EVAL, "create_asr_provider", return_value=_S2Asr()),
                mock.patch.object(EVAL, "create_refiner", side_effect=_make_s2_ref),
                mock.patch("sys.stdout", out_s2),
                mock.patch("sys.stderr", err_s2),
            ):
                rc_s2 = EVAL.main([*common, "--tag", "pcb_s2"])

            self.assertEqual(rc_s2, 3, out_s2.getvalue())
            self.assertEqual(s2_asr_calls[0], 2)
            self.assertEqual(s2_asr_closes[0], 1)
            self.assertEqual(s2_ref_calls[0], 2)
            self.assertEqual(seen_cfg_fast, [False])
            self.assertEqual(seen_allow_fast, [False, False])
            self.assertEqual(seen_asr_allow_fast, [False, False])
            self.assertIn("POLICY CIRCUIT BREAKER TRIPPED", out_s2.getvalue())
            self.assertIn("[POLICY_CIRCUIT_BREAKER]", err_s2.getvalue())
            self.assertNotIn(eval_canary, err_s2.getvalue())
            self.assertNotIn("机密草稿第2条", err_s2.getvalue())

            out_json = eval_dir / "pcb_s2.json"
            assert_private_file_mode(self, out_json, 0o600, allow_inherited_from_private_parent=True)
            doc_s2 = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(len(doc_s2["samples"]), 2)
            self.assertTrue(doc_s2["samples"][0]["ok"])
            self.assertEqual(doc_s2["samples"][0]["refiner_warning"], "")
            self.assertFalse(doc_s2["samples"][1]["ok"])
            self.assertTrue(doc_s2["samples"][1]["policy_blocked"])
            self.assertEqual(doc_s2["samples"][1]["skipped_reason"], "policy_blocked")
            self.assertEqual(doc_s2["samples"][1]["policy_block_reason"], "content_policy")
            self.assertNotIn(eval_canary, doc_s2["samples"][1]["refiner_warning"])
            self.assertIn("[REDACTED]", doc_s2["samples"][1]["refiner_warning"])
            expected_cb = {
                "tripped": True,
                "stage": "stage2",
                "provider": "deepseek",
                "trigger_index": 2,
                "trigger_recording": recs[1].name,
                "completed": 1,
                "total_prepared": 5,
                "skipped_remaining": 3,
                "reason": "content_policy",
            }
            self.assertEqual(doc_s2["meta"]["policy_circuit_breaker"], expected_cb)
            self.assertEqual(doc_s2["aggregate"]["policy_circuit_breaker"], expected_cb)

            # 2) Stage 1 trips on recording #2 (two-stage AND single-hop, agent & general modes) -> #3-#5 zero calls
            for single_hop_flag, asr_err_txt, exp_reason in (
                (False, "dashscope chat/completions blocked (content_filter)", "output_blocked:content_filter"),
                (True, "codex-cli refused the turn", "codex_refusal"),
            ):
                with self.subTest(single_hop=single_hop_flag):
                    s1_calls = [0]
                    s1_closes = [0]
                    s1_seen_allow_fast: list[bool] = []

                    class _S1TripAsr:
                        provider_name = "dashscope"
                        single_hop = single_hop_flag

                        def transcribe(self, _wav: bytes, context=None, **kw) -> AsrResult:
                            s1_calls[0] += 1
                            s1_seen_allow_fast.append(bool(getattr(context, "allow_fast", True)))
                            if s1_calls[0] == 2:
                                raise AsrError(asr_err_txt)
                            return AsrResult(
                                text="第一条转写",
                                provider="dashscope",
                                model="qwen3-asr-flash",
                                latency_ms=30,
                                is_single_hop_refined=single_hop_flag,
                            )

                        def close(self) -> None:
                            s1_closes[0] += 1

                    class _PassRef:
                        provider_name = "deepseek"

                        def refine(self, asr_res, **_rkw) -> RefinerResult:
                            return RefinerResult(
                                text=asr_res.text,
                                provider="deepseek",
                                model="ds-v3",
                                latency_ms=15,
                            )

                        def close(self) -> None:
                            pass

                    tag_name = f"pcb_s1_{'sh' if single_hop_flag else '2s'}"
                    out_s1, err_s1 = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.dict(os.environ, env, clear=True),
                        mock.patch.object(EVAL, "create_asr_provider", return_value=_S1TripAsr()),
                        mock.patch.object(EVAL, "create_refiner", return_value=_PassRef()),
                        mock.patch("sys.stdout", out_s1),
                        mock.patch("sys.stderr", err_s1),
                    ):
                        rc_s1 = EVAL.main([*common, "--tag", tag_name])
                    self.assertEqual(rc_s1, 3, out_s1.getvalue())
                    self.assertEqual(s1_calls[0], 2)
                    self.assertEqual(s1_closes[0], 1)
                    self.assertEqual(s1_seen_allow_fast, [False, False])
                    self.assertIn("[POLICY_CIRCUIT_BREAKER]", err_s1.getvalue())
                    s1_json = eval_dir / f"{tag_name}.json"
                    assert_private_file_mode(self, s1_json, 0o600, allow_inherited_from_private_parent=True)
                    doc_s1 = json.loads(s1_json.read_text(encoding="utf-8"))
                    self.assertEqual(len(doc_s1["samples"]), 2)
                    self.assertEqual(doc_s1["meta"]["policy_circuit_breaker"]["stage"], "stage1")
                    self.assertEqual(doc_s1["meta"]["policy_circuit_breaker"]["reason"], exp_reason)
                    self.assertEqual(doc_s1["meta"]["policy_circuit_breaker"]["completed"], 1)
                    self.assertEqual(doc_s1["meta"]["policy_circuit_breaker"]["skipped_remaining"], 3)

            # 3) Non-policy Stage 1 AsrError still propagates (never swallowed)
            class _TransientS1Asr:
                provider_name = "dashscope"
                single_hop = False

                def transcribe(self, _wav: bytes, context=None, **kw) -> AsrResult:
                    raise AsrError("HTTP 503 service unavailable")

            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(EVAL, "create_asr_provider", return_value=_TransientS1Asr()),
                mock.patch.object(EVAL, "create_refiner", return_value=_PassRef()),
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", io.StringIO()),
                self.assertRaises(AsrError),
            ):
                EVAL.main([*common, "--tag", "pcb_s1_transient"])

            # 5) --manifest-from / --asr-from MUST skip policy_blocked=True samples (never replay their asr_draft)
            ab_ref_drafts: list[str] = []

            class _AbCandRef:
                provider_name = "deepseek"

                def refine(self, asr_res, **_rkw) -> RefinerResult:
                    ab_ref_drafts.append(asr_res.text)
                    return RefinerResult(
                        text=f"候选精修:{asr_res.text}", provider="deepseek", model="ds-v3", latency_ms=10
                    )

                def close(self) -> None:
                    pass

            out_ab, err_ab = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(EVAL, "create_refiner", return_value=_AbCandRef()),
                mock.patch("sys.stdout", out_ab),
                mock.patch("sys.stderr", err_ab),
            ):
                rc_ab = EVAL.main(
                    [
                        *common,
                        "--manifest-from", "pcb_s2",
                        "--asr-from", "pcb_s2",
                        "--tag", "pcb_ab_cand",
                    ]
                )
            self.assertEqual(rc_ab, 0, out_ab.getvalue())
            self.assertEqual(len(ab_ref_drafts), 1)
            self.assertEqual(ab_ref_drafts[0], "机密草稿第1条")
            self.assertIn("skipped 1 policy_blocked sample(s)", err_ab.getvalue())
            doc_ab = json.loads((eval_dir / "pcb_ab_cand.json").read_text(encoding="utf-8"))
            self.assertEqual(len(doc_ab["samples"]), 1)
            self.assertEqual(doc_ab["meta"]["manifest_skipped_policy_blocked"], 1)
            self.assertEqual(doc_ab["meta"]["asr_from_skipped_policy_blocked"], 1)

            # All-blocked manifest -> clean SystemExit
            only_blocked_path = eval_dir / "pcb_only_blocked.json"
            only_blocked_path.write_text(
                json.dumps({"samples": [doc_s2["samples"][1]]}, ensure_ascii=False),
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.stderr", io.StringIO()),
                self.assertRaises(SystemExit) as cm_ob,
            ):
                EVAL.main([*common, "--manifest-from", "pcb_only_blocked", "--tag", "pcb_ob_run"])
            self.assertIn("non-policy-blocked", str(cm_ob.exception))

            # 5b) Standalone --manifest-from with duplicate SHA1 (both normal AND policy_blocked) MUST subtract mf_policy_sha1
            dup_sha_normal = dict(doc_s2["samples"][1])
            dup_sha_normal["policy_blocked"] = False
            dup_sha_normal["skipped_reason"] = ""
            mixed_mf_path = eval_dir / "pcb_mixed_dup_sha.json"
            mixed_mf_path.write_text(
                json.dumps(
                    {"samples": [doc_s2["samples"][0], dup_sha_normal, doc_s2["samples"][1]]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            mf_only_asr_calls: list[int] = [0]

            class _MfOnlyAsr:
                provider_name = "dashscope"
                single_hop = False

                def transcribe(self, _wav: bytes, context=None, **kw) -> AsrResult:
                    mf_only_asr_calls[0] += 1
                    return AsrResult(text=f"mf-draft-{mf_only_asr_calls[0]}", provider="dashscope", model="qwen3", latency_ms=10)

                def close(self) -> None:
                    pass

            out_mf, err_mf = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(EVAL, "create_asr_provider", return_value=_MfOnlyAsr()),
                mock.patch.object(EVAL, "create_refiner", return_value=_AbCandRef()),
                mock.patch("sys.stdout", out_mf),
                mock.patch("sys.stderr", err_mf),
            ):
                rc_mf = EVAL.main([*common, "--manifest-from", "pcb_mixed_dup_sha", "--tag", "pcb_mf_only"])
            self.assertEqual(rc_mf, 0, out_mf.getvalue())
            self.assertEqual(mf_only_asr_calls[0], 1)
            doc_mf = json.loads((eval_dir / "pcb_mf_only.json").read_text(encoding="utf-8"))
            self.assertEqual(len(doc_mf["samples"]), 1)
            self.assertEqual(doc_mf["samples"][0]["recording_sha1"], doc_s2["samples"][0]["recording_sha1"])
            self.assertEqual(doc_mf["meta"]["manifest_total"], 1)
            self.assertEqual(doc_mf["meta"]["manifest_skipped_policy_blocked"], 1)

            # Standalone --manifest-from where the ONLY SHA1 has mixed normal + policy_blocked -> clean SystemExit
            only_mixed_path = eval_dir / "pcb_only_mixed_dup.json"
            only_mixed_path.write_text(
                json.dumps({"samples": [dup_sha_normal, doc_s2["samples"][1]]}, ensure_ascii=False),
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.stderr", io.StringIO()),
                self.assertRaises(SystemExit) as cm_om,
            ):
                EVAL.main([*common, "--manifest-from", "pcb_only_mixed_dup", "--tag", "pcb_om_run"])
            self.assertIn("non-policy-blocked", str(cm_om.exception))

            # 6) Non-policy Stage 2 fallback (HTTP 503) completes all 5 samples and exits 0
            neg_s2_calls = [0]

            class _NegS2Asr:
                provider_name = "dashscope"
                single_hop = False

                def transcribe(self, _wav: bytes, context=None, **kw) -> AsrResult:
                    return AsrResult(text="正常语音", provider="dashscope", model="qwen3-asr-flash", latency_ms=20)

            class _NegS2Ref:
                provider_name = "deepseek"

                def refine(self, asr_res, **_rkw) -> RefinerResult:
                    neg_s2_calls[0] += 1
                    return RefinerResult(
                        text=asr_res.text,
                        provider="deepseek",
                        model="ds-v3",
                        latency_ms=10,
                        used_fallback="asr_draft" if neg_s2_calls[0] == 2 else "",
                        warning="HTTP 503 service unavailable" if neg_s2_calls[0] == 2 else "",
                    )

                def close(self) -> None:
                    pass

            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(EVAL, "create_asr_provider", return_value=_NegS2Asr()),
                mock.patch.object(EVAL, "create_refiner", return_value=_NegS2Ref()),
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                rc_ok = EVAL.main([*common, "--tag", "pcb_s2_neg"])
            self.assertEqual(rc_ok, 0)
            self.assertEqual(neg_s2_calls[0], 5)
            doc_ok = json.loads((eval_dir / "pcb_s2_neg.json").read_text(encoding="utf-8"))
            self.assertFalse(doc_ok["meta"]["policy_circuit_breaker"]["tripped"])

    def test_e2e_system_policy_circuit_breaker_helpers_and_aborts(self) -> None:
        from agent_voice_input._remote_probe import PriorDiscovery

        e2e_mod = self._load_script("e2e_system.py", "e2e_system_pcb_test")

        # 1) Pure helper positive & negative checks
        self.assertEqual(
            e2e_mod._detect_record_policy_block({"refiner_warning": "HTTP 400 (content_policy)"}),
            "content_policy",
        )
        self.assertEqual(
            e2e_mod._detect_record_policy_block({"error": "codex-cli refused the turn"}),
            "codex_refusal",
        )
        self.assertEqual(
            e2e_mod._detect_record_policy_block({"refiner_warning": "HTTP 503 service unavailable"}),
            "",
        )
        self.assertEqual(
            e2e_mod._detect_c1_ping_policy_block(
                "[ping] asr (dashscope): OK\n[ping] refiner (openai): FAIL (HTTP 400 (content_policy))\n",
                "",
            ),
            "content_policy",
        )
        self.assertEqual(
            e2e_mod._detect_c1_ping_policy_block(
                "[ping] refiner (openai): OK (content_policy_violation ignored on passing line)\n",
                "",
            ),
            "",
        )
        self.assertEqual(
            e2e_mod._detect_c1_ping_policy_block(
                "",
                "codex-cli blocked by policy (HTTP 400)\n",
            ),
            "codex_policy_block",
        )
        self.assertEqual(
            e2e_mod._detect_c1_ping_policy_block(
                "[ping] refiner: FAIL (codex-cli refused non-openai model_provider)\n",
                "",
            ),
            "",
        )

        # 2) Mocked offline e2e_system.main() abort verification across C1, C2, C5, C6, C8b (cross-platform 0-skip)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir(mode=0o700)
            cfg_path = root / "config.toml"
            cfg_path.write_text(
                '[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "deepseek"\n',
                encoding="utf-8",
            )
            wav_p = root / "utt.wav"
            wav_p.write_bytes(_make_voiced_wav(1.5))
            saved1 = root / "saved1.wav"
            saved2 = root / "saved2.wav"
            saved1.write_bytes(_make_voiced_wav(1.5, freq_hz=220.0))
            saved2.write_bytes(_make_voiced_wav(1.5, freq_hz=330.0))

            env = _make_isolated_env(
                home,
                DASHSCOPE_API_KEY="sk-e2e-dash-key",
                DEEPSEEK_API_KEY="sk-e2e-ds-key",
                OPENAI_API_KEY="sk-e2e-oai-key",
            )
            utt_items = [
                {"id": f"U{i}", "name": f"utt{i}", "wav_path": str(wav_p), "duration_sec": 1.5, "probe_phrases": ()}
                for i in (1, 2, 3)
            ]
            ng_item = {"id": "NG1", "name": "non_git", "wav_path": str(wav_p), "duration_sec": 1.5, "probe_phrases": ()}

            def _run_e2e_scenario(
                *,
                c1_ping_out: str = "[ping] asr (dashscope): OK\n[ping] refiner (deepseek): OK\n",
                c1_ping_rc: int = 0,
                saved_limit: int = 0,
                host_saved: list[Path] | None = None,
                trip_seq: int = 0,
                trip_field: str = "refiner_warning",
                trip_msg: str = "",
                json_mode: bool = True,
                cfg_override_text: str | None = None,
            ):
                if cfg_override_text is not None:
                    cfg_path.write_text(cfg_override_text, encoding="utf-8")
                else:
                    cfg_path.write_text(
                        '[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "deepseek"\n',
                        encoding="utf-8",
                    )
                daemon_inits = [0]
                rec_starts = [0]
                completed_records: list[dict[str, object]] = []
                delivered_texts: list[str] = []
                active_platform: list[object] = []
                diag_obs: dict[str, object] = {
                    "asr_close_count": 0,
                    "ref_close_count": 0,
                    "asr_cfg_fast": [],
                    "ref_cfg_fast": [],
                    "daemon_cfg_fast": [],
                }

                class _FakeDaemon:
                    def __init__(self, dcfg, **dkw) -> None:
                        daemon_inits[0] += 1
                        diag_obs["daemon_cfg_fast"].append(bool(dcfg.refiner.fast))  # type: ignore[union-attr]
                        self.cfg = dcfg
                        self.runtime_dir = Path(dkw["runtime_dir"])
                        self.tracker = dkw["tracker"]
                        self.asr_provider = dkw["asr_provider"]
                        self.refiner = dkw["refiner"]
                        active_platform.clear()
                        active_platform.append(dkw["platform"])

                    def serve_forever(self) -> None:
                        (self.runtime_dir / "control.sock").write_bytes(b"")

                    def wait_pending_archives(self, timeout_sec: float = 2.0) -> None:
                        del timeout_sec

                    def close(self) -> None:
                        self.asr_provider.close()
                        self.refiner.close()

                class _FakeAsr:
                    provider_name = "dashscope"
                    single_hop = False
                    cfg = None

                    def transcribe(self, _w: bytes, **_kw) -> AsrResult:
                        return AsrResult(text="stub", provider="dashscope", model="qwen3-asr-flash", latency_ms=10)

                    def close(self) -> None:
                        diag_obs["asr_close_count"] = int(diag_obs["asr_close_count"]) + 1  # type: ignore[arg-type]

                class _FakeRef:
                    provider_name = "deepseek"
                    cfg = None

                    def close(self) -> None:
                        diag_obs["ref_close_count"] = int(diag_obs["ref_close_count"]) + 1  # type: ignore[arg-type]

                def _make_asr(c_arg, *_a, **_kw):
                    diag_obs["asr_cfg_fast"].append(bool(c_arg.refiner.fast))  # type: ignore[union-attr]
                    return _FakeAsr()

                def _make_ref(c_arg, *_a, **_kw):
                    diag_obs["ref_cfg_fast"].append(bool(c_arg.refiner.fast))  # type: ignore[union-attr]
                    return _FakeRef()

                def _fake_c1(argv, **_kw):
                    if "--ping" in argv:
                        return c1_ping_rc, c1_ping_out, "", False
                    return 0, "doctor ok\n", "", False

                def _fake_ipc(_rt, payload, **_kw):
                    cmd = payload.get("cmd")
                    if cmd == "status":
                        return {
                            "ok": True,
                            "state": "idle",
                            "pending_count": 0,
                            "recent_results": list(completed_records),
                        }
                    if cmd == "rec_start":
                        rec_starts[0] += 1
                        return {"ok": True}
                    if cmd == "rec_stop":
                        seq = rec_starts[0]
                        txt = f"delivered line {seq}"
                        delivered_texts.append(txt)
                        if active_platform:
                            active_platform[0].delivered_by_seq[seq] = txt  # type: ignore[attr-defined]
                        rec: dict[str, object] = {
                            "seq_id": seq,
                            "ok": seq != trip_seq,
                            "pasted": seq != trip_seq,
                            "asr_ms": 20,
                            "refine_ms": 15,
                            "deliver_ms": 5,
                            "total_ms": 40,
                            "ctx_chunks": 2,
                            "ctx_chars": 60000,
                            "input_tokens": 1200,
                            "cached_input_tokens": 900 if seq >= 2 else 0,
                            "raw_audio_sec": 1.5,
                            "session_key": "",
                            "ctx_fallback": "prior_session",
                            "refiner_fallback": "asr_draft" if seq == trip_seq else "",
                            "refiner_warning": "",
                            "error": "",
                        }
                        if seq == trip_seq:
                            rec[trip_field] = trip_msg
                        completed_records.append(rec)
                        return {"ok": True}
                    return {"ok": True}

                def _fake_subproc(cmd, **kw):
                    is_text = bool(kw.get("text") or kw.get("universal_newlines"))
                    empty = "" if is_text else b""
                    if isinstance(cmd, list) and cmd and cmd[0] == "/fake/tmux":
                        if "display-message" in cmd:
                            s = f"{root}/tmux.sock\x1f%0\x1f/dev/ttys0\n"
                            return mock.Mock(returncode=0, stdout=s if is_text else s.encode("utf-8"), stderr=empty)
                        if "capture-pane" in cmd:
                            s = "\n".join(delivered_texts) + "\n"
                            return mock.Mock(returncode=0, stdout=s if is_text else s.encode("utf-8"), stderr=empty)
                        return mock.Mock(returncode=0, stdout=empty, stderr=empty)
                    return mock.Mock(returncode=0, stdout=empty, stderr=empty)

                orig_list_saved = e2e_mod.list_saved_recordings

                def _fake_list_saved(d: Path):
                    if host_saved is not None and d == e2e_mod.resolve_archive_audio_dir(env, create=False):
                        return list(host_saved)
                    return orig_list_saved(d)

                argv = [
                    "--config", str(cfg_path),
                    "--saved-limit", str(saved_limit),
                    "--skip-fault-check",
                ]
                if json_mode:
                    argv.append("--json")

                out_buf, err_buf = io.StringIO(), io.StringIO()
                from agent_voice_input import session_registry as _sreg_mod

                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.object(_sreg_mod._os_compat, "is_wsl_or_posix_host", return_value=True),
                    mock.patch.object(e2e_mod._tmux, "resolve_tmux_bin", return_value="/fake/tmux"),
                    mock.patch.object(e2e_mod, "_prepare_utterance_wavs", return_value=(utt_items, ng_item, True)),
                    mock.patch.object(e2e_mod, "_run_c1_doctor_cmd", side_effect=_fake_c1),
                    mock.patch.object(e2e_mod, "VoiceInputDaemon", _FakeDaemon),
                    mock.patch.object(e2e_mod, "send_control_command", side_effect=_fake_ipc),
                    mock.patch.object(e2e_mod, "create_asr_provider", side_effect=_make_asr),
                    mock.patch.object(e2e_mod, "create_refiner", side_effect=_make_ref),
                    mock.patch.object(e2e_mod, "list_saved_recordings", side_effect=_fake_list_saved),
                    mock.patch.object(
                        e2e_mod,
                        "discover_cli_prior_sessions_with_status",
                        return_value=PriorDiscovery(candidates=(), status="complete"),
                    ),
                    mock.patch.object(e2e_mod.subprocess, "run", side_effect=_fake_subproc),
                    mock.patch.object(e2e_mod.time, "sleep", side_effect=lambda _s: None),
                    mock.patch("sys.stdout", out_buf),
                    mock.patch("sys.stderr", err_buf),
                ):
                    rc = e2e_mod.main(argv)
                return rc, out_buf.getvalue(), err_buf.getvalue(), daemon_inits[0], rec_starts[0], diag_obs

            # Scenario 1: C1 doctor --ping trips via REAL probe_api_key_refiner_inference outputs -> skips daemon, exit 3
            from agent_voice_input.config import Config as _Cfg, RefinerConfig as _RefCfg, resolve_credentials as _res_creds
            from agent_voice_input.http_transport import HttpResponse as _HttpResp
            from agent_voice_input.refiner import probe_api_key_refiner_inference as _probe_ref

            c1_probe_cases = (
                (
                    "responses_refusal",
                    "openai",
                    "responses",
                    "https://api.openai.com/v1",
                    "gpt-5-mini",
                    200,
                    {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}]},
                    "model_refusal",
                ),
                (
                    "responses_incomplete_cf",
                    "openai",
                    "responses",
                    "https://api.openai.com/v1",
                    "gpt-5-mini",
                    200,
                    {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}, "output": []},
                    "responses_incomplete:content_filter",
                ),
                (
                    "gemini_403_model_armor",
                    "gemini",
                    "auto",
                    "https://generativelanguage.googleapis.com/v1beta",
                    "gemini-2.5-flash",
                    403,
                    {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "Request blocked by MODEL_ARMOR"}},
                    "content_policy",
                ),
                (
                    "chat_403_meta_moderation",
                    "openrouter",
                    "chat-completions",
                    "https://openrouter.ai/api/v1",
                    "openai/gpt-5-mini",
                    403,
                    {"error": {"type": "permission_error", "message": "denied", "metadata": {"error_type": "moderation_blocked"}}},
                    "content_policy",
                ),
                (
                    "chat_400_dashscope_data_inspection",
                    "dashscope",
                    "chat-completions",
                    "https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "qwen-plus",
                    400,
                    {"code": "DataInspectionFailed", "message": "Input data may contain inappropriate content."},
                    "content_policy",
                ),
            )
            for c1_lbl, p_prov, p_api, p_base, p_mod, p_sc, p_body, exp_c1_reason in c1_probe_cases:
                with self.subTest(c1_real_probe=c1_lbl):
                    p_cfg = _Cfg(refiner=_RefCfg(provider=p_prov, api=p_api, model=p_mod))
                    p_env = {"OPENAI_API_KEY": "sk-p", "GEMINI_API_KEY": "AIza-p", "OPENROUTER_API_KEY": "sk-p", "DASHSCOPE_API_KEY": "sk-p"}
                    p_st, _p_ms, p_det = _probe_ref(
                        provider=p_prov,
                        cfg=p_cfg,
                        creds=_res_creds(p_cfg, p_env),
                        env=p_env,
                        base_url=p_base,
                        api_key="sk-p",
                        target_model=p_mod,
                        transport=lambda _r, _sc=p_sc, _b=p_body: _HttpResp(
                            _sc, {"content-type": "application/json"}, json.dumps(_b).encode("utf-8")
                        ),
                    )
                    self.assertEqual(p_st, "FAIL", p_det)
                    rc1, out1, err1, d1, rs1, _obs1 = _run_e2e_scenario(
                        c1_ping_out=f"[ping] refiner ({p_prov}): {p_det}\n",
                        c1_ping_rc=1,
                    )
                    self.assertEqual(rc1, 3, out1)
                    self.assertEqual(d1, 0)
                    self.assertEqual(rs1, 0)
                    self.assertIn("[POLICY_CIRCUIT_BREAKER]", err1)
                    j1 = json.loads(out1)
                    self.assertEqual(
                        j1["policy_circuit_breaker"],
                        {"tripped": True, "check": "C1_doctor", "sample_id": "doctor_ping", "reason": exp_c1_reason},
                    )
                    self.assertEqual([c["id"] for c in j1["checks"]], ["C1_doctor"])

            # Scenario 2: C2 U1 trips -> U2/U3 never run (rec_starts==1), fast locked False, ASR closed, exit 3
            rc2, out2, err2, d2, rs2, obs2 = _run_e2e_scenario(
                trip_seq=1,
                trip_field="refiner_warning",
                trip_msg="refiner output blocked by refusal",
                json_mode=False,
                cfg_override_text=(
                    '[asr]\nprovider = "dashscope"\n'
                    '[refiner]\nprovider = "openai"\napi = "responses"\nfast = true\n'
                ),
            )
            self.assertEqual(rc2, 3, out2)
            self.assertEqual(d2, 1)
            self.assertEqual(rs2, 1)
            self.assertEqual(obs2["asr_cfg_fast"], [False])
            self.assertEqual(obs2["ref_cfg_fast"], [False])
            self.assertEqual(obs2["daemon_cfg_fast"], [False])
            self.assertEqual(obs2["asr_close_count"], 1)
            self.assertEqual(obs2["ref_close_count"], 1)
            self.assertIn("[POLICY_CIRCUIT_BREAKER]", err2)
            self.assertIn("ABORTED(POLICY_CIRCUIT_BREAKER)", out2)
            self.assertIn("POLICY CIRCUIT BREAKER TRIPPED", out2)
            self.assertNotIn("C5_mp3_archive_and_saved_replay", out2)

            # Scenario 2b: C2 U2 trips -> U3 never started (rec_starts==2), skips C5/C6/C8b, exit 3
            rc2b, out2b, err2b, d2b, rs2b, obs2b = _run_e2e_scenario(
                trip_seq=2,
                trip_field="refiner_warning",
                trip_msg="HTTP 400 (content_policy)",
            )
            self.assertEqual(rc2b, 3, out2b)
            self.assertEqual(d2b, 1)
            self.assertEqual(rs2b, 2)
            self.assertEqual(obs2b["asr_close_count"], 1)
            self.assertIn("[POLICY_CIRCUIT_BREAKER]", err2b)
            j2b = json.loads(out2b)
            self.assertEqual(j2b["policy_circuit_breaker"]["check"], "C2_serial_e2e_tmux")
            self.assertEqual(j2b["policy_circuit_breaker"]["sample_id"], "U2")
            self.assertEqual(len(j2b["utterances"]), 2)
            self.assertNotIn("C5_mp3_archive_and_saved_replay", [c["id"] for c in j2b["checks"]])

            # Scenario 2c: Shared in-process proxy circuit breaker short-circuits queued U3 (0 upstream calls) & forwards close()
            from agent_voice_input.asr_base import AsrError as _AsrErr

            shared_cb = e2e_mod._SharedPolicyAbort()
            inner_asr_calls = [0]
            inner_asr_closes = [0]
            inner_ref_calls = [0]
            inner_ref_closes = [0]

            class _InnerAsr:
                provider_name = "dashscope"
                single_hop = False

                def transcribe(self, _wav: bytes, **_kw) -> AsrResult:
                    inner_asr_calls[0] += 1
                    return AsrResult(text=f"draft-{inner_asr_calls[0]}", provider="dashscope", model="qwen3", latency_ms=5)

                def close(self) -> None:
                    inner_asr_closes[0] += 1

            class _InnerRef:
                provider_name = "deepseek"
                cfg = None

                def refine(self, draft, **_kw) -> RefinerResult:
                    inner_ref_calls[0] += 1
                    if inner_ref_calls[0] == 2:
                        return RefinerResult(
                            text=str(draft), provider="deepseek", model="ds", latency_ms=5,
                            used_fallback="asr_draft", warning="HTTP 400 (content_policy)",
                        )
                    return RefinerResult(text="clean", provider="deepseek", model="ds", latency_ms=5)

                def close(self) -> None:
                    inner_ref_closes[0] += 1

            asr_p = e2e_mod._ObservingAsrProxy(_InnerAsr(), policy_abort=shared_cb)
            ref_p = e2e_mod._ObservingRefinerProxy(_InnerRef(), shared_cb)
            asr_p.transcribe(b"u1")
            ref_p.refine("u1")
            asr_p.transcribe(b"u2")
            ref_p.refine("u2")
            self.assertTrue(shared_cb.snapshot()[0])
            with self.assertRaises(_AsrErr) as cm_sc:
                asr_p.transcribe(b"u3")
            self.assertEqual(cm_sc.exception.retry_kind, "never")
            self.assertEqual(inner_asr_calls[0], 2)
            sc_ref_res = ref_p.refine("u3")
            self.assertEqual(sc_ref_res.used_fallback, "policy_circuit_breaker")
            self.assertEqual(inner_ref_calls[0], 2)
            asr_p.close()
            ref_p.close()
            self.assertEqual(inner_asr_closes[0], 1)
            self.assertEqual(inner_ref_closes[0], 1)

            # Scenario 2d: Concurrent 2-worker backoff cancellation via shared _policy_abort -> is_cancelled
            #   (U3 enters 503 backoff -> U2 trips policy block -> U3 wakes up and cancels with 0 retry sends)
            import threading as _threading
            from agent_voice_input.asr_base import BaseAsrProvider as _BaseAsr
            from agent_voice_input.refiner import OpenAICompatibleRefiner as _CompatRef

            conc_cb = e2e_mod._SharedPolicyAbort()
            u3_in_backoff = _threading.Event()
            u2_tripped_ev = _threading.Event()
            tx_lock = _threading.Lock()
            tx_log: list[tuple[str, bool]] = []

            def _conc_ref_tx(req) -> _HttpResp:
                body_str = (req.body or b"").decode("utf-8", errors="replace")
                tag = "U2" if "utt-u2-policy" in body_str else "U3"
                with tx_lock:
                    tx_log.append((tag, conc_cb.snapshot()[0]))
                if tag == "U3":
                    return _HttpResp(
                        503,
                        {"content-type": "application/json"},
                        json.dumps({"error": {"type": "server_error", "message": "temporary 503"}}).encode("utf-8"),
                    )
                return _HttpResp(
                    400,
                    {"content-type": "application/json"},
                    json.dumps({"error": {"code": "content_policy_violation", "message": "blocked"}}).encode("utf-8"),
                )

            def _conc_sleep(_sec: float) -> None:
                u3_in_backoff.set()
                u2_tripped_ev.wait(timeout=5.0)

            conc_cfg = _Cfg(refiner=_RefCfg(provider="openai", api="chat-completions", model="gpt-5-mini", max_retries=2))
            conc_env = {"OPENAI_API_KEY": "sk-conc-test"}
            real_ref = _CompatRef(
                conc_cfg,
                _res_creds(conc_cfg, conc_env),
                provider_name="openai",
                env=conc_env,
                transport=_conc_ref_tx,
                sleep_fn=_conc_sleep,
            )
            conc_ref_proxy = e2e_mod._ObservingRefinerProxy(real_ref, conc_cb)
            u3_res_box: list[RefinerResult] = []
            u2_res_box: list[RefinerResult] = []

            def _run_u3() -> None:
                u3_res_box.append(conc_ref_proxy.refine("utt-u3-503"))

            def _run_u2() -> None:
                self.assertTrue(u3_in_backoff.wait(timeout=5.0))
                u2_res_box.append(conc_ref_proxy.refine("utt-u2-policy"))
                u2_tripped_ev.set()

            t_u3 = _threading.Thread(target=_run_u3)
            t_u2 = _threading.Thread(target=_run_u2)
            t_u3.start()
            t_u2.start()
            t_u3.join(timeout=5.0)
            t_u2.join(timeout=5.0)
            self.assertFalse(t_u3.is_alive())
            self.assertFalse(t_u2.is_alive())
            self.assertTrue(conc_cb.snapshot()[0])
            self.assertEqual(len(tx_log), 2, tx_log)
            self.assertTrue(all(not tripped_at_send for _t, tripped_at_send in tx_log), tx_log)
            self.assertEqual(u3_res_box[0].used_fallback, "superseded")
            self.assertIn("HTTP 400 (content_policy)", u2_res_box[0].warning)

            # Same shared-abort is_cancelled propagation for _ObservingAsrProxy during ASR backoff
            asr_cb = e2e_mod._SharedPolicyAbort()
            asr_in_backoff = _threading.Event()
            asr_tripped_ev = _threading.Event()
            asr_attempts: list[bool] = []

            class _RetryAsr(_BaseAsr):
                provider_name = "dashscope"

                def __init__(self) -> None:
                    super().__init__(
                        _Cfg(),
                        _res_creds(_Cfg(), {}),
                        sleep_fn=self._backoff_sleep,
                    )

                def _backoff_sleep(self, _s: float) -> None:
                    asr_in_backoff.set()
                    asr_tripped_ev.wait(timeout=5.0)

                def transcribe(self, wav_bytes: bytes, context=None, *, is_cancelled=None, cancel_token=None) -> AsrResult:
                    del wav_bytes, context

                    def _attempt(_rem: float) -> str:
                        asr_attempts.append(asr_cb.snapshot()[0])
                        raise _AsrErr("HTTP 503 transient", retry_kind="transient", request_sent=True)

                    _txt, _ret, cancelled = self._execute_with_retry(
                        deadline=self.clock_fn() + 30.0,
                        pacer_key="",
                        is_cancelled=is_cancelled,
                        attempt_fn=_attempt,
                        cancel_token=cancel_token,
                    )
                    return AsrResult(text="" if cancelled else _txt, provider="dashscope", model="qwen3", latency_ms=1)

            asr_retry_proxy = e2e_mod._ObservingAsrProxy(_RetryAsr(), policy_abort=asr_cb)
            asr_out: list[AsrResult] = []

            def _run_asr_u3() -> None:
                asr_out.append(asr_retry_proxy.transcribe(b"u3"))

            t_asr = _threading.Thread(target=_run_asr_u3)
            t_asr.start()
            self.assertTrue(asr_in_backoff.wait(timeout=5.0))
            asr_cb.trip("stage2", "content_policy")
            asr_tripped_ev.set()
            t_asr.join(timeout=5.0)
            self.assertFalse(t_asr.is_alive())
            self.assertEqual(asr_attempts, [False])
            self.assertEqual(asr_out[0].text, "")

            # Scenario 3: C5 replay_targets (2 host recordings), S1 (seq 4) trips -> S2 skipped, exit 3
            rc3, out3, err3, _d3, rs3, _obs3 = _run_e2e_scenario(
                saved_limit=2,
                host_saved=[saved1, saved2],
                trip_seq=4,
                trip_field="refiner_warning",
                trip_msg="Gemini generateContent blocked (SAFETY)",
            )
            self.assertEqual(rc3, 3, out3)
            self.assertEqual(rs3, 4)  # 3 C2 utterances + S1 only (S2 skipped!)
            self.assertIn("[POLICY_CIRCUIT_BREAKER]", err3)
            j3 = json.loads(out3)
            self.assertEqual(len(j3["saved_replays"]), 1)
            self.assertEqual(j3["policy_circuit_breaker"]["check"], "C5_mp3_archive_and_saved_replay")
            self.assertEqual(j3["policy_circuit_breaker"]["sample_id"], "S1")
            self.assertNotIn("C6_non_git_and_ssh_isolation", [c["id"] for c in j3["checks"]])

            # Scenario 4: C6 NG1 (seq 4 when saved_limit=0) trips -> NG2/SSH1/SSH2 skipped, exit 3
            rc4, out4, err4, _d4, rs4, _obs4 = _run_e2e_scenario(
                saved_limit=0,
                trip_seq=4,
                trip_field="refiner_warning",
                trip_msg="agy refused the refinement turn",
            )
            self.assertEqual(rc4, 3, out4)
            self.assertEqual(rs4, 4)  # 3 C2 utterances + NG1 only (NG2/SSH1/SSH2 skipped!)
            self.assertIn("[POLICY_CIRCUIT_BREAKER]", err4)
            j4 = json.loads(out4)
            self.assertEqual(j4["policy_circuit_breaker"]["check"], "C6_non_git_and_ssh_isolation")
            self.assertEqual(j4["policy_circuit_breaker"]["sample_id"], "NG1")
            self.assertNotIn("C8_cold_start_real_discovery", [c["id"] for c in j4["checks"]])

            # Scenario 5: C8b (seq 8 when saved_limit=0: 3 C2 + 4 C6 + C8b) trips -> C3/C7 skipped, exit 3
            rc5, out5, err5, _d5, rs5, _obs5 = _run_e2e_scenario(
                saved_limit=0,
                trip_seq=8,
                trip_field="error",
                trip_msg="codex-cli blocked by policy (HTTP 400)",
            )
            self.assertEqual(rc5, 3, out5)
            self.assertEqual(rs5, 8)
            self.assertIn("[POLICY_CIRCUIT_BREAKER]", err5)
            j5 = json.loads(out5)
            self.assertEqual(j5["policy_circuit_breaker"]["check"], "C8_cold_start_real_discovery")
            self.assertEqual(j5["policy_circuit_breaker"]["sample_id"], "C8b")
            self.assertNotIn("C3_diag_privacy_contract", [c["id"] for c in j5["checks"]])
            self.assertNotIn("C7_native_hud_self_check", [c["id"] for c in j5["checks"]])


if __name__ == "__main__":
    unittest.main()
