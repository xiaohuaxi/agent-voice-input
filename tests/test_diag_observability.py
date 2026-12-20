"""Offline unit tests for redacted ASR retry_reasons and refiner lock_wait_ms diagnostics."""
from __future__ import annotations

import errno
import http.client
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
    cap_asr_retry_reasons,
    sanitize_asr_retry_reason,
)
from agent_voice_input.asr_doubao import DoubaoAsrProvider  # noqa: E402
from agent_voice_input.asr_providers import OpenRouterASRProvider  # noqa: E402
from agent_voice_input.audio_proc import pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    AsrConfig,
    Config,
    CredentialItem,
    ProviderCredentials,
    RefinerConfig,
)
from agent_voice_input.control_ipc import append_diag_record, read_diag_history  # noqa: E402
from agent_voice_input.daemon_pipeline import (  # noqa: E402
    PipelineResult,
    _Stage1State,
    _transcribe_wav_chunks,
    build_pipeline_summary,
)
from agent_voice_input.diagnose import (  # noqa: E402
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
from agent_voice_input.refiner_agy import AgyRefiner  # noqa: E402
from agent_voice_input.refiner_codex_cli import CodexCliRefiner  # noqa: E402
from agent_voice_input.refiner_core import RefinerResult  # noqa: E402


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
            out_box: list[RefinerResult] = []
            err_box: list[BaseException] = []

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
                    th = threading.Thread(target=_run_refine)
                    th.start()
                    self.assertTrue(wait_entered.wait(timeout=5.0), "refine did not reach lock wait")
                    # Simulate 350ms waiting for a previous long utterance holding _worker_lock.
                    clock.advance(0.350)
                    ref._worker_lock.release()
                    release_lock.set()
                    th.join(timeout=5.0)
                    self.assertFalse(th.is_alive(), "refine thread did not finish")
            finally:
                if ref._worker_lock.locked():
                    ref._worker_lock.release()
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


if __name__ == "__main__":
    unittest.main()
