"""Offline unit tests for daemon.log standard logging bridge and safe refiner retry logs."""
from __future__ import annotations

import contextlib
import io
import logging
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input import daemon as daemon_mod  # noqa: E402
from agent_voice_input import refiner_agy as agy_mod  # noqa: E402
from agent_voice_input import refiner_codex_cli as codex_mod  # noqa: E402
from agent_voice_input import refiner_core as refiner_core_mod  # noqa: E402
from agent_voice_input.cancel import CancelToken  # noqa: E402
from agent_voice_input.config import Config, RefinerConfig  # noqa: E402
from agent_voice_input.control_ipc import (  # noqa: E402
    DaemonAlreadyRunningError,
    ManagedDaemonLogStream,
    rotate_daemon_log_if_needed,
)
from agent_voice_input.daemon import (  # noqa: E402
    VoiceInputDaemon,
    _DaemonStderrLogHandler,
    _attach_daemon_log_bridge,
)
from agent_voice_input.http_transport import HttpTransportError  # noqa: E402
from agent_voice_input.openai_oauth import OAuthAuthRequiredError, OAuthTransientError  # noqa: E402
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.refiner_agy import AgyRefiner, _AgyRpcError  # noqa: E402
from agent_voice_input.refiner_codex_cli import CodexCliRefiner, _CodexCliRpcError  # noqa: E402
from agent_voice_input.refiner_core import (  # noqa: E402
    NoopRefiner,
    _RefinerAttemptError,
    _run_refiner_retry_loop,
    _safe_refiner_log_code,
    _transport_error_code,
)
from agent_voice_input.refiner_responses import OpenAIResponsesRefiner  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += max(0.0, float(sec))


class _MinimalPlatform:
    def start_event_listener(self, cb: object, *, stop_evt: threading.Event | None = None) -> None:
        _ = (cb, stop_evt)

    def get_foreground_window(self) -> ForegroundWindow:
        return ForegroundWindow()

    def hud(self, state: str, **kwargs: object) -> None:
        _ = (state, kwargs)

    def beep(self, kind: str) -> None:
        _ = kind

    def deliver_text(self, text: str, seq_id: int, target_hwnd: int = 0, **kwargs: object) -> PasteOutcome:
        _ = (text, seq_id, target_hwnd, kwargs)
        return PasteOutcome(pasted=True, clipboard=False, reason="ok")

    def close(self, *, deadline: float | None = None) -> None:
        _ = deadline


class _StubAsr:
    provider_name = "stub"
    single_hop = False

    def close(self) -> None:
        pass


def _make_daemon(td: str, *, log_max_bytes: int = 0) -> VoiceInputDaemon:
    rt = Path(td) / "rt"
    rt.mkdir(parents=True, exist_ok=True)
    cfg = Config(refiner=RefinerConfig(provider="off"))
    env = {"HOME": td, "OPENAI_API_KEY": "sk-proj-" + ("a" * 28)}
    return VoiceInputDaemon(
        cfg,
        env=env,
        runtime_dir=rt,
        platform=_MinimalPlatform(),
        asr_provider=_StubAsr(),
        refiner=NoopRefiner(),
        tracker=SessionTracker(home_dir=Path(td), env=env, runtime_dir=rt, proc_root=Path(td) / "np"),
        log_max_bytes=log_max_bytes,
    )


class TestDaemonLogBridgeLifecycle(unittest.TestCase):
    def test_init_does_not_mutate_package_logger_and_null_handler_blocks_last_resort(self) -> None:
        pkg_logger = logging.getLogger("agent_voice_input")
        # refiner_core.py attaches NullHandler idempotently without touching __init__.py
        self.assertTrue(any(isinstance(h, logging.NullHandler) for h in pkg_logger.handlers))
        init_src = (SRC_DIR / "agent_voice_input" / "__init__.py").read_text(encoding="utf-8")
        self.assertNotIn("import logging", init_src)

        before_handlers = list(pkg_logger.handlers)
        before_level = pkg_logger.level
        before_propagate = pkg_logger.propagate
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td)
            try:
                self.assertEqual(pkg_logger.handlers, before_handlers)
                self.assertEqual(pkg_logger.level, before_level)
                self.assertEqual(pkg_logger.propagate, before_propagate)
            finally:
                d.close()

        # Non-daemon CLI warning emission must NOT leak raw WARNING lines via logging.lastResort.
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            clock = _FakeClock(50.0)
            cfg = Config(refiner=RefinerConfig(provider="openai", max_retries=0, timeout_sec=5.0))
            _run_refiner_retry_loop(
                cfg=cfg,
                env={},
                provider_name="openai",
                model="gpt-6.1-terra",
                clean_draft="draft",
                t0=clock(),
                tsec=5.0,
                clock_fn=clock,
                sleep_fn=clock.advance,
                rand_fn=lambda: 0.0,
                is_cancelled=None,
                pacer_key_fn=lambda: "k",
                secrets_fn=lambda: (),
                attempt_fn=lambda *_a: (_ for _ in ()).throw(
                    _RefinerAttemptError("bad", retry_kind="never", error_code="config")
                ),
            )
        self.assertEqual(buf.getvalue(), "")

    def test_serve_forever_acquire_lock_failure_never_attaches_or_rotates(self) -> None:
        pkg_logger = logging.getLogger("agent_voice_input")
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, log_max_bytes=16)
            d.log_path.write_text("x" * 128, encoding="utf-8")
            before_handlers = list(pkg_logger.handlers)
            before_level = pkg_logger.level
            before_propagate = pkg_logger.propagate
            try:
                with (
                    mock.patch.object(d, "acquire_lock", side_effect=DaemonAlreadyRunningError(12345)),
                    mock.patch.object(daemon_mod, "_attach_daemon_log_bridge") as m_attach,
                    mock.patch.object(d, "_maybe_rotate_daemon_log_locked") as m_rot,
                ):
                    with self.assertRaises(DaemonAlreadyRunningError):
                        d.serve_forever()
                m_attach.assert_not_called()
                m_rot.assert_not_called()
                self.assertEqual(pkg_logger.handlers, before_handlers)
                self.assertEqual(pkg_logger.level, before_level)
                self.assertEqual(pkg_logger.propagate, before_propagate)
            finally:
                d.close()

    def test_serve_forever_attaches_after_lock_captures_shutdown_and_restores_on_normal_and_error(self) -> None:
        pkg_logger = logging.getLogger("agent_voice_input")
        ext_handler = logging.NullHandler()
        orig_level = pkg_logger.level
        orig_propagate = pkg_logger.propagate
        pkg_logger.addHandler(ext_handler)
        pkg_logger.setLevel(logging.NOTSET)
        pkg_logger.propagate = True
        try:
            for close_raises in (False, True):
                with self.subTest(close_raises=close_raises), tempfile.TemporaryDirectory() as td:
                    d = _make_daemon(td)
                    captured = io.StringIO()
                    order: list[str] = []
                    orig_acquire = d.acquire_lock
                    orig_startup_gh = d._startup_general_history_after_lock
                    orig_close = d.close

                    def _wrapped_acquire() -> None:
                        order.append("acquire_lock")
                        self.assertFalse(
                            any(isinstance(h, _DaemonStderrLogHandler) for h in pkg_logger.handlers)
                        )
                        orig_acquire()

                    def _wrapped_startup_gh() -> None:
                        order.append("startup_gh")
                        self.assertTrue(
                            any(isinstance(h, _DaemonStderrLogHandler) for h in pkg_logger.handlers)
                        )
                        self.assertEqual(pkg_logger.level, logging.INFO)
                        self.assertFalse(pkg_logger.propagate)
                        logging.getLogger("agent_voice_input.refiner_core").info("startup_info_bridge_ok")
                        orig_startup_gh()
                        d._stop_evt.set()

                    def _wrapped_close() -> None:
                        order.append("close")
                        self.assertTrue(
                            any(isinstance(h, _DaemonStderrLogHandler) for h in pkg_logger.handlers)
                        )
                        logging.getLogger("agent_voice_input.refiner_codex_cli").warning(
                            "shutdown_warn_bridge_ok"
                        )
                        orig_close()
                        if close_raises:
                            raise RuntimeError("close boom")

                    with (
                        contextlib.redirect_stderr(captured),
                        mock.patch.object(d, "acquire_lock", side_effect=_wrapped_acquire),
                        mock.patch.object(d, "_startup_general_history_after_lock", side_effect=_wrapped_startup_gh),
                        mock.patch.object(d, "close", side_effect=_wrapped_close),
                    ):
                        if close_raises:
                            with self.assertRaisesRegex(RuntimeError, "close boom"):
                                d.serve_forever()
                        else:
                            d.serve_forever()

                    self.assertEqual(order, ["acquire_lock", "startup_gh", "close"])
                    out = captured.getvalue()
                    self.assertIn("INFO: refiner_core: startup_info_bridge_ok", out)
                    self.assertIn("WARNING: refiner_codex_cli: shutdown_warn_bridge_ok", out)
                    # Complete restoration of logger state & preservation of external handlers
                    self.assertFalse(
                        any(isinstance(h, _DaemonStderrLogHandler) for h in pkg_logger.handlers)
                    )
                    self.assertIn(ext_handler, pkg_logger.handlers)
                    self.assertTrue(any(isinstance(h, logging.NullHandler) for h in pkg_logger.handlers))
                    self.assertEqual(pkg_logger.level, logging.NOTSET)
                    self.assertTrue(pkg_logger.propagate)
        finally:
            pkg_logger.removeHandler(ext_handler)
            pkg_logger.setLevel(orig_level)
            pkg_logger.propagate = orig_propagate

    def test_bridge_duplicate_attach_is_noop_and_restore_idempotent(self) -> None:
        pkg_logger = logging.getLogger("agent_voice_input")
        sink1: list[tuple[str, str]] = []
        sink2: list[tuple[str, str]] = []
        restore1 = _attach_daemon_log_bridge(lambda lvl, msg: sink1.append((lvl, msg)))
        try:
            restore2 = _attach_daemon_log_bridge(lambda lvl, msg: sink2.append((lvl, msg)))
            logging.getLogger("agent_voice_input.refiner_core").info("only_sink1")
            restore2()  # Must not detach handler owned by restore1
            logging.getLogger("agent_voice_input.refiner_core").info("still_sink1")
            self.assertEqual(len(sink1), 2)
            self.assertEqual(sink2, [])
        finally:
            restore1()
            restore1()  # Idempotent second call
        self.assertFalse(any(isinstance(h, _DaemonStderrLogHandler) for h in pkg_logger.handlers))

    def test_handler_py313_compat_reentrancy_guard_redaction_and_exc_info_stripping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td)
            try:
                # 1. Default createLock() intact (non-None for logging.shutdown()) while handle() skips it.
                received: list[tuple[str, str]] = []
                h = _DaemonStderrLogHandler(lambda lvl, msg: received.append((lvl, msg)))
                self.assertIsNotNone(h.lock)
                # Hold h.lock from current/another thread to prove handle() does NOT acquire h.lock!
                lock_held = threading.Event()
                release_lock = threading.Event()

                def _hold() -> None:
                    h.acquire()
                    try:
                        lock_held.set()
                        release_lock.wait(timeout=5.0)
                    finally:
                        h.release()

                th = threading.Thread(target=_hold, daemon=True)
                th.start()
                self.assertTrue(lock_held.wait(timeout=2.0))
                try:
                    rec = logging.LogRecord(
                        name="agent_voice_input.refiner_core",
                        level=logging.WARNING,
                        pathname=__file__,
                        lineno=1,
                        msg="nonblocking_handle_ok",
                        args=(),
                        exc_info=None,
                    )
                    self.assertTrue(h.handle(rec))
                    self.assertEqual(received, [("WARNING", "refiner_core: nonblocking_handle_ok")])
                finally:
                    release_lock.set()
                    th.join(timeout=2.0)
                    h.close()

                # 2. Redaction, multi-line flattening, malformed args, exc_info class-name-only stripping
                captured = io.StringIO()
                secret_key = "sk-proj-" + ("a" * 28)
                prose_sentinel = "SUPER_PRIVATE_SPOKEN_PROSE_SENTINEL"
                restore = _attach_daemon_log_bridge(d._log_line)
                try:
                    with contextlib.redirect_stderr(captured):
                        sub_logger = logging.getLogger("agent_voice_input.refiner_core")
                        sub_logger.warning("line1\nline2\tkey=%s\x07", secret_key)
                        sub_logger.warning("malformed %s %s", "only_one")
                        try:
                            raise ValueError(f"{prose_sentinel} {secret_key}")
                        except ValueError:
                            sub_logger.exception("boom_caught")
                        # Unknown level normalized to INFO
                        d._log_line("WEIRD_LEVEL", "normalized_level_msg")
                finally:
                    restore()

                lines = captured.getvalue().splitlines()
                self.assertEqual(len(lines), 4, lines)
                self.assertIn("WARNING: refiner_core: line1 line2 key=", lines[0])
                self.assertNotIn(secret_key, lines[0])
                self.assertNotIn("\x07", lines[0])
                self.assertIn("WARNING: refiner_core: <malformed log record>", lines[1])
                self.assertIn("ERROR: refiner_core: boom_caught [exc=ValueError]", lines[2])
                self.assertNotIn(prose_sentinel, lines[2])
                self.assertNotIn(secret_key, lines[2])
                self.assertNotIn("Traceback", "\n".join(lines))
                self.assertIn("INFO: normalized_level_msg", lines[3])

                # 3. Redaction exception drops line safely without falling back to raw text
                captured_err = io.StringIO()
                with (
                    contextlib.redirect_stderr(captured_err),
                    mock.patch.object(d, "_redact", side_effect=RuntimeError("redact failed")),
                ):
                    d._log_line("WARNING", f"NEVER_LEAK_{prose_sentinel}")
                self.assertEqual(captured_err.getvalue(), "")

                # 4. Re-entrancy guard prevents self-deadlock on recursive _log_line / logger call
                captured_reent = io.StringIO()
                orig_redact = d._redact

                def _recursive_redact(text: object) -> str:
                    d._log_line("WARNING", "nested_should_drop")
                    return orig_redact(text)

                with (
                    contextlib.redirect_stderr(captured_reent),
                    mock.patch.object(d, "_redact", side_effect=_recursive_redact),
                ):
                    d._log_line("INFO", "outer_log_succeeds")
                out_reent = captured_reent.getvalue()
                self.assertIn("outer_log_succeeds", out_reent)
                self.assertNotIn("nested_should_drop", out_reent)
            finally:
                d.close()

    def test_concurrent_log_info_logging_and_rotation_no_interleaving_or_deadlock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, log_max_bytes=256)
            try:
                written: list[str] = []
                rotations = [0]

                class _AtomicLineStream:
                    def write(self, s: str) -> int:
                        written.append(s)
                        return len(s)

                    def flush(self) -> None:
                        pass

                def _fake_rotate(_path: Path, *, max_bytes: int = 0) -> bool:
                    _ = max_bytes
                    rotations[0] += 1
                    return rotations[0] % 5 == 0

                restore = _attach_daemon_log_bridge(d._log_line)
                errors: list[BaseException] = []
                n_threads = 6
                n_per_thread = 25
                barrier = threading.Barrier(n_threads, timeout=5.0)
                stream = _AtomicLineStream()

                def _worker(tid: int) -> None:
                    try:
                        sub = logging.getLogger("agent_voice_input.refiner_codex_cli")
                        barrier.wait()
                        for i in range(n_per_thread):
                            if (tid + i) % 2 == 0:
                                d._log_info(f"direct_t{tid}_i{i}")
                            else:
                                sub.warning("bridged_t%d_i%d", tid, i)
                    except BaseException as exc:
                        errors.append(exc)

                try:
                    with (
                        contextlib.redirect_stderr(stream),  # type: ignore[arg-type]
                        mock.patch.object(daemon_mod, "rotate_daemon_log_if_needed", side_effect=_fake_rotate),
                    ):
                        threads = [
                            threading.Thread(target=_worker, args=(tid,), daemon=True)
                            for tid in range(n_threads)
                        ]
                        for th in threads:
                            th.start()
                        for th in threads:
                            th.join(timeout=10.0)
                            self.assertFalse(th.is_alive(), "log worker deadlocked")
                finally:
                    restore()

                self.assertEqual(errors, [])
                self.assertEqual(len(written), n_threads * n_per_thread)
                self.assertGreaterEqual(rotations[0], n_threads * n_per_thread)
                for chunk in written:
                    self.assertTrue(chunk.endswith("\n"))
                    self.assertEqual(chunk.count("\n"), 1)
                    self.assertIn("[agent-voice-input]", chunk)

                # Real file-backed rotation via ManagedDaemonLogStream continues writing to new daemon.log
                log_stream = ManagedDaemonLogStream(d.log_path)
                try:
                    restore_real = _attach_daemon_log_bridge(d._log_line)
                    try:
                        with (
                            contextlib.redirect_stderr(log_stream),  # type: ignore[arg-type]
                            mock.patch.object(
                                daemon_mod,
                                "rotate_daemon_log_if_needed",
                                side_effect=lambda p, max_bytes=0: rotate_daemon_log_if_needed(
                                    p, max_bytes=max_bytes, managed_stream=log_stream
                                ),
                            ),
                        ):
                            sub = logging.getLogger("agent_voice_input.refiner_core")
                            for idx in range(4):
                                sub.warning("rot_payload_%02d_%s", idx, "x" * 60)
                    finally:
                        restore_real()
                finally:
                    log_stream.close()
                backup = d.log_path.with_name(f"{d.log_path.name}.1")
                self.assertTrue(backup.is_file())
                self.assertTrue(d.log_path.is_file())
                backup_txt = backup.read_text(encoding="utf-8")
                active_txt = d.log_path.read_text(encoding="utf-8")
                self.assertIn("rot_payload_00_", backup_txt)
                self.assertIn("rot_payload_03_", active_txt)
            finally:
                d.close()


class TestSafeRefinerRetryAndFallbackLogs(unittest.TestCase):
    def test_error_code_normalization_and_transport_classification(self) -> None:
        self.assertEqual(_safe_refiner_log_code(""), "-")
        self.assertEqual(_safe_refiner_log_code("BUDGET_TIMEOUT"), "budget_timeout")
        self.assertEqual(_safe_refiner_log_code("protocol_echo"), "protocol_echo")
        self.assertEqual(_safe_refiner_log_code("rate_limit_exceeded"), "rate_limit_exceeded")
        self.assertEqual(_safe_refiner_log_code("policy"), "policy")
        # Arbitrary upstream free text MUST map to "other", never pass through
        self.assertEqual(_safe_refiner_log_code("custom_secret_prose_code"), "other")
        self.assertEqual(_safe_refiner_log_code("my_vendor_err_123"), "other")

        self.assertEqual(
            _transport_error_code(HttpTransportError("t", retry_kind="transient", reason="read_timeout")),
            "transport_timeout",
        )
        self.assertEqual(
            _transport_error_code(HttpTransportError("e", retry_kind="transient", reason="unexpected_eof")),
            "transport_eof",
        )
        self.assertEqual(
            _transport_error_code(HttpTransportError("x", retry_kind="transient", reason="dns_error")),
            "transport_error",
        )
        self.assertEqual(_transport_error_code(TimeoutError("secret timeout")), "transport_timeout")
        self.assertEqual(_transport_error_code(ConnectionResetError("secret reset")), "transport_eof")
        self.assertEqual(_transport_error_code(RuntimeError("secret runtime")), "transport_error")

    def test_retry_loop_no_logs_on_clean_success_or_cancel(self) -> None:
        clock = _FakeClock(10.0)
        cfg = Config(refiner=RefinerConfig(provider="openai", max_retries=2, timeout_sec=10.0))
        with self.assertNoLogs("agent_voice_input.refiner_core", level="INFO"):
            res = _run_refiner_retry_loop(
                cfg=cfg,
                env={},
                provider_name="openai",
                model="gpt-6.1-terra",
                clean_draft="clean",
                t0=clock(),
                tsec=10.0,
                clock_fn=clock,
                sleep_fn=clock.advance,
                rand_fn=lambda: 0.0,
                is_cancelled=None,
                pacer_key_fn=lambda: "ok-key",
                secrets_fn=lambda: (),
                attempt_fn=lambda *_a: ("cleaned", (10, 5, 3, 0), 0),
            )
        self.assertEqual(res.used_fallback, "")

        tok = CancelToken()
        tok.cancel("cancelled")
        with self.assertNoLogs("agent_voice_input.refiner_core", level="INFO"):
            res_c = _run_refiner_retry_loop(
                cfg=cfg,
                env={},
                provider_name="openai",
                model="gpt-6.1-terra",
                clean_draft="clean",
                t0=clock(),
                tsec=10.0,
                clock_fn=clock,
                sleep_fn=clock.advance,
                rand_fn=lambda: 0.0,
                is_cancelled=None,
                cancel_token=tok,
                pacer_key_fn=lambda: "cancel-key",
                secrets_fn=lambda: (),
                attempt_fn=lambda *_a: ("cleaned", (10, 5, 3, 0), 0),
            )
        self.assertEqual(res_c.used_fallback, "cancelled")

    def test_retry_loop_401_refresh_independent_attempt_retry_and_fallback_zero_sentinel(self) -> None:
        sentinel = "RAW_ERR_PROSE_SENTINEL_NEVER_LOG"
        # 1. 401 refresh succeeds -> INFO attempt=1, then attempt=2 transient -> WARNING retry 1/2,
        #    then attempt=3 succeeds -> retries=1 (401 did NOT consume retry budget).
        clock = _FakeClock(100.0)
        cfg = Config(refiner=RefinerConfig(provider="chatgpt", max_retries=2, timeout_sec=30.0))
        calls = [0]

        def _attempt_401_then_transient(*_a: object):
            calls[0] += 1
            if calls[0] == 1:
                raise _RefinerAttemptError(
                    f"401 {sentinel}", retry_kind="never", http_status=401, error_code="token_expired"
                )
            if calls[0] == 2:
                raise _RefinerAttemptError(
                    f"503 {sentinel}",
                    retry_kind="transient",
                    http_status=503,
                    error_code="unknown_vendor_detail_xyz",
                )
            return ("最终文本", (20, 10, 5, 0), 0)

        with self.assertLogs("agent_voice_input.refiner_core", level="INFO") as cm:
            res = _run_refiner_retry_loop(
                cfg=cfg,
                env={},
                provider_name="chatgpt",
                model="gpt-6.1-terra",
                clean_draft="draft",
                t0=clock(),
                tsec=30.0,
                clock_fn=clock,
                sleep_fn=clock.advance,
                rand_fn=lambda: 0.0,
                is_cancelled=None,
                pacer_key_fn=lambda: "p-401",
                secrets_fn=lambda: (),
                attempt_fn=_attempt_401_then_transient,
                on_401_refresh=lambda _rem: clock.advance(0.1),
            )
        self.assertEqual(res.used_fallback, "")
        self.assertEqual(res.retries, 1)
        joined = "\n".join(cm.output)
        self.assertNotIn(sentinel, joined)
        self.assertNotIn("unknown_vendor_detail_xyz", joined)
        self.assertIn(
            "INFO:agent_voice_input.refiner_core:refiner_auth_refreshed provider=chatgpt "
            "model=gpt-6.1-terra stage=auth_401 attempt=1 status=401",
            joined,
        )
        self.assertIn(
            "WARNING:agent_voice_input.refiner_core:refiner_retry_scheduled provider=chatgpt "
            "model=gpt-6.1-terra stage=refine attempt=2 retries=1/2 kind=transient status=503 code=other",
            joined,
        )

        # 2. Protocol echo -> deterministic error_code=protocol_echo, stop=non_retryable, single WARNING
        clock2 = _FakeClock(200.0)
        with self.assertLogs("agent_voice_input.refiner_core", level="INFO") as cm_echo:
            res_echo = _run_refiner_retry_loop(
                cfg=cfg,
                env={},
                provider_name="openai",
                model="gpt-6.1-terra",
                clean_draft="hello",
                t0=clock2(),
                tsec=10.0,
                clock_fn=clock2,
                sleep_fn=clock2.advance,
                rand_fn=lambda: 0.0,
                is_cancelled=None,
                pacer_key_fn=lambda: "p-echo",
                secrets_fn=lambda: (),
                attempt_fn=lambda *_a: ("<task_reminder>echo</task_reminder>", (5, 0, 5, 0), 0),
            )
        self.assertEqual(res_echo.used_fallback, "asr_draft")
        self.assertEqual(len(cm_echo.output), 1)
        self.assertIn("refiner_fallback target=asr_draft", cm_echo.output[0])
        self.assertIn("code=protocol_echo stop=non_retryable", cm_echo.output[0])

        # 3. 401 refresh failure -> code=oauth_refresh_failed stop=refresh_failed, zero sentinel
        clock3 = _FakeClock(300.0)
        with self.assertLogs("agent_voice_input.refiner_core", level="INFO") as cm_ref_fail:
            res_rf = _run_refiner_retry_loop(
                cfg=cfg,
                env={},
                provider_name="chatgpt",
                model="gpt-6.1-terra",
                clean_draft="hello",
                t0=clock3(),
                tsec=10.0,
                clock_fn=clock3,
                sleep_fn=clock3.advance,
                rand_fn=lambda: 0.0,
                is_cancelled=None,
                pacer_key_fn=lambda: "p-rf",
                secrets_fn=lambda: (),
                attempt_fn=lambda *_a: (_ for _ in ()).throw(
                    _RefinerAttemptError(f"401 {sentinel}", retry_kind="never", http_status=401)
                ),
                on_401_refresh=lambda _rem: (_ for _ in ()).throw(RuntimeError(f"refresh {sentinel}")),
            )
        self.assertEqual(res_rf.used_fallback, "asr_draft")
        self.assertEqual(len(cm_ref_fail.output), 1)
        self.assertIn("code=oauth_refresh_failed stop=refresh_failed", cm_ref_fail.output[0])
        self.assertNotIn(sentinel, cm_ref_fail.output[0])

        # 4. Budget timeout + raw transport exception -> deterministic error_code & retry_limit/budget
        clock4 = _FakeClock(400.0)
        cfg_1 = Config(refiner=RefinerConfig(provider="openai", max_retries=1, timeout_sec=10.0))
        with self.assertLogs("agent_voice_input.refiner_core", level="INFO") as cm_tmo:
            res_tmo = _run_refiner_retry_loop(
                cfg=cfg_1,
                env={},
                provider_name="openai",
                model="gpt-6.1-terra",
                clean_draft="hello",
                t0=clock4(),
                tsec=10.0,
                clock_fn=clock4,
                sleep_fn=clock4.advance,
                rand_fn=lambda: 0.0,
                is_cancelled=None,
                pacer_key_fn=lambda: "p-tmo",
                secrets_fn=lambda: (),
                attempt_fn=lambda *_a: (_ for _ in ()).throw(TimeoutError(f"sock {sentinel}")),
            )
        self.assertEqual(res_tmo.used_fallback, "asr_draft")
        joined_tmo = "\n".join(cm_tmo.output)
        self.assertNotIn(sentinel, joined_tmo)
        self.assertIn("refiner_retry_scheduled", joined_tmo)
        self.assertIn("code=transport_timeout", joined_tmo)
        self.assertIn("stop=retry_limit", joined_tmo)

    def test_responses_pre_send_oauth_retry_and_fallback_logs_zero_sentinel(self) -> None:
        sentinel = "OAUTH_ERR_PROSE_SENTINEL"
        clock = _FakeClock(500.0)
        cfg = Config(refiner=RefinerConfig(provider="chatgpt", max_retries=1, timeout_sec=20.0))
        ref = OpenAIResponsesRefiner(
            cfg,
            env={},
            clock_fn=clock,
            sleep_fn=clock.advance,
            rand_fn=lambda: 0.0,
        )
        try:
            with (
                mock.patch.object(
                    ref,
                    "_resolve_endpoint_and_auth",
                    side_effect=[
                        OAuthTransientError(f"net1 {sentinel}", status_code=503, retryable_pre_send=True),
                        OAuthAuthRequiredError(f"auth {sentinel}", code="invalid_grant"),
                    ],
                ),
                self.assertLogs("agent_voice_input.refiner_responses", level="INFO") as cm,
            ):
                res = ref.refine("test draft")
            self.assertEqual(res.used_fallback, "asr_draft")
            joined = "\n".join(cm.output)
            self.assertNotIn(sentinel, joined)
            self.assertIn("refiner_retry_scheduled", joined)
            self.assertIn("stage=auth_pre_send", joined)
            self.assertIn("status=503 code=oauth_transient", joined)
            self.assertIn("refiner_fallback target=asr_draft", joined)
            self.assertIn("code=invalid_grant stop=non_retryable", joined)
        finally:
            ref.close()

    def test_codex_cli_audio_retry_log_and_agy_conversation_cold_fallback_log(self) -> None:
        # 1. codex-cli single-hop audio retry logs WARNING stage=audio without double fallback log
        sentinel = "AUDIO_RETRY_SENTINEL_SECRET"
        clock = _FakeClock(600.0)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_bin = td_path / "codex"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            cfg = Config(refiner=RefinerConfig(provider="codex-cli"))
            cfg.asr.max_retries = 1
            ref = CodexCliRefiner(
                cfg,
                env={"CODEX_BIN": str(fake_bin)},
                runtime_dir=td_path / "rt",
                clock_fn=clock,
                sleep_fn=clock.advance,
                rand_fn=lambda: 0.0,
            )
            calls = [0]

            def _fake_audio_session(**_kw: object):
                calls[0] += 1
                if calls[0] == 1:
                    raise _CodexCliRpcError(f"transient {sentinel}", source="status")
                return ("音频结果", "thr-1", 1, "gpt-6.3-astra", "low", (10, 0, 5, 0), 10, 0, "plus")

            try:
                with (
                    mock.patch.object(codex_mod, "inspect_codex_bin", return_value=(str(fake_bin), None)),
                    mock.patch.object(ref, "_run_app_server_session", side_effect=_fake_audio_session),
                    self.assertLogs("agent_voice_input.refiner_codex_cli", level="INFO") as cm_audio,
                ):
                    asr_res = ref.transcribe_audio("data:audio/wav;base64,AAAA")
                self.assertEqual(asr_res.text, "音频结果")
                self.assertEqual(asr_res.retries, 1)
                self.assertEqual(len(cm_audio.output), 1)
                self.assertIn("refiner_retry_scheduled provider=codex-cli", cm_audio.output[0])
                self.assertIn("stage=audio attempt=1 retries=1/1 kind=transient status=- code=status", cm_audio.output[0])
                self.assertNotIn(sentinel, cm_audio.output[0])
            finally:
                ref.close()

        # 2. agy hot resume rejected with source="conversation" logs fixed INFO line
        clock_agy = _FakeClock(700.0)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_agy = td_path / "agy"
            fake_agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_agy.chmod(0o755)
            cfg_agy = Config(refiner=RefinerConfig(provider="agy", include_git_status=False))
            ref_agy = AgyRefiner(
                cfg_agy,
                env={"AGY_BIN": str(fake_agy)},
                runtime_dir=td_path / "rt",
                clock_fn=clock_agy,
                sleep_fn=clock_agy.advance,
                rand_fn=lambda: 0.0,
            )
            step = [0]

            def _fake_agy_acp(**kw: object):
                step[0] += 1
                if step[0] == 1:
                    return ("第一句", "cid-1", "gemini-helium", (10, 0, 5, 0), 0)
                if step[0] == 2:
                    self.assertEqual(kw.get("conversation_id"), "cid-1")
                    raise _AgyRpcError("expired", source="conversation")
                self.assertEqual(kw.get("conversation_id"), "")
                return ("冷建成功", "cid-2", "gemini-helium", (12, 0, 6, 0), 0)

            try:
                with (
                    mock.patch.object(agy_mod, "inspect_agy_bin", return_value=(str(fake_agy), None)),
                    mock.patch.object(ref_agy, "_run_acp_session", side_effect=_fake_agy_acp),
                ):
                    r1 = ref_agy.refine("第一句", session_key="sess-conv")
                    self.assertEqual(r1.text, "第一句")
                    with self.assertLogs("agent_voice_input.refiner_agy", level="INFO") as cm_agy:
                        r2 = ref_agy.refine("第二句", session_key="sess-conv")
                self.assertEqual(r2.text, "冷建成功")
                self.assertTrue(
                    any(
                        "agy session/resume rejected (source=conversation); falling back to cold session" in ln
                        for ln in cm_agy.output
                    ),
                    cm_agy.output,
                )
            finally:
                ref_agy.close()


if __name__ == "__main__":
    unittest.main()
