"""Offline unit tests for redacted ASR retry_reasons and refiner lock_wait_ms diagnostics."""
from __future__ import annotations

from contextlib import redirect_stdout
import errno
import http.client
import io
import json
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import agent_voice_input.http_transport as transport_mod  # noqa: E402
import agent_voice_input.refiner_agy as agy_mod  # noqa: E402
import agent_voice_input.refiner_codex_cli as codex_mod  # noqa: E402
from agent_voice_input.asr_base import (  # noqa: E402
    AsrError,
    MAX_ASR_RETRY_REASONS,
    _classify_http_retry_reason,
    cap_asr_retry_reasons,
    sanitize_asr_retry_reason,
)
from agent_voice_input.asr_doubao import DoubaoAsrProvider  # noqa: E402
from agent_voice_input.asr_providers import OpenRouterASRProvider  # noqa: E402
from agent_voice_input.audio_proc import pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.cancel import CancelToken, OperationCancelled  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    AsrConfig,
    Config,
    CredentialItem,
    ProviderCredentials,
    RefinerConfig,
)
from agent_voice_input.cli import main as cli_main  # noqa: E402
from agent_voice_input.control_ipc import (  # noqa: E402
    append_diag_record,
    build_daemon_status_response,
    read_diag_history,
)
from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance  # noqa: E402
from agent_voice_input.daemon_pipeline import (  # noqa: E402
    PipelineResult,
    _Stage1State,
    _build_transcript_archive_record,
    _transcribe_wav_chunks,
    build_pipeline_summary,
    finalize_commit_slot_outcome,
)
from agent_voice_input.diagnose import (  # noqa: E402
    _DIAG_BOOL_FIELDS,
    _DIAG_NUMERIC_FIELDS,
    _sanitize_diag_record,
)
from agent_voice_input.http_retry import reset_rate_limit_pacers  # noqa: E402
from agent_voice_input.http_transport import (  # noqa: E402
    HttpRequest,
    HttpResponse,
    HttpTransportError,
    classify_transport_reason,
    urllib_http_transport,
)
from agent_voice_input.llm_common import AsrResult  # noqa: E402
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.refiner_agy import AgyRefiner  # noqa: E402
from agent_voice_input.refiner_codex_cli import CodexCliRefiner  # noqa: E402
from agent_voice_input.refiner_core import BaseRefiner, NoopRefiner, RefinerResult  # noqa: E402
from agent_voice_input.refiner_responses import OpenAIResponsesRefiner  # noqa: E402
from tests._win_test_helpers import write_fake_python_cli  # noqa: E402


def _make_speech_wav(duration_sec: float = 0.6, *, sample_rate: int = 16000) -> bytes:
    n = int(sample_rate * duration_sec)
    samples = [4000 if (i // 16) % 2 == 0 else -4000 for i in range(n)]
    return pack_pcm16_mono_wav(samples, sample_rate=sample_rate)


def _make_two_chunk_wav() -> bytes:
    # 1.2s voiced + 0.5s silence + 1.8s voiced => splits cleanly into 2 chunks of distinct sizes at max_chunk_sec=2.0
    sr = 16000
    voiced1 = [5000 if (i // 16) % 2 == 0 else -5000 for i in range(int(sr * 1.2))]
    silence = [0] * int(sr * 0.5)
    voiced2 = [5000 if (i // 16) % 2 == 0 else -5000 for i in range(int(sr * 1.8))]
    return pack_pcm16_mono_wav([*voiced1, *silence, *voiced2], sample_rate=sr)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self._lock = threading.Lock()
        self.now = float(start)

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def advance(self, dt: float) -> None:
        with self._lock:
            self.now += float(dt)


class TestAsrRetryReasonsObservability(unittest.TestCase):
    def setUp(self) -> None:
        reset_rate_limit_pacers()

    def tearDown(self) -> None:
        reset_rate_limit_pacers()

    def test_classify_transport_reason_taxonomy(self) -> None:
        self.assertEqual(classify_transport_reason(TimeoutError("timed out")), "transport_timeout")
        self.assertEqual(
            classify_transport_reason(ssl.SSLEOFError("EOF occurred in violation of protocol")),
            "transport_eof",
        )
        self.assertEqual(
            classify_transport_reason(http.client.RemoteDisconnected("closed without response")),
            "transport_eof",
        )
        self.assertEqual(
            classify_transport_reason(http.client.IncompleteRead(b"part", 10)),
            "transport_eof",
        )
        self.assertEqual(
            classify_transport_reason(ConnectionResetError(errno.ECONNRESET, "reset by peer")),
            "transport_reset",
        )
        self.assertEqual(
            classify_transport_reason(BrokenPipeError("broken pipe")),
            "transport_reset",
        )
        self.assertEqual(
            classify_transport_reason(ConnectionRefusedError("refused")),
            "transport_refused",
        )
        self.assertEqual(
            classify_transport_reason(socket.gaierror(socket.EAI_AGAIN, "try again")),
            "transport_dns",
        )
        self.assertEqual(
            classify_transport_reason(ssl.SSLError("SSL syscall error")),
            "transport_ssl",
        )
        self.assertEqual(
            classify_transport_reason(
                HttpTransportError("wrapped", retry_kind="transient", reason="transport_eof")
            ),
            "transport_eof",
        )
        self.assertEqual(
            classify_transport_reason(OSError(errno.ENETUNREACH, "network unreachable")),
            "transport_unreachable",
        )
        self.assertEqual(
            classify_transport_reason(OSError(errno.EINVAL, "other os err")),
            "transport_os_error",
        )

    def test_urllib_http_transport_preserves_redacted_transport_reason(self) -> None:
        req = HttpRequest(
            url="https://openrouter.ai/api/v1/audio/transcriptions",
            method="POST",
            headers={},
            body=b"{}",
            timeout_sec=5.0,
        )
        cases = (
            (ssl.SSLEOFError("EOF"), "transport_eof"),
            (ConnectionResetError(errno.ECONNRESET, "reset"), "transport_reset"),
            (TimeoutError("read timed out"), "transport_timeout"),
        )
        for raw_exc, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                with (
                    mock.patch.object(transport_mod, "_should_use_system_proxy", return_value=False),
                    mock.patch.object(transport_mod, "_execute_keepalive", side_effect=raw_exc),
                ):
                    with self.assertRaises(HttpTransportError) as cm:
                        urllib_http_transport(req, env={})
                self.assertEqual(cm.exception.retry_kind, "transient")
                self.assertEqual(cm.exception.reason, expected_reason)

    def test_openrouter_asr_records_redacted_retry_reasons_and_diag(self) -> None:
        secret = "sk-or-v1-supersecret-token-999999"
        dictation_text = "这是不应该泄露到诊断标签里的真实口述正文"
        clock = _FakeClock(10.0)
        calls = {"n": 0}

        def _fake_transport(_req: HttpRequest) -> HttpResponse:
            calls["n"] += 1
            if calls["n"] == 1:
                return HttpResponse(
                    status=502,
                    headers={},
                    body=f"Bad Gateway https://openrouter.ai/secret {secret} {dictation_text}".encode("utf-8"),
                )
            if calls["n"] == 2:
                return HttpResponse(
                    status=200,
                    headers={},
                    body=json.dumps(
                        {
                            "error": {
                                "code": 503,
                                "type": "server_error",
                                "message": f"upstream failed {secret} https://secret.example {dictation_text}",
                            }
                        }
                    ).encode("utf-8"),
                )
            if calls["n"] == 3:
                raise ConnectionResetError(errno.ECONNRESET, f"reset {secret} https://openrouter.ai")
            return HttpResponse(
                status=200,
                headers={},
                body=json.dumps({"text": dictation_text}).encode("utf-8"),
            )

        cfg = Config(asr=AsrConfig(provider="openrouter", max_retries=4, timeout_sec=30.0))
        creds = ProviderCredentials(openrouter=CredentialItem(secret, "OPENROUTER_API_KEY"))
        prov = OpenRouterASRProvider(
            cfg,
            creds,
            env={"OPENROUTER_API_KEY": secret},
            transport=_fake_transport,
            clock_fn=clock,
            sleep_fn=clock.advance,
            rand_fn=lambda: 0.0,
        )

        with mock.patch("agent_voice_input.asr_providers._prepare_openrouter_stt_audio", return_value=(b"RIFF", "wav")):
            res = prov.transcribe(_make_speech_wav())

        self.assertEqual(res.text, dictation_text)
        self.assertEqual(res.retries, 3)
        self.assertEqual(res.retry_reasons, ("http_502", "json_error_503", "transport_reset"))

        summary = build_pipeline_summary(1, PipelineResult(ok=True, seq_id=1, asr=res, final_text=res.text))
        self.assertEqual(summary["asr_retries"], 3)
        self.assertEqual(summary["asr_retry_reasons"], ["http_502", "json_error_503", "transport_reset"])

        with tempfile.TemporaryDirectory(prefix="avi-diag-asr-") as td:
            rt = Path(td)
            append_diag_record(rt, summary)
            loaded = read_diag_history(rt, limit=5)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["asr_retry_reasons"], ["http_502", "json_error_503", "transport_reset"])
            raw_line = (rt / "diag.jsonl").read_text(encoding="utf-8")
            self.assertNotIn(secret, raw_line)
            self.assertNotIn(dictation_text, raw_line)
            self.assertNotIn("https://", raw_line)

            san = _sanitize_diag_record(loaded[0], lambda s: s.replace(secret, "[REDACTED]"))
            self.assertEqual(san["asr_retry_reasons"], ["http_502", "json_error_503", "transport_reset"])

    def test_json_error_with_secret_or_url_falls_back_to_generic_json_error_tag(self) -> None:
        secret = "sk-or-v1-secretcode-123456"
        clock = _FakeClock(50.0)
        calls = {"n": 0}

        def _fake_transport(_req: HttpRequest) -> HttpResponse:
            calls["n"] += 1
            if calls["n"] == 1:
                return HttpResponse(
                    status=200,
                    headers={},
                    body=json.dumps(
                        {
                            "error": {
                                "code": secret,
                                "type": "https://evil.example/v1/leak",
                                "metadata": {"error_type": "provider_overloaded"},
                                "message": "temporary overload",
                            }
                        }
                    ).encode("utf-8"),
                )
            if calls["n"] == 2:
                return HttpResponse(
                    status=200,
                    headers={},
                    body=json.dumps(
                        {
                            "error": {
                                "code": secret,
                                "type": "server_error",
                                "message": "secret leak attempt",
                            }
                        }
                    ).encode("utf-8"),
                )
            if calls["n"] == 3:
                return HttpResponse(
                    status=200,
                    headers={},
                    body=json.dumps(
                        {
                            "error": {
                                "code": "https://bad.example/path",
                                "type": "x" * 60,
                                "message": "transient upstream",
                            },
                            "choices": [{"finish_reason": "error"}],
                        }
                    ).encode("utf-8"),
                )
            return HttpResponse(status=200, headers={}, body=b'{"text": "ok"}')

        cfg = Config(asr=AsrConfig(provider="openrouter", max_retries=4, timeout_sec=30.0))
        creds = ProviderCredentials(openrouter=CredentialItem(secret, "OPENROUTER_API_KEY"))
        prov = OpenRouterASRProvider(
            cfg,
            creds,
            env={"OPENROUTER_API_KEY": secret},
            transport=_fake_transport,
            clock_fn=clock,
            sleep_fn=clock.advance,
            rand_fn=lambda: 0.0,
        )
        with mock.patch("agent_voice_input.asr_providers._prepare_openrouter_stt_audio", return_value=(b"RIFF", "wav")):
            res = prov.transcribe(_make_speech_wav())

        self.assertEqual(res.retries, 3)
        self.assertEqual(
            res.retry_reasons,
            ("json_error_provider_overloaded", "json_error_server_error", "json_error_finish_error"),
        )
        for tag in res.retry_reasons:
            self.assertNotIn(secret, tag)
            self.assertNotIn("http://", tag)
            self.assertNotIn("https://", tag)

    def test_json_error_strict_semantic_allowlist_blocks_free_text_domains_and_unknown_numbers(self) -> None:
        # Direct classification checks: free-form dictation, schemeless host/path, hotwords,
        # and unknown numeric codes must collapse to fixed "json_error" (or fall through to a
        # known allowlisted service enum), never leaking dynamic suffixes.
        self.assertEqual(
            _classify_http_retry_reason(
                200,
                {"error": {"code": "Meet Alice at noon", "type": "server_error"}},
            ),
            "json_error_server_error",
        )
        self.assertEqual(
            _classify_http_retry_reason(
                200,
                {"error": {"code": "Meet Alice at noon", "type": "demo.invalid/x"}},
            ),
            "json_error",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": "qdrant"}}),
            "json_error",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": 98765432}}),
            "json_error",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": "123456"}}),
            "json_error",
        )
        # Known service enums and known numeric HTTP/Doubao codes pass cleanly.
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": "rate_limit_exceeded"}}),
            "json_error_rate_limit_exceeded",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"type": "service_unavailable"}}),
            "json_error_service_unavailable",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": 429}}),
            "json_error_429",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, None, api_code="55000031"),
            "json_error_55000031",
        )
        self.assertEqual(_classify_http_retry_reason(302), "http_error")

        # End-to-end OpenRouter retry (both retry-then-success and final failure) never emits
        # free-text / schemeless-domain suffixes.
        clock = _FakeClock(60.0)
        calls = {"n": 0}

        def _tx_success(_req: HttpRequest) -> HttpResponse:
            calls["n"] += 1
            if calls["n"] == 1:
                return HttpResponse(
                    status=200,
                    headers={},
                    body=json.dumps(
                        {"error": {"code": "Meet Alice at noon", "type": "server_error"}}
                    ).encode("utf-8"),
                )
            if calls["n"] == 2:
                return HttpResponse(
                    status=200,
                    headers={},
                    body=json.dumps(
                        {"error": {"code": "demo.invalid/x", "type": "timeout"}}
                    ).encode("utf-8"),
                )
            if calls["n"] == 3:
                return HttpResponse(
                    status=200,
                    headers={},
                    body=json.dumps(
                        {"error": {"code": 987654, "type": "unknown"}, "choices": [{"finish_reason": "error"}]}
                    ).encode("utf-8"),
                )
            return HttpResponse(status=200, headers={}, body=b'{"text": "ok"}')

        cfg = Config(asr=AsrConfig(provider="openrouter", max_retries=4, timeout_sec=30.0))
        creds = ProviderCredentials(openrouter=CredentialItem("sk-or-test-key", "OPENROUTER_API_KEY"))
        prov = OpenRouterASRProvider(
            cfg,
            creds,
            env={"OPENROUTER_API_KEY": "sk-or-test-key"},
            transport=_tx_success,
            clock_fn=clock,
            sleep_fn=clock.advance,
            rand_fn=lambda: 0.0,
        )
        with mock.patch("agent_voice_input.asr_providers._prepare_openrouter_stt_audio", return_value=(b"RIFF", "wav")):
            res = prov.transcribe(_make_speech_wav())
        self.assertEqual(res.retries, 3)
        self.assertEqual(
            res.retry_reasons,
            ("json_error_server_error", "json_error_timeout", "json_error_finish_error"),
        )

        # Final failure after retries also keeps only allowlisted tags.
        def _tx_always_fail(_req: HttpRequest) -> HttpResponse:
            return HttpResponse(
                status=200,
                headers={},
                body=json.dumps(
                    {"error": {"code": "Meet Alice at noon", "type": "server_error"}}
                ).encode("utf-8"),
            )

        prov_fail = OpenRouterASRProvider(
            Config(asr=AsrConfig(provider="openrouter", max_retries=2, timeout_sec=30.0)),
            creds,
            env={"OPENROUTER_API_KEY": "sk-or-test-key"},
            transport=_tx_always_fail,
            clock_fn=clock,
            sleep_fn=clock.advance,
            rand_fn=lambda: 0.0,
        )
        with mock.patch("agent_voice_input.asr_providers._prepare_openrouter_stt_audio", return_value=(b"RIFF", "wav")):
            with self.assertRaises(AsrError) as cm_fail:
                prov_fail.transcribe(_make_speech_wav())
        self.assertEqual(cm_fail.exception.retries_used, 2)
        self.assertEqual(
            cm_fail.exception.retry_reasons,
            ("json_error_server_error", "json_error_server_error"),
        )

        # Shared sanitizer rejects unallowlisted dynamic tags directly.
        for rejected in (
            "json_error_meet_alice_at_noon",
            "json_error_demo_invalid_x",
            "json_error_987654",
            "json_error_qdrant",
            "qdrant",
            "http_200",
            "http_999",
            "http_5\uff10\uff13",
            "http_4\u0664\u0664",
        ):
            self.assertEqual(sanitize_asr_retry_reason(rejected), "", f"should reject {rejected!r}")

    def test_numeric_error_code_exact_match_and_ascii_http_tag_only(self) -> None:
        # Signed or text-suffixed numeric codes must not normalize into json_error_503
        # and mask a real allowlisted type such as rate_limit_error.
        self.assertEqual(
            _classify_http_retry_reason(
                200,
                {"error": {"code": "-503", "type": "rate_limit_error"}},
            ),
            "json_error_rate_limit_error",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": "-503"}}),
            "json_error",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": -503}}),
            "json_error",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": "503\u9519\u8bef"}}),
            "json_error",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": "\u5185\u90e8\u9519\u8bef503"}}),
            "json_error",
        )
        # Stripped exact ASCII numeric code and dotted service token normalization remain supported.
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": " 503 "}}),
            "json_error_503",
        )
        self.assertEqual(
            _classify_http_retry_reason(200, {"error": {"code": "Throttling.RateQuota"}}),
            "json_error_throttling_ratequota",
        )
        # Unicode decimal digits must be rejected in HTTP status retry tags.
        self.assertEqual(sanitize_asr_retry_reason("http_5\uff10\uff13"), "")
        self.assertEqual(sanitize_asr_retry_reason("http_4\u0664\u0664"), "")
        self.assertEqual(sanitize_asr_retry_reason("http_502", extra_secrets=("http_502",)), "")
        self.assertEqual(
            cap_asr_retry_reasons(["http_5\uff10\uff13", "http_4\u0664\u0664", "http_503"]),
            ("http_503",),
        )

        # End-to-end OpenRouter retry with code="-503" and type="rate_limit_error" records rate_limit_error.
        clock = _FakeClock(70.0)
        calls = {"n": 0}

        def _tx_neg_code(_req: HttpRequest) -> HttpResponse:
            calls["n"] += 1
            if calls["n"] == 1:
                return HttpResponse(
                    status=200,
                    headers={},
                    body=json.dumps(
                        {"error": {"code": "-503", "type": "rate_limit_error", "message": "slow down"}}
                    ).encode("utf-8"),
                )
            return HttpResponse(status=200, headers={}, body=b'{"text": "ok"}')

        cfg = Config(asr=AsrConfig(provider="openrouter", max_retries=2, timeout_sec=30.0))
        creds = ProviderCredentials(openrouter=CredentialItem("sk-or-test-key", "OPENROUTER_API_KEY"))
        prov = OpenRouterASRProvider(
            cfg,
            creds,
            env={"OPENROUTER_API_KEY": "sk-or-test-key"},
            transport=_tx_neg_code,
            clock_fn=clock,
            sleep_fn=clock.advance,
            rand_fn=lambda: 0.0,
        )
        with mock.patch("agent_voice_input.asr_providers._prepare_openrouter_stt_audio", return_value=(b"RIFF", "wav")):
            res = prov.transcribe(_make_speech_wav())
        self.assertEqual(res.retries, 1)
        self.assertEqual(res.retry_reasons, ("json_error_rate_limit_error",))

    def test_no_retry_omits_asr_retry_reasons_and_cap_enforces_limit(self) -> None:
        res_clean = AsrResult(text="hello", provider="openrouter", model="m", latency_ms=100)
        self.assertEqual(res_clean.retry_reasons, ())
        summ_clean = build_pipeline_summary(1, PipelineResult(ok=True, seq_id=1, asr=res_clean, final_text="hello"))
        self.assertNotIn("asr_retry_reasons", summ_clean)
        self.assertNotIn("asr_retries", summ_clean)

        many = [f"http_{500 + (i % 5)}" for i in range(12)]
        capped = cap_asr_retry_reasons(many)
        self.assertEqual(len(capped), MAX_ASR_RETRY_REASONS)
        self.assertEqual(capped, tuple(many[:MAX_ASR_RETRY_REASONS]))
        self.assertEqual(sanitize_asr_retry_reason("https://leak.example/x"), "")
        self.assertEqual(sanitize_asr_retry_reason("http_502"), "http_502")

    def test_doubao_asr_records_retry_reasons_on_success_and_failure(self) -> None:
        clock = _FakeClock(20.0)
        calls = {"n": 0}

        def _fake_transport(_req: HttpRequest) -> HttpResponse:
            calls["n"] += 1
            if calls["n"] == 1:
                return HttpResponse(status=503, headers={}, body=b"unavailable")
            return HttpResponse(
                status=200,
                headers={"X-Api-Status-Code": "20000000"},
                body=json.dumps({"result": {"text": "豆包识别成功"}}).encode("utf-8"),
            )

        cfg = Config(asr=AsrConfig(provider="doubao", max_retries=2, timeout_sec=30.0))
        creds = ProviderCredentials(
            doubao_app_id=CredentialItem("app123", "DOUBAO_ASR_APP_ID"),
            doubao_key=CredentialItem("doubao-secret-xyz", "DOUBAO_ASR_API_KEY"),
        )
        prov = DoubaoAsrProvider(
            cfg,
            creds,
            env={},
            transport=_fake_transport,
            clock_fn=clock,
            sleep_fn=clock.advance,
            rand_fn=lambda: 0.0,
        )
        res = prov.transcribe(_make_speech_wav())
        self.assertEqual(res.text, "豆包识别成功")
        self.assertEqual(res.retries, 1)
        self.assertEqual(res.retry_reasons, ("http_503",))

        # Final failure after repeated 503 preserves all retry reasons.
        prov_fail = DoubaoAsrProvider(
            cfg,
            creds,
            env={},
            transport=lambda _req: HttpResponse(status=503, headers={}, body=b"unavailable"),
            clock_fn=clock,
            sleep_fn=clock.advance,
            rand_fn=lambda: 0.0,
        )
        with self.assertRaises(AsrError) as cm_fail:
            prov_fail.transcribe(_make_speech_wav())
        self.assertEqual(cm_fail.exception.retries_used, 2)
        self.assertEqual(cm_fail.exception.retry_reasons, ("http_503", "http_503"))

        # Cancel during 2nd request after 503 preserves both retries_used and retry_reasons.
        tok = CancelToken()
        cancel_calls = {"n": 0}

        def _tx_cancel_on_retry(_req: HttpRequest) -> HttpResponse:
            cancel_calls["n"] += 1
            if cancel_calls["n"] == 1:
                return HttpResponse(status=503, headers={}, body=b"unavailable")
            tok.cancel("cancelled")
            raise ConnectionResetError(errno.ECONNRESET, "aborted on cancel")

        prov_cancel = DoubaoAsrProvider(
            cfg,
            creds,
            env={},
            transport=_tx_cancel_on_retry,
            clock_fn=clock,
            sleep_fn=clock.advance,
            rand_fn=lambda: 0.0,
        )
        with self.assertRaises(OperationCancelled) as cm_cancel:
            prov_cancel.transcribe(_make_speech_wav(), cancel_token=tok)
        self.assertEqual(cm_cancel.exception.retries_used, 1)
        self.assertEqual(cm_cancel.exception.retry_reasons, ("http_503",))

        # Single-chunk _transcribe_wav_chunks propagates cancelled retry_reasons to state_out.
        st_single = _Stage1State(t_total0=0.0)
        tok_s = CancelToken()
        cancel_calls_s = {"n": 0}

        def _tx_cancel_single(_req: HttpRequest) -> HttpResponse:
            cancel_calls_s["n"] += 1
            if cancel_calls_s["n"] == 1:
                return HttpResponse(status=503, headers={}, body=b"unavailable")
            tok_s.cancel("cancelled")
            raise ConnectionResetError(errno.ECONNRESET, "aborted on cancel")

        prov_single_c = DoubaoAsrProvider(
            cfg,
            creds,
            env={},
            transport=_tx_cancel_single,
            clock_fn=clock,
            sleep_fn=clock.advance,
            rand_fn=lambda: 0.0,
        )
        with self.assertRaises(OperationCancelled):
            _transcribe_wav_chunks(
                _make_speech_wav(),
                eff_asr=prov_single_c,
                asr_ctx=None,
                floor_dbfs=-50.0,
                cancel_token=tok_s,
                state_out=st_single,
            )
        self.assertEqual(st_single.asr_retries, 1)
        self.assertEqual(st_single.asr_retry_reasons, ("http_503",))

    def test_multi_chunk_aggregates_retry_reasons_in_order_and_caps_at_8(self) -> None:
        wav_two = _make_two_chunk_wav()

        class _MultiChunkStubAsr:
            provider_name = "openrouter"
            single_hop = False
            max_chunk_sec = None

            def __init__(self, per_chunk_reasons: list[tuple[str, ...]]) -> None:
                self._per_chunk = per_chunk_reasons

            def transcribe(
                self,
                wav_bytes: bytes,
                context: object = None,
                *,
                is_cancelled: object = None,
                cancel_token: object = None,
            ) -> AsrResult:
                del context, is_cancelled, cancel_token
                # Chunk 0 is shorter (~1.45s < 52KB), chunk 1 is longer (~2.05s > 58KB).
                idx = 0 if len(wav_bytes) < 55000 else 1
                reasons = self._per_chunk[idx]
                return AsrResult(
                    text=f"chunk{idx}",
                    provider="openrouter",
                    model="stt-test",
                    latency_ms=80,
                    retries=len(reasons),
                    retry_reasons=reasons,
                )

        # Case 1: 2 chunks merge their retry_reasons in chunk order and preserve them in diag.jsonl
        st = _Stage1State(t_total0=0.0)
        stub = _MultiChunkStubAsr([("http_502",), ("transport_eof", "http_429")])
        res, n_chunks, _chunk_secs = _transcribe_wav_chunks(
            wav_two,
            eff_asr=stub,  # type: ignore[arg-type]
            asr_ctx=None,
            floor_dbfs=-50.0,
            max_chunk_sec=2.0,
            state_out=st,
        )
        self.assertEqual(n_chunks, 2)
        self.assertEqual(res.retries, 3)
        self.assertEqual(res.retry_reasons, ("http_502", "transport_eof", "http_429"))
        self.assertEqual(st.asr_retry_reasons, ("http_502", "transport_eof", "http_429"))

        summ = build_pipeline_summary(1, PipelineResult(ok=True, seq_id=1, asr=res, asr_chunks=2, final_text=res.text))
        self.assertEqual(summ["asr_retries"], 3)
        self.assertEqual(summ["asr_retry_reasons"], ["http_502", "transport_eof", "http_429"])

        # Case 2: cap merged reasons across chunks at MAX_ASR_RETRY_REASONS (8)
        stub_many = _MultiChunkStubAsr(
            [
                ("http_502", "http_502", "http_503", "http_503", "http_504"),
                ("transport_eof", "transport_reset", "http_429", "http_429", "transport_timeout"),
            ]
        )
        res_many, n_many, _ = _transcribe_wav_chunks(
            wav_two,
            eff_asr=stub_many,  # type: ignore[arg-type]
            asr_ctx=None,
            floor_dbfs=-50.0,
            max_chunk_sec=2.0,
        )
        self.assertEqual(n_many, 2)
        self.assertEqual(res_many.retries, 10)
        self.assertEqual(
            res_many.retry_reasons,
            (
                "http_502",
                "http_502",
                "http_503",
                "http_503",
                "http_504",
                "transport_eof",
                "transport_reset",
                "http_429",
            ),
        )

    def test_single_chunk_failure_propagates_retry_reasons_to_state_and_exception(self) -> None:
        class _FailAsr:
            provider_name = "openrouter"
            single_hop = False
            max_chunk_sec = None

            def transcribe(self, *_args: object, **_kwargs: object) -> AsrResult:
                raise AsrError(
                    "HTTP 502 (server_error)",
                    retry_kind="transient",
                    retries_used=2,
                    retry_reason="http_502",
                    retry_reasons=("http_502", "transport_eof"),
                )

        st = _Stage1State(t_total0=0.0)
        with self.assertRaises(AsrError) as cm:
            _transcribe_wav_chunks(
                _make_speech_wav(),
                eff_asr=_FailAsr(),  # type: ignore[arg-type]
                asr_ctx=None,
                floor_dbfs=-50.0,
                state_out=st,
            )
        self.assertEqual(st.asr_retries, 2)
        self.assertEqual(st.asr_retry_reasons, ("http_502", "transport_eof"))
        self.assertEqual(getattr(cm.exception, "_asr_retry_reasons", ()), ("http_502", "transport_eof"))

    def test_multi_chunk_cancel_preserves_and_aggregates_retry_reasons(self) -> None:
        wav_two = _make_two_chunk_wav()

        # Case 1: Sibling chunk fails (1 retry) while chunk 0 is cancelled after retrying (1 retry).
        # Both chunks' retry_reasons must be aggregated in chunk order without dropping cancelled chunk.
        chunk0_started = threading.Event()

        class _SiblingCancelStubAsr:
            provider_name = "doubao"
            single_hop = False
            max_chunk_sec = None

            def transcribe(
                self,
                wav_bytes: bytes,
                context: object = None,
                *,
                is_cancelled: object = None,
                cancel_token: CancelToken | None = None,
            ) -> AsrResult:
                del context, is_cancelled
                idx = 0 if len(wav_bytes) < 55000 else 1
                if idx == 0:
                    chunk0_started.set()
                    ev = threading.Event()
                    assert cancel_token is not None
                    cancel_token.bind_event(ev)
                    try:
                        ev.wait(timeout=3.0)
                    finally:
                        cancel_token.unbind_event(ev)
                    raise OperationCancelled(
                        "sibling_failed", retries_used=1, retry_reasons=("http_503",)
                    )
                chunk0_started.wait(timeout=3.0)
                raise AsrError(
                    "HTTP 502 (server_error)",
                    retry_kind="transient",
                    retries_used=1,
                    retry_reason="http_502",
                    retry_reasons=("http_502",),
                )

        st_sib = _Stage1State(t_total0=0.0)
        with self.assertRaises(AsrError) as cm_sib:
            _transcribe_wav_chunks(
                wav_two,
                eff_asr=_SiblingCancelStubAsr(),  # type: ignore[arg-type]
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=2.0,
                state_out=st_sib,
            )
        self.assertEqual(st_sib.asr_retries, 2)
        self.assertEqual(st_sib.asr_retry_reasons, ("http_503", "http_502"))
        self.assertEqual(getattr(cm_sib.exception, "_asr_retries", 0), 2)
        self.assertEqual(getattr(cm_sib.exception, "_asr_retry_reasons", ()), ("http_503", "http_502"))

        # Case 2: Outer user cancel while both chunks already retried -> OperationCancelled carries merged reasons.
        tok = CancelToken()
        both_ready = threading.Barrier(2, timeout=3.0)

        class _OuterCancelStubAsr:
            provider_name = "doubao"
            single_hop = False
            max_chunk_sec = None

            def transcribe(
                self,
                wav_bytes: bytes,
                context: object = None,
                *,
                is_cancelled: object = None,
                cancel_token: CancelToken | None = None,
            ) -> AsrResult:
                del context, is_cancelled, cancel_token
                idx = 0 if len(wav_bytes) < 55000 else 1
                both_ready.wait()
                if idx == 1:
                    tok.cancel("cancelled")
                raise OperationCancelled(
                    "cancelled",
                    retries_used=1,
                    retry_reasons=("http_503",) if idx == 0 else ("transport_eof",),
                )

        st_outer = _Stage1State(t_total0=0.0)
        with self.assertRaises(OperationCancelled) as cm_outer:
            _transcribe_wav_chunks(
                wav_two,
                eff_asr=_OuterCancelStubAsr(),  # type: ignore[arg-type]
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=2.0,
                cancel_token=tok,
                state_out=st_outer,
            )
        self.assertEqual(cm_outer.exception.retries_used, 2)
        self.assertEqual(cm_outer.exception.retry_reasons, ("http_503", "transport_eof"))
        self.assertEqual(st_outer.asr_retries, 2)
        self.assertEqual(st_outer.asr_retry_reasons, ("http_503", "transport_eof"))


class TestRefinerLockWaitMsObservability(unittest.TestCase):
    def test_codex_cli_records_lock_wait_ms_and_preserves_refine_ms_semantics(self) -> None:
        clock = _FakeClock(1000.0)
        with tempfile.TemporaryDirectory(prefix="avi-codex-lockwait-") as td:
            td_path = Path(td)
            fake_bin = td_path / "codex"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", timeout_sec=15.0))
            ref = CodexCliRefiner(
                cfg,
                env={"CODEX_BIN": str(fake_bin)},
                runtime_dir=td_path / "rt",
                clock_fn=clock,
                sleep_fn=clock.advance,
                rand_fn=lambda: 0.0,
            )

            wait_entered = threading.Event()
            release_lock = threading.Event()
            orig_acquire_lock_until = codex_mod.acquire_lock_until

            def _controlled_acquire(lock, deadline, clock_fn, is_aborted):
                # Hold/release happens deterministically without real sleeps:
                # signal outer thread when worker lock contention begins, then wait for release.
                wait_entered.set()
                self.assertTrue(release_lock.wait(timeout=5.0), "release_lock timed out")
                return orig_acquire_lock_until(lock, deadline, clock_fn, is_aborted)

            def _fake_session(*_args, **_kwargs):
                clock.advance(0.120)
                return ("精修完成", "tid-1", 1, "gpt-6.1-terra", "low", (100, 80, 12, 0), 100, 15, "plus")

            ref._worker_lock.acquire()
            lock_held_by_main = True
            out_box: list[RefinerResult] = []
            err_box: list[BaseException] = []
            th: threading.Thread | None = None

            def _run_refine() -> None:
                try:
                    out_box.append(ref.refine("原始草稿", session_key="codex:sess-1"))
                except BaseException as exc:  # pragma: no cover - test failure capture
                    err_box.append(exc)

            try:
                with (
                    mock.patch.object(codex_mod, "inspect_codex_bin", return_value=(str(fake_bin), None)),
                    mock.patch.object(codex_mod, "acquire_lock_until", side_effect=_controlled_acquire),
                    mock.patch.object(ref, "_run_app_server_session", side_effect=_fake_session),
                ):
                    try:
                        th = threading.Thread(target=_run_refine)
                        th.start()
                        self.assertTrue(wait_entered.wait(timeout=5.0), "refine did not reach lock wait")
                        # Simulate 350ms waiting for a previous long utterance holding _worker_lock.
                        clock.advance(0.350)
                        ref._worker_lock.release()
                        lock_held_by_main = False
                        release_lock.set()
                        th.join(timeout=5.0)
                        self.assertFalse(th.is_alive(), "refine thread did not finish")
                    finally:
                        if lock_held_by_main:
                            ref._worker_lock.release()
                            lock_held_by_main = False
                        release_lock.set()
                        if th is not None and th.is_alive():
                            th.join(timeout=3.0)
            finally:
                if lock_held_by_main:
                    ref._worker_lock.release()
                    lock_held_by_main = False
                ref.close()

            self.assertEqual(err_box, [])
            self.assertEqual(len(out_box), 1)
            res = out_box[0]
            self.assertEqual(res.text, "精修完成")
            self.assertEqual(res.lock_wait_ms, 350)
            # Existing refine_ms / latency_ms semantics stay total elapsed (350 + 120 = 470ms).
            self.assertEqual(res.latency_ms, 470)

            summary = build_pipeline_summary(
                2,
                PipelineResult(ok=True, seq_id=2, refined=res, final_text=res.text),
            )
            self.assertEqual(summary["refiner_lock_wait_ms"], 350)
            self.assertEqual(summary["refine_ms"], 470)

            rt = td_path / "rt"
            append_diag_record(rt, summary)
            loaded = read_diag_history(rt, limit=5)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["refiner_lock_wait_ms"], 350)
            self.assertEqual(loaded[0]["refine_ms"], 470)

            self.assertIn("refiner_lock_wait_ms", _DIAG_NUMERIC_FIELDS)
            san = _sanitize_diag_record(loaded[0], lambda s: s)
            self.assertEqual(san["refiner_lock_wait_ms"], 350)

    def test_codex_cli_zero_lock_wait_omits_diag_field_and_timeout_fallback_records_wait(self) -> None:
        # Zero lock wait omits refiner_lock_wait_ms (matches sparse diag.jsonl convention).
        r_no_wait = RefinerResult(text="ok", provider="codex-cli", model="gpt-6.1-terra", latency_ms=110)
        self.assertEqual(r_no_wait.lock_wait_ms, 0)
        s_no_wait = build_pipeline_summary(1, PipelineResult(ok=True, seq_id=1, refined=r_no_wait, final_text="ok"))
        self.assertNotIn("refiner_lock_wait_ms", s_no_wait)

        # Lock timeout fallback records elapsed lock_wait_ms.
        clock = _FakeClock(500.0)
        with tempfile.TemporaryDirectory(prefix="avi-codex-locktmo-") as td:
            td_path = Path(td)
            fake_bin = td_path / "codex"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            cfg = Config(refiner=RefinerConfig(provider="codex-cli", timeout_sec=2.0))
            ref = CodexCliRefiner(
                cfg,
                env={"CODEX_BIN": str(fake_bin)},
                runtime_dir=td_path / "rt",
                clock_fn=clock,
                sleep_fn=clock.advance,
                rand_fn=lambda: 0.0,
            )

            def _timeout_acquire(_lock, _deadline, _clock_fn, _is_aborted):
                clock.advance(2.0)
                return "timeout"

            try:
                with (
                    mock.patch.object(codex_mod, "inspect_codex_bin", return_value=(str(fake_bin), None)),
                    mock.patch.object(codex_mod, "acquire_lock_until", side_effect=_timeout_acquire),
                ):
                    res = ref.refine("等待锁超时", session_key="codex:tmo")
            finally:
                ref.close()

            self.assertEqual(res.used_fallback, "asr_draft")
            self.assertEqual(res.lock_wait_ms, 2000)
            self.assertEqual(res.latency_ms, 2000)

    def test_agy_refiner_records_lock_wait_ms_with_preserved_latency_semantics(self) -> None:
        clock = _FakeClock(2000.0)
        with tempfile.TemporaryDirectory(prefix="avi-agy-lockwait-") as td:
            td_path = Path(td)
            fake_bin = td_path / "agy"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            cfg = Config(refiner=RefinerConfig(provider="agy", timeout_sec=15.0))
            ref = AgyRefiner(
                cfg,
                env={"AGY_BIN": str(fake_bin)},
                runtime_dir=td_path / "rt",
                clock_fn=clock,
                sleep_fn=clock.advance,
                rand_fn=lambda: 0.0,
            )

            orig_acquire = agy_mod._agy_acquire_lock_until
            calls = {"n": 0}

            def _fake_acquire(lock, deadline, clock_fn, is_aborted):
                calls["n"] += 1
                # First lock is session lock (+40ms), second is worker lock (+210ms)
                clock.advance(0.040 if calls["n"] == 1 else 0.210)
                return orig_acquire(lock, deadline, clock_fn, is_aborted)

            def _fake_acp(*_args, **_kwargs):
                clock.advance(0.090)
                return ("AGY精修", "cid-1", "gemini-3-flash", (50, 40, 8, 0), 10)

            try:
                with (
                    mock.patch.object(agy_mod, "inspect_agy_bin", return_value=(str(fake_bin), None)),
                    mock.patch.object(agy_mod, "_agy_acquire_lock_until", side_effect=_fake_acquire),
                    mock.patch.object(ref, "_run_acp_session", side_effect=_fake_acp),
                ):
                    res = ref.refine("草稿", session_key="agy:sess-1")
            finally:
                ref.close()

            self.assertEqual(res.text, "AGY精修")
            self.assertEqual(res.lock_wait_ms, 250)
            self.assertEqual(res.latency_ms, 340)

    def test_daemon_cancel_during_refiner_lock_wait_preserves_lock_wait_ms(self) -> None:
        class _MiniPlatform:
            def get_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat")

            def is_allowed_terminal(self, _win: ForegroundWindow) -> bool:
                return False

            def deliver_text(self, *_args: object, **_kwargs: object) -> PasteOutcome:
                return PasteOutcome(pasted=False, clipboard=False, reason="cancelled")

            def show_hud(self, *_args: object, **_kwargs: object) -> None:
                return None

            def beep(self, *_args: object, **_kwargs: object) -> None:
                return None

            def close(self, **_kwargs: object) -> None:
                return None

        class _StubAsr:
            provider_name = "openrouter"
            single_hop = False
            max_chunk_sec = None

            def transcribe(self, *_args: object, **_kwargs: object) -> AsrResult:
                return AsrResult(text="测试锁等待取消", provider="openrouter", model="stt", latency_ms=25)

        class _CancelLockWaitRefiner(BaseRefiner):
            provider_name = "codex-cli"

            def refine(self, draft: object, **_kwargs: object) -> RefinerResult:
                tok = _kwargs.get("cancel_token")
                if isinstance(tok, CancelToken):
                    tok.cancel("cancelled")
                return RefinerResult(
                    text="",
                    provider="codex-cli",
                    model="gpt-6.1-terra",
                    latency_ms=140,
                    used_fallback="cancelled",
                    lock_wait_ms=140,
                )

        with tempfile.TemporaryDirectory(prefix="avi-daemon-cancel-lw-") as td:
            rt = Path(td) / "rt"
            rt.mkdir(parents=True, exist_ok=True)
            cfg = Config(refiner=RefinerConfig(provider="codex-cli"))
            env = {
                "AGENT_VOICE_INPUT_HOME": str(Path(td) / "home"),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
            }
            ref = _CancelLockWaitRefiner()
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                platform=_MiniPlatform(),
                asr_provider=_StubAsr(),
                refiner=ref,
                runtime_dir=rt,
            )
            try:
                task = _QueuedUtterance(
                    seq_id=1,
                    raw_wav=_make_speech_wav(),
                    origin_win=ForegroundWindow(hwnd=1, process="WeChat", bundle_id="com.tencent.xinWeChat", title="Chat"),
                    audio_source="live",
                )
                with daemon._commit_cv:
                    daemon._pipeline_tasks.append(task)
                daemon.run_utterance(task)
                last = daemon.last_result or {}
                self.assertFalse(last.get("ok"))
                self.assertEqual(last.get("skipped_reason"), "cancelled")
                self.assertEqual(last.get("refiner_lock_wait_ms"), 140)
                self.assertEqual(last.get("refine_ms"), 140)
                self.assertEqual(last.get("refiner_provider"), "codex-cli")
                self.assertFalse(last.get("pasted"))

                diag_rows = read_diag_history(rt, limit=5)
                self.assertEqual(len(diag_rows), 1)
                self.assertEqual(diag_rows[0]["skipped_reason"], "cancelled")
                self.assertEqual(diag_rows[0]["refiner_lock_wait_ms"], 140)
                self.assertEqual(diag_rows[0]["refine_ms"], 140)

                # Also verify finalize_commit_slot_outcome directly preserves ref_res lock_wait_ms on cancel.
                st2 = _Stage1State(
                    t_total0=0.0,
                    asr_res=AsrResult(text="草稿", provider="openrouter", model="stt", latency_ms=20),
                    ref_res=RefinerResult(
                        text="",
                        provider="agy",
                        model="gemini-3-flash",
                        latency_ms=180,
                        used_fallback="cancelled",
                        lock_wait_ms=180,
                    ),
                )
                task2 = _QueuedUtterance(
                    seq_id=2,
                    raw_wav=_make_speech_wav(),
                    origin_win=ForegroundWindow(),
                    audio_source="live",
                )
                task2.cancel_token.cancel("cancelled")
                outcome = finalize_commit_slot_outcome(
                    task=task2,
                    st=st2,
                    slot_exc=None,
                    stage2_ref_res=st2.ref_res,
                    stop_evt=threading.Event(),
                    platform=_MiniPlatform(),
                    tracker=daemon.tracker,
                    env=env,
                    asr_provider=_StubAsr(),
                    refiner=ref,
                    redact_fn=lambda e: str(e),
                    summarize_fn=lambda r: build_pipeline_summary(2, r),
                    stash_fn=lambda: "",
                    deliver_fn=lambda *_a: PasteOutcome(pasted=False, clipboard=False, reason="cancelled"),
                )
                self.assertIsNotNone(outcome)
                assert outcome is not None
                self.assertEqual(outcome[0]["skipped_reason"], "cancelled")
                self.assertEqual(outcome[0]["refiner_lock_wait_ms"], 180)
                self.assertEqual(outcome[0]["refine_ms"], 180)
            finally:
                daemon.stop()
                ref.close()

    def test_diagnose_sanitize_filters_invalid_asr_retry_reasons(self) -> None:
        secret = "sk_secret_token_999"
        raw = {
            "seq_id": 9,
            "ok": True,
            "refiner_lock_wait_ms": 420,
            "asr_retry_reasons": [
                "http_502",
                "https://openrouter.ai/api/v1",
                secret,
                "json_error_meet_alice_at_noon",
                "json_error_demo_invalid_x",
                "json_error_987654",
                "qdrant",
                "bad space tag",
                "x" * 50,
                123,
                "transport_eof",
                "json_error_503",
                "http_429",
                "transport_reset",
                "transport_timeout",
                "http_500",
                "http_504",
                "http_520",
                "http_522",
            ],
        }
        clean = _sanitize_diag_record(raw, lambda s: s.replace(secret, "[REDACTED]"))
        self.assertEqual(clean["refiner_lock_wait_ms"], 420)
        self.assertEqual(
            clean["asr_retry_reasons"],
            [
                "http_502",
                "transport_eof",
                "json_error_503",
                "http_429",
                "transport_reset",
                "transport_timeout",
                "http_500",
                "http_504",
            ],
        )
        # All-invalid retry reasons are dropped sparsely.
        clean_empty = _sanitize_diag_record(
            {
                "seq_id": 10,
                "ok": True,
                "asr_retry_reasons": [
                    "json_error_meet_alice_at_noon",
                    "json_error_demo_invalid_x",
                    "json_error_123456",
                    "http_5\uff10\uff13",
                    "http_4\u0664\u0664",
                ],
            },
            lambda s: s,
        )
        self.assertNotIn("asr_retry_reasons", clean_empty)

    def test_diag_history_and_status_history_json_sanitize_legacy_dynamic_reasons(self) -> None:
        with tempfile.TemporaryDirectory(prefix="avi-status-hist-san-") as td:
            rt = Path(td) / "rt"
            rt.mkdir(parents=True, exist_ok=True)
            home = Path(td) / "home"
            home.mkdir(parents=True, exist_ok=True)
            append_diag_record(
                rt,
                {
                    "id": "u-legacy-mixed",
                    "seq_id": 1,
                    "ok": True,
                    "asr_retry_reasons": [
                        "json_error_meet_alice_at_noon",
                        "http_5\uff10\uff13",
                        "http_503",
                    ],
                    "inline_hotword_reasons": [
                        "secret_blocked",
                        "legacy_free_text_leak",
                        "secret_blocked",
                    ],
                },
            )
            append_diag_record(
                rt,
                {
                    "id": "u-legacy-all-bad",
                    "seq_id": 2,
                    "ok": True,
                    "asr_retry_reasons": ["json_error_meet_alice_at_noon", "http_4\u0664\u0664"],
                    "inline_hotword_reasons": ["not_in_allowlist"],
                },
            )
            append_diag_record(
                rt,
                {
                    "id": "u-legacy-non-list",
                    "seq_id": 3,
                    "ok": True,
                    "asr_retry_reasons": "json_error_meet_alice_at_noon",
                    "inline_hotword_reasons": "bad_scalar",
                },
            )

            # 1) read_diag_history sanitizes legacy dynamic tags and drops empty/non-list fields.
            rows = read_diag_history(rt, limit=10)
            self.assertEqual([r["id"] for r in rows], ["u-legacy-mixed", "u-legacy-all-bad", "u-legacy-non-list"])
            self.assertEqual(rows[0]["asr_retry_reasons"], ["http_503"])
            self.assertEqual(rows[0]["inline_hotword_reasons"], ["secret_blocked"])
            self.assertNotIn("asr_retry_reasons", rows[1])
            self.assertNotIn("inline_hotword_reasons", rows[1])
            self.assertNotIn("asr_retry_reasons", rows[2])
            self.assertNotIn("inline_hotword_reasons", rows[2])

            # 2) Online build_daemon_status_response sanitizes disk history, fallback last_result,
            #    explicit last_result, and in-memory recent_results consistently.
            pipeline_snap = {"asr": {"provider": "openrouter"}, "refiner": {"provider": "none"}}
            resp_fallback = build_daemon_status_response(
                runtime_dir=rt,
                req={"cmd": "status", "history": 5},
                build_id="deadbeef1234",
                state="idle",
                seq_id=3,
                pending_count=0,
                active_pipeline=pipeline_snap,
                resolved_refiner_provider="none",
                shim_ok=True,
                shim_error="",
                last_result={},
                remote_hosts=None,
                mem_recent_results=[],
            )
            self.assertEqual(resp_fallback["recent_results"][0]["asr_retry_reasons"], ["http_503"])
            self.assertEqual(resp_fallback["recent_results"][0]["inline_hotword_reasons"], ["secret_blocked"])
            self.assertNotIn("asr_retry_reasons", resp_fallback["recent_results"][1])
            self.assertNotIn("asr_retry_reasons", resp_fallback["last_result"])
            self.assertNotIn("inline_hotword_reasons", resp_fallback["last_result"])

            resp_explicit = build_daemon_status_response(
                runtime_dir=rt,
                req={"cmd": "status", "history": 5},
                build_id="deadbeef1234",
                state="idle",
                seq_id=4,
                pending_count=0,
                active_pipeline=pipeline_snap,
                resolved_refiner_provider="none",
                shim_ok=True,
                shim_error="",
                last_result={
                    "id": "u-mem-4",
                    "seq_id": 4,
                    "ok": True,
                    "asr_retry_reasons": ["json_error_meet_alice_at_noon", "http_502"],
                    "inline_hotword_reasons": ["ungrounded", "free_text"],
                },
                remote_hosts=None,
                mem_recent_results=[
                    {
                        "id": "u-mem-4",
                        "seq_id": 4,
                        "ok": True,
                        "asr_retry_reasons": ["json_error_meet_alice_at_noon", "http_502"],
                        "inline_hotword_reasons": ["ungrounded", "free_text"],
                    }
                ],
            )
            self.assertEqual(resp_explicit["last_result"]["asr_retry_reasons"], ["http_502"])
            self.assertEqual(resp_explicit["last_result"]["inline_hotword_reasons"], ["ungrounded"])
            self.assertEqual(resp_explicit["recent_results"][-1]["asr_retry_reasons"], ["http_502"])
            self.assertEqual(resp_explicit["recent_results"][-1]["inline_hotword_reasons"], ["ungrounded"])

            # 3) Offline CLI `status --history 5 --json` matches diagnose allowlist semantics.
            buf = io.StringIO()
            env = {
                "AGENT_VOICE_INPUT_HOME": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AGENT_VOICE_INPUT_CONFIG": "",
            }
            with (
                mock.patch.dict("os.environ", env, clear=False),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                redirect_stdout(buf),
            ):
                rc = cli_main(["status", "--history", "5", "--json"])
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["recent_results"][0]["asr_retry_reasons"], ["http_503"])
            self.assertEqual(payload["recent_results"][0]["inline_hotword_reasons"], ["secret_blocked"])
            self.assertNotIn("asr_retry_reasons", payload["recent_results"][1])
            self.assertNotIn("asr_retry_reasons", payload["last_result"])
            self.assertNotIn("json_error_meet_alice_at_noon", buf.getvalue())
            self.assertNotIn("legacy_free_text_leak", buf.getvalue())

    def test_asr_chunk_ms_single_concurrent_serial_failure_and_diagnose_allowlist(self) -> None:
        import agent_voice_input.daemon_pipeline as dp_mod
        from agent_voice_input.audio_proc import inspect_wav_chunks

        # 1. Single-chunk recording -> deterministic 1-element asr_chunk_ms via injected fake clock
        single_clock = _FakeClock(10.0)

        class _SingleStub:
            provider_name = "openrouter"
            max_chunk_sec = None

            def transcribe(self, _wav: bytes, **_kw: object) -> AsrResult:
                single_clock.advance(0.015)
                return AsrResult(text="single", provider="openrouter", model="stt", latency_ms=15)

        st_single = _Stage1State(t_total0=single_clock())
        res_single, cnt_single, secs_single = _transcribe_wav_chunks(
            _make_speech_wav(1.0),
            eff_asr=_SingleStub(),  # type: ignore[arg-type]
            asr_ctx=None,
            floor_dbfs=-50.0,
            max_chunk_sec=None,
            state_out=st_single,
            clock_fn=single_clock,
        )
        self.assertEqual(cnt_single, 1)
        self.assertEqual(secs_single, ())
        self.assertEqual(res_single.chunk_ms, (15,))
        self.assertEqual(st_single.asr_chunk_ms, (15,))

        # 1b. Single-chunk OperationCancelled attaches _asr_chunk_ms consistently on exception & state
        cancel_single_clock = _FakeClock(20.0)

        class _SingleCancelStub:
            provider_name = "openrouter"
            max_chunk_sec = None

            def transcribe(self, _wav: bytes, **_kw: object) -> AsrResult:
                cancel_single_clock.advance(0.017)
                raise OperationCancelled("cancelled")

        st_single_cancel = _Stage1State(t_total0=cancel_single_clock())
        with self.assertRaises(OperationCancelled) as cm_single_cancel:
            _transcribe_wav_chunks(
                _make_speech_wav(1.0),
                eff_asr=_SingleCancelStub(),  # type: ignore[arg-type]
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=None,
                state_out=st_single_cancel,
                clock_fn=cancel_single_clock,
            )
        self.assertEqual(st_single_cancel.asr_chunk_ms, (17,))
        self.assertEqual(getattr(cm_single_cancel.exception, "_asr_chunk_ms", ()), (17,))

        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp) / "rt"
            rt.mkdir()
            summ_single = build_pipeline_summary(
                1,
                PipelineResult(
                    ok=True,
                    seq_id=1,
                    asr=res_single,
                    asr_chunks=1,
                    asr_chunk_ms=st_single.asr_chunk_ms,
                    final_text="single",
                ),
            )
            self.assertEqual(summ_single["asr_chunk_ms"], [15])
            append_diag_record(rt, summ_single)

            # 2. Multi-chunk 2-way concurrent: identify chunks by WAV byte length, synchronize
            #    via Barrier + post-return clock hook (zero sleeps, zero wall-clock margin) so
            #    chunk 1 finishes & records 15ms BEFORE chunk 0 finishes & records 85ms, yet
            #    asr_chunk_ms preserves chunk index order (85, 15).
            two_wav = _make_two_chunk_wav()
            two_infos = inspect_wav_chunks(two_wav, max_chunk_sec=2.0, floor_dbfs=-50.0)
            self.assertEqual(len(two_infos), 2)
            chunk0_len = len(two_infos[0].wav_bytes)
            chunk1_len = len(two_infos[1].wav_bytes)
            self.assertNotEqual(chunk0_len, chunk1_len)

            conc_clock = _FakeClock(100.0)
            both_entered = threading.Barrier(2, timeout=2.0)
            chunk1_returning = threading.Event()
            chunk1_timed = threading.Event()
            chunk1_tid_box: list[int] = []
            seen_conc_lens: list[int] = []
            seen_conc_lock = threading.Lock()

            def _conc_clock_fn() -> float:
                val = conc_clock()
                if (
                    chunk1_returning.is_set()
                    and chunk1_tid_box
                    and threading.get_ident() == chunk1_tid_box[0]
                ):
                    chunk1_timed.set()
                return val

            class _OutOfOrderConcurrentStub:
                provider_name = "openrouter"
                max_chunk_sec = None

                def transcribe(self, wav: bytes, **_kw: object) -> AsrResult:
                    with seen_conc_lock:
                        seen_conc_lens.append(len(wav))
                    both_entered.wait()
                    if len(wav) == chunk0_len:
                        if not chunk1_timed.wait(timeout=2.0):
                            raise AssertionError("chunk 1 did not finish recording elapsed ms")
                        conc_clock.advance(0.070)
                        return AsrResult(text="first", provider="openrouter", model="stt", latency_ms=85)
                    if len(wav) != chunk1_len:
                        raise AssertionError(f"unexpected chunk len {len(wav)} != {chunk1_len}")
                    chunk1_tid_box.append(threading.get_ident())
                    conc_clock.advance(0.015)
                    chunk1_returning.set()
                    return AsrResult(text="second", provider="openrouter", model="stt", latency_ms=15)

            st_conc = _Stage1State(t_total0=conc_clock())
            res_conc, cnt_conc, _ = _transcribe_wav_chunks(
                two_wav,
                eff_asr=_OutOfOrderConcurrentStub(),  # type: ignore[arg-type]
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=2.0,
                state_out=st_conc,
                clock_fn=_conc_clock_fn,
            )
            self.assertEqual(set(seen_conc_lens), {chunk0_len, chunk1_len})
            self.assertEqual(cnt_conc, 2)
            self.assertEqual(res_conc.chunk_ms, (85, 15))
            self.assertEqual(st_conc.asr_chunk_ms, (85, 15))

            summ_conc = build_pipeline_summary(
                2,
                PipelineResult(
                    ok=True,
                    seq_id=2,
                    asr=res_conc,
                    asr_chunks=2,
                    asr_chunk_secs=(1.5, 2.0),
                    asr_chunk_ms=st_conc.asr_chunk_ms,
                    final_text="first second",
                ),
            )
            self.assertEqual(summ_conc["asr_chunk_ms"], [85, 15])
            append_diag_record(rt, summ_conc)

            # 3. Serial multi-chunk (max_chunk_concurrency=1) preserves exact index order
            ser_clock = _FakeClock(200.0)

            class _SerialStub:
                provider_name = "codex-cli"
                max_chunk_sec = None
                max_chunk_concurrency = 1

                def transcribe(self, wav: bytes, **_kw: object) -> AsrResult:
                    if len(wav) == chunk0_len:
                        ser_clock.advance(0.012)
                        return AsrResult(text="s0", provider="codex-cli", model="gpt-6.3-astra", latency_ms=12)
                    if len(wav) != chunk1_len:
                        raise AssertionError(f"unexpected chunk len {len(wav)} != {chunk1_len}")
                    ser_clock.advance(0.045)
                    return AsrResult(text="s1", provider="codex-cli", model="gpt-6.3-astra", latency_ms=45)

            res_ser, cnt_ser, _ = _transcribe_wav_chunks(
                two_wav,
                eff_asr=_SerialStub(),  # type: ignore[arg-type]
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=2.0,
                clock_fn=ser_clock,
            )
            self.assertEqual(cnt_ser, 2)
            self.assertEqual(res_ser.chunk_ms, (12, 45))

            # 4. Serial failure on chunk 0 records only the 1 dispatched chunk (not skipped chunk 1)
            fail_clock = _FakeClock(300.0)

            class _FailFirstSerialStub:
                provider_name = "codex-cli"
                max_chunk_sec = None
                max_chunk_concurrency = 1

                def transcribe(self, _wav: bytes, **_kw: object) -> AsrResult:
                    fail_clock.advance(0.025)
                    raise AsrError("boom", retry_kind="never")

            st_fail = _Stage1State(t_total0=fail_clock())
            with self.assertRaises(AsrError) as cm_fail:
                _transcribe_wav_chunks(
                    two_wav,
                    eff_asr=_FailFirstSerialStub(),  # type: ignore[arg-type]
                    asr_ctx=None,
                    floor_dbfs=-50.0,
                    max_chunk_sec=2.0,
                    state_out=st_fail,
                    clock_fn=fail_clock,
                )
            self.assertEqual(st_fail.asr_chunk_ms, (25,))
            self.assertEqual(getattr(cm_fail.exception, "_asr_chunk_ms", ()), (25,))

            # 4b. 2-way concurrent failure where chunk 1 fails fast and chunk 0 exceeds the abort
            #     grace window -> asr_chunk_ms preserves [chunk0_wait_ms, chunk1_ms] in chunk order
            #     without dropping chunk 0, and exception + _Stage1State share the exact snapshot.
            main_tid = threading.get_ident()
            grace_fail_clock = _FakeClock(400.0)
            fail_barrier = threading.Barrier(2, timeout=2.0)
            fail1_raising = threading.Event()
            fail1_timed = threading.Event()
            fail1_tid_box: list[int] = []
            release_slow0 = threading.Event()
            slow0_exited = threading.Event()

            def _grace_fail_clock_fn() -> float:
                tid = threading.get_ident()
                if tid == main_tid and fail1_timed.is_set():
                    with grace_fail_clock._lock:
                        grace_fail_clock.now = 400.260
                    return 400.260
                val = grace_fail_clock()
                if fail1_raising.is_set() and fail1_tid_box and tid == fail1_tid_box[0]:
                    fail1_timed.set()
                return val

            class _Slow0Fail1ConcurrentStub:
                provider_name = "openrouter"
                max_chunk_sec = None

                def transcribe(self, wav: bytes, **_kw: object) -> AsrResult:
                    fail_barrier.wait()
                    if len(wav) == chunk0_len:
                        try:
                            release_slow0.wait(timeout=10.0)
                        finally:
                            slow0_exited.set()
                        return AsrResult(text="late", provider="openrouter", model="stt", latency_ms=300)
                    fail1_tid_box.append(threading.get_ident())
                    grace_fail_clock.advance(0.010)
                    fail1_raising.set()
                    raise AsrError("chunk1 fast boom", retry_kind="never")

            st_grace_fail = _Stage1State(t_total0=grace_fail_clock())
            try:
                with mock.patch.object(dp_mod, "ASR_CHUNK_ABORT_GRACE_SEC", 0.02):
                    with self.assertRaises(AsrError) as cm_grace_fail:
                        _transcribe_wav_chunks(
                            two_wav,
                            eff_asr=_Slow0Fail1ConcurrentStub(),  # type: ignore[arg-type]
                            asr_ctx=None,
                            floor_dbfs=-50.0,
                            max_chunk_sec=2.0,
                            state_out=st_grace_fail,
                            clock_fn=_grace_fail_clock_fn,
                        )
                self.assertEqual(st_grace_fail.asr_chunk_ms, (260, 10))
                self.assertEqual(getattr(cm_grace_fail.exception, "_asr_chunk_ms", ()), (260, 10))
            finally:
                release_slow0.set()
                self.assertTrue(slow0_exited.wait(timeout=2.0))

            # 4c. 2-way concurrent outer cancel where chunk 1 exits immediately and chunk 0 exceeds
            #     the abort grace window -> asr_chunk_ms preserves [chunk0_wait_ms, chunk1_ms] on
            #     BOTH _Stage1State and OperationCancelled._asr_chunk_ms.
            grace_cancel_clock = _FakeClock(500.0)
            cancel_barrier = threading.Barrier(2, timeout=2.0)
            cancel1_raising = threading.Event()
            cancel1_timed = threading.Event()
            cancel1_tid_box: list[int] = []
            release_cancel0 = threading.Event()
            cancel0_exited = threading.Event()
            outer_cancel_tok = CancelToken()

            def _grace_cancel_clock_fn() -> float:
                tid = threading.get_ident()
                if tid == main_tid and cancel1_timed.is_set():
                    with grace_cancel_clock._lock:
                        grace_cancel_clock.now = 500.260
                    return 500.260
                val = grace_cancel_clock()
                if cancel1_raising.is_set() and cancel1_tid_box and tid == cancel1_tid_box[0]:
                    cancel1_timed.set()
                return val

            class _Slow0CancelConcurrentStub:
                provider_name = "openrouter"
                max_chunk_sec = None

                def transcribe(self, wav: bytes, **_kw: object) -> AsrResult:
                    cancel_barrier.wait()
                    if len(wav) == chunk0_len:
                        try:
                            release_cancel0.wait(timeout=10.0)
                        finally:
                            cancel0_exited.set()
                        return AsrResult(text="late", provider="openrouter", model="stt", latency_ms=300)
                    cancel1_tid_box.append(threading.get_ident())
                    grace_cancel_clock.advance(0.008)
                    cancel1_raising.set()
                    outer_cancel_tok.cancel("cancelled")
                    raise OperationCancelled("cancelled")

            st_grace_cancel = _Stage1State(t_total0=grace_cancel_clock())
            try:
                with mock.patch.object(dp_mod, "ASR_CHUNK_ABORT_GRACE_SEC", 0.02):
                    with self.assertRaises(OperationCancelled) as cm_grace_cancel:
                        _transcribe_wav_chunks(
                            two_wav,
                            eff_asr=_Slow0CancelConcurrentStub(),  # type: ignore[arg-type]
                            asr_ctx=None,
                            floor_dbfs=-50.0,
                            max_chunk_sec=2.0,
                            cancel_token=outer_cancel_tok,
                            state_out=st_grace_cancel,
                            clock_fn=_grace_cancel_clock_fn,
                        )
                self.assertEqual(st_grace_cancel.asr_chunk_ms, (260, 8))
                self.assertEqual(getattr(cm_grace_cancel.exception, "_asr_chunk_ms", ()), (260, 8))
            finally:
                release_cancel0.set()
                self.assertTrue(cancel0_exited.wait(timeout=2.0))

            # 5. Empty chunk_ms omitted from build_pipeline_summary; diag.jsonl round-trip intact
            summ_empty = build_pipeline_summary(
                3, PipelineResult(ok=False, seq_id=3, skipped_reason="too_short")
            )
            self.assertNotIn("asr_chunk_ms", summ_empty)

            rows = read_diag_history(rt, limit=5)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["asr_chunk_ms"], [15])
            self.assertEqual(rows[1]["asr_chunk_ms"], [85, 15])

            # 6. diagnose._sanitize_diag_record allowlist keeps non-negative ints and drops invalid entries
            san = _sanitize_diag_record(
                {"asr_chunk_ms": [120, True, False, -5, "bad", 3.5, 450]},
                lambda s: s,
            )
            self.assertEqual(san["asr_chunk_ms"], [120, 0, 450])
            san_empty = _sanitize_diag_record({"asr_chunk_ms": [True, "x"]}, lambda s: s)
            self.assertNotIn("asr_chunk_ms", san_empty)


class TestSparseRefinerFastAndSessionInitDiag(unittest.TestCase):
    def test_refiner_fast_sparse_contract_across_providers_fallbacks_and_chunks(self) -> None:
        # 1. OpenAIResponsesRefiner: official openai fast=True sets used_fast=True;
        #    fast=False, allow_fast=False, non-official base_url, and fallback all stay False.
        sse_ok = (
            b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"OK."}\n\n'
            b'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed",'
            b'"usage":{"input_tokens":10,"input_tokens_details":{"cached_tokens":5},"output_tokens":2}}}\n\n'
        )
        cfg_fast = Config(refiner=RefinerConfig(provider="openai", model="gpt-6.1-terra", fast=True))
        env_key = {"OPENAI_API_KEY": "sk-" + ("a" * 24)}
        ref_fast = OpenAIResponsesRefiner(
            cfg_fast,
            env=env_key,
            transport=lambda _req: HttpResponse(status=200, headers={"content-type": "text/event-stream"}, body=sse_ok),
        )
        try:
            r_ok = ref_fast.refine("测试快模式", allow_fast=True)
            self.assertEqual(r_ok.used_fallback, "")
            self.assertTrue(r_ok.used_fast)
            s_ok = build_pipeline_summary(1, PipelineResult(ok=True, seq_id=1, refined=r_ok, final_text=r_ok.text))
            self.assertIs(s_ok.get("refiner_fast"), True)

            # allow_fast=False (selftest_wav / probe_route / transcribe) MUST stay False & omitted
            r_no_allow = ref_fast.refine("测试探活", allow_fast=False)
            self.assertFalse(r_no_allow.used_fast)
            s_no_allow = build_pipeline_summary(
                2, PipelineResult(ok=True, seq_id=2, refined=r_no_allow, final_text=r_no_allow.text)
            )
            self.assertNotIn("refiner_fast", s_no_allow)
        finally:
            ref_fast.close()

        # Fallback to asr_draft MUST force used_fast=False even when fast=True
        ref_fail = OpenAIResponsesRefiner(
            Config(refiner=RefinerConfig(provider="openai", model="gpt-6.1-terra", fast=True, max_retries=0)),
            env=env_key,
            transport=lambda _req: HttpResponse(
                status=400, headers={"content-type": "application/json"}, body=b'{"error":{"message":"bad"}}'
            ),
        )
        try:
            r_fb = ref_fail.refine("测试降级", allow_fast=True)
            self.assertEqual(r_fb.used_fallback, "asr_draft")
            self.assertFalse(r_fb.used_fast)
            s_fb = build_pipeline_summary(3, PipelineResult(ok=True, seq_id=3, refined=r_fb, final_text=r_fb.text))
            self.assertNotIn("refiner_fast", s_fb)
        finally:
            ref_fail.close()

        # Non-official base_url MUST NOT set service_tier or used_fast
        ref_third = OpenAIResponsesRefiner(
            Config(
                refiner=RefinerConfig(
                    provider="openai",
                    model="gpt-6.1-terra",
                    api="responses",
                    base_url="https://proxy.example.test/v1",
                    fast=True,
                )
            ),
            env=env_key,
            transport=lambda _req: HttpResponse(status=200, headers={"content-type": "text/event-stream"}, body=sse_ok),
        )
        try:
            r_third = ref_third.refine("第三方端点", allow_fast=True)
            self.assertEqual(r_third.used_fallback, "")
            self.assertFalse(r_third.used_fast)
            s_third = build_pipeline_summary(4, PipelineResult(ok=True, seq_id=4, refined=r_third, final_text=r_third.text))
            self.assertNotIn("refiner_fast", s_third)
        finally:
            ref_third.close()

        # 2. Single-hop passthrough & forced two-stage override
        sh_asr = AsrResult(
            text="单跳完成",
            provider="codex-cli",
            model="gpt-6.3-astra",
            latency_ms=800,
            is_single_hop_refined=True,
            used_fast=True,
            session_init_ms=260,
        )
        r_noop = NoopRefiner().refine(sh_asr)
        self.assertEqual(r_noop.used_fallback, "single_hop_passthrough")
        self.assertTrue(r_noop.used_fast)
        self.assertEqual(r_noop.session_init_ms, 260)
        s_sh = build_pipeline_summary(5, PipelineResult(ok=True, seq_id=5, asr=sh_asr, refined=r_noop, final_text=r_noop.text))
        self.assertIs(s_sh.get("refiner_fast"), True)
        self.assertEqual(s_sh.get("refiner_session_init_ms"), 260)

        # Forced Stage 2 non-fast refiner overrides Stage 1 used_fast=True
        r_stage2_slow = RefinerResult(text="二段精修", provider="agy", model="gemini-helium", latency_ms=500, used_fast=False)
        s_forced = build_pipeline_summary(
            6, PipelineResult(ok=True, seq_id=6, asr=sh_asr, refined=r_stage2_slow, final_text=r_stage2_slow.text)
        )
        self.assertNotIn("refiner_fast", s_forced)
        self.assertNotIn("refiner_session_init_ms", s_forced)

        # 3. Multi-chunk single-hop aggregation: all(used_fast) & sum(session_init_ms)
        two_wav = _make_speech_wav(2.2) + b""
        # Build a 4.4s wav with middle pause so max_chunk_sec=2.5 splits into 2 chunks
        sr = 16000
        speech = [4000 if (i // 16) % 2 == 0 else -4000 for i in range(int(sr * 1.8))]
        pause = [0] * int(sr * 0.6)
        two_chunk_wav = pack_pcm16_mono_wav(speech + pause + speech, sample_rate=sr)

        class _MultiChunkFastStub:
            provider_name = "codex-cli"
            max_chunk_concurrency = 1
            single_hop = True

            def __init__(self, flags: list[bool], sess_ms: list[int]) -> None:
                self._flags = list(flags)
                self._sess_ms = list(sess_ms)
                self._idx = 0

            def transcribe(self, _wav: bytes, **_kw: object) -> AsrResult:
                i = self._idx
                self._idx += 1
                return AsrResult(
                    text=f"chunk{i}",
                    provider="codex-cli",
                    model="gpt-6.3-astra",
                    latency_ms=100,
                    is_single_hop_refined=True,
                    used_fast=self._flags[i],
                    session_init_ms=self._sess_ms[i],
                )

        res_all, n_all, _ = _transcribe_wav_chunks(
            two_chunk_wav,
            eff_asr=_MultiChunkFastStub([True, True], [180, 40]),  # type: ignore[arg-type]
            asr_ctx=None,
            floor_dbfs=-50.0,
            max_chunk_sec=2.5,
        )
        self.assertEqual(n_all, 2)
        self.assertTrue(res_all.used_fast)
        self.assertEqual(res_all.session_init_ms, 220)

        res_mixed, n_mixed, _ = _transcribe_wav_chunks(
            two_chunk_wav,
            eff_asr=_MultiChunkFastStub([True, False], [150, 0]),  # type: ignore[arg-type]
            asr_ctx=None,
            floor_dbfs=-50.0,
            max_chunk_sec=2.5,
        )
        self.assertEqual(n_mixed, 2)
        self.assertFalse(res_mixed.used_fast)
        self.assertEqual(res_mixed.session_init_ms, 150)

        # 4. [archive] 16-field contract strictly untouched
        arch_rec = _build_transcript_archive_record(
            PipelineResult(ok=True, seq_id=7, asr=sh_asr, refined=r_noop, final_text="单跳完成"),
            utterance_id="utt-arch-1",
            ts_iso="2026-12-31T10:00:00+08:00",
        )
        self.assertEqual(len(arch_rec), 16)
        self.assertNotIn("refiner_fast", arch_rec)
        self.assertNotIn("refiner_session_init_ms", arch_rec)

    def test_refiner_fast_gated_off_on_post_inference_cancel_empty_partial_and_draft_backfill(self) -> None:
        from agent_voice_input.diagnose import summarize_diag_records
        from agent_voice_input.inline_hotwords import InlineHotwordOp, InlineHotwordParseResult

        # 1. Post-inference cancellation (both two-stage and single-hop) omits refiner_fast
        #    while preserving refiner_session_init_ms.
        ref_fast_done = RefinerResult(
            text="精修完成",
            provider="codex-cli",
            model="gpt-6.1-terra",
            latency_ms=600,
            used_fast=True,
            session_init_ms=215,
        )
        s_cancel_2stage = build_pipeline_summary(
            10,
            PipelineResult(
                ok=False,
                seq_id=10,
                skipped_reason="cancelled",
                refined=ref_fast_done,
            ),
        )
        self.assertNotIn("refiner_fast", s_cancel_2stage)
        self.assertEqual(s_cancel_2stage.get("refiner_session_init_ms"), 215)

        sh_fast_done = AsrResult(
            text="单跳完成",
            provider="codex-cli",
            model="gpt-6.3-astra",
            latency_ms=700,
            is_single_hop_refined=True,
            used_fast=True,
            session_init_ms=305,
        )
        s_cancel_1hop = build_pipeline_summary(
            11,
            PipelineResult(
                ok=False,
                seq_id=11,
                skipped_reason="cancelled",
                asr=sh_fast_done,
                refined=None,
            ),
        )
        self.assertNotIn("refiner_fast", s_cancel_1hop)
        self.assertEqual(s_cancel_1hop.get("refiner_session_init_ms"), 305)

        # Real VoiceInputDaemon._finalize_cancelled_task with completed stage2 ref_res & single-hop asr_res
        with tempfile.TemporaryDirectory(prefix="avi-cancel-fast-") as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            d = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env={"HOME": td},
                runtime_dir=rt,
                platform=mock.MagicMock(
                    get_foreground_window=mock.MagicMock(return_value=ForegroundWindow()),
                    deliver_text=mock.MagicMock(return_value=PasteOutcome(True, False, "ok")),
                ),
                asr_provider=mock.MagicMock(provider_name="codex-cli", single_hop=True),
                refiner=NoopRefiner(),
            )
            try:
                tok1 = CancelToken()
                tok1.cancel("cancelled")
                st1 = _Stage1State(t_total0=0.0, asr_res=sh_fast_done, ref_res=ref_fast_done)
                task1 = _QueuedUtterance(
                    seq_id=101,
                    raw_wav=b"",
                    audio_source="test",
                    origin_win=ForegroundWindow(),
                    cancel_token=tok1,
                    enqueued_ts=0.0,
                )
                task1.st = st1
                d._finalize_cancelled_utterance(task1, sync_hud_after=False)

                tok2 = CancelToken()
                tok2.cancel("cancelled")
                st2 = _Stage1State(t_total0=0.0, asr_res=sh_fast_done, ref_res=None)
                task2 = _QueuedUtterance(
                    seq_id=102,
                    raw_wav=b"",
                    audio_source="test",
                    origin_win=ForegroundWindow(),
                    cancel_token=tok2,
                    enqueued_ts=0.0,
                )
                task2.st = st2
                d._finalize_cancelled_utterance(task2, sync_hud_after=False)

                diag_rows = read_diag_history(rt, limit=5)
                self.assertEqual(len(diag_rows), 2)
                self.assertNotIn("refiner_fast", diag_rows[0])
                self.assertEqual(diag_rows[0].get("refiner_session_init_ms"), 215)
                self.assertNotIn("refiner_fast", diag_rows[1])
                self.assertEqual(diag_rows[1].get("refiner_session_init_ms"), 305)
            finally:
                d.close()

        # 2. Single-hop empty_asr skips omit refiner_fast while keeping refiner_session_init_ms.
        sh_empty = AsrResult(
            text="",
            provider="codex-cli",
            model="gpt-6.3-astra",
            latency_ms=400,
            is_single_hop_refined=True,
            used_fast=True,
            session_init_ms=240,
        )
        s_empty = build_pipeline_summary(
            12,
            PipelineResult(
                ok=False,
                seq_id=12,
                skipped_reason="empty_asr",
                asr=sh_empty,
                refined=None,
            ),
        )
        self.assertNotIn("refiner_fast", s_empty)
        self.assertEqual(s_empty.get("refiner_session_init_ms"), 240)

        # 3. Pure inline-hotword command aborted with partial_asr omits refiner_fast (keeps session_init_ms),
        #    while a SUCCEEDED pure inline-hotword command MUST keep refiner_fast=True!
        pure_hw = InlineHotwordParseResult(
            kind="pure_command",
            clean_body="",
            ops=(InlineHotwordOp(op="add_term", term="Qdrant"),),
        )
        ref_pure_cmd = RefinerResult(
            text="",
            provider="codex-cli",
            model="gpt-6.1-terra",
            latency_ms=350,
            used_fast=True,
            session_init_ms=190,
            draft_backfilled=False,
            inline_hotwords=pure_hw,
        )
        s_partial = build_pipeline_summary(
            13,
            PipelineResult(
                ok=False,
                seq_id=13,
                skipped_reason="partial_asr",
                refined=ref_pure_cmd,
                asr_missed_chunks=1,
            ),
        )
        self.assertNotIn("refiner_fast", s_partial)
        self.assertEqual(s_partial.get("refiner_session_init_ms"), 190)

        s_pure_ok = build_pipeline_summary(
            14,
            PipelineResult(
                ok=True,
                seq_id=14,
                final_text="",
                refined=ref_pure_cmd,
            ),
        )
        self.assertIs(s_pure_ok.get("refiner_fast"), True)
        self.assertEqual(s_pure_ok.get("refiner_session_init_ms"), 190)

        # 4. OpenAIResponsesRefiner short-draft empty response -> draft_backfilled=True -> used_fast=False
        sse_empty = (
            b'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed",'
            b'"output":[],"usage":{"input_tokens":10,"output_tokens":0}}}\n\n'
        )
        ref_resp_bf = OpenAIResponsesRefiner(
            Config(refiner=RefinerConfig(provider="openai", model="gpt-6.1-terra", fast=True, max_retries=0)),
            env={"OPENAI_API_KEY": "sk-" + ("b" * 24)},
            transport=lambda _req: HttpResponse(
                status=200, headers={"content-type": "text/event-stream"}, body=sse_empty
            ),
        )
        try:
            r_bf = ref_resp_bf.refine("你好", allow_fast=True)
            self.assertEqual(r_bf.used_fallback, "")
            self.assertTrue(r_bf.draft_backfilled)
            self.assertEqual(r_bf.text, "你好")
            self.assertFalse(r_bf.used_fast)
            s_bf = build_pipeline_summary(
                15, PipelineResult(ok=True, seq_id=15, refined=r_bf, final_text=r_bf.text)
            )
            self.assertNotIn("refiner_fast", s_bf)
            self.assertEqual(summarize_diag_records([s_bf])["refiner_fast_count"], 0)
        finally:
            ref_resp_bf.close()

        # 5. CodexCliRefiner draft_backfilled=True & single-hop empty transcription -> used_fast=False
        codex_bf_script = """\
import json, sys
threads = 0
turns = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mid = msg.get("id")
    m = msg.get("method")
    p = msg.get("params") or {}
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"userAgent": "fake"}}), flush=True)
    elif m == "initialized":
        continue
    elif m == "account/read":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"account": {"type": "chatgpt", "planType": "plus"}, "userId": "u1"}}), flush=True)
    elif m == "config/read":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"config": {"model_provider": "openai", "mcp_servers": {}}, "layers": []}}), flush=True)
    elif m == "model/list":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"data": [
            {"id": "gpt-6.1-terra", "model": "gpt-6.1-terra", "hidden": False, "inputModalities": ["text"], "defaultReasoningEffort": "low", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]},
            {"id": "gpt-6.3-astra", "model": "gpt-6.3-astra", "hidden": False, "inputModalities": ["text", "audio"], "defaultReasoningEffort": "low", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]},
        ], "nextCursor": None}}), flush=True)
    elif m == "thread/unsubscribe":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"status": "unsubscribed"}}), flush=True)
    elif m == "thread/start":
        threads += 1
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": f"thr-{threads}"}, "model": p.get("model", "gpt-6.1-terra"), "modelProvider": "openai"}}), flush=True)
    elif m == "turn/start":
        turns += 1
        tid = p.get("threadId", "")
        turn_id = f"turn-{turns}"
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"turn": {"id": turn_id, "status": "inProgress", "items": []}}}), flush=True)
        has_audio = any(x.get("type") == "audio" for x in p.get("input", []))
        out_txt = "" if has_audio else "【】"
        if out_txt:
            print(json.dumps({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"id": "a1", "type": "agentMessage", "text": out_txt}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "items": []}}}), flush=True)
"""
        with tempfile.TemporaryDirectory(prefix="avi-codex-bf-") as td:
            td_path = Path(td)
            fake_codex = write_fake_python_cli(td_path, "codex", codex_bf_script)
            ref_c = CodexCliRefiner(
                Config(refiner=RefinerConfig(provider="codex-cli", fast=True, max_retries=0, include_git_status=False)),
                env={"HOME": str(td_path), "CODEX_BIN": str(fake_codex)},
                runtime_dir=td_path / "rt",
            )
            try:
                rc_bf = ref_c.refine("keep draft", session_key="sess-bf", allow_fast=True)
                self.assertEqual(rc_bf.used_fallback, "")
                self.assertTrue(rc_bf.draft_backfilled)
                self.assertEqual(rc_bf.text, "keep draft")
                self.assertFalse(rc_bf.used_fast)
                s_c_bf = build_pipeline_summary(
                    16, PipelineResult(ok=True, seq_id=16, refined=rc_bf, final_text=rc_bf.text)
                )
                self.assertNotIn("refiner_fast", s_c_bf)
                self.assertEqual(summarize_diag_records([s_c_bf])["refiner_fast_count"], 0)

                aud_empty = ref_c.transcribe_audio("data:audio/wav;base64,AAAA", allow_fast=True)
                self.assertEqual(aud_empty.text, "")
                self.assertFalse(aud_empty.used_fast)
            finally:
                ref_c.close()

    def test_agy_and_codex_session_init_ms_fake_clock_accumulation_and_hot_zero(self) -> None:
        # 1. AgyRefiner real _run_acp_session with deterministic fake clock advancing per RPC
        agy_script = """\
import json, sys
mode_file = sys.argv[1] if len(sys.argv) > 1 else ""
turn = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mid = msg.get("id")
    m = msg.get("method")
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}), flush=True)
    elif m == "session/new":
        turn += 1
        print(json.dumps({
            "jsonrpc": "2.0", "id": mid,
            "result": {
                "sessionId": f"cid-{turn}",
                "configOptions": [
                    {"id": "model", "currentValue": "other-model", "options": [{"value": "gemini-helium"}]},
                    {"id": "thought_level", "currentValue": "high", "options": [{"value": "low"}, {"value": "high"}]},
                ],
            },
        }), flush=True)
    elif m == "session/resume":
        print(json.dumps({
            "jsonrpc": "2.0", "id": mid,
            "error": {"code": -32602, "message": "conversation not found"},
        }), flush=True)
    elif m == "session/set_config_option":
        cid = msg["params"]["configId"]
        val = msg["params"]["value"]
        opts = [
            {"id": "model", "currentValue": "gemini-helium", "options": [{"value": "gemini-helium"}]},
            {"id": "thought_level", "currentValue": val if cid == "thought_level" else "high", "options": [{"value": "low"}, {"value": "high"}]},
        ]
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": opts}}), flush=True)
    elif m == "session/prompt":
        sid = msg["params"]["sessionId"]
        txt = msg["params"]["prompt"][0]["text"]
        if "FAIL_PROMPT" in txt:
            print(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "transient err"}}), flush=True)
            continue
        print(json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "AGY_OK"}}},
        }), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}), flush=True)
"""
        clock = _FakeClock(1000.0)
        with tempfile.TemporaryDirectory(prefix="avi-agy-sessinit-") as td:
            td_path = Path(td)
            fake_agy = write_fake_python_cli(td_path, "agy", agy_script)
            cfg = Config(refiner=RefinerConfig(provider="agy", max_retries=1, include_git_status=False))
            ref = AgyRefiner(
                cfg,
                env={"HOME": str(td_path), "AGY_BIN": str(fake_agy)},
                runtime_dir=td_path / "rt",
                clock_fn=clock,
                sleep_fn=clock.advance,
                rand_fn=lambda: 0.0,
            )
            orig_spawn = ref._spawn_worker

            def _clocked_spawn(*, agy_bin: str, workdir: Path):
                w = orig_spawn(agy_bin=agy_bin, workdir=workdir)
                orig_write = w.stdin_writer.write

                def _timed_write(data: bytes, **kw: object):
                    m = json.loads(data.decode("utf-8")).get("method")
                    if m == "initialize":
                        clock.advance(0.300)
                    elif m == "session/new":
                        clock.advance(0.200)
                    elif m == "session/resume":
                        clock.advance(0.110)
                    elif m == "session/set_config_option":
                        clock.advance(0.045)
                    elif m == "session/prompt":
                        clock.advance(0.500)
                    return orig_write(data, **kw)

                w.stdin_writer.write = _timed_write  # type: ignore[method-assign]
                return w

            try:
                with mock.patch.object(ref, "_spawn_worker", side_effect=_clocked_spawn):
                    # Cold turn 1: session/new (200ms) + model switch (45ms) + thought_level switch (45ms) = 290ms
                    r1 = ref.refine("第一句", session_key="agy-sess-1")
                    self.assertEqual(r1.used_fallback, "")
                    self.assertFalse(r1.used_fast)
                    self.assertEqual(r1.session_init_ms, 290)
                    s1 = build_pipeline_summary(1, PipelineResult(ok=True, seq_id=1, refined=r1, final_text=r1.text))
                    self.assertEqual(s1["refiner_session_init_ms"], 290)
                    self.assertNotIn("refiner_fast", s1)

                    # Hot turn 2 (already loaded in live worker): session_init_ms == 0 (omitted)
                    r2 = ref.refine("第二句", session_key="agy-sess-1")
                    self.assertEqual(r2.used_fallback, "")
                    self.assertEqual(r2.session_init_ms, 0)
                    s2 = build_pipeline_summary(2, PipelineResult(ok=True, seq_id=2, refined=r2, final_text=r2.text))
                    self.assertNotIn("refiner_session_init_ms", s2)

                    # Simulate worker eviction -> resume rejects (conversation, 110ms) -> cold new+set_config (290ms) = 400ms
                    assert ref._worker is not None
                    ref._worker.loaded_sessions.clear()
                    r3 = ref.refine("第三句", session_key="agy-sess-1")
                    self.assertEqual(r3.used_fallback, "")
                    self.assertEqual(r3.session_init_ms, 400)

                    # Fallback preserves accumulated session_init_ms across 2 attempts (290 + 290 = 580ms)
                    r4 = ref.refine("FAIL_PROMPT", session_key="agy-sess-fail")
                    self.assertEqual(r4.used_fallback, "asr_draft")
                    self.assertEqual(r4.retries, 1)
                    self.assertEqual(r4.session_init_ms, 580)
            finally:
                ref.close()

        # 2. CodexCliRefiner real _run_app_server_session with deterministic fake clock
        codex_script = """\
import json, sys
threads = 0
turns = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mid = msg.get("id")
    m = msg.get("method")
    p = msg.get("params") or {}
    if m == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"userAgent": "fake"}}), flush=True)
    elif m == "initialized":
        continue
    elif m == "account/read":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"account": {"type": "chatgpt", "planType": "plus"}, "userId": "u1"}}), flush=True)
    elif m == "config/read":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"config": {"model_provider": "openai", "mcp_servers": {}}, "layers": []}}), flush=True)
    elif m == "model/list":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"data": [
            {"id": "gpt-6.1-terra", "model": "gpt-6.1-terra", "hidden": False, "inputModalities": ["text"], "defaultReasoningEffort": "low", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]},
            {"id": "gpt-6.3-astra", "model": "gpt-6.3-astra", "hidden": False, "inputModalities": ["text", "audio"], "defaultReasoningEffort": "low", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]},
        ], "nextCursor": None}}), flush=True)
    elif m == "thread/unsubscribe":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"status": "unsubscribed"}}), flush=True)
    elif m == "thread/start":
        threads += 1
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"thread": {"id": f"thr-{threads}"}, "model": p.get("model", "gpt-6.1-terra"), "modelProvider": "openai"}}), flush=True)
    elif m == "turn/start":
        turns += 1
        tid = p.get("threadId", "")
        turn_id = f"turn-{turns}"
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"turn": {"id": turn_id, "status": "inProgress", "items": []}}}), flush=True)
        in_txt = " ".join(str(x.get("text") or "") for x in p.get("input", []))
        if "FAIL_CODEX" in in_txt:
            print(json.dumps({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "failed", "items": [], "error": {"codexErrorInfo": {"serverError": {}}, "message": "blip"}}}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"id": "a1", "type": "agentMessage", "text": "CODEX_OK"}}}), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "items": []}}}), flush=True)
"""
        clock_c = _FakeClock(2000.0)
        with tempfile.TemporaryDirectory(prefix="avi-codex-sessinit-") as td:
            td_path = Path(td)
            fake_codex = write_fake_python_cli(td_path, "codex", codex_script)
            cfg_c = Config(refiner=RefinerConfig(provider="codex-cli", max_retries=1, fast=True, include_git_status=False))
            ref_c = CodexCliRefiner(
                cfg_c,
                env={"HOME": str(td_path), "CODEX_BIN": str(fake_codex)},
                runtime_dir=td_path / "rt",
                clock_fn=clock_c,
                sleep_fn=clock_c.advance,
                rand_fn=lambda: 0.0,
            )
            orig_spawn_c = ref_c._spawn_worker

            def _clocked_spawn_c(*, codex_bin: str, empty_dir: Path):
                w = orig_spawn_c(codex_bin=codex_bin, empty_dir=empty_dir)
                orig_write = w.stdin_writer.write

                def _timed_write(data: bytes, **kw: object):
                    m = json.loads(data.decode("utf-8")).get("method")
                    if m == "config/read":
                        clock_c.advance(0.090)
                    elif m == "thread/start":
                        clock_c.advance(0.210)
                    elif m == "thread/unsubscribe":
                        clock_c.advance(0.070)
                    elif m == "turn/start":
                        clock_c.advance(0.300)
                    return orig_write(data, **kw)

                w.stdin_writer.write = _timed_write  # type: ignore[method-assign]
                return w

            try:
                with mock.patch.object(ref_c, "_spawn_worker", side_effect=_clocked_spawn_c):
                    # Cold turn 1 on fresh worker: config_fresh_for_next_thread=True skips config/read,
                    # only thread/start (210ms) counted!
                    rc1 = ref_c.refine("首句", session_key="c-sess-1", allow_fast=True)
                    self.assertEqual(rc1.used_fallback, "")
                    self.assertTrue(rc1.used_fast)
                    self.assertEqual(rc1.session_init_ms, 210)

                    # Hot turn 2 on same thread: 0ms
                    rc2 = ref_c.refine("续句", session_key="c-sess-1", allow_fast=True)
                    self.assertEqual(rc2.used_fallback, "")
                    self.assertTrue(rc2.used_fast)
                    self.assertEqual(rc2.session_init_ms, 0)

                    # Cold turn 3 on reused worker for new session: config/read (90ms) + thread/start (210ms) = 300ms
                    rc3 = ref_c.refine("新会话", session_key="c-sess-2", allow_fast=False)
                    self.assertEqual(rc3.used_fallback, "")
                    self.assertFalse(rc3.used_fast)
                    self.assertEqual(rc3.session_init_ms, 300)

                    # Single-hop audio cold turn on reused worker: isolate_session=False -> used_fast=True, sess_init=300ms
                    a1 = ref_c.transcribe_audio("data:audio/wav;base64,AAAA", session_key="c-aud-1", allow_fast=True)
                    self.assertEqual(a1.text, "CODEX_OK")
                    self.assertTrue(a1.used_fast)
                    self.assertEqual(a1.session_init_ms, 300)
                    # isolate_session=True -> used_fast=False
                    a2 = ref_c.transcribe_audio("data:audio/wav;base64,AAAA", isolate_session=True, allow_fast=True)
                    self.assertFalse(a2.used_fast)

                    # Multi-retry fallback preserves accumulated session_init_ms (300ms on reused + 210ms on fresh = 510ms) and used_fast=False
                    rc_fail = ref_c.refine("FAIL_CODEX", session_key="c-sess-fail", allow_fast=True)
                    self.assertEqual(rc_fail.used_fallback, "asr_draft")
                    self.assertEqual(rc_fail.retries, 1)
                    self.assertFalse(rc_fail.used_fast)
                    self.assertEqual(rc_fail.session_init_ms, 510)
            finally:
                ref_c.close()


if __name__ == "__main__":
    unittest.main()
