"""Unit tests for Wave 1 Bundle 3: DashScope recitation rescue, steady-noise gate, single-hop truncation."""
from __future__ import annotations

import json
import math
import random
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from agent_voice_input.asr_base import (  # noqa: E402
    AsrError,
    _compose_context_text,
    _compose_context_text_with_kept,
)
from agent_voice_input.asr_providers import (  # noqa: E402
    ChatAudioAsrProvider,
    DashScopeAsrProvider,
    GeminiAudioProvider,
    _is_dashscope_hotword_recitation,
    _normalize_recitation_text,
    transcribe,
)
from agent_voice_input.http_retry import reset_rate_limit_pacers  # noqa: E402
from agent_voice_input.http_transport import (  # noqa: E402
    HttpRequest,
    HttpResponse,
)
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.audio_proc import (  # noqa: E402
    AudioGateResult,
    TARGET_SAMPLE_RATE,
    _SPLIT_FRAME_SAMPLES,
    _compute_frame_db,
    list_failed_audios,
    pack_pcm16_mono_wav,
    process_wav,
)
from agent_voice_input.config import Config, resolve_credentials  # noqa: E402
from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance, append_diag_record  # noqa: E402
from agent_voice_input.daemon_pipeline import (  # noqa: E402
    PipelineResult,
    _Stage1State,
    _execute_stage1,
    _transcribe_wav_chunks,
    build_pipeline_summary,
    run_pipeline_once,
)
from agent_voice_input.diagnose import (  # noqa: E402
    _DIAG_BOOL_FIELDS,
    _sanitize_diag_record,
    collect_live_diagnostics,
    diagnose_record_flags,
    format_live_diagnostics_markdown,
    summarize_diag_records,
)
from agent_voice_input.http_transport import CancelToken  # noqa: E402
from agent_voice_input.llm_common import _GEMINI_BLOCKED_FINISH_REASONS  # noqa: E402
from agent_voice_input.platform_common import ForegroundWindow  # noqa: E402
from agent_voice_input.refiner_core import NoopRefiner  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402


def _make_sample_wav(duration_sec: float = 0.5, amp: int = 3000) -> bytes:
    n = int(round(duration_sec * TARGET_SAMPLE_RATE))
    samples = [int(amp * math.sin(2.0 * math.pi * 440.0 * i / TARGET_SAMPLE_RATE)) for i in range(n)]
    return pack_pcm16_mono_wav(samples)


def _make_white_noise_wav(duration_sec: float = 4.0, amp: int = 2400, seed: int = 42) -> bytes:
    rng = random.Random(seed)
    n = int(round(duration_sec * TARGET_SAMPLE_RATE))
    # Uniform white noise has crest factor ~4.8 dB, flat frame distribution, ZCR ~0.50.
    samples = [rng.randint(-amp, amp) for _ in range(n)]
    return pack_pcm16_mono_wav(samples)


def _make_speech_like_wav(duration_sec: float = 4.0) -> bytes:
    """High-crest modulated low-frequency waveform mimicking voiced speech envelopes (crest > 14 dB)."""
    n = int(round(duration_sec * TARGET_SAMPLE_RATE))
    samples: list[int] = []
    for i in range(n):
        t = i / float(TARGET_SAMPLE_RATE)
        # Sharp syllabic peaks over quiet speech floor -> realistic speech crest factor (~15 dB).
        env = 0.04 + (0.96 * (math.sin(2.0 * math.pi * 2.5 * t) ** 16))
        val = int(20000 * env * math.sin(2.0 * math.pi * 220.0 * t))
        samples.append(val)
    return pack_pcm16_mono_wav(samples)


def _make_noise_with_speech_burst_wav(
    duration_sec: float = 4.0,
    noise_amp: int = 1200,
    burst_start_sec: float = 1.6,
    burst_dur_sec: float = 0.45,
    burst_amp: int = 4200,
    seed: int = 7,
) -> bytes:
    rng = random.Random(seed)
    n = int(round(duration_sec * TARGET_SAMPLE_RATE))
    b_start = int(round(burst_start_sec * TARGET_SAMPLE_RATE))
    b_end = int(round((burst_start_sec + burst_dur_sec) * TARGET_SAMPLE_RATE))
    samples: list[int] = []
    for i in range(n):
        val = rng.randint(-noise_amp, noise_amp)
        if b_start <= i < b_end:
            val += int(burst_amp * math.sin(2.0 * math.pi * 260.0 * i / TARGET_SAMPLE_RATE))
        samples.append(max(-32767, min(32767, val)))
    return pack_pcm16_mono_wav(samples)


def _dashscope_200(text: str) -> HttpResponse:
    return HttpResponse(
        status=200,
        headers={"content-type": "application/json"},
        body=json.dumps(
            {"choices": [{"message": {"role": "assistant", "content": text}}]},
            ensure_ascii=False,
        ).encode("utf-8"),
    )


def _dashscope_native_200(text: str) -> HttpResponse:
    return HttpResponse(
        status=200,
        headers={"content-type": "application/json"},
        body=json.dumps({"output": {"text": text}}, ensure_ascii=False).encode("utf-8"),
    )


class DashScopeRecitationRescueTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_rate_limit_pacers()

    def tearDown(self) -> None:
        reset_rate_limit_pacers()

    def test_recitation_detector_normalization_and_window_boundaries(self) -> None:
        terms = [
            "Qwen3-ASR",
            "DashScope",
            "SessionTracker",
            "OpenRouter",
            "Antigravity",
            "FastAPI",
            "Kubernetes",
            "PostgreSQL",
        ]
        # NFKC full-width + casefold + punctuation/spaces ignored.
        recited = "前缀说明：Ｑｗｅｎ３　ａｓｒ、dashscope，SessionTracker / openrouter、antigravity、fastapi、kubernetes、postgresql 尾缀"
        self.assertTrue(_is_dashscope_hotword_recitation(recited, terms))
        self.assertEqual(_normalize_recitation_text("Ｑｗｅｎ３ - ASR!"), "qwen3asr")

        # All separator styles (LF, CRLF, Chinese/ASCII comma, ideographic comma, space, mixed) trigger layer-1.
        for label, sample in (
            ("lf", "\n".join(terms)),
            ("crlf", "\r\n".join(terms)),
            ("ideographic_comma", "、".join(terms)),
            ("ascii_comma", ", ".join(terms)),
            ("cjk_comma", "，".join(terms)),
            ("space", " ".join(terms)),
            (
                "mixed",
                f"{terms[0]}\n{terms[1]}、{terms[2]}, {terms[3]}，{terms[4]} {terms[5]}\r\n{terms[6]} / {terms[7]}",
            ),
        ):
            with self.subTest(sep=label):
                self.assertTrue(_is_dashscope_hotword_recitation(sample, terms))

        # Normal dictation mentioning 4-6 hotwords naturally must NOT false-positive.
        for normal_text in (
            "我们今天排查一下 Qwen3-ASR 在 DashScope 和 SessionTracker 以及 OpenRouter 下的延迟",
            "把 Qwen3-ASR、DashScope、SessionTracker、OpenRouter、Antigravity、FastAPI 这六个模块的日志合并一下",
        ):
            with self.subTest(normal_text=normal_text[:20]):
                self.assertFalse(_is_dashscope_hotword_recitation(normal_text, terms))

        # Only 7 consecutive terms -> does NOT trigger.
        self.assertFalse(_is_dashscope_hotword_recitation("、".join(terms[:7]), terms))
        self.assertFalse(_is_dashscope_hotword_recitation("\n".join(terms[:7]), terms))
        self.assertFalse(_is_dashscope_hotword_recitation("、".join(terms[:7]), terms[:7]))

        # 8 terms whose concatenated normalized length < 16 -> does NOT trigger.
        short_terms = ["a", "b", "c", "d", "e", "f", "g", "h"]
        self.assertFalse(_is_dashscope_hotword_recitation("".join(short_terms), short_terms))

        # Punctuation-only term normalizes to "" and breaks the 8-term sliding window.
        broken_terms = [*terms[:4], "---", *terms[4:]]
        self.assertFalse(_is_dashscope_hotword_recitation("、".join(terms), broken_terms))

        # Empty output -> False.
        self.assertFalse(_is_dashscope_hotword_recitation("", terms))

    def test_compose_context_text_with_kept_matches_wrapper(self) -> None:
        ctx = AsrContext(
            hotwords=["AlphaOne", "BetaTwo", "GammaThree"],
            git_status="M src/app.py",
            dialog_text="recent chat",
            manual_hotwords_loaded=True,
        )
        text_pair, kept = _compose_context_text_with_kept(ctx, 3800, max_dialog_chars=2000)
        self.assertEqual(text_pair, _compose_context_text(ctx, 3800, max_dialog_chars=2000))
        self.assertEqual(kept, ("AlphaOne", "BetaTwo", "GammaThree"))
        sections = text_pair.split("\n\n")
        self.assertEqual(len(sections), 3)
        self.assertEqual(sections[0], "常用技术术语：\nAlphaOne\nBetaTwo\nGammaThree")
        self.assertEqual(sections[1], "工作区变更文件：\nM src/app.py")
        self.assertTrue(sections[2].endswith("recent chat"))

        no_hw_text, no_hw_kept = _compose_context_text_with_kept(
            ctx, 3800, include_hotwords=False
        )
        self.assertEqual(no_hw_kept, ())
        self.assertNotIn("常用技术术语", no_hw_text)
        for term in ("AlphaOne", "BetaTwo", "GammaThree"):
            self.assertNotIn(term, no_hw_text)

        zero_text, zero_kept = _compose_context_text_with_kept(ctx, 0)
        self.assertEqual((zero_text, zero_kept), ("", ()))

    def test_dashscope_recitation_triggers_single_empty_context_rescue(self) -> None:
        terms = [f"TermAlpha{i}" for i in range(10)]
        captured: list[dict[str, object]] = []
        responses = [
            _dashscope_200("常用技术术语：\n" + "\n".join(terms[:8])),
            _dashscope_200("请帮我看一下这段报错日志"),
        ]

        def fake_transport(req: HttpRequest) -> HttpResponse:
            captured.append(json.loads(req.body.decode("utf-8")))
            return responses.pop(0)

        cfg = Config()
        cfg.asr.provider = "dashscope"
        cfg.asr.model = "qwen3-asr-flash"
        cfg.asr.timeout_sec = 20.0
        env = {"DASHSCOPE_API_KEY": "sk-test-dashscope"}
        creds = resolve_credentials(cfg, env)

        res = transcribe(
            _make_sample_wav(),
            cfg,
            creds=creds,
            env=env,
            context=AsrContext(hotwords=terms, dialog_text="背景对话", manual_hotwords_loaded=True),
            transport=fake_transport,
            clock_fn=lambda: 100.0,
        )
        self.assertEqual(res.text, "请帮我看一下这段报错日志")
        self.assertTrue(res.recitation_rescued)
        self.assertEqual(res.retries, 0)
        self.assertEqual(len(captured), 2)

        # First call had newline-isolated system context; rescue call omits system message completely and reuses audio URI.
        msgs1 = captured[0]["messages"]
        msgs2 = captured[1]["messages"]
        assert isinstance(msgs1, list) and isinstance(msgs2, list)
        self.assertEqual([m["role"] for m in msgs1], ["system", "user"])
        sys_text_1 = msgs1[0]["content"][0]["text"]
        self.assertTrue(sys_text_1.startswith("常用技术术语：\n" + "\n".join(terms) + "\n\n"))
        self.assertNotIn("、", sys_text_1.split("\n\n", 1)[0])
        self.assertEqual([m["role"] for m in msgs2], ["user"])
        self.assertEqual(msgs1[1]["content"], msgs2[0]["content"])

    def test_dashscope_rescue_result_accepted_unconditionally_even_if_matches_hotwords(self) -> None:
        terms = [f"ModuleName{i}" for i in range(9)]
        recited_list = "、".join(terms[:8])
        calls = 0

        def fake_transport(_req: HttpRequest) -> HttpResponse:
            nonlocal calls
            calls += 1
            return _dashscope_200(recited_list)

        cfg = Config()
        cfg.asr.provider = "dashscope"
        cfg.asr.model = "qwen3-asr-flash"
        env = {"DASHSCOPE_API_KEY": "sk-test-dashscope"}
        creds = resolve_credentials(cfg, env)

        res = transcribe(
            _make_sample_wav(),
            cfg,
            creds=creds,
            env=env,
            context=AsrContext(hotwords=terms, manual_hotwords_loaded=True),
            transport=fake_transport,
            clock_fn=lambda: 10.0,
        )
        self.assertEqual(calls, 2)
        self.assertEqual(res.text, recited_list)
        self.assertTrue(res.recitation_rescued)
        self.assertEqual(res.retries, 0)

    def test_dashscope_rescue_shares_deadline_and_rejects_when_budget_under_2s(self) -> None:
        terms = [f"BudgetTerm{i}" for i in range(8)]
        now_box = [100.0]
        calls = 0

        def fake_clock() -> float:
            return now_box[0]

        def fake_transport(_req: HttpRequest) -> HttpResponse:
            nonlocal calls
            calls += 1
            # Advance clock so only 1.5s remain out of 10.0s timeout.
            now_box[0] = 108.5
            return _dashscope_200("、".join(terms))

        cfg = Config()
        cfg.asr.provider = "dashscope"
        cfg.asr.model = "qwen3-asr-flash"
        cfg.asr.timeout_sec = 10.0
        env = {"DASHSCOPE_API_KEY": "sk-test-dashscope"}
        creds = resolve_credentials(cfg, env)

        with self.assertRaises(AsrError) as cm:
            transcribe(
                _make_sample_wav(),
                cfg,
                creds=creds,
                env=env,
                context=AsrContext(hotwords=terms, manual_hotwords_loaded=True),
                transport=fake_transport,
                clock_fn=fake_clock,
            )
        self.assertEqual(calls, 1)
        self.assertEqual(cm.exception.retry_kind, "transient")

    def test_dashscope_rescue_shares_remaining_retry_budget_and_accumulates_transport_retries(self) -> None:
        terms = [f"RetryTerm{i}" for i in range(8)]
        seq = [
            HttpResponse(status=503, headers={}, body=b'{"error":{"message":"busy"}}'),
            _dashscope_200("、".join(terms)),
            HttpResponse(status=503, headers={}, body=b'{"error":{"message":"busy2"}}'),
            _dashscope_200("最终救援文本"),
        ]
        calls = 0

        def fake_transport(_req: HttpRequest) -> HttpResponse:
            nonlocal calls
            calls += 1
            return seq.pop(0)

        cfg = Config()
        cfg.asr.provider = "dashscope"
        cfg.asr.model = "qwen3-asr-flash"
        cfg.asr.timeout_sec = 30.0
        cfg.asr.max_retries = 2
        env = {"DASHSCOPE_API_KEY": "sk-test-dashscope"}
        creds = resolve_credentials(cfg, env)

        res = transcribe(
            _make_sample_wav(),
            cfg,
            creds=creds,
            env=env,
            context=AsrContext(hotwords=terms, manual_hotwords_loaded=True),
            transport=fake_transport,
            clock_fn=lambda: 50.0,
            sleep_fn=lambda _s: None,
            rand_fn=lambda: 0.0,
        )
        self.assertEqual(calls, 4)
        self.assertEqual(res.text, "最终救援文本")
        self.assertTrue(res.recitation_rescued)
        # 1 transport retry in phase 1 + 1 transport retry in rescue phase = 2 (rescue initial call adds 0).
        self.assertEqual(res.retries, 2)

        # Now with max_retries=1: phase 1 uses 1 retry -> rescue gets 0 remaining retries and fails on first 503.
        seq2 = [
            HttpResponse(status=503, headers={}, body=b'{"error":{"message":"busy"}}'),
            _dashscope_200("、".join(terms)),
            HttpResponse(status=503, headers={}, body=b'{"error":{"message":"busy2"}}'),
        ]
        cfg.asr.max_retries = 1
        calls2 = 0

        def fake_transport2(_req: HttpRequest) -> HttpResponse:
            nonlocal calls2
            calls2 += 1
            return seq2.pop(0)

        with self.assertRaises(AsrError):
            transcribe(
                _make_sample_wav(),
                cfg,
                creds=creds,
                env=env,
                context=AsrContext(hotwords=terms, manual_hotwords_loaded=True),
                transport=fake_transport2,
                clock_fn=lambda: 50.0,
                sleep_fn=lambda _s: None,
                rand_fn=lambda: 0.0,
            )
        self.assertEqual(calls2, 3)

    def test_dashscope_rescue_cancellation_and_native_route(self) -> None:
        terms = [f"NativeTerm{i}" for i in range(8)]
        cfg = Config()
        cfg.asr.provider = "dashscope"
        cfg.asr.model = "qwen-audio-turbo"
        cfg.asr.timeout_sec = 20.0
        env = {"DASHSCOPE_API_KEY": "sk-test-dashscope"}
        creds = resolve_credentials(cfg, env)

        # Native route sends newline-isolated hotwords and rescue strips system message.
        captured_native: list[dict[str, object]] = []
        native_resps = [
            _dashscope_native_200("\n".join(terms)),
            _dashscope_native_200("原生路线救援成功"),
        ]

        def native_transport(req: HttpRequest) -> HttpResponse:
            captured_native.append(json.loads(req.body.decode("utf-8")))
            return native_resps.pop(0)

        res = transcribe(
            _make_sample_wav(),
            cfg,
            creds=creds,
            env=env,
            context=AsrContext(hotwords=terms, manual_hotwords_loaded=True),
            transport=native_transport,
            clock_fn=lambda: 10.0,
        )
        self.assertEqual(res.text, "原生路线救援成功")
        self.assertTrue(res.recitation_rescued)
        self.assertEqual(len(captured_native), 2)
        in1 = captured_native[0]["input"]
        in2 = captured_native[1]["input"]
        assert isinstance(in1, dict) and isinstance(in2, dict)
        self.assertEqual([m["role"] for m in in1["messages"]], ["system", "user"])
        self.assertEqual(
            in1["messages"][0]["content"][0]["text"],
            "常用技术术语：\n" + "\n".join(terms),
        )
        self.assertEqual([m["role"] for m in in2["messages"]], ["user"])

        # Cancel right during rescue: returns empty text and recitation_rescued=False.
        tok = CancelToken()
        calls_c = 0

        def cancel_on_second(_req: HttpRequest) -> HttpResponse:
            nonlocal calls_c
            calls_c += 1
            if calls_c == 1:
                return _dashscope_native_200("、".join(terms))
            tok.cancel("cancelled")
            return _dashscope_native_200("should be ignored")

        res_c = transcribe(
            _make_sample_wav(),
            cfg,
            creds=creds,
            env=env,
            context=AsrContext(hotwords=terms, manual_hotwords_loaded=True),
            transport=cancel_on_second,
            clock_fn=lambda: 10.0,
            cancel_token=tok,
        )
        self.assertEqual(calls_c, 2)
        self.assertEqual(res_c.text, "")
        self.assertFalse(res_c.recitation_rescued)
        self.assertEqual(res_c.retries, 0)

        # Cancel right before rescue starts (after first call finishes with recitation).
        pre_cancel_flag = [False]
        pre_calls = 0

        def cancel_after_first(_req: HttpRequest) -> HttpResponse:
            nonlocal pre_calls
            pre_calls += 1
            pre_cancel_flag[0] = True
            return _dashscope_native_200("、".join(terms))

        # Note: _execute_with_retry checks eff_cancelled after attempt_fn returns,
        # so simulate cancellation flipping only on the post-recitation check via a counter.
        check_count = [0]

        def flip_on_post_check() -> bool:
            check_count[0] += 1
            # 1: loop start, 2: _send start, 3: _send guard, 4: _send end, 5: loop post-attempt -> False
            # 6: pre-rescue check -> True
            return check_count[0] >= 6

        res_pre = transcribe(
            _make_sample_wav(),
            cfg,
            creds=creds,
            env=env,
            context=AsrContext(hotwords=terms, manual_hotwords_loaded=True),
            transport=cancel_after_first,
            clock_fn=lambda: 10.0,
            is_cancelled=flip_on_post_check,
        )
        self.assertEqual(pre_calls, 1)
        self.assertEqual(res_pre.text, "")
        self.assertFalse(res_pre.recitation_rescued)

        # Empty draft on rescue is accepted cleanly with recitation_rescued=True.
        empty_resps = [_dashscope_native_200("、".join(terms)), _dashscope_native_200("")]
        res_empty = transcribe(
            _make_sample_wav(),
            cfg,
            creds=creds,
            env=env,
            context=AsrContext(hotwords=terms, manual_hotwords_loaded=True),
            transport=lambda _r: empty_resps.pop(0),
            clock_fn=lambda: 10.0,
        )
        self.assertEqual(res_empty.text, "")
        self.assertTrue(res_empty.recitation_rescued)

    def test_multichunk_recitation_rescued_aggregation_and_diag_allowlist(self) -> None:
        class _ChunkFakeAsr:
            provider_name = "dashscope"
            single_hop = False
            max_chunk_sec = 1.0

            def __init__(self) -> None:
                self._n = 0

            def transcribe(self, wav_bytes: bytes, **_kw: object) -> AsrResult:
                self._n += 1
                return AsrResult(
                    text=f"段落{self._n}",
                    provider="dashscope",
                    model="qwen3-asr-flash",
                    latency_ms=10,
                    recitation_rescued=(self._n == 2),
                )

        wav = _make_sample_wav(duration_sec=2.5)
        merged, n_chunks, _secs = _transcribe_wav_chunks(
            wav,
            eff_asr=_ChunkFakeAsr(),  # type: ignore[arg-type]
            asr_ctx=AsrContext(),
            floor_dbfs=-50.0,
            max_chunk_sec=1.0,
        )
        self.assertGreater(n_chunks, 1)
        self.assertTrue(merged.recitation_rescued)

        pipe_res = PipelineResult(
            ok=True,
            seq_id=1,
            final_text=merged.text,
            asr=merged,
        )
        summary = build_pipeline_summary(1, pipe_res)
        self.assertIs(summary.get("recitation_rescued"), True)
        self.assertIn("recitation_rescued", _DIAG_BOOL_FIELDS)
        sanitized = _sanitize_diag_record(summary, lambda s: s)
        self.assertIs(sanitized.get("recitation_rescued"), True)

    def test_diagnose_recitation_rescued_flags_summary_markdown_and_privacy(self) -> None:
        # 1. diagnose_record_flags: True / False / missing / non-bool / coexistence with ASR_SLOW & SKIP(empty_asr)
        self.assertEqual(
            diagnose_record_flags(
                {"ok": True, "asr_ms": 500, "recitation_rescued": True},
                is_first_for_session=True,
            ),
            ["RECITATION_RESCUED"],
        )
        self.assertEqual(
            diagnose_record_flags(
                {"ok": True, "asr_ms": 500, "recitation_rescued": False},
                is_first_for_session=True,
            ),
            [],
        )
        self.assertEqual(
            diagnose_record_flags(
                {"ok": True, "asr_ms": 500},
                is_first_for_session=True,
            ),
            [],
        )
        for non_bool in (1, "true", ["yes"]):
            self.assertNotIn(
                "RECITATION_RESCUED",
                diagnose_record_flags(
                    {"ok": True, "asr_ms": 500, "recitation_rescued": non_bool},
                    is_first_for_session=True,
                ),
            )

        slow_and_rescued = diagnose_record_flags(
            {"ok": True, "asr_ms": 5000, "recitation_rescued": True},
            is_first_for_session=True,
        )
        self.assertIn("RECITATION_RESCUED", slow_and_rescued)
        self.assertIn("ASR_SLOW", slow_and_rescued)

        skip_and_rescued = diagnose_record_flags(
            {
                "ok": False,
                "skipped_reason": "empty_asr",
                "recitation_rescued": True,
                "asr_ms": 5000,
            },
            is_first_for_session=True,
        )
        self.assertEqual(skip_and_rescued, ["SKIP(empty_asr)", "RECITATION_RESCUED"])
        self.assertEqual(
            diagnose_record_flags(
                {"ok": False, "skipped_reason": "empty_asr", "recitation_rescued": False},
                is_first_for_session=True,
            ),
            ["SKIP(empty_asr)"],
        )

        # 2. summarize_diag_records: counts full records (ok + skipped), keeps fallback_count untouched
        records_with_rescues = [
            {
                "ok": True,
                "asr_ms": 5000,
                "refine_ms": 500,
                "total_ms": 5600,
                "recitation_rescued": True,
                "diag_flags": slow_and_rescued,
            },
            {
                "ok": False,
                "skipped_reason": "empty_asr",
                "recitation_rescued": True,
                "diag_flags": skip_and_rescued,
            },
            {
                "ok": True,
                "asr_ms": 400,
                "refine_ms": 300,
                "total_ms": 750,
                "recitation_rescued": False,
                "diag_flags": [],
            },
        ]
        stats = summarize_diag_records(records_with_rescues)
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["ok_count"], 2)
        self.assertEqual(stats["failed_or_skipped"], 1)
        self.assertEqual(stats["fallback_count"], 0)
        self.assertEqual(stats["recitation_rescued_count"], 2)
        self.assertEqual(stats["flag_counts"].get("RECITATION_RESCUED"), 2)
        self.assertEqual(stats["flag_counts"].get("SKIP"), 1)
        self.assertEqual(stats["flag_counts"].get("ASR_SLOW"), 1)

        empty_stats = summarize_diag_records([])
        self.assertEqual(empty_stats["recitation_rescued_count"], 0)
        zero_stats = summarize_diag_records(
            [{"ok": True, "asr_ms": 300, "refine_ms": 200, "total_ms": 500, "diag_flags": []}]
        )
        self.assertEqual(zero_stats["recitation_rescued_count"], 0)

        # 3. End-to-end collect_live_diagnostics + Markdown formatting (zero noise at 0 vs >0 summary + Flags column + privacy)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt_zero = root / "rt_zero"
            rt_hit = root / "rt_hit"
            rt_zero.mkdir(mode=0o700)
            rt_hit.mkdir(mode=0o700)

            cfg = Config()
            cfg.asr.provider = "dashscope"
            cfg.asr.model = "qwen3-asr-flash"
            env_diag = {"HOME": str(root / "home"), "PATH": "", "DASHSCOPE_API_KEY": "sk-diag-a5-secret"}

            append_diag_record(
                rt_zero,
                {
                    "ts": 1700002000.0,
                    "seq_id": 1,
                    "ok": True,
                    "asr_provider": "dashscope",
                    "asr_ms": 350,
                    "refine_ms": 200,
                    "total_ms": 580,
                },
            )
            payload_zero = collect_live_diagnostics(cfg, env_diag, runtime_dir=rt_zero, last=5)
            self.assertEqual(payload_zero["summary"]["recitation_rescued_count"], 0)
            md_zero = format_live_diagnostics_markdown(payload_zero)
            self.assertNotIn("recitation_rescued=", md_zero)
            self.assertNotIn("RECITATION_RESCUED", md_zero)

            # Records with recitation_rescued=True (one ok + ASR_SLOW, one skipped empty_asr) plus synthetic private fields
            append_diag_record(
                rt_hit,
                {
                    "ts": 1700002100.0,
                    "seq_id": 10,
                    "ok": True,
                    "asr_provider": "dashscope",
                    "asr_ms": 5200,
                    "refine_ms": 300,
                    "total_ms": 5600,
                    "recitation_rescued": True,
                    "hotwords": ["SecretHotwordAlpha", "SecretHotwordBeta"],
                    "draft": "PRIVATE_ASR_DRAFT_BODY",
                    "final": "PRIVATE_FINAL_BODY",
                },
            )
            append_diag_record(
                rt_hit,
                {
                    "ts": 1700002120.0,
                    "seq_id": 11,
                    "ok": False,
                    "skipped_reason": "empty_asr",
                    "asr_provider": "dashscope",
                    "asr_ms": 1200,
                    "recitation_rescued": True,
                    "text": "PRIVATE_SKIP_SPEECH_TEXT",
                },
            )
            payload_hit = collect_live_diagnostics(cfg, env_diag, runtime_dir=rt_hit, last=5)
            self.assertEqual(payload_hit["summary"]["recitation_rescued_count"], 2)
            self.assertEqual(payload_hit["summary"]["fallback_count"], 0)
            self.assertEqual(
                payload_hit["recent_results"][0]["diag_flags"],
                ["RECITATION_RESCUED", "ASR_SLOW"],
            )
            self.assertEqual(
                payload_hit["recent_results"][1]["diag_flags"],
                ["SKIP(empty_asr)", "RECITATION_RESCUED"],
            )
            md_hit = format_live_diagnostics_markdown(payload_hit)
            self.assertIn(", recitation_rescued=`2`)", md_hit)
            self.assertIn("RECITATION_RESCUED, ASR_SLOW", md_hit)
            self.assertIn("SKIP(empty_asr), RECITATION_RESCUED", md_hit)
            # Table keeps original 14-column header (no extra sparse column).
            self.assertIn(
                "| Seq | Time | Session | Audio(s) | Sync | ASR | Init | Refine | Deliv | Total(ms) | Ctx(ch/chr) | In / Cached (Hit%) | Rsn | Flags |",
                md_hit,
            )
            # Zero hotwords / speech / secret leakage in JSON or Markdown.
            serialized_hit = json.dumps(payload_hit, ensure_ascii=False)
            for forbidden in (
                "SecretHotwordAlpha",
                "SecretHotwordBeta",
                "PRIVATE_ASR_DRAFT_BODY",
                "PRIVATE_FINAL_BODY",
                "PRIVATE_SKIP_SPEECH_TEXT",
                "sk-diag-a5-secret",
            ):
                self.assertNotIn(forbidden, serialized_hit)
                self.assertNotIn(forbidden, md_hit)


class SteadyNoiseGateTests(unittest.TestCase):
    def test_steady_white_noise_blocked_only_when_flag_enabled(self) -> None:
        noise_wav = _make_white_noise_wav(duration_sec=4.0, amp=2400)
        res_off = process_wav(noise_wav, reject_steady_noise=False)
        self.assertTrue(res_off.passed)
        self.assertEqual(res_off.reason, "ok")
        self.assertFalse(res_off.steady_noise_gated)

        res_on = process_wav(noise_wav, reject_steady_noise=True, silence_trim="off")
        self.assertFalse(res_on.passed)
        self.assertEqual(res_on.reason, "silence")
        self.assertTrue(res_on.steady_noise_gated)
        self.assertEqual(res_on.wav_bytes, b"")
        self.assertFalse(res_on.all_zero)

    def test_short_white_noise_under_3s_not_gated(self) -> None:
        short_noise = _make_white_noise_wav(duration_sec=2.5, amp=2400)
        res = process_wav(short_noise, reject_steady_noise=True, silence_trim="off")
        self.assertTrue(res.passed)
        self.assertFalse(res.steady_noise_gated)

    def test_normal_speech_bypasses_frame_stats_via_coarse_crest_filter(self) -> None:
        speech_wav = _make_speech_like_wav(duration_sec=4.0)
        with mock.patch("agent_voice_input.audio_proc._compute_frame_db") as m_fdb:
            res = process_wav(speech_wav, reject_steady_noise=True, silence_trim="off")
        self.assertTrue(res.passed)
        self.assertFalse(res.steady_noise_gated)
        m_fdb.assert_not_called()

    def test_low_zcr_steady_tone_and_noise_with_speech_burst_are_not_gated(self) -> None:
        # Pure 440 Hz tone has low crest (~3 dB) and flat envelope, but low ZCR (~0.055 < 0.32).
        tone_wav = _make_sample_wav(duration_sec=4.0, amp=3000)
        res_tone = process_wav(tone_wav, reject_steady_noise=True, silence_trim="off")
        self.assertTrue(res_tone.passed)
        self.assertFalse(res_tone.steady_noise_gated)

        # Steady noise floor with a 0.45s localized speech burst must pass.
        burst_wav = _make_noise_with_speech_burst_wav(duration_sec=4.0)
        res_burst = process_wav(burst_wav, reject_steady_noise=True, silence_trim="off")
        self.assertTrue(res_burst.passed)
        self.assertFalse(res_burst.steady_noise_gated)

        # Two-level noise (low crest <= 9 dB, but vp95 - vp10 > 6.5 dB) passes via condition 1.
        rng = random.Random(99)
        n_half = 2 * TARGET_SAMPLE_RATE
        two_level = [rng.randint(-500, 500) for _ in range(n_half)] + [
            rng.randint(-2000, 2000) for _ in range(n_half)
        ]
        res_two = process_wav(pack_pcm16_mono_wav(two_level), reject_steady_noise=True, silence_trim="off")
        self.assertTrue(res_two.passed)
        self.assertFalse(res_two.steady_noise_gated)

        # Steady noise with a single transient click (crest <= 9 dB, dr <= 6.5 dB, peak - vp95 > 7.5 dB) passes via condition 2.
        rng2 = random.Random(101)
        spiked = [rng2.randint(-2400, 2400) for _ in range(4 * TARGET_SAMPLE_RATE)]
        spiked[1000] = 3800
        res_spike = process_wav(pack_pcm16_mono_wav(spiked), reject_steady_noise=True, silence_trim="off")
        self.assertTrue(res_spike.passed)
        self.assertFalse(res_spike.steady_noise_gated)

        # Condition 3 sliding-window (15 frames = 0.30s > vp50 + 6.0 dB) exact boundary:
        # 10s (500 frames) alternating +/-1000 base (ZCR=1.0, crest ~5.8 dB <= 9.0 dB, vp95-vp10 = 0 dB,
        # peak-vp95 = +6.24 dB <= 7.5 dB) with localized +/-2050 (+6.24 dB) burst.
        def _make_burst_boundary_wav(burst_start_frame: int, burst_frames: int) -> bytes:
            total_frames = 500
            base_frame = [1000, -1000] * (_SPLIT_FRAME_SAMPLES // 2)
            burst_frame = [2050, -2050] * (_SPLIT_FRAME_SAMPLES // 2)
            pcm: list[int] = []
            for f_idx in range(total_frames):
                if burst_start_frame <= f_idx < burst_start_frame + burst_frames:
                    pcm.extend(burst_frame)
                else:
                    pcm.extend(base_frame)
            return pack_pcm16_mono_wav(pcm)

        # 15-frame burst at frame 0 (initial window) and frame 200 (sliding window): both pass coarse filter
        # and are saved strictly by condition 3.
        for start_f in (0, 200):
            wav_15 = _make_burst_boundary_wav(start_f, 15)
            with mock.patch("agent_voice_input.audio_proc._compute_frame_db", wraps=_compute_frame_db) as m_fdb:
                res_15 = process_wav(wav_15, reject_steady_noise=True, silence_trim="off")
            m_fdb.assert_called_once()
            self.assertTrue(res_15.passed, msg=f"start_f={start_f}")
            self.assertFalse(res_15.steady_noise_gated, msg=f"start_f={start_f}")

        # 14-frame burst (1 frame below 0.30s window; max 15-frame avg is vp50 + 5.82 dB <= 6.0 dB):
        # falls through condition 3 to ZCR=1.0 and is gated as steady noise.
        wav_14 = _make_burst_boundary_wav(200, 14)
        with mock.patch("agent_voice_input.audio_proc._compute_frame_db", wraps=_compute_frame_db) as m_fdb14:
            res_14 = process_wav(wav_14, reject_steady_noise=True, silence_trim="off")
        m_fdb14.assert_called_once()
        self.assertFalse(res_14.passed)
        self.assertEqual(res_14.reason, "silence")
        self.assertTrue(res_14.steady_noise_gated)

    def test_stage1_and_daemon_bypass_for_retry_file_selftest_and_recorder_lost(self) -> None:
        noise_wav = _make_white_noise_wav(duration_sec=4.0, amp=2400)
        cfg = Config()
        cfg.audio.silence_trim = "off"

        class _DummyAsr:
            provider_name = "dashscope"
            single_hop = False

            def transcribe(self, _wav: bytes, **_kw: object) -> AsrResult:
                return AsrResult(text="hello", provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_HOME": td}
            tracker = SessionTracker(home_dir=Path(td), runtime_dir=Path(td), env=env)
            try:
                # 1. Live capture (avfoundation) with recorder_lost=False -> steady_noise_gated=True
                st_live = _Stage1State(t_total0=0.0)
                _execute_stage1(
                    st_live,
                    noise_wav,
                    cfg=cfg,
                    env=env,
                    tracker=tracker,
                    eff_asr=_DummyAsr(),  # type: ignore[arg-type]
                    eff_refiner=NoopRefiner(),
                    platform=None,
                    origin_window=ForegroundWindow(),
                    window_title_override=None,
                    audio_source="avfoundation",
                    explicit_mode="general",
                    seq_id=1,
                    max_chunk_sec=None,
                    is_current_seq=None,
                    is_cancelled=None,
                    cancel_token=None,
                    cancel_check=None,
                    cancel_reason_fn=lambda: "",
                    archive_sink=None,
                    recorder_lost=False,
                )
                self.assertEqual(st_live.skipped_reason, "silence")
                assert st_live.gate is not None
                self.assertTrue(st_live.gate.steady_noise_gated)
                summary = build_pipeline_summary(
                    1,
                    PipelineResult(
                        ok=False,
                        seq_id=1,
                        skipped_reason=st_live.skipped_reason,
                        gate=st_live.gate,
                    ),
                )
                self.assertIs(summary.get("steady_noise_gated"), True)
                self.assertIn("steady_noise_gated", _DIAG_BOOL_FIELDS)
                sanitized = _sanitize_diag_record(summary, lambda s: s)
                self.assertIs(sanitized.get("steady_noise_gated"), True)

                # 2. Bypass sources: retry, file, selftest_wav, and live with recorder_lost=True
                for src, rec_lost in (
                    ("retry", False),
                    ("file", False),
                    ("selftest_wav", False),
                    ("avfoundation", True),
                ):
                    st_bp = _Stage1State(t_total0=0.0)
                    _execute_stage1(
                        st_bp,
                        noise_wav,
                        cfg=cfg,
                        env=env,
                        tracker=tracker,
                        eff_asr=_DummyAsr(),  # type: ignore[arg-type]
                        eff_refiner=NoopRefiner(),
                        platform=None,
                        origin_window=ForegroundWindow(),
                        window_title_override=None,
                        audio_source=src,
                        explicit_mode="general",
                        seq_id=2,
                        max_chunk_sec=None,
                        is_current_seq=None,
                        is_cancelled=None,
                        cancel_token=None,
                        cancel_check=None,
                        cancel_reason_fn=lambda: "",
                        archive_sink=None,
                        recorder_lost=rec_lost,
                    )
                    self.assertEqual(st_bp.skipped_reason, "", msg=f"src={src} recorder_lost={rec_lost}")
                    assert st_bp.gate is not None
                    self.assertTrue(st_bp.gate.passed)
                    self.assertFalse(st_bp.gate.steady_noise_gated)
            finally:
                tracker.close()

    def test_daemon_run_stage1_forwards_task_recorder_lost(self) -> None:
        noise_wav = _make_white_noise_wav(duration_sec=4.0, amp=2400)
        cfg = Config()
        cfg.refiner.provider = "off"

        class _DummyAsr:
            provider_name = "dashscope"
            single_hop = False

            def transcribe(self, _wav: bytes, **_kw: object) -> AsrResult:
                return AsrResult(text="残段文本", provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        class _DummyPlatform:
            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow()

        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, "AGENT_VOICE_INPUT_HOME": td}
            daemon = VoiceInputDaemon(
                cfg=cfg,
                env=env,
                platform=_DummyPlatform(),  # type: ignore[arg-type]
                asr_provider=_DummyAsr(),  # type: ignore[arg-type]
                refiner=NoopRefiner(),
                runtime_dir=Path(td),
            )
            try:
                task = _QueuedUtterance(
                    seq_id=9,
                    raw_wav=noise_wav,
                    audio_source="avfoundation",
                    origin_win=ForegroundWindow(),
                    no_paste=True,
                    silent_hud=True,
                    recorder_lost=True,
                )
                with daemon._commit_cv:
                    daemon._pipeline_tasks.append(task)
                daemon.run_utterance(task)
                self.assertIsNotNone(task.st)
                assert task.st is not None
                self.assertEqual(task.st.skipped_reason, "")
                self.assertIsNotNone(task.st.gate)
                assert task.st.gate is not None
                self.assertTrue(task.st.gate.passed)
                self.assertFalse(task.st.gate.steady_noise_gated)
                self.assertTrue(daemon.last_result.get("ok"), daemon.last_result)
            finally:
                daemon.tracker.close()


class SingleHopTruncationTests(unittest.TestCase):
    def setUp(self) -> None:
        reset_rate_limit_pacers()

    def tearDown(self) -> None:
        reset_rate_limit_pacers()

    def test_gemini_shared_blocked_set_untouched(self) -> None:
        self.assertNotIn("MAX_TOKENS", _GEMINI_BLOCKED_FINISH_REASONS)

    def test_gemini_single_hop_max_tokens_raises_non_retryable_even_with_partial_text(self) -> None:
        calls = 0

        def fake_transport(_req: HttpRequest) -> HttpResponse:
            nonlocal calls
            calls += 1
            return HttpResponse(
                status=200,
                headers={"content-type": "application/json"},
                body=json.dumps(
                    {
                        "candidates": [
                            {
                                "finishReason": "MAX_TOKENS",
                                "content": {"parts": [{"text": "这是一段被截断的前半句"}]},
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
            )

        cfg = Config()
        cfg.asr.provider = "gemini"
        cfg.asr.model = "gemini-2.5-flash"
        cfg.asr.max_retries = 2
        env = {"GEMINI_API_KEY": "AIzaSyDummyGeminiTestKey123456"}
        creds = resolve_credentials(cfg, env)
        provider = GeminiAudioProvider(
            cfg, creds, env=env, transport=fake_transport, clock_fn=lambda: 10.0, sleep_fn=lambda _s: None
        )

        with self.assertRaises(AsrError) as cm:
            provider.transcribe(_make_sample_wav(), context=AsrContext(manual_hotwords_loaded=True))
        self.assertEqual(calls, 1)
        self.assertEqual(cm.exception.retry_kind, "never")
        self.assertIn("MAX_TOKENS", str(cm.exception))

    def test_chat_audio_single_hop_length_raises_non_retryable_even_with_partial_text(self) -> None:
        calls = 0

        def fake_transport(_req: HttpRequest) -> HttpResponse:
            nonlocal calls
            calls += 1
            return HttpResponse(
                status=200,
                headers={"content-type": "application/json"},
                body=json.dumps(
                    {
                        "choices": [
                            {
                                "finish_reason": "length",
                                "message": {"role": "assistant", "content": "截断了一半的输出"},
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
            )

        cfg = Config()
        cfg.asr.provider = "openrouter"
        cfg.asr.model = "google/gemini-2.5-flash"
        cfg.asr.max_retries = 2
        env = {"OPENROUTER_API_KEY": "sk-or-v1-dummy-test-key"}
        creds = resolve_credentials(cfg, env)
        provider = ChatAudioAsrProvider(
            cfg,
            creds,
            provider_name="openrouter",
            env=env,
            transport=fake_transport,
            clock_fn=lambda: 10.0,
            sleep_fn=lambda _s: None,
        )

        with self.assertRaises(AsrError) as cm:
            provider.transcribe(_make_sample_wav(), context=AsrContext(manual_hotwords_loaded=True))
        self.assertEqual(calls, 1)
        self.assertEqual(cm.exception.retry_kind, "never")
        self.assertIn("length", str(cm.exception))

    def test_single_hop_truncation_stashes_failed_audio_in_pipeline(self) -> None:
        def fake_gemini_transport(_req: HttpRequest) -> HttpResponse:
            return HttpResponse(
                status=200,
                headers={"content-type": "application/json"},
                body=json.dumps(
                    {
                        "candidates": [
                            {
                                "finishReason": "MAX_TOKENS",
                                "content": {"parts": [{"text": "半截输出"}]},
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
            )

        cfg = Config()
        cfg.asr.provider = "gemini"
        cfg.asr.model = "gemini-2.5-flash"
        cfg.refiner.provider = "off"
        wav = _make_speech_like_wav(duration_sec=1.0)
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            env = {"HOME": td, "AGENT_VOICE_INPUT_HOME": td, "GEMINI_API_KEY": "AIzaSyDummyGeminiTestKey123456"}
            creds = resolve_credentials(cfg, env)
            provider = GeminiAudioProvider(
                cfg, creds, env=env, transport=fake_gemini_transport, clock_fn=lambda: 10.0
            )
            with self.assertRaises(AsrError) as cm:
                run_pipeline_once(
                    wav,
                    cfg=cfg,
                    creds=creds,
                    asr_provider=provider,
                    refiner=NoopRefiner(),
                    audio_source="avfoundation",
                    dry_run=True,
                    runtime_dir=rt,
                    env=env,
                    mode="general",
                )
            self.assertEqual(cm.exception.retry_kind, "never")
            failed_wavs = list_failed_audios(rt)
            self.assertEqual(len(failed_wavs), 1)


if __name__ == "__main__":
    unittest.main()
