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
            self.assertEqual(stat.S_IMODE(dst.stat().st_mode), 0o600)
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
            self.assertEqual(stat.S_IMODE(diff_p.stat().st_mode), 0o600)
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

            self.assertEqual(stat.S_IMODE(eval_dir.stat().st_mode), 0o700)
            for fname in ("asr_cache.json", "base_v1.json", "cand_v2.json", "diff_base_v1_vs_cand_v2.md"):
                fpath = eval_dir / fname
                self.assertTrue(fpath.is_file(), fname)
                self.assertEqual(stat.S_IMODE(fpath.stat().st_mode), 0o600)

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

            env_patch = {
                "HOME": str(sys_home),
                "AGENT_VOICE_INPUT_HOME": str(env_app),
                "DASHSCOPE_API_KEY": "sk-ali-env-home-key",
                "OPENAI_API_KEY": "sk-openai-wrong-key",
            }
            with (
                mock.patch.dict(os.environ, env_patch, clear=False),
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
                    return RefinerResult(text="测试语音。", provider="codex", model="gpt-5", latency_ms=10)

                def close(self) -> None:
                    pass

            base_cfg = Config(refiner=RefinerConfig(provider="codex"))
            env = {
                "HOME": str(root),
                "AGENT_VOICE_INPUT_HOME": str(host_app),
                "DASHSCOPE_API_KEY": "sk-ali-bench-test",
            }

            def _run_case(*, no_hotwords: bool, hotwords_file: str, snapshot_text: str) -> None:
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
                        hotwords_snapshot_text=snapshot_text,
                    )

            # 1. --no-hotwords must NOT leak host personal.txt into WAV pipeline
            _run_case(no_hotwords=True, hotwords_file="", snapshot_text="")
            self.assertEqual(captured_asr_hw[-1], ())
            self.assertEqual(captured_ref_vocab[-1], "")
            self.assertNotIn("HostSecretTerm", captured_ref_vocab[-1])

            # 2. --hotwords-file snapshot must inject selected entries into WAV pipeline, NOT host personal.txt
            custom_snap = bench_mod._render_hotwords_snapshot(
                bench_mod.load_hotwords_table(custom_hw, env=env, use_cache=False).entries
            )
            _run_case(no_hotwords=False, hotwords_file=str(custom_hw), snapshot_text=custom_snap)
            self.assertEqual(captured_asr_hw[-1], ("CustomBenchTerm",))
            self.assertIn("CustomBenchTerm (ASR has misheard as: 客制词)", captured_ref_vocab[-1])
            self.assertNotIn("HostSecretTerm", captured_ref_vocab[-1])

            # 3. End-to-end main(--wav): leaf symlink hotwords file is rejected in BOTH phases (never followed)
            cfg_file = host_app / "config.toml"
            cfg_file.write_text('[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "codex"\n', encoding="utf-8")
            secret_target = root / "secret_target.txt"
            secret_target.write_text("!SymlinkSecretTerm <- 秘词\n", encoding="utf-8")
            leaf_sym = root / "leaf_link_hotwords.txt"
            leaf_sym.symlink_to(secret_target)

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
                mock.patch.dict(os.environ, env, clear=False),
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
                mock.patch.dict(os.environ, env, clear=False),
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
            os.chmod(auth_dir, 0o700)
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
            os.chmod(store_file, 0o600)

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


if __name__ == "__main__":
    unittest.main()
