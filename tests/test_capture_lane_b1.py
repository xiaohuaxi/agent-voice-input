"""Deterministic race & behavior tests for Phase 2B (B1 single-owner capture_lane)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest import mock
import wave

from agent_voice_input.app_scope import GHOSTTY_BUNDLE_ID
from agent_voice_input.asr_providers import AsrResult
from agent_voice_input.audio_proc import AudioGateResult
from agent_voice_input.cancel import CancelToken, OperationCancelled, wait_event
from agent_voice_input.config import (
    AsrConfig,
    AudioConfig,
    Config,
    DEFAULT_LINUX_TAIL_DRAIN_SEC,
    DEFAULT_MACOS_TAIL_DRAIN_SEC,
    DEFAULT_WSL_TAIL_DRAIN_SEC,
    HotkeyConfig,
    RefinerConfig,
)
from agent_voice_input.daemon import VoiceInputDaemon
from agent_voice_input.hud import (
    CENTER_HUD_STATES,
    STARTING_MIC_HUD_COPY,
    default_hud_duration_ms,
    format_starting_mic_hud_text,
)
from agent_voice_input.platform_common import (
    ForegroundWindow,
    JsonlShimMixin,
    MicrophoneUnavailableError,
    PasteOutcome,
)
from agent_voice_input.platform_linux import LinuxPlatform, _generate_sine_pcm16
from agent_voice_input.platform_macos import MacOSPlatform, _APPLE_SEP, _FrontmostProbeResult
from agent_voice_input._tmux import TmuxClientInfo, TmuxPaneInfo, TmuxServerSnapshot
from agent_voice_input.session_ctx import SessionTracker
from agent_voice_input.platform_wsl import WslPlatform
from agent_voice_input.refiner_core import RefinerResult


def _make_valid_wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(_generate_sine_pcm16(440.0, duration_ms=500, amplitude=0.35))
    return buf.getvalue()


class _FakeB1Platform:
    """Minimal controllable platform for deterministic B1 capture_lane race tests."""

    def __init__(self, wav_bytes: bytes = b"") -> None:
        self.wav_bytes = wav_bytes or _make_valid_wav()
        self.hud_calls: list[tuple[str, dict[str, Any]]] = []
        self.beeps: list[str] = []
        self.deliveries: list[tuple[str, ForegroundWindow | None]] = []
        self._delivery_cond = threading.Condition()
        self.start_calls = 0
        self.stop_calls = 0
        self.cancel_calls = 0
        self.is_recording = False
        self.last_audio_error = ""
        self._last_stop_recorder_lost = False
        self._recorder_lost_cb: Any = None
        self._start_hook: Any = None
        self._stop_hook: Any = None
        self._fg_hook: Any = None
        self._event_worker: threading.Thread | None = None

    def set_recorder_lost_callback(self, cb: Any) -> None:
        self._recorder_lost_cb = cb

    def start_recording(
        self,
        runtime_dir: Path,
        *,
        loopback: bool = False,
        seq_id: int | None = None,
        cancel_token: CancelToken | None = None,
    ) -> None:
        del runtime_dir, loopback
        self.start_calls += 1
        if self._start_hook is not None:
            self._start_hook(seq_id=seq_id, cancel_token=cancel_token)
        self.is_recording = True

    def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
        del drain
        self.stop_calls += 1
        if self._stop_hook is not None:
            self._stop_hook()
        self.is_recording = False
        return self.wav_bytes, "fake-mic"

    def cancel_recording(self) -> None:
        self.cancel_calls += 1
        self.is_recording = False

    def get_foreground_window(self) -> ForegroundWindow:
        if self._fg_hook is not None:
            return self._fg_hook()
        return ForegroundWindow(hwnd=101, process="Ghostty", title="zsh")

    def resolve_foreground_window(self, window: ForegroundWindow) -> ForegroundWindow:
        if self._fg_hook is not None:
            return self._fg_hook(window)
        return window

    def deliver_text(
        self,
        text: str,
        *,
        origin_window: ForegroundWindow | None = None,
        **_kw: Any,
    ) -> PasteOutcome:
        with self._delivery_cond:
            self.deliveries.append((text, origin_window))
            self._delivery_cond.notify_all()
        return PasteOutcome(pasted=True, clipboard=True, reason="ok")

    def wait_deliveries(self, count: int = 1, timeout: float = 3.0) -> bool:
        with self._delivery_cond:
            return self._delivery_cond.wait_for(lambda: len(self.deliveries) >= count, timeout=timeout)

    def hud(self, state: str, **kwargs: Any) -> None:
        self.hud_calls.append((state, dict(kwargs)))

    def beep(self, kind: str) -> None:
        self.beeps.append(kind)

    def start_listener(self, callback: Any) -> None:
        del callback

    def close(self, *, deadline: float | None = None) -> None:
        pass


class _StaticASR:
    def transcribe(self, wav_bytes: bytes, **kw: Any) -> AsrResult:
        del wav_bytes, kw
        return AsrResult(text="hello world", provider="groq", model="whisper", latency_ms=5)


class _PassRefiner:
    def refine(self, asr_res: Any, **kw: Any) -> RefinerResult:
        del kw
        txt = asr_res.text if hasattr(asr_res, "text") else str(asr_res)
        return RefinerResult(text=txt, provider="openai", model="gpt-5-mini", latency_ms=5)


class TestCaptureLaneB1(unittest.TestCase):
    def _make_daemon(
        self,
        tmp: Path,
        plat: _FakeB1Platform,
        *,
        lang: str = "zh",
    ) -> VoiceInputDaemon:
        cfg = Config()
        cfg.audio.beep = False
        cfg.hotkey.debounce_ms = 0
        cfg.hotkey.scope = "all"
        cfg.ui.language = lang
        return VoiceInputDaemon(
            cfg,
            platform=plat,
            asr_provider=_StaticASR(),
            refiner=_PassRefiner(),
            runtime_dir=tmp,
            env={"GROQ_API_KEY": "gsk_test"},
        )

    def test_legacy_four_lock_and_startup_hook_symbols_removed(self) -> None:
        """B1 structural check: legacy 4-lock startup cancel and 3-method platform hooks are completely gone."""
        for attr in ("arm_recording_startup", "abort_recording_startup", "disarm_recording_startup"):
            for cls in (JsonlShimMixin, LinuxPlatform, MacOSPlatform, WslPlatform):
                self.assertFalse(hasattr(cls, attr), f"{cls.__name__} still exposes {attr}")
        with tempfile.TemporaryDirectory(prefix="avi-b1-struct-") as td:
            plat = _FakeB1Platform()
            d = self._make_daemon(Path(td), plat)
            try:
                for attr in (
                    "_trigger_lock",
                    "_ctrl_trigger_q",
                    "_ctrl_trigger_cv",
                    "_ctrl_trigger_worker",
                    "_aborted_startup_seqs",
                    "_last_aborted_startup_seq",
                    "_pop_queued_start_cancel_or_arm",
                    "_abort_recording_startup_if_seq",
                ):
                    self.assertFalse(hasattr(d, attr), f"VoiceInputDaemon still has legacy {attr}")
            finally:
                d.close()

    def test_hold_cancel_from_event_worker_cancels_blocked_startup_in_milliseconds(self) -> None:
        """Native hotkey hold_cancel arriving via _event_worker cancels a 15s-blocked start_recording in milliseconds."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-hold-") as td:
            plat = _FakeB1Platform()
            entered = threading.Event()
            exited = threading.Event()
            saw_cancelled = threading.Event()

            def _blocked_start(*, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                del seq_id
                entered.set()
                assert cancel_token is not None
                # Simulate macOS 15s permission wait woken immediately by CancelToken.
                try:
                    wait_event(threading.Event(), timeout=15.0, cancel_token=cancel_token)
                    cancel_token.checkpoint()
                except OperationCancelled:
                    saw_cancelled.set()
                    raise
                finally:
                    exited.set()

            plat._start_hook = _blocked_start
            d = self._make_daemon(Path(td), plat)
            try:
                worker_dispatch_elapsed: list[float] = []
                worker_done = threading.Event()

                def _fake_event_worker() -> None:
                    # 1. Dispatch toggle from native hotkey event loop (must be non-blocking!).
                    t0 = time.monotonic()
                    d._on_platform_event({"event": "toggle", "hwnd": 101, "process": "Ghostty", "title": "zsh"})
                    worker_dispatch_elapsed.append(time.monotonic() - t0)
                    # Wait until capture_lane is genuinely blocked inside start_recording().
                    assert entered.wait(timeout=2.0)
                    # 2. Dispatch hold_cancel from the SAME event worker while capture_lane is blocked!
                    t1 = time.monotonic()
                    d._on_platform_event({"event": "hold_cancel", "hwnd": 101, "process": "Ghostty", "title": "zsh"})
                    worker_dispatch_elapsed.append(time.monotonic() - t1)
                    worker_done.set()

                ev_th = threading.Thread(target=_fake_event_worker, name="avi-fake-event-worker", daemon=True)
                plat._event_worker = ev_th
                ev_th.start()

                self.assertTrue(worker_done.wait(timeout=3.0), "event worker was blocked by capture_lane!")
                self.assertTrue(exited.wait(timeout=3.0), "start_recording did not unblock promptly on hold_cancel!")
                self.assertTrue(saw_cancelled.is_set())
                self.assertLess(worker_dispatch_elapsed[0], 1.5)
                self.assertLess(worker_dispatch_elapsed[1], 1.5)

                # Wait for capture_lane to finish cleanup back to idle.
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    with d._lock:
                        if d._capture_phase == "idle" and not d._recording_active:
                            break
                    time.sleep(0.01)
                with d._lock:
                    self.assertEqual(d._capture_phase, "idle")
                    self.assertFalse(d._recording_active)
                    self.assertIsNone(d._startup_session)
                self.assertFalse(plat.is_recording)
                ev_th.join(timeout=3.0)
            finally:
                d.close()

    def test_try_commit_atomic_race_when_cancel_wins_just_as_start_recording_returns(self) -> None:
        """If cancel wins startup_tok right as start_recording() returns normally, try_commit() fails and cleans up immediately."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-commit-") as td:
            plat = _FakeB1Platform()
            ready_to_return = threading.Event()
            allow_return = threading.Event()

            def _racing_start(*, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                del seq_id, cancel_token
                # Pretend OS mic just opened right as we pause before returning.
                plat.is_recording = True
                ready_to_return.set()
                allow_return.wait(timeout=3.0)
                # Return normally (WITHOUT raising OperationCancelled) to exercise daemon's startup_tok.try_commit()!

            plat._start_hook = _racing_start
            d = self._make_daemon(Path(td), plat)
            try:
                start_res: dict[str, Any] = {}
                cancel_res: dict[str, Any] = {}

                th_start = threading.Thread(
                    target=lambda: start_res.update(d.handle_trigger("toggle", silent_hud=True)),
                    daemon=True,
                )
                th_start.start()
                self.assertTrue(ready_to_return.wait(timeout=2.0))

                with d._lock:
                    sess = d._startup_session
                    self.assertEqual(d._capture_phase, "starting")
                self.assertIsNotNone(sess)
                assert sess is not None
                seq_started = sess.seq_id

                # Fire handle_cancel concurrently; it wins startup_tok.cancel("cancelled") under self._lock.
                cancelled_evt = threading.Event()
                sess.startup_tok.bind_event(cancelled_evt)
                try:
                    th_cancel = threading.Thread(
                        target=lambda: cancel_res.update(d.handle_cancel(silent_hud=True)),
                        daemon=True,
                    )
                    th_cancel.start()
                    self.assertTrue(cancelled_evt.wait(timeout=3.0))
                finally:
                    sess.startup_tok.unbind_event(cancelled_evt)
                self.assertTrue(sess.startup_tok.is_cancelled())

                # Now let start_recording() return normally! try_commit() MUST return False and call cancel_recording()!
                allow_return.set()
                th_start.join(timeout=3.0)
                th_cancel.join(timeout=3.0)

                self.assertEqual(plat.cancel_calls, 1, "leaked live mic: cancel_recording() was not called!")
                self.assertFalse(plat.is_recording)
                self.assertFalse(start_res.get("ok"), start_res)
                self.assertEqual(start_res.get("ignored"), "cancelled", start_res)
                self.assertTrue(cancel_res.get("ok"), cancel_res)
                self.assertEqual(cancel_res.get("cancelled_recording"), seq_started)
                self.assertEqual(cancel_res.get("cancelled_ids"), [seq_started])
                with d._lock:
                    self.assertEqual(d._capture_phase, "idle")
                    self.assertFalse(d._recording_active)
                    self.assertIsNone(d._startup_session)
            finally:
                allow_return.set()
                d.close()

    @unittest.skipIf(os.name == "nt", "POSIX-only: MacOSPlatform, LinuxPlatform, and WslPlatform disconnect callbacks")
    def test_recorder_lost_callback_nonblocking_and_no_legacy_forwarder_threads(self) -> None:
        """Device disconnect callback is non-blocking onto capture_lane with zero deadlock and no legacy forwarder threads."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-disc-") as td:
            # 1. Verify VoiceInputDaemon._on_recorder_lost_async returns BEFORE gated stop_recording() completes.
            plat = _FakeB1Platform()
            stop_entered = threading.Event()
            release_stop = threading.Event()
            stop_done = threading.Event()
            stop_released_explicitly = [False]

            def _gated_stop() -> None:
                stop_entered.set()
                stop_released_explicitly[0] = release_stop.wait(timeout=6.0)
                stop_done.set()

            plat._stop_hook = _gated_stop
            d = self._make_daemon(Path(td), plat)
            try:
                r1 = d.handle_trigger("toggle", silent_hud=True)
                self.assertTrue(r1.get("ok"), r1)
                seq1 = r1["seq_id"]

                t0 = time.monotonic()
                d._on_recorder_lost_async(seq_id=seq1)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.5)
                self.assertFalse(
                    stop_done.is_set(),
                    "_on_recorder_lost_async must return before capture_lane finishes stop_recording()",
                )
                self.assertTrue(
                    stop_entered.wait(timeout=3.0),
                    "capture_lane did not invoke stop_recording() for recorder_lost",
                )
                self.assertFalse(stop_done.is_set())
                release_stop.set()
                self.assertTrue(stop_done.wait(timeout=3.0))

                # capture_lane drains recorder_lost and stops the live recording cleanly.
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    with d._lock:
                        if not d._recording_active and d._capture_phase == "idle":
                            break
                    time.sleep(0.01)
                with d._lock:
                    self.assertFalse(d._recording_active)
                    self.assertEqual(d._capture_phase, "idle")
                self.assertTrue(stop_released_explicitly[0])
                self.assertEqual(plat.stop_calls, 1)
            finally:
                release_stop.set()
                d.close()

            # 2. Verify MacOSPlatform._on_shim_internal_event does NOT spawn avi-mac-rec-disconnect thread.
            cfg = Config()
            cfg.audio.beep = False
            mac_plat = MacOSPlatform(cfg, env={})
            try:
                self.assertFalse(hasattr(mac_plat, "_rec_cleanup_threads"))
                cb_calls: list[tuple[int | None, str]] = []
                mac_plat.set_recorder_lost_callback(
                    lambda *, seq_id=None: cb_calls.append((seq_id, threading.current_thread().name))
                )
                with mac_plat._rec_cond:
                    mac_plat._cur_session = mock.MagicMock(
                        active=True,
                        aborted=False,
                        busy=False,
                        active_uid="mic-1",
                        daemon_seq_id=42,
                        force_lost_reason="",
                    )
                caller_name = threading.current_thread().name
                mac_plat._on_shim_internal_event(
                    {"event": "audio_devices_changed", "has_input": False, "input_uids": []}
                )
                self.assertEqual(cb_calls, [(42, caller_name)])
                live_names = [t.name for t in threading.enumerate()]
                self.assertNotIn("avi-mac-rec-disconnect", live_names)
            finally:
                mac_plat.close()

            # 3. Verify LinuxPlatform and WslPlatform early-exit disconnect does NOT spawn forwarder threads.
            linux_plat = LinuxPlatform(cfg, env={"WAYLAND_DISPLAY": "wayland-0"})
            wsl_plat = WslPlatform(cfg, env={})
            try:
                for name, p_inst in (("linux", linux_plat), ("wsl", wsl_plat)):
                    self.assertTrue(hasattr(p_inst, "set_recorder_lost_callback"), name)
                live_names = [t.name for t in threading.enumerate()]
                self.assertNotIn("avi-linux-early-exit", live_names)
            finally:
                linux_plat.close()
                wsl_plat.close()

    def test_slow_origin_window_probe_does_not_block_capture_lane_and_cancels_on_abort(self) -> None:
        """Slow _OriginWindowProbe runs off capture_lane, is awaited in Stage 1 after gate, and cancels on abort."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-probe-") as td:
            plat = _FakeB1Platform()
            probe1_entered = threading.Event()
            probe1_release = threading.Event()
            probe_calls = {"n": 0}
            gate_result = AudioGateResult(
                passed=True,
                reason="ok",
                wav_bytes=plat.wav_bytes,
                duration_sec=0.5,
                voiced_sec=0.4,
                rms_dbfs=-18.0,
                gain_db=0.0,
            )

            def _slow_resolve(win: ForegroundWindow) -> ForegroundWindow:
                probe_calls["n"] += 1
                idx = probe_calls["n"]
                if idx == 1:
                    probe1_entered.set()
                    probe1_release.wait(timeout=5.0)
                    return ForegroundWindow(hwnd=101, process="Ghostty", title="[resolved-1]")
                return ForegroundWindow(hwnd=202, process="Ghostty", title=f"[resolved-{idx}]")

            plat._fg_hook = _slow_resolve
            d = self._make_daemon(Path(td), plat)
            try:
                with mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_result):
                    # Recording 1 starts with unresolved origin (triggers _OriginWindowProbe) and returns immediately.
                    t0 = time.monotonic()
                    r1_start = d.handle_trigger("toggle", ForegroundWindow(hwnd=101, process="Ghostty"), silent_hud=True)
                    self.assertTrue(r1_start.get("ok"), r1_start)
                    self.assertLess(time.monotonic() - t0, 1.0)
                    self.assertTrue(probe1_entered.wait(timeout=3.0))

                    # Stop recording 1 while probe 1 is STILL blocked -> capture_lane must NOT stall!
                    t1 = time.monotonic()
                    r1_stop = d.handle_trigger("toggle", silent_hud=True)
                    self.assertTrue(r1_stop.get("ok"), r1_stop)
                    self.assertLess(time.monotonic() - t1, 1.0)

                    # Start recording 2 immediately while utterance 1's probe is STILL blocked!
                    t2 = time.monotonic()
                    r2_start = d.handle_trigger("toggle", ForegroundWindow(hwnd=202, process="Ghostty"), silent_hud=True)
                    self.assertTrue(r2_start.get("ok"), r2_start)
                    self.assertLess(time.monotonic() - t2, 1.0)
                    with d._lock:
                        tok2 = d._origin_cancel_token
                    self.assertIsNotNone(tok2)
                    assert tok2 is not None

                    # Cancel recording 2 -> cancels recording 2's origin probe token cleanly.
                    r2_cancel = d.handle_cancel(silent_hud=True)
                    self.assertTrue(r2_cancel.get("ok"), r2_cancel)
                    self.assertTrue(tok2.is_cancelled())

                    # Release probe 1 -> utterance 1 finishes Stage 1 with resolved origin title and delivers!
                    probe1_release.set()
                    self.assertTrue(plat.wait_deliveries(1, timeout=3.0))
                    self.assertEqual(len(plat.deliveries), 1)
                    _, delivered_origin = plat.deliveries[0]
                    self.assertIsNotNone(delivered_origin)
                    assert delivered_origin is not None
                    self.assertEqual(delivered_origin.title, "[resolved-1]")
            finally:
                probe1_release.set()
                d.close()

    def test_startup_hud_hint_fires_only_above_threshold_and_localizes(self) -> None:
        """Startup >threshold shows native 'processing' hint with localized text; fast startup never flashes."""
        self.assertEqual(format_starting_mic_hud_text("zh"), STARTING_MIC_HUD_COPY[0])
        self.assertEqual(format_starting_mic_hud_text("en"), STARTING_MIC_HUD_COPY[1])
        self.assertEqual(format_starting_mic_hud_text("auto"), STARTING_MIC_HUD_COPY[1])

        with tempfile.TemporaryDirectory(prefix="avi-b1-hud-") as td:
            # 1. Fast startup (< threshold): no "processing" flash.
            plat_fast = _FakeB1Platform()
            fast_hint_evt = threading.Event()
            orig_fast_hud = plat_fast.hud

            def _watch_fast_hud(state: str, **kw: Any) -> None:
                orig_fast_hud(state, **kw)
                if state == "processing":
                    fast_hint_evt.set()

            plat_fast.hud = _watch_fast_hud  # type: ignore[method-assign]
            d_fast = self._make_daemon(Path(td) / "fast", plat_fast, lang="en")
            try:
                with mock.patch.object(VoiceInputDaemon, "_STARTUP_HUD_DELAY_SEC", 0.25):
                    r_fast = d_fast.handle_trigger("toggle")
                    self.assertTrue(r_fast.get("ok"), r_fast)
                    # Timer must already be cancelled when entering live; brief negative event check confirms no late fire.
                    with d_fast._lock:
                        self.assertIsNone(d_fast._startup_hud_timer)
                    self.assertFalse(fast_hint_evt.wait(timeout=0.05))
                states = [st for st, _ in plat_fast.hud_calls]
                self.assertNotIn("processing", states)
                self.assertIn("recording", states)
            finally:
                d_fast.close()

            # 2. Slow startup (> threshold) completing to live: emits processing hint then transitions to recording.
            plat_slow = _FakeB1Platform()
            allow_slow = threading.Event()
            hint_seen = threading.Event()
            orig_hud = plat_slow.hud

            def _watch_hud(state: str, **kw: Any) -> None:
                orig_hud(state, **kw)
                if state == "processing":
                    hint_seen.set()

            plat_slow.hud = _watch_hud  # type: ignore[method-assign]
            plat_slow._start_hook = lambda **_kw: allow_slow.wait(timeout=3.0)
            d_slow = self._make_daemon(Path(td) / "slow", plat_slow, lang="en")
            try:
                with mock.patch.object(VoiceInputDaemon, "_STARTUP_HUD_DELAY_SEC", 0.04):
                    res_slow: dict[str, Any] = {}
                    th = threading.Thread(
                        target=lambda: res_slow.update(d_slow.handle_trigger("toggle")),
                        daemon=True,
                    )
                    th.start()
                    self.assertTrue(hint_seen.wait(timeout=2.0), "starting HUD hint did not appear after delay")
                    allow_slow.set()
                    th.join(timeout=2.0)
                self.assertTrue(res_slow.get("ok"), res_slow)
                proc_calls = [(st, kw) for st, kw in plat_slow.hud_calls if st == "processing"]
                self.assertEqual(len(proc_calls), 1)
                self.assertEqual(proc_calls[0][1].get("text"), STARTING_MIC_HUD_COPY[1])
                self.assertEqual(proc_calls[0][1].get("layer"), "main")
                self.assertTrue(proc_calls[0][1].get("clear_toast"))
                self.assertEqual(plat_slow.hud_calls[-1][0], "recording")
            finally:
                allow_slow.set()
                d_slow.close()

            # 3. Slow startup (> threshold) that fails with MicrophoneUnavailableError clears the startup main HUD.
            plat_err = _FakeB1Platform()
            allow_err = threading.Event()
            err_hint_seen = threading.Event()
            orig_err_hud = plat_err.hud

            def _watch_err_hud(state: str, **kw: Any) -> None:
                orig_err_hud(state, **kw)
                if state == "processing":
                    err_hint_seen.set()

            plat_err.hud = _watch_err_hud  # type: ignore[method-assign]

            def _failing_start(**_kw: Any) -> None:
                allow_err.wait(timeout=3.0)
                raise MicrophoneUnavailableError("mic denied", reason_code="permission_denied")

            plat_err._start_hook = _failing_start
            d_err = self._make_daemon(Path(td) / "err", plat_err, lang="zh")
            try:
                with mock.patch.object(VoiceInputDaemon, "_STARTUP_HUD_DELAY_SEC", 0.04):
                    res_err: dict[str, Any] = {}
                    th = threading.Thread(
                        target=lambda: res_err.update(d_err.handle_trigger("toggle")),
                        daemon=True,
                    )
                    th.start()
                    self.assertTrue(err_hint_seen.wait(timeout=2.0))
                    allow_err.set()
                    th.join(timeout=2.0)
                self.assertFalse(res_err.get("ok"), res_err)
                proc_calls = [(st, kw) for st, kw in plat_err.hud_calls if st == "processing"]
                self.assertEqual(len(proc_calls), 1)
                self.assertEqual(proc_calls[0][1].get("text"), STARTING_MIC_HUD_COPY[0])
                # Error HUD must clear the temporary startup main HUD (clear_main=True).
                err_calls = [(st, kw) for st, kw in plat_err.hud_calls if st != "processing"]
                self.assertTrue(err_calls, "expected error HUD call after startup failure")
                self.assertTrue(err_calls[-1][1].get("clear_main"), f"startup main HUD leaked: {plat_err.hud_calls}")
            finally:
                allow_err.set()
                d_err.close()

    def test_p1_3_shim_disconnected_queued_behind_ptt_start_auto_stops_on_lane(self) -> None:
        """P1-3: shim_disconnected enters capture_lane FIFO and matches _recording_shim_id on lane."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p13-") as td:
            plat = _FakeB1Platform()
            stop1_entered = threading.Event()
            allow_stop1 = threading.Event()
            orig_stop = plat.stop_recording

            def _gated_stop(*, drain: bool = True) -> tuple[bytes, str]:
                if plat.stop_calls == 0:
                    stop1_entered.set()
                    allow_stop1.wait(timeout=3.0)
                return orig_stop(drain=drain)

            plat.stop_recording = _gated_stop  # type: ignore[method-assign]
            d = self._make_daemon(Path(td), plat)
            try:
                # Start recording #1 and begin stopping it (holding capture_lane busy).
                r1 = d.handle_trigger("toggle", ForegroundWindow(101, "Ghostty", "zsh"), silent_hud=True)
                self.assertTrue(r1.get("ok"), r1)
                stop_th = threading.Thread(
                    target=lambda: d.handle_trigger("toggle", silent_hud=True),
                    daemon=True,
                )
                stop_th.start()
                self.assertTrue(stop1_entered.wait(timeout=2.0))

                # While capture_lane is still draining stop #1, native shim emits ptt_start(55)
                # immediately followed by shim_disconnected(55) from the event thread (wait=False).
                d._on_platform_event_async(
                    {
                        "event": "ptt_start",
                        "hwnd": 101,
                        "process": "Ghostty",
                        "title": "zsh",
                        "_shim_instance_id": 55,
                    }
                )
                d._on_platform_event_async({"event": "shim_disconnected", "_shim_instance_id": 55})

                # Unblock stop #1 -> lane executes ptt_start(55) then shim_disconnected(55) in FIFO order.
                allow_stop1.set()
                stop_th.join(timeout=2.0)

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    with d._lock:
                        if plat.stop_calls >= 2 and not d._recording_active and d._capture_phase == "idle":
                            break
                    time.sleep(0.01)
                self.assertEqual(plat.stop_calls, 2)
                self.assertFalse(plat.is_recording)
                with d._lock:
                    self.assertFalse(d._recording_active)
                    self.assertEqual(d._capture_phase, "idle")

                # Mismatched shim_instance_id queued behind ptt_start(56) must NOT stop PTT #3.
                d._on_platform_event(
                    {
                        "event": "ptt_start",
                        "hwnd": 101,
                        "process": "Ghostty",
                        "title": "zsh",
                        "_shim_instance_id": 56,
                    },
                    wait=True,
                )
                res_stale = d._handle_shim_disconnected({"event": "shim_disconnected", "_shim_instance_id": 55})
                self.assertEqual(res_stale.get("ignored"), "not_matching_ptt")
                self.assertTrue(d._recording_active)
                d.handle_trigger("ptt_cancel", silent_hud=True)
            finally:
                allow_stop1.set()
                d.close()

    def test_p1_4_windowless_ipc_toggle_locks_lightweight_origin_and_drifts_on_failure(self) -> None:
        """P1-4: windowless IPC toggle locks Window A before start_recording and marks origin_drifted on failure/conflict."""
        # Subcase A: WSL-style platform (no resolve_foreground_window) switches from A -> B during slow start_recording.
        class _WslLikePlatform(_FakeB1Platform):
            resolve_foreground_window = None  # type: ignore[assignment]

        with tempfile.TemporaryDirectory(prefix="avi-b1-p14a-") as td:
            plat = _WslLikePlatform()
            cur_fg = [ForegroundWindow(hwnd=101, process="WindowsTerminal.exe", title="Tab A")]
            plat._fg_hook = lambda: cur_fg[0]

            def _switch_during_start(*, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                del seq_id, cancel_token
                # User switches focus to Window B while mic is starting!
                cur_fg[0] = ForegroundWindow(hwnd=202, process="chrome.exe", title="Tab B")

            plat._start_hook = _switch_during_start
            d = self._make_daemon(Path(td), plat)
            try:
                gate_ok = AudioGateResult(
                    passed=True,
                    reason="ok",
                    wav_bytes=plat.wav_bytes,
                    duration_sec=0.5,
                    voiced_sec=0.4,
                    rms_dbfs=-18.0,
                    gain_db=0.0,
                )
                with mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_ok):
                    r_start = d.handle_trigger("toggle", silent_hud=True)
                    self.assertTrue(r_start.get("ok"), r_start)
                    with d._lock:
                        self.assertEqual(d._origin_win.hwnd, 101)
                        self.assertEqual(d._origin_win.title, "Tab A")
                        self.assertFalse(d._origin_win.origin_drifted)
                    r_stop = d.handle_trigger("toggle", silent_hud=True)
                    self.assertTrue(r_stop.get("ok"), r_stop)
                    self.assertTrue(plat.wait_deliveries(1, timeout=3.0))
                    self.assertEqual(len(plat.deliveries), 1)
                    _, origin = plat.deliveries[0]
                    assert origin is not None
                    self.assertEqual(origin.hwnd, 101)
                    self.assertFalse(origin.origin_drifted)
            finally:
                d.close()

        # Subcase B: Platform WITH resolve_foreground_window returning Window B detects conflict against lightweight Window A.
        with tempfile.TemporaryDirectory(prefix="avi-b1-p14b-") as td:
            plat_b = _FakeB1Platform()
            plat_b.get_foreground_window = lambda: ForegroundWindow(hwnd=101, process="Ghostty", title="zsh")  # type: ignore[method-assign]
            plat_b.resolve_foreground_window = lambda _w=None: ForegroundWindow(hwnd=202, process="Safari", title="Docs")  # type: ignore[method-assign]
            d_b = self._make_daemon(Path(td), plat_b)
            try:
                gate_ok = AudioGateResult(
                    passed=True,
                    reason="ok",
                    wav_bytes=plat_b.wav_bytes,
                    duration_sec=0.5,
                    voiced_sec=0.4,
                    rms_dbfs=-18.0,
                    gain_db=0.0,
                )
                with mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_ok):
                    r_start = d_b.handle_trigger("toggle", silent_hud=True)
                    self.assertTrue(r_start.get("ok"), r_start)
                    r_stop = d_b.handle_trigger("toggle", silent_hud=True)
                    self.assertTrue(r_stop.get("ok"), r_stop)
                    self.assertTrue(plat_b.wait_deliveries(1, timeout=3.0))
                    self.assertEqual(len(plat_b.deliveries), 1)
                    _, origin_b = plat_b.deliveries[0]
                    assert origin_b is not None
                    self.assertTrue(origin_b.origin_drifted, f"expected conflict drift, got {origin_b}")
            finally:
                d_b.close()

        # Subcase C: Lightweight foreground probe failure marks origin_drifted=True immediately (never re-samples B).
        with tempfile.TemporaryDirectory(prefix="avi-b1-p14c-") as td:
            plat_c = _WslLikePlatform()
            calls = {"n": 0}

            def _fail_first_then_b() -> ForegroundWindow:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("fg_window rpc timeout")
                return ForegroundWindow(hwnd=202, process="chrome.exe", title="Window B")

            plat_c._fg_hook = _fail_first_then_b
            d_c = self._make_daemon(Path(td), plat_c)
            try:
                r_start = d_c.handle_trigger("toggle", silent_hud=True)
                self.assertTrue(r_start.get("ok"), r_start)
                with d_c._lock:
                    self.assertTrue(d_c._origin_win.origin_drifted)
                self.assertEqual(calls["n"], 1, "must not re-sample Window B after initial probe failed")
                d_c.handle_trigger("ptt_cancel", silent_hud=True)
            finally:
                d_c.close()

    def test_p1_5_atomic_fast_cancel_or_enqueue_for_ipc_and_try_commit_loss(self) -> None:
        """P1-5: single-lock fast-cancel-or-enqueue works for IPC cancel socket and try_commit() loss fallback."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p15-") as td:
            plat = _FakeB1Platform()
            entered = threading.Event()

            def _slow_start(*, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                del seq_id
                entered.set()
                assert cancel_token is not None
                wait_event(threading.Event(), timeout=15.0, cancel_token=cancel_token)
                cancel_token.checkpoint()

            plat._start_hook = _slow_start
            d = self._make_daemon(Path(td), plat)
            try:
                # 1. IPC socket cancel atomically fast-cancels blocked starting session.
                start_res: dict[str, Any] = {}
                th_start = threading.Thread(
                    target=lambda: start_res.update(
                        d.handle_trigger("toggle", ForegroundWindow(101, "Ghostty", "zsh"), silent_hud=True)
                    ),
                    daemon=True,
                )
                th_start.start()
                self.assertTrue(entered.wait(timeout=2.0))

                c_sock, s_sock = socket.socketpair()
                try:
                    c_sock.settimeout(2.0)
                    handed_off = d._dispatch_control_trigger(s_sock, {"cmd": "cancel", "silent_hud": True})
                    self.assertTrue(handed_off)
                    raw_reply = c_sock.recv(4096)
                    reply = json.loads(raw_reply.decode("utf-8").strip())
                finally:
                    c_sock.close()
                    try:
                        s_sock.close()
                    except OSError:
                        pass
                th_start.join(timeout=2.0)
                self.assertTrue(reply.get("ok"), reply)
                self.assertEqual(reply.get("cancelled_recording"), 1)
                self.assertEqual(start_res.get("ignored"), "cancelled")

                # 2. P1-A: Single-lock arbitration when mark_cancelled() loses to try_commit():
                #    a third concurrent toggle MUST NOT jump ahead of cancel in _capture_q;
                #    recording #2 is cancelled (never submitted to ASR) and background utterance #1 survives!
                plat._start_hook = None
                ref1_entered = threading.Event()
                ref1_release = threading.Event()
                asr_calls = [0]

                class _CountingASR:
                    def transcribe(self, wav_bytes: bytes, **kw: Any) -> AsrResult:
                        del wav_bytes, kw
                        asr_calls[0] += 1
                        return AsrResult(text=f"utt-{asr_calls[0]}", provider="groq", model="whisper", latency_ms=5)

                class _BlockingRefiner:
                    def refine(self, asr_res: Any, **kw: Any) -> RefinerResult:
                        del kw
                        ref1_entered.set()
                        ref1_release.wait(timeout=5.0)
                        txt = asr_res.text if hasattr(asr_res, "text") else str(asr_res)
                        return RefinerResult(text=f"refined:{txt}", provider="openai", model="gpt-5-mini", latency_ms=5)

                d.asr_provider = _CountingASR()  # type: ignore[assignment]
                d.refiner = _BlockingRefiner()  # type: ignore[assignment]
                gate_ok = AudioGateResult(
                    passed=True,
                    reason="ok",
                    wav_bytes=plat.wav_bytes,
                    duration_sec=0.5,
                    voiced_sec=0.4,
                    rms_dbfs=-18.0,
                    gain_db=0.0,
                )
                entered2 = threading.Event()
                allow_return2 = threading.Event()
                cancel_saw_commit = threading.Event()
                toggle3_entering = threading.Event()
                toggle3_thread_ref: list[threading.Thread | None] = [None]
                orig_mark_cancelled = CancelToken.mark_cancelled
                orig_capture_cv = d._capture_cv

                class _ProbingCV:
                    def __init__(self, inner: threading.Condition) -> None:
                        self._inner = inner

                    def __enter__(self) -> bool:
                        if toggle3_thread_ref[0] is not None and threading.current_thread() is toggle3_thread_ref[0]:
                            toggle3_entering.set()
                        return self._inner.__enter__()

                    def __exit__(self, *args: Any) -> Any:
                        return self._inner.__exit__(*args)

                    def __getattr__(self, name: str) -> Any:
                        return getattr(self._inner, name)

                def _race_start2(*, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                    del seq_id
                    assert cancel_token is not None
                    # Commit before returning while _capture_phase is still "starting" so
                    # cancel's mark_cancelled() deterministically loses under _capture_cv!
                    self.assertTrue(cancel_token.try_commit())
                    entered2.set()
                    allow_return2.wait(timeout=3.0)

                def _contending_mark_cancelled(
                    tok_self: CancelToken, reason: str = "cancelled"
                ) -> tuple[bool, list[threading.Event], list[Any]]:
                    res = orig_mark_cancelled(tok_self, reason)
                    if not res[0]:
                        cancel_saw_commit.set()
                        # Wait while STILL holding _capture_cv until toggle3 reaches _capture_cv.__enter__()!
                        toggle3_entering.wait(timeout=3.0)
                    return res

                with mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_ok):
                    win = ForegroundWindow(101, "Ghostty", "zsh")
                    # Put utterance #1 into background refining.
                    self.assertTrue(d.handle_trigger("toggle", win, silent_hud=True)["ok"])
                    self.assertTrue(d.handle_trigger("toggle", win, silent_hud=True)["ok"])
                    self.assertTrue(ref1_entered.wait(timeout=2.0))

                    # Start utterance #2 (commits token inside _race_start2 and pauses before returning).
                    plat._start_hook = _race_start2
                    start2_res: dict[str, Any] = {}
                    th_start2 = threading.Thread(
                        target=lambda: start2_res.update(d.handle_trigger("toggle", win, silent_hud=True)),
                        daemon=True,
                    )
                    th_start2.start()
                    self.assertTrue(entered2.wait(timeout=2.0))

                    cancel2_res: dict[str, Any] = {}
                    toggle3_res: dict[str, Any] = {}
                    d._capture_cv = _ProbingCV(orig_capture_cv)  # type: ignore[assignment]
                    try:
                        with mock.patch.object(CancelToken, "mark_cancelled", _contending_mark_cancelled):
                            th_cancel2 = threading.Thread(
                                target=lambda: cancel2_res.update(d.handle_cancel(silent_hud=True)),
                                daemon=True,
                            )
                            th_cancel2.start()
                            self.assertTrue(cancel_saw_commit.wait(timeout=2.0))

                            # Launch competing third toggle WHILE cancel2 holds _capture_cv after losing mark_cancelled.
                            plat._start_hook = None

                            def _run_toggle3() -> None:
                                toggle3_res.update(d.handle_trigger("toggle", win, silent_hud=True))

                            th_toggle3 = threading.Thread(target=_run_toggle3, daemon=True)
                            toggle3_thread_ref[0] = th_toggle3
                            th_toggle3.start()

                            with orig_capture_cv:
                                q2_ok = orig_capture_cv.wait_for(lambda: len(d._capture_q) >= 2, timeout=3.0)
                                orig_capture_cv.notify()
                                queued_kinds = [c.kind for c in d._capture_q]
                            self.assertTrue(q2_ok, f"expected 2 queued capture cmds, got {queued_kinds}")
                            self.assertEqual(
                                queued_kinds,
                                ["cancel", "trigger"],
                                f"third toggle jumped ahead of cancel! queue={queued_kinds}",
                            )
                            allow_return2.set()
                            th_start2.join(timeout=3.0)
                            th_cancel2.join(timeout=3.0)
                            th_toggle3.join(timeout=3.0)
                    finally:
                        d._capture_cv = orig_capture_cv

                    self.assertTrue(start2_res.get("ok"), start2_res)
                    seq2 = start2_res["seq_id"]
                    self.assertTrue(cancel2_res.get("ok"), cancel2_res)
                    self.assertEqual(cancel2_res.get("cancelled_recording"), seq2, cancel2_res)
                    # Toggle #3 ran AFTER cancel2 -> started fresh recording #3 rather than submitting #2!
                    self.assertTrue(toggle3_res.get("ok"), toggle3_res)
                    self.assertEqual(toggle3_res.get("state"), "recording", toggle3_res)
                    self.assertTrue(d._recording_active)
                    self.assertEqual(asr_calls[0], 1, "cancelled utterance #2 must never be submitted to ASR")

                    # Background utterance #1 was NOT killed by cancel2 and delivers cleanly!
                    ref1_release.set()
                    self.assertTrue(plat.wait_deliveries(1, timeout=3.0))
                    self.assertEqual(len(plat.deliveries), 1)
                    self.assertEqual(plat.deliveries[0][0], "refined:utt-1")
                    d.handle_trigger("ptt_cancel", silent_hud=True)
            finally:
                allow_return2.set() if "allow_return2" in locals() else None
                toggle3_entering.set() if "toggle3_entering" in locals() else None
                ref1_release.set() if "ref1_release" in locals() else None
                d.close()

    def test_p1_6_arrival_ts_debounce_prevents_swallowing_backlogged_keys(self) -> None:
        """P1-6: _last_trigger_ts uses arrival_ts so backlogged keys during slow start or cancel are never debounced."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p16-") as td:
            now = [100.0]
            plat = _FakeB1Platform()
            entered = threading.Event()
            release = threading.Event()
            release_c = threading.Event()

            def _slow_first_start(*, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                del cancel_token
                if seq_id == 1:
                    entered.set()
                    release.wait(timeout=6.0)

            plat._start_hook = _slow_first_start
            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            cfg.hotkey.scope = "all"
            d = VoiceInputDaemon(
                cfg,
                platform=plat,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                runtime_dir=Path(td),
                env={"GROQ_API_KEY": "gsk_test"},
                clock_fn=lambda: now[0],
            )
            try:
                win = ForegroundWindow(101, "Ghostty", "zsh")
                r1_box: dict[str, Any] = {}
                th1 = threading.Thread(
                    target=lambda: r1_box.update(d.handle_trigger("toggle", win, silent_hud=True)),
                    daemon=True,
                )
                th1.start()
                self.assertTrue(entered.wait(timeout=2.0))

                # User presses stop at t=100.5 and next start at t=101.1 while start #1 is still blocked.
                r2_box: dict[str, Any] = {}
                r3_box: dict[str, Any] = {}
                now[0] = 100.5
                th2 = threading.Thread(
                    target=lambda: r2_box.update(d.handle_trigger("toggle", win, silent_hud=True)),
                    daemon=True,
                )
                th2.start()
                with d._capture_cv:
                    q1_ok = d._capture_cv.wait_for(lambda: len(d._capture_q) >= 1, timeout=3.0)
                    d._capture_cv.notify()
                self.assertTrue(q1_ok, "second toggle did not enqueue while slow start #1 was blocked")
                now[0] = 101.1
                th3 = threading.Thread(
                    target=lambda: r3_box.update(d.handle_trigger("toggle", win, silent_hud=True)),
                    daemon=True,
                )
                th3.start()
                with d._capture_cv:
                    q2_ok = d._capture_cv.wait_for(lambda: len(d._capture_q) >= 2, timeout=3.0)
                    d._capture_cv.notify()
                self.assertTrue(q2_ok, "third toggle did not enqueue while slow start #1 was blocked")

                # Slow start #1 finishes at execution time t=102.0 (> 101.1!).
                now[0] = 102.0
                release.set()
                th1.join(timeout=2.0)
                th2.join(timeout=2.0)
                th3.join(timeout=2.0)

                self.assertTrue(r1_box.get("ok"), r1_box)
                self.assertTrue(r2_box.get("ok"), r2_box)
                # Key 3 must NOT be debounced as negative delta (101.1 - 102.0 < 0)!
                self.assertTrue(r3_box.get("ok"), r3_box)
                self.assertEqual(r3_box.get("state"), "recording", r3_box)
                self.assertTrue(d._recording_active)
                d.handle_trigger("ptt_cancel", silent_hud=True)

                # Also verify fast-cancel cleanup time does not advance _last_trigger_ts past queued next key.
                now[0] = 200.0
                entered_c = threading.Event()
                at_release_c = threading.Event()

                def _slow_cancel_start(*, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                    del seq_id
                    entered_c.set()
                    assert cancel_token is not None
                    wait_event(threading.Event(), timeout=5.0, cancel_token=cancel_token)
                    # Simulate slow cleanup advancing execution clock to 201.5 before returning.
                    now[0] = 201.5
                    at_release_c.set()
                    release_c.wait(timeout=6.0)
                    cancel_token.checkpoint()

                plat._start_hook = _slow_cancel_start
                th_cs = threading.Thread(
                    target=lambda: d.handle_trigger("toggle", win, silent_hud=True),
                    daemon=True,
                )
                th_cs.start()
                self.assertTrue(entered_c.wait(timeout=2.0))

                now[0] = 200.3
                cancel_box: dict[str, Any] = {}
                th_cc = threading.Thread(
                    target=lambda: cancel_box.update(d.handle_cancel(silent_hud=True)),
                    daemon=True,
                )
                th_cc.start()
                self.assertTrue(at_release_c.wait(timeout=3.0), "slow cancel cleanup did not reach release_c gate")
                self.assertGreaterEqual(now[0], 201.5, "slow cancel cleanup did not reach release_c gate")
                # Next start arrives at t=200.9 (after cancel arrival 200.3, before cleanup finishes at 201.5).
                plat._start_hook = None
                now[0] = 200.9
                next_box: dict[str, Any] = {}
                th_next = threading.Thread(
                    target=lambda: next_box.update(d.handle_trigger("toggle", win, silent_hud=True)),
                    daemon=True,
                )
                th_next.start()
                with d._capture_cv:
                    qn_ok = d._capture_cv.wait_for(lambda: len(d._capture_q) >= 1, timeout=3.0)
                    d._capture_cv.notify()
                self.assertTrue(qn_ok, "next toggle did not enqueue during slow cancel cleanup")
                now[0] = 201.5
                release_c.set()
                th_cs.join(timeout=2.0)
                th_cc.join(timeout=2.0)
                th_next.join(timeout=2.0)
                self.assertTrue(cancel_box.get("ok"), cancel_box)
                self.assertTrue(next_box.get("ok"), next_box)
                self.assertEqual(next_box.get("state"), "recording", next_box)
                d.handle_trigger("ptt_cancel", silent_hud=True)
            finally:
                release.set()
                release_c.set()
                d.close()

    def test_p2_1_already_stopped_absorbs_toggle_during_auto_stop_and_recorder_lost_drain(self) -> None:
        """P2-1: toggle arriving during auto-stop or recorder_lost stop_recording() drain is absorbed as already_stopped."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p21-") as td:
            now = [10.0]
            plat = _FakeB1Platform()
            stop_entered = threading.Event()
            stop_release = threading.Event()
            return_empty = [False]
            orig_stop = plat.stop_recording

            def _slow_stop(*, drain: bool = True) -> tuple[bytes, str]:
                stop_entered.set()
                stop_release.wait(timeout=6.0)
                if return_empty[0]:
                    plat.stop_calls += 1
                    plat.is_recording = False
                    return b"", "fake-mic"
                return orig_stop(drain=drain)

            plat.stop_recording = _slow_stop  # type: ignore[method-assign]
            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            cfg.hotkey.scope = "all"
            d = VoiceInputDaemon(
                cfg,
                platform=plat,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                runtime_dir=Path(td),
                env={"GROQ_API_KEY": "gsk_test"},
                clock_fn=lambda: now[0],
            )
            try:
                win = ForegroundWindow(101, "Ghostty", "zsh")
                # Subcase A: max-duration auto-stop drain
                r1 = d.handle_trigger("toggle", win, silent_hud=True)
                self.assertTrue(r1.get("ok"), r1)
                seq1 = r1["seq_id"]

                now[0] = 20.0
                th_auto = threading.Thread(
                    target=lambda: d.handle_trigger("toggle", expected_seq_id=seq1, silent_hud=True),
                    daemon=True,
                )
                th_auto.start()
                self.assertTrue(stop_entered.wait(timeout=2.0))

                # User taps toggle at t=20.3 while auto-stop is still draining.
                now[0] = 20.3
                user_box: dict[str, Any] = {}
                th_user = threading.Thread(
                    target=lambda: user_box.update(d.handle_trigger("toggle", win, silent_hud=True)),
                    daemon=True,
                )
                th_user.start()
                with d._capture_cv:
                    q_auto_ok = d._capture_cv.wait_for(lambda: len(d._capture_q) >= 1, timeout=3.0)
                    d._capture_cv.notify()
                self.assertTrue(q_auto_ok, "user toggle did not enqueue during auto-stop drain")

                # Drain finishes at t=20.8.
                now[0] = 20.8
                stop_release.set()
                th_auto.join(timeout=2.0)
                th_user.join(timeout=2.0)

                self.assertTrue(user_box.get("ok"), user_box)
                self.assertEqual(user_box.get("ignored"), "already_stopped", user_box)
                self.assertFalse(d._recording_active)

                # Single-use absorption: a subsequent toggle at t=21.0 starts a fresh recording!
                now[0] = 21.0
                r_next = d.handle_trigger("toggle", win, silent_hud=True)
                self.assertTrue(r_next.get("ok"), r_next)
                self.assertEqual(r_next.get("state"), "recording", r_next)
                seq2 = r_next["seq_id"]

                # Subcase B: recorder_lost drain with no valid audio (fails gate, not inflight).
                stop_entered.clear()
                stop_release.clear()
                return_empty[0] = True
                now[0] = 35.0
                d._on_recorder_lost_async(seq_id=seq2)
                self.assertTrue(stop_entered.wait(timeout=2.0))

                now[0] = 35.3
                user_lost_box: dict[str, Any] = {}
                th_user_lost = threading.Thread(
                    target=lambda: user_lost_box.update(d.handle_trigger("toggle", win, silent_hud=True)),
                    daemon=True,
                )
                th_user_lost.start()
                with d._capture_cv:
                    q_lost_ok = d._capture_cv.wait_for(lambda: len(d._capture_q) >= 1, timeout=3.0)
                    d._capture_cv.notify()
                self.assertTrue(q_lost_ok, "user toggle did not enqueue during recorder_lost drain")

                now[0] = 35.8
                stop_release.set()
                th_user_lost.join(timeout=2.0)
                self.assertTrue(user_lost_box.get("ok"), user_lost_box)
                self.assertEqual(user_lost_box.get("ignored"), "already_stopped", user_lost_box)
                self.assertFalse(d._recording_active)
            finally:
                stop_release.set()
                d.close()

    def test_p2_2_native_ptt_cancel_fast_aborts_slow_ptt_startup_and_preserves_bg_refiner(self) -> None:
        """P2-2: native ptt_cancel fast-aborts & head-aborts matching PTT startup without toast or cancelling bg refiner."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p22-") as td:
            plat = _FakeB1Platform()
            ref_entered = threading.Event()
            ref_release = threading.Event()

            class _SlowRefiner:
                def refine(self, asr_res: Any, **kw: Any) -> RefinerResult:
                    del kw
                    ref_entered.set()
                    ref_release.wait(timeout=5.0)
                    txt = asr_res.text if hasattr(asr_res, "text") else str(asr_res)
                    return RefinerResult(text=f"refined:{txt}", provider="openai", model="gpt-5-mini", latency_ms=5)

            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            cfg.hotkey.scope = "all"
            d = VoiceInputDaemon(
                cfg,
                platform=plat,
                asr_provider=_StaticASR(),
                refiner=_SlowRefiner(),
                runtime_dir=Path(td),
                env={"GROQ_API_KEY": "gsk_test"},
            )
            try:
                gate_ok = AudioGateResult(
                    passed=True,
                    reason="ok",
                    wav_bytes=plat.wav_bytes,
                    duration_sec=0.5,
                    voiced_sec=0.4,
                    rms_dbfs=-18.0,
                    gain_db=0.0,
                )
                win = ForegroundWindow(101, "Ghostty", "zsh")
                with mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_ok):
                    # Utterance #1 enters background refining.
                    self.assertTrue(d.handle_trigger("toggle", win, silent_hud=True)["ok"])
                    self.assertTrue(d.handle_trigger("toggle", win, silent_hud=True)["ok"])
                    self.assertTrue(ref_entered.wait(timeout=2.0))

                    # Utterance #2 starts via native ptt_start(77) and blocks in 15s start_recording().
                    start2_entered = threading.Event()
                    saw_cancelled = threading.Event()

                    def _blocked_ptt_start(*, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                        del seq_id
                        start2_entered.set()
                        assert cancel_token is not None
                        try:
                            wait_event(threading.Event(), timeout=15.0, cancel_token=cancel_token)
                            cancel_token.checkpoint()
                        except OperationCancelled:
                            saw_cancelled.set()
                            raise

                    plat._start_hook = _blocked_ptt_start
                    plat.hud_calls.clear()
                    d._on_platform_event_async(
                        {
                            "event": "ptt_start",
                            "hwnd": 101,
                            "process": "Ghostty",
                            "title": "zsh",
                            "_shim_instance_id": 77,
                        }
                    )
                    self.assertTrue(start2_entered.wait(timeout=2.0))

                    # Native ptt_cancel(77) fast-aborts slow PTT startup!
                    t0 = time.monotonic()
                    d._on_platform_event_async(
                        {
                            "event": "ptt_cancel",
                            "hwnd": 101,
                            "process": "Ghostty",
                            "title": "zsh",
                            "_shim_instance_id": 77,
                        }
                    )
                    self.assertTrue(saw_cancelled.wait(timeout=3.0), "ptt_cancel did not fast-abort PTT startup!")
                    self.assertLess(time.monotonic() - t0, 1.5)

                    dl = time.monotonic() + 2.0
                    while time.monotonic() < dl:
                        with d._lock:
                            if d._capture_phase == "idle" and not d._recording_active:
                                break
                        time.sleep(0.01)
                    self.assertEqual(d._capture_phase, "idle")
                    # Must NOT emit "cancelled" toast (show_cancelled_toast=False).
                    self.assertNotIn("cancelled", [st for st, _ in plat.hud_calls])

                    # Queued head-cancel test: queue [ptt_start(77), ptt_cancel(77)] behind a busy stop/start -> never calls start_recording!
                    starts_before = plat.start_calls
                    gate_busy = threading.Event()
                    busy_entered = threading.Event()
                    plat._start_hook = lambda **_kw: (busy_entered.set(), gate_busy.wait(timeout=2.0))
                    d._on_platform_event_async(
                        {"event": "toggle", "hwnd": 101, "process": "Ghostty", "title": "zsh"}
                    )
                    self.assertTrue(busy_entered.wait(timeout=2.0))
                    d._on_platform_event_async(
                        {"event": "toggle", "hwnd": 101, "process": "Ghostty", "title": "zsh"}
                    )
                    d._on_platform_event_async(
                        {"event": "ptt_start", "hwnd": 101, "process": "Ghostty", "title": "zsh", "_shim_instance_id": 77}
                    )
                    d._on_platform_event_async(
                        {"event": "ptt_cancel", "hwnd": 101, "process": "Ghostty", "title": "zsh", "_shim_instance_id": 77}
                    )
                    plat.hud_calls.clear()
                    gate_busy.set()
                    dl = time.monotonic() + 2.0
                    while time.monotonic() < dl:
                        with d._lock:
                            if not d._capture_q and d._capture_phase == "idle":
                                break
                        time.sleep(0.01)
                    # Only the 1 busy toggle started; queued ptt_start was head-cancelled before start_recording()!
                    self.assertEqual(plat.start_calls, starts_before + 1)
                    self.assertNotIn("cancelled", [st for st, _ in plat.hud_calls])

                    # Background utterance #1 (and the completed busy toggle utterance) were NEVER cancelled
                    # by either ptt_cancel and both deliver normally once ref_release unblocks!
                    ref_release.set()
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and (d.state != "idle" or len(plat.deliveries) < 2):
                        time.sleep(0.01)
                    self.assertEqual(d.state, "idle")
                    self.assertEqual([txt for txt, _ in plat.deliveries], ["refined:hello world", "refined:hello world"])
            finally:
                ref_release.set()
                d.close()

    def test_p2_3_macos_concurrent_origin_probe_prefetches_remote_once(self) -> None:
        """P2-3: concurrent origin probe finishing before start_recording returns triggers _maybe_prefetch_remote only once."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p23a-") as td:
            plat = _FakeB1Platform()
            plat._concurrent_origin_resolve = True  # type: ignore[attr-defined]
            probe_done = threading.Event()
            prefetch_done = threading.Event()
            resolved_win = ForegroundWindow(hwnd=101, process="Ghostty", title="ssh prod")

            def _fast_resolve(win: ForegroundWindow) -> ForegroundWindow:
                del win
                probe_done.set()
                return resolved_win

            plat._fg_hook = _fast_resolve

            def _wait_probe_then_start(*, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                del seq_id, cancel_token
                # Guarantee concurrent probe completes and dispatches prefetch BEFORE start_recording() returns!
                self.assertTrue(probe_done.wait(timeout=3.0))
                self.assertTrue(prefetch_done.wait(timeout=3.0))

            plat._start_hook = _wait_probe_then_start
            d = self._make_daemon(Path(td), plat)
            try:
                prefetch_calls: list[tuple[ForegroundWindow, int]] = []
                d._maybe_prefetch_remote = lambda w, *, seq_id: (  # type: ignore[method-assign]
                    prefetch_calls.append((w, seq_id)),
                    prefetch_done.set(),
                )
                r_start = d.handle_trigger(
                    "toggle",
                    ForegroundWindow(hwnd=101, process="Ghostty", title=""),
                    silent_hud=True,
                )
                self.assertTrue(r_start.get("ok"), r_start)
                self.assertEqual(len(prefetch_calls), 1, f"expected single prefetch, got {prefetch_calls}")
                d.handle_trigger("ptt_cancel", silent_hud=True)
            finally:
                d.close()

        # Immediate non-async probe (WSL-style, no resolve_foreground_window) still dispatches prefetch once via peek().
        class _ImmediatePlatform(_FakeB1Platform):
            resolve_foreground_window = None  # type: ignore[assignment]

        with tempfile.TemporaryDirectory(prefix="avi-b1-p23b-") as td:
            plat_imm = _ImmediatePlatform()
            d_imm = self._make_daemon(Path(td), plat_imm)
            try:
                prefetch_calls_imm: list[tuple[ForegroundWindow, int]] = []
                d_imm._maybe_prefetch_remote = lambda w, *, seq_id: prefetch_calls_imm.append((w, seq_id))  # type: ignore[method-assign]
                r_start = d_imm.handle_trigger(
                    "toggle",
                    ForegroundWindow(hwnd=101, process="WindowsTerminal.exe", title="ssh prod"),
                    silent_hud=True,
                )
                self.assertTrue(r_start.get("ok"), r_start)
                self.assertEqual(len(prefetch_calls_imm), 1, f"expected single immediate prefetch, got {prefetch_calls_imm}")
                d_imm.handle_trigger("ptt_cancel", silent_hud=True)
            finally:
                d_imm.close()

    def test_p1_b_live_ptt_cancel_requires_matching_ptt_origin(self) -> None:
        """P1-B: live hotkey ptt_cancel must not abort IPC toggle recordings or mismatched-shim PTT recordings."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p1b-") as td:
            plat = _FakeB1Platform()
            d = self._make_daemon(Path(td), plat)
            try:
                win = ForegroundWindow(101, "Ghostty", "zsh")
                # 1. Start live recording via IPC toggle (not ptt_start).
                r_ipc = d.handle_trigger("toggle", win, silent_hud=True)
                self.assertTrue(r_ipc.get("ok"), r_ipc)
                self.assertTrue(d._recording_active)

                # Native hotkey ptt_cancel (e.g. user pressed modifier combo like Ctrl+C) must be ignored!
                r_ign = d.handle_trigger(
                    "ptt_cancel",
                    win,
                    silent_hud=True,
                    from_hotkey=True,
                    shim_instance_id=77,
                )
                self.assertTrue(r_ign.get("ok"), r_ign)
                self.assertEqual(r_ign.get("ignored"), "not_matching_ptt", r_ign)
                self.assertTrue(d._recording_active)
                self.assertEqual(plat.cancel_calls, 0)

                # Direct non-hotkey ptt_cancel still works for explicit cleanup.
                r_clean = d.handle_trigger("ptt_cancel", silent_hud=True)
                self.assertTrue(r_clean.get("ok"), r_clean)
                self.assertFalse(d._recording_active)
                self.assertEqual(plat.cancel_calls, 1)

                # 2. Start live recording via native ptt_start from shim 77.
                r_ptt = d.handle_trigger(
                    "ptt_start",
                    win,
                    silent_hud=True,
                    from_hotkey=True,
                    shim_instance_id=77,
                )
                self.assertTrue(r_ptt.get("ok"), r_ptt)
                self.assertTrue(d._recording_active)

                # Stale hotkey ptt_cancel from a different shim instance (76) must be ignored!
                r_stale = d.handle_trigger(
                    "ptt_cancel",
                    win,
                    silent_hud=True,
                    from_hotkey=True,
                    shim_instance_id=76,
                )
                self.assertTrue(r_stale.get("ok"), r_stale)
                self.assertEqual(r_stale.get("ignored"), "not_matching_ptt", r_stale)
                self.assertTrue(d._recording_active)
                self.assertEqual(plat.cancel_calls, 1)

                # Matching shim 77 ptt_cancel aborts cleanly!
                r_match = d.handle_trigger(
                    "ptt_cancel",
                    win,
                    silent_hud=True,
                    from_hotkey=True,
                    shim_instance_id=77,
                )
                self.assertTrue(r_match.get("ok"), r_match)
                self.assertNotIn("ignored", r_match)
                self.assertFalse(d._recording_active)
                self.assertEqual(plat.cancel_calls, 2)
            finally:
                d.close()

    def test_p1_c_macos_ghostty_windowless_ipc_locks_surface_or_drifts_on_split_switch(self) -> None:
        """P1-C: windowless IPC in macOS Ghostty locks split A surface_id synchronously or fails closed on missing surface_id."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p1c-") as td:
            tmp = Path(td)
            env = {"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none", "GROQ_API_KEY": "gsk_test"}
            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            cfg.hotkey.scope = "all"
            wav_bytes = _make_valid_wav()
            gate_ok = AudioGateResult(
                passed=True,
                reason="ok",
                wav_bytes=wav_bytes,
                duration_sec=0.5,
                voiced_sec=0.4,
                rms_dbfs=-18.0,
                gain_db=0.0,
            )

            # Subcase 1: Sync query gets split A before start_recording; switching to split B (same hwnd & title "zsh")
            #            during start_recording keeps surface_id="surf-A" and NEVER binds or pastes into surf-B.
            plat1 = MacOSPlatform(cfg, env=env, cache_dir=tmp / "c1")
            cur_split = ["surf-A"]
            ghostty_delivered: list[str] = []
            clipboard_writes: list[str] = []

            plat1._query_frontmost_probe = lambda *, deadline=None, cancel_token=None, shim_only=False: _FrontmostProbeResult(  # type: ignore[method-assign]
                process="Ghostty",
                bundle_id=GHOSTTY_BUNDLE_ID,
                title="zsh",
                pid=901,
                hwnd=101,
                from_shim=True,
                ax_trusted=True,
            )
            plat1._query_ghostty_terminal_ex = lambda *, deadline=None, **_kw: (  # type: ignore[method-assign]
                "ok_front",
                (
                    cur_split[0],
                    "zsh",
                    "/dev/ttys916",
                    str(tmp),
                    955,
                ),
            )

            def _start_then_switch_to_b(_rt: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                del _rt, loopback, seq_id, cancel_token
                cur_split[0] = "surf-B"

            plat1.start_recording = _start_then_switch_to_b  # type: ignore[method-assign]
            plat1.stop_recording = lambda *, drain=True: (wav_bytes, "avfoundation")  # type: ignore[method-assign]
            plat1._copy_to_clipboard = lambda txt, **_kw: (clipboard_writes.append(txt), True)[1]  # type: ignore[method-assign]
            plat1._deliver_to_ghostty_surface = (  # type: ignore[method-assign]
                lambda txt, sid, *, on_direct_success, on_fallback, deadline=None, origin_window=None, is_cancelled=None, before_commit=None: (
                    ghostty_delivered.append(sid),
                    on_direct_success("ok", "Ghostty")
                    if sid == cur_split[0]
                    else on_fallback("focus_changed", "Ghostty"),
                )[1]
            )
            d1 = VoiceInputDaemon(
                cfg,
                platform=plat1,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                tracker=SessionTracker(home_dir=tmp, runtime_dir=tmp / "rt1", proc_root=None, env=env),
                runtime_dir=tmp / "rt1",
                env=env,
            )
            try:
                with (
                    mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_ok),
                    mock.patch(
                        "agent_voice_input.session_ctx._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch(
                        "agent_voice_input.session_registry._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch("agent_voice_input.session_discovery.ps_proc_info_with_start", return_value=None),
                    mock.patch.object(SessionTracker, "_find_tty_ssh_target", return_value=None),
                ):
                    r1_s = d1.handle_trigger("toggle", silent_hud=True)
                    self.assertTrue(r1_s.get("ok"), r1_s)
                    with d1._lock:
                        self.assertEqual(d1._origin_win.surface_id, "surf-A")
                        self.assertFalse(d1._origin_win.origin_drifted)
                    r1_e = d1.handle_trigger("toggle", silent_hud=True)
                    seq1 = r1_e["seq_id"]
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and d1.last_result.get("seq_id") != seq1:
                        time.sleep(0.01)
                    self.assertEqual(d1.last_result.get("seq_id"), seq1)
                    self.assertEqual(ghostty_delivered, ["surf-A"])
                    self.assertEqual(d1.last_result.get("delivery_status"), "copied")
                    self.assertEqual(clipboard_writes, ["hello world"])
            finally:
                d1.close()

            # Subcase 2: Sync Ghostty surface_id query returns None (timeout/unavailable); user switches to split B
            #            and Ghostty AppleScript later returns surf-B. Must fail closed (origin_drifted=True) and
            #            NEVER merge surf-B into origin_window or call _deliver_to_ghostty_surface!
            plat2 = MacOSPlatform(cfg, env=env, cache_dir=tmp / "c2")
            ghostty_ready = [False]
            ghostty_delivered2: list[str] = []
            clipboard_writes2: list[str] = []

            plat2._query_frontmost_probe = lambda *, deadline=None, cancel_token=None, shim_only=False: _FrontmostProbeResult(  # type: ignore[method-assign]
                process="Ghostty",
                bundle_id=GHOSTTY_BUNDLE_ID,
                title="zsh",
                pid=901,
                hwnd=101,
                from_shim=True,
                ax_trusted=True,
            )
            plat2._query_ghostty_terminal_ex = lambda *, deadline=None, **_kw: (  # type: ignore[method-assign]
                ("ok_front", ("surf-B", "zsh", "/dev/ttys917", str(tmp), 956))
                if ghostty_ready[0]
                else ("unavailable", None)
            )

            def _enable_split_b_during_start(_rt: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: CancelToken | None = None) -> None:
                del _rt, loopback, seq_id, cancel_token
                ghostty_ready[0] = True

            plat2.start_recording = _enable_split_b_during_start  # type: ignore[method-assign]
            plat2.stop_recording = lambda *, drain=True: (wav_bytes, "avfoundation")  # type: ignore[method-assign]
            plat2._copy_to_clipboard = lambda txt, **_kw: (clipboard_writes2.append(txt), True)[1]  # type: ignore[method-assign]
            plat2._deliver_to_ghostty_surface = (  # type: ignore[method-assign]
                lambda txt, sid, *, on_direct_success, on_fallback, deadline=None, origin_window=None, is_cancelled=None, before_commit=None: (
                    ghostty_delivered2.append(sid),
                    on_direct_success("ok", "Ghostty"),
                )[1]
            )
            d2 = VoiceInputDaemon(
                cfg,
                platform=plat2,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                tracker=SessionTracker(home_dir=tmp, runtime_dir=tmp / "rt2", proc_root=None, env=env),
                runtime_dir=tmp / "rt2",
                env=env,
            )
            try:
                with (
                    mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_ok),
                    mock.patch(
                        "agent_voice_input.session_ctx._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch(
                        "agent_voice_input.session_registry._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch("agent_voice_input.session_discovery.ps_proc_info_with_start", return_value=None),
                    mock.patch.object(SessionTracker, "_find_tty_ssh_target", return_value=None),
                ):
                    r2_s = d2.handle_trigger("toggle", silent_hud=True)
                    self.assertTrue(r2_s.get("ok"), r2_s)
                    with d2._lock:
                        self.assertTrue(d2._origin_win.origin_drifted)
                        self.assertEqual(d2._origin_win.surface_id, "")
                    r2_e = d2.handle_trigger("toggle", silent_hud=True)
                    seq2 = r2_e["seq_id"]
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and d2.last_result.get("seq_id") != seq2:
                        time.sleep(0.01)
                    self.assertEqual(d2.last_result.get("seq_id"), seq2)
                    self.assertEqual(ghostty_delivered2, [], "must never inject into unverified split B!")
                    self.assertEqual(d2.last_result.get("delivery_status"), "copied")
                    self.assertEqual(clipboard_writes2, ["hello world"])
            finally:
                d2.close()

    def test_p2_1_auto_stop_exception_records_already_stopped_absorption_window(self) -> None:
        """P2-1: when auto-stop stop_recording() raises an exception, queued user toggle is still absorbed as already_stopped."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p21-err-") as td:
            now = [10.0]
            plat = _FakeB1Platform()
            stop_entered = threading.Event()
            stop_release = threading.Event()

            def _failing_stop(*, drain: bool = True) -> tuple[bytes, str]:
                del drain
                stop_entered.set()
                stop_release.wait(timeout=6.0)
                plat.is_recording = False
                raise RuntimeError("win_shim stop timeout")

            plat.stop_recording = _failing_stop  # type: ignore[method-assign]
            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            cfg.hotkey.scope = "all"
            d = VoiceInputDaemon(
                cfg,
                platform=plat,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                runtime_dir=Path(td),
                env={"GROQ_API_KEY": "gsk_test"},
                clock_fn=lambda: now[0],
            )
            try:
                win = ForegroundWindow(101, "Ghostty", "zsh")
                r1 = d.handle_trigger("toggle", win, silent_hud=True)
                self.assertTrue(r1.get("ok"), r1)
                seq1 = r1["seq_id"]

                now[0] = 20.0
                auto_box: dict[str, Any] = {}
                th_auto = threading.Thread(
                    target=lambda: auto_box.update(
                        d.handle_trigger("toggle", expected_seq_id=seq1, silent_hud=True)
                    ),
                    daemon=True,
                )
                th_auto.start()
                self.assertTrue(stop_entered.wait(timeout=2.0))

                # User taps toggle at t=20.3 while failing auto-stop is still in progress.
                now[0] = 20.3
                user_box: dict[str, Any] = {}
                th_user = threading.Thread(
                    target=lambda: user_box.update(d.handle_trigger("toggle", win, silent_hud=True)),
                    daemon=True,
                )
                th_user.start()
                with d._capture_cv:
                    q_err_ok = d._capture_cv.wait_for(lambda: len(d._capture_q) >= 1, timeout=3.0)
                    d._capture_cv.notify()
                self.assertTrue(q_err_ok, "user toggle did not enqueue during failing auto-stop")

                now[0] = 20.8
                stop_release.set()
                th_auto.join(timeout=2.0)
                th_user.join(timeout=2.0)

                self.assertFalse(auto_box.get("ok"), auto_box)
                self.assertTrue(user_box.get("ok"), user_box)
                self.assertEqual(user_box.get("ignored"), "already_stopped", user_box)
                self.assertFalse(d._recording_active)

                # Single-use absorption: a subsequent toggle at t=21.0 starts fresh recording!
                now[0] = 21.0
                r_next = d.handle_trigger("toggle", win, silent_hud=True)
                self.assertTrue(r_next.get("ok"), r_next)
                self.assertEqual(r_next.get("state"), "recording", r_next)
                d.handle_trigger("ptt_cancel", silent_hud=True)
            finally:
                stop_release.set()
                d.close()

    @unittest.skipIf(os.name == "nt", "POSIX-only: WslPlatform windowless IPC probe")
    def test_p2_2_windowless_ipc_lightweight_probe_arms_startup_hud_and_honors_cancel_token(self) -> None:
        """P2-2: startup HUD timer arms before windowless lightweight probe, and cancel_token aborts slow WSL probe immediately."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p22-hud-") as td:
            tmp = Path(td)
            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            cfg.hotkey.scope = "all"
            plat = WslPlatform(cfg, env={"GROQ_API_KEY": "gsk_test"})
            hud_calls: list[tuple[str, dict[str, Any]]] = []
            hud_seen = threading.Event()

            def _record_hud(state: str, **kw: Any) -> None:
                hud_calls.append((state, kw))
                if state == "processing":
                    hud_seen.set()

            plat.hud = _record_hud  # type: ignore[method-assign]
            plat._has_managed_shim = lambda: True  # type: ignore[method-assign]

            probe_entered = threading.Event()
            seen_deadline: list[float | None] = []
            seen_tok: list[CancelToken | None] = []

            def _slow_wsl_rpc(
                _self: Any,
                payload: dict[str, Any],
                timeout_sec: float = 5.0,
                **kw: Any,
            ) -> dict[str, Any] | None:
                del _self, payload, timeout_sec
                seen_deadline.append(kw.get("deadline"))
                seen_tok.append(kw.get("cancel_token"))
                probe_entered.set()
                tok = kw.get("cancel_token")
                if tok is not None:
                    wait_event(threading.Event(), timeout=5.0, cancel_token=tok)
                    tok.checkpoint()
                return None

            d = VoiceInputDaemon(
                cfg,
                platform=plat,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                runtime_dir=tmp / "rt",
                env={"GROQ_API_KEY": "gsk_test"},
            )
            d._STARTUP_HUD_DELAY_SEC = 0.04
            try:
                start_box: dict[str, Any] = {}
                with mock.patch.object(JsonlShimMixin, "_shim_rpc", _slow_wsl_rpc):
                    t0 = time.monotonic()
                    th_start = threading.Thread(
                        target=lambda: start_box.update(d.handle_trigger("toggle")),
                        daemon=True,
                    )
                    th_start.start()
                    self.assertTrue(probe_entered.wait(timeout=2.0))
                    # Startup HUD timer must fire even while blocked inside lightweight origin probe!
                    self.assertTrue(
                        hud_seen.wait(timeout=3.0),
                        f"expected processing startup HUD during slow lightweight probe, got {hud_calls}",
                    )
                    # Cancel immediately aborts blocked lightweight probe via startup_tok!
                    t_cancel = time.monotonic()
                    r_cancel = d.handle_cancel(silent_hud=True)
                    th_start.join(timeout=3.0)
                    self.assertLess(time.monotonic() - t_cancel, 1.5)
                    self.assertTrue(r_cancel.get("ok"), r_cancel)
                    self.assertEqual(start_box.get("ignored"), "cancelled", start_box)
                    self.assertEqual(len(seen_deadline), 1)
                    self.assertIsNotNone(seen_deadline[0])
                    assert seen_deadline[0] is not None
                    self.assertLessEqual(seen_deadline[0] - t0, 1.5)
                    self.assertIsNotNone(seen_tok[0])
            finally:
                d.close()

    def test_p1_d_macos_ghostty_secondary_instance_windowless_ipc_and_hotkey_degrade_safely(self) -> None:
        """P1-D: verified multi-instance Ghostty P2 degrades to Cmd+V without drifting; unavailable/mismatch still fails closed."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-p1d-") as td:
            tmp = Path(td)
            env = {"HOME": str(tmp), "AGENT_VOICE_INPUT_SWIFTC": "none", "GROQ_API_KEY": "gsk_test"}
            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            cfg.hotkey.scope = "all"
            wav_bytes = _make_valid_wav()
            gate_ok = AudioGateResult(
                passed=True,
                reason="ok",
                wav_bytes=wav_bytes,
                duration_sec=0.5,
                voiced_sec=0.4,
                rms_dbfs=-18.0,
                gain_db=0.0,
            )

            p2_probe = _FrontmostProbeResult(
                process="Ghostty",
                bundle_id=GHOSTTY_BUNDLE_ID,
                title="p2-term",
                pid=902,
                hwnd=202,
                from_shim=True,
                ax_trusted=True,
                app_instances=2,
            )
            p2_ps_rows = [
                (902, 1, "Ss", "", ["/Applications/Ghostty.app/Contents/MacOS/ghostty"]),
                (9020, 902, "Ss", "/dev/ttys920", ["/usr/bin/login", "-fp", "dev"]),
                (9021, 9020, "S+", "/dev/ttys920", ["-zsh"]),
            ]

            # Subcase 1: Windowless IPC in P2 -> verified not_frontmost + matching recheck -> ghostty_window_fallback=True -> Cmd+V
            plat1 = MacOSPlatform(cfg, env=env, cache_dir=tmp / "c1")
            ghostty_direct_calls: list[str] = []
            paste_rpcs: list[dict[str, Any]] = []
            plat1._shim_caps = {"paste_clip", "key_state_immediate"}
            plat1._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat1._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
            plat1._query_frontmost_probe = lambda *, deadline=None, cancel_token=None, shim_only=False: p2_probe  # type: ignore[method-assign]
            plat1._run_osascript = lambda args, *, timeout=2.5, **_kw: mock.Mock(  # type: ignore[method-assign]
                returncode=0,
                stdout=_APPLE_SEP.join(["surf-p1", "p1", "/dev/ttys918", str(tmp), "955", "0"]) + "\n",
                stderr="",
            )
            plat1._shim_rpc = lambda payload, **_kw: (  # type: ignore[method-assign]
                {"ok": True, "hotkey_held": False}
                if payload.get("cmd") == "key_state"
                else (paste_rpcs.append(dict(payload)), {"ok": True, "posted": True, "clipboard": True, "reason": "ok", "fg_process": "Ghostty"})[1]
            )
            plat1._deliver_to_ghostty_surface = lambda txt, sid, **kw: (ghostty_direct_calls.append(sid), PasteOutcome(False, True, "focus_changed", "Ghostty"))[1]  # type: ignore[method-assign]
            plat1.start_recording = lambda _rt, **_kw: None  # type: ignore[method-assign]
            plat1.stop_recording = lambda *, drain=True: (wav_bytes, "avfoundation")  # type: ignore[method-assign]

            d1 = VoiceInputDaemon(
                cfg,
                platform=plat1,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                tracker=SessionTracker(home_dir=tmp, runtime_dir=tmp / "rt1", proc_root=None, env=env),
                runtime_dir=tmp / "rt1",
                env=env,
            )
            try:
                with (
                    mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_ok),
                    mock.patch.object(SessionTracker, "_list_darwin_user_ps_rows", return_value=p2_ps_rows),
                    mock.patch(
                        "agent_voice_input.session_ctx._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch(
                        "agent_voice_input.session_registry._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch("agent_voice_input.session_discovery.ps_proc_info_with_start", return_value=None),
                    mock.patch.object(SessionTracker, "_find_tty_ssh_target", return_value=None),
                ):
                    r1_s = d1.handle_trigger("toggle", silent_hud=True)
                    self.assertTrue(r1_s.get("ok"), r1_s)
                    with d1._lock:
                        self.assertFalse(d1._origin_win.origin_drifted)
                        self.assertTrue(d1._origin_win.ghostty_window_fallback)
                        self.assertEqual(d1._origin_win.surface_id, "")
                        self.assertEqual(d1._origin_win.hwnd, 202)
                    r1_e = d1.handle_trigger("toggle", silent_hud=True)
                    seq1 = r1_e["seq_id"]
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and d1.last_result.get("seq_id") != seq1:
                        time.sleep(0.01)
                    self.assertEqual(d1.last_result.get("seq_id"), seq1)
                    self.assertEqual(d1.last_result.get("delivery_status"), "pasted")
                    self.assertEqual(ghostty_direct_calls, [])
                    self.assertEqual(len(paste_rpcs), 1)
                    self.assertEqual(paste_rpcs[0].get("expect_hwnd"), 202)
            finally:
                d1.close()

            # Subcase 2: Multi-instance query unavailable (-1743 / timeout) MUST remain fail-closed (origin_drifted=True, clipboard only)
            plat2 = MacOSPlatform(cfg, env=env, cache_dir=tmp / "c2")
            clip2: list[str] = []
            plat2._query_frontmost_probe = lambda *, deadline=None, cancel_token=None, shim_only=False: p2_probe  # type: ignore[method-assign]
            plat2._run_osascript = lambda args, *, timeout=2.5, **_kw: mock.Mock(  # type: ignore[method-assign]
                returncode=1, stdout="", stderr="Not authorized (-1743)"
            )
            plat2._copy_to_clipboard = lambda txt, **_kw: (clip2.append(txt), True)[1]  # type: ignore[method-assign]
            plat2.start_recording = lambda _rt, **_kw: None  # type: ignore[method-assign]
            plat2.stop_recording = lambda *, drain=True: (wav_bytes, "avfoundation")  # type: ignore[method-assign]
            d2 = VoiceInputDaemon(
                cfg,
                platform=plat2,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                tracker=SessionTracker(home_dir=tmp, runtime_dir=tmp / "rt2", proc_root=None, env=env),
                runtime_dir=tmp / "rt2",
                env=env,
            )
            try:
                with (
                    mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_ok),
                    mock.patch(
                        "agent_voice_input.session_ctx._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch(
                        "agent_voice_input.session_registry._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch("agent_voice_input.session_discovery.ps_proc_info_with_start", return_value=None),
                    mock.patch.object(SessionTracker, "_find_tty_ssh_target", return_value=None),
                ):
                    r2_s = d2.handle_trigger("toggle", silent_hud=True)
                    self.assertTrue(r2_s.get("ok"), r2_s)
                    with d2._lock:
                        self.assertTrue(d2._origin_win.origin_drifted)
                        self.assertFalse(d2._origin_win.ghostty_window_fallback)
                    r2_e = d2.handle_trigger("toggle", silent_hud=True)
                    seq2 = r2_e["seq_id"]
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and d2.last_result.get("seq_id") != seq2:
                        time.sleep(0.01)
                    self.assertEqual(d2.last_result.get("delivery_status"), "copied")
                    self.assertEqual(clip2, ["hello world"])
            finally:
                d2.close()

            # Subcase 3: Shim hotkey event (app_instances=2) on P2 with background P1 sole tmux client
            #            verifies sync_session receives allow_unscoped_fallback=False and Cmd+V lands on expect_hwnd=202
            plat3 = MacOSPlatform(cfg, env=env, cache_dir=tmp / "c3")
            paste_rpcs3: list[dict[str, Any]] = []
            seen_allow_unscoped: list[bool] = []
            plat3._shim_caps = {"paste_clip", "key_state_immediate"}
            plat3._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat3._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
            plat3._query_frontmost_probe = lambda *, deadline=None, cancel_token=None, shim_only=False: p2_probe  # type: ignore[method-assign]
            plat3._run_osascript = lambda args, *, timeout=2.5, **_kw: mock.Mock(  # type: ignore[method-assign]
                returncode=0,
                stdout="not_frontmost\n",
                stderr="",
            )
            plat3._shim_rpc = lambda payload, **_kw: (  # type: ignore[method-assign]
                {"ok": True, "hotkey_held": False}
                if payload.get("cmd") == "key_state"
                else (paste_rpcs3.append(dict(payload)), {"ok": True, "posted": True, "clipboard": True, "reason": "ok", "fg_process": "Ghostty"})[1]
            )
            plat3.start_recording = lambda _rt, **_kw: None  # type: ignore[method-assign]
            plat3.stop_recording = lambda *, drain=True: (wav_bytes, "avfoundation")  # type: ignore[method-assign]

            p1_tmux_snap = TmuxServerSnapshot(
                clients=(
                    TmuxClientInfo(
                        client_tty="/dev/ttys918",
                        session_id="$1",
                        window_id="@1",
                        pane_id="%1",
                        client_pid=1100,
                        focused=True,
                        socket_path=str(tmp / "p1.sock"),
                    ),
                ),
                panes=(
                    TmuxPaneInfo(
                        session_id="$1",
                        window_id="@1",
                        pane_id="%1",
                        pane_pid=1101,
                        pane_tty="/dev/ttys919",
                        pane_title="p1-claude",
                        current_path=str(tmp / "p1"),
                        socket_path=str(tmp / "p1.sock"),
                        window_active=True,
                        pane_active=True,
                    ),
                ),
            )
            tracker3 = SessionTracker(home_dir=tmp, runtime_dir=tmp / "rt3", proc_root=None, env=env)
            orig_sync = tracker3.sync_session

            def _spy_sync(*args: Any, **kwargs: Any) -> Any:
                seen_allow_unscoped.append(bool(kwargs.get("allow_unscoped_fallback", True)))
                return orig_sync(*args, **kwargs)

            tracker3.sync_session = _spy_sync  # type: ignore[method-assign]
            tracker3._probe_tmux = lambda **_kw: p1_tmux_snap  # type: ignore[method-assign]
            d3 = VoiceInputDaemon(
                cfg,
                platform=plat3,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                tracker=tracker3,
                runtime_dir=tmp / "rt3",
                env=env,
            )
            try:
                with (
                    mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_ok),
                    mock.patch.object(SessionTracker, "_list_darwin_user_ps_rows", return_value=p2_ps_rows),
                    mock.patch(
                        "agent_voice_input.session_ctx._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch(
                        "agent_voice_input.session_registry._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch("agent_voice_input.session_discovery.ps_proc_info_with_start", return_value=None),
                    mock.patch.object(SessionTracker, "_find_tty_ssh_target", return_value=None),
                ):
                    d3._on_platform_event({
                        "event": "toggle",
                        "hwnd": 202,
                        "process": "Ghostty",
                        "bundle_id": GHOSTTY_BUNDLE_ID,
                        "pid": 902,
                        "title": "p2-term",
                        "ax_trusted": True,
                        "app_instances": 2,
                    })
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl:
                        with d3._lock:
                            if d3._recording_active:
                                break
                        time.sleep(0.01)
                    d3._on_platform_event({
                        "event": "toggle",
                        "hwnd": 202,
                        "process": "Ghostty",
                        "bundle_id": GHOSTTY_BUNDLE_ID,
                        "pid": 902,
                        "title": "p2-term",
                        "ax_trusted": True,
                        "app_instances": 2,
                    })
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and not d3.last_result.get("delivery_status"):
                        time.sleep(0.01)
                    self.assertEqual(d3.last_result.get("delivery_status"), "pasted")
                    self.assertEqual(seen_allow_unscoped, [False])
                    self.assertEqual(len(paste_rpcs3), 1)
                    self.assertEqual(paste_rpcs3[0].get("expect_hwnd"), 202)
            finally:
                d3.close()

            # Subcase 4 (P0-1): Daemon launched inside P1's $TMUX; native hotkey in P2 (app_instances=2)
            #            when Ghostty AppleScript is denied (-1743) OR times out (None) MUST mark
            #            origin_drifted=True, skip session sync, skip $TMUX paste-buffer, and keep clipboard only.
            for label, osa_res in (
                ("automation_denied", mock.Mock(returncode=1, stdout="", stderr="Not authorized (-1743)")),
                ("timeout", None),
            ):
                p1_sock4 = str(tmp / f"p1-{label}.sock")
                env4 = {**env, "TMUX": f"{p1_sock4},100,0", "TMUX_PANE": "%1"}
                plat4 = MacOSPlatform(cfg, env=env4, cache_dir=tmp / f"c4-{label}")
                tmux_calls4: list[dict[str, Any]] = []
                paste_rpcs4: list[dict[str, Any]] = []
                sync_calls4: list[dict[str, Any]] = []
                clip4: list[str] = []
                plat4._shim_caps = {"paste_clip", "key_state_immediate"}
                plat4._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat4._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                plat4._query_frontmost_probe = lambda *, deadline=None, cancel_token=None, shim_only=False: p2_probe  # type: ignore[method-assign]
                plat4._run_osascript = lambda args, *, timeout=2.5, _r=osa_res, **_kw: _r  # type: ignore[method-assign]
                plat4._resolve_tmux_exe = lambda: "/opt/homebrew/bin/tmux"  # type: ignore[method-assign]
                plat4._deliver_via_tmux_buffer = lambda *a, **kw: (tmux_calls4.append(dict(kw)), True)[1]  # type: ignore[method-assign]
                plat4._shim_rpc = lambda payload, **_kw: (  # type: ignore[method-assign]
                    {"ok": True, "hotkey_held": False}
                    if payload.get("cmd") == "key_state"
                    else (
                        (clip4.append(str(payload.get("text") or "")), {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only"})[1]
                        if payload.get("force_clipboard_only")
                        else (paste_rpcs4.append(dict(payload)), {"ok": True, "posted": True, "clipboard": True, "reason": "ok"})[1]
                    )
                )
                plat4.start_recording = lambda _rt, **_kw: None  # type: ignore[method-assign]
                plat4.stop_recording = lambda *, drain=True: (wav_bytes, "avfoundation")  # type: ignore[method-assign]

                tracker4 = SessionTracker(home_dir=tmp, runtime_dir=tmp / f"rt4-{label}", proc_root=None, env=env4)
                tracker4.sync_session = lambda *a, **kw: (sync_calls4.append(dict(kw)), None)[1]  # type: ignore[method-assign]
                d4 = VoiceInputDaemon(
                    cfg,
                    platform=plat4,
                    asr_provider=_StaticASR(),
                    refiner=_PassRefiner(),
                    tracker=tracker4,
                    runtime_dir=tmp / f"rt4-{label}",
                    env=env4,
                )
                try:
                    with mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=gate_ok):
                        d4._on_platform_event({
                            "event": "toggle",
                            "hwnd": 202,
                            "process": "Ghostty",
                            "bundle_id": GHOSTTY_BUNDLE_ID,
                            "pid": 902,
                            "title": "p2-term",
                            "ax_trusted": True,
                            "app_instances": 2,
                        })
                        dl = time.monotonic() + 3.0
                        while time.monotonic() < dl:
                            with d4._lock:
                                if d4._recording_active and d4._origin_win.origin_drifted:
                                    break
                            time.sleep(0.01)
                        with d4._lock:
                            self.assertTrue(d4._origin_win.origin_drifted, label)
                            self.assertFalse(d4._origin_win.ghostty_window_fallback, label)
                        d4._on_platform_event({
                            "event": "toggle",
                            "hwnd": 202,
                            "process": "Ghostty",
                            "bundle_id": GHOSTTY_BUNDLE_ID,
                            "pid": 902,
                            "title": "p2-term",
                            "ax_trusted": True,
                            "app_instances": 2,
                        })
                        dl = time.monotonic() + 3.0
                        while time.monotonic() < dl and not d4.last_result.get("delivery_status"):
                            time.sleep(0.01)
                        self.assertEqual(d4.last_result.get("delivery_status"), "copied", label)
                        self.assertEqual(sync_calls4, [], f"{label}: drifted origin must not bind session")
                        self.assertEqual(tmux_calls4, [], f"{label}: drifted origin must not write to $TMUX")
                        self.assertEqual(paste_rpcs4, [], f"{label}: drifted origin must not post Cmd+V")
                        self.assertEqual(clip4, ["hello world"], label)
                finally:
                    d4.close()

            # Subcase 5 (P1-2): Windowless IPC lightweight origin preserves probe GUI PID when
            #            single-instance Ghostty terminal query returns terminal.pid == 0.
            plat5 = MacOSPlatform(cfg, env=env, cache_dir=tmp / "c5")
            p1_probe = _FrontmostProbeResult(
                process="Ghostty",
                bundle_id=GHOSTTY_BUNDLE_ID,
                title="",
                pid=901,
                hwnd=101,
                from_shim=True,
                ax_trusted=True,
                app_instances=1,
            )
            plat5._query_frontmost_probe = lambda *, deadline=None, cancel_token=None: p1_probe  # type: ignore[method-assign]
            plat5._run_osascript = lambda args, *, timeout=2.5, **_kw: mock.Mock(  # type: ignore[method-assign]
                returncode=0,
                stdout=_APPLE_SEP.join(["surf-p1", "zsh", "/dev/ttys001", str(tmp), "0", "1"]) + "\n",
                stderr="",
            )
            d5 = VoiceInputDaemon(
                cfg,
                platform=plat5,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                runtime_dir=tmp / "rt5",
                env=env,
            )
            try:
                sampled5 = d5._capture_lightweight_origin_window(timeout_sec=1.0)
                self.assertFalse(sampled5.origin_drifted)
                self.assertEqual(sampled5.surface_id, "surf-p1")
                self.assertEqual(sampled5.pid, 901)
            finally:
                d5.close()

    def test_scenario4_max_duration_center_alert_immediate_protection_and_negatives(self) -> None:
        """Scenario 4: Explicit stop_reason='max_duration' dismisses active initial_silence,
        emits 5000ms centered max_duration immediately in stopping phase (before stop_recording
        finishes), protects against fast background done/copied/empty within 5s, expires after
        5s on fake clock, clears immediately on new recording start, and never false-triggers on
        shim_disconnected PTT or stale expected_seq_id.
        """
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            now_box = [100.0]

            for completion_variant in ("done", "copied", "empty"):
                with self.subTest(completion_variant=completion_variant):
                    now_box[0] = 100.0
                    rt = base / f"rt-{completion_variant}"
                    rt.mkdir(mode=0o700, exist_ok=True)
                    stop_entered = threading.Event()
                    stop_release = threading.Event()
                    done_ev = threading.Event()

                    class _MaxDurPlatform(_FakeB1Platform):
                        def __init__(self) -> None:
                            super().__init__()
                            if completion_variant == "empty":
                                self.wav_bytes = b""
                            self.silence_cb: Any = None

                        def set_silence_alert_callback(self, cb: Any) -> None:
                            self.silence_cb = cb

                        def deliver_text(
                            self,
                            text: str,
                            *,
                            origin_window: ForegroundWindow | None = None,
                            **_kw: Any,
                        ) -> PasteOutcome:
                            with self._delivery_cond:
                                self.deliveries.append((text, origin_window))
                                self._delivery_cond.notify_all()
                            if completion_variant == "copied":
                                return PasteOutcome(pasted=False, clipboard=True, reason="focus_changed")
                            return PasteOutcome(pasted=True, clipboard=True, reason="ok")

                    plat = _MaxDurPlatform()

                    def _blocking_stop() -> None:
                        stop_entered.set()
                        if not stop_release.wait(timeout=5.0):
                            raise RuntimeError("timed out waiting for stop_release")

                    plat._stop_hook = _blocking_stop
                    cfg = Config(
                        asr=AsrConfig(provider="dashscope"),
                        refiner=RefinerConfig(provider="off", include_git_status=False),
                        audio=AudioConfig(beep=False, tail_drain_sec=0.0),
                        hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
                    )
                    env = {"HOME": str(base), "DASHSCOPE_API_KEY": "sk-test-key"}
                    d = VoiceInputDaemon(
                        cfg,
                        env=env,
                        runtime_dir=rt,
                        platform=plat,
                        asr_provider=_StaticASR(),
                        refiner=_PassRefiner(),
                        tracker=SessionTracker(home_dir=base, runtime_dir=rt, proc_root=None, env=env),
                        clock_fn=lambda: now_box[0],
                        paste_settle_sec=0.0,
                    )
                    orig_pub = d._publish_utterance_outcome

                    def _spy_pub(task: Any, st: Any, outcome: Any) -> None:
                        try:
                            return orig_pub(task, st, outcome)
                        finally:
                            if task.seq_id == 1:
                                done_ev.set()

                    d._publish_utterance_outcome = _spy_pub  # type: ignore[method-assign]
                    try:
                        self.assertIn("max_duration", CENTER_HUD_STATES)
                        self.assertEqual(default_hud_duration_ms("max_duration"), 5000)

                        r_start = d.handle_trigger("toggle")
                        self.assertTrue(r_start["ok"], r_start)
                        seq1 = int(r_start["seq_id"])

                        # Activate persistent initial_silence first
                        plat.hud_calls.clear()
                        plat.silence_cb(seq1, "all_zero")
                        self.assertEqual([c[0] for c in plat.hud_calls], ["initial_silence"])

                        # Trigger max_duration timeout in worker thread (blocks inside stop_recording)
                        plat.hud_calls.clear()
                        t_max = threading.Thread(target=d._on_max_duration_timeout, args=(seq1,))
                        t_max.start()
                        self.assertTrue(stop_entered.wait(timeout=5.0), "stop_recording did not start")

                        # BEFORE stop_recording returns: initial_silence was dismissed and max_duration
                        # was ALREADY emitted immediately on entering stopping!
                        states_during_stop = [c[0] for c in plat.hud_calls]
                        self.assertIn("hide_toast", states_during_stop)
                        self.assertIn("max_duration", states_during_stop)
                        self.assertLess(
                            states_during_stop.index("hide_toast"),
                            states_during_stop.index("max_duration"),
                        )

                        # Release stop_recording -> background finishes at t+1.5s (inside 5s window)
                        now_box[0] = 101.5
                        plat.hud_calls.clear()
                        stop_release.set()
                        t_max.join(timeout=5.0)
                        self.assertFalse(t_max.is_alive())
                        self.assertTrue(done_ev.wait(timeout=5.0), "utterance did not finish publishing")
                        with d._hud_lock:
                            pass

                        post_calls = list(plat.hud_calls)
                        post_states = [c[0] for c in post_calls]
                        if completion_variant == "done":
                            # Main-slot done preserves clear_toast=False under active max_duration
                            done_calls = [kw for st_n, kw in post_calls if st_n == "done"]
                            self.assertTrue(done_calls, f"expected main done HUD, got {post_calls}")
                            for kw in done_calls:
                                self.assertIs(kw.get("clear_toast"), False)
                        elif completion_variant == "copied":
                            # Main-slot copied keeps clear_toast=False (never clobbers centered max_duration),
                            # and toast-layer copied is suppressed during the 5s protection window
                            copied_calls = [kw for st_n, kw in post_calls if st_n == "copied"]
                            self.assertTrue(copied_calls, f"expected main copied HUD, got {post_calls}")
                            for kw in copied_calls:
                                self.assertIs(kw.get("clear_toast"), False)
                            plat.hud_calls.clear()
                            d._hud("copied", text="bg copied", layer="toast", clear_main=False)
                            self.assertEqual(plat.hud_calls, [])
                        elif completion_variant == "empty":
                            self.assertNotIn("empty", post_states)
                            # Suppressed clear_main=True toast degrades to hide(clear_toast=False)
                            hide_calls = [kw for st_n, kw in post_calls if st_n == "hide"]
                            self.assertTrue(hide_calls, f"expected degraded hide, got {post_calls}")
                            for kw in hide_calls:
                                self.assertIs(kw.get("clear_toast"), False)

                        # Advance fake clock past 5.0s window -> protection expires and normal toasts pass
                        now_box[0] = 105.1
                        plat.hud_calls.clear()
                        d._hud("empty", clear_main=False)
                        self.assertEqual([c[0] for c in plat.hud_calls], ["empty"])
                    finally:
                        stop_release.set()
                        d.close()

            # Subcase B: Actively starting a new recording before 5s expires clears max_duration
            #            immediately; shim_disconnected PTT & stale expected_seq_id NEVER emit max_duration.
            now_box[0] = 200.0
            rt_b = base / "rt-neg"
            rt_b.mkdir(mode=0o700, exist_ok=True)
            plat_b = _FakeB1Platform()
            cfg_b = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="off", include_git_status=False),
                audio=AudioConfig(beep=False, tail_drain_sec=0.0),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            env_b = {"HOME": str(base), "DASHSCOPE_API_KEY": "sk-test-key"}
            d_b = VoiceInputDaemon(
                cfg_b,
                env=env_b,
                runtime_dir=rt_b,
                platform=plat_b,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                tracker=SessionTracker(home_dir=base, runtime_dir=rt_b, proc_root=None, env=env_b),
                clock_fn=lambda: now_box[0],
                paste_settle_sec=0.0,
            )
            try:
                # 1) Trigger max_duration at t=200.0 -> protected until 205.0
                seq_m = int(d_b.handle_trigger("toggle")["seq_id"])
                plat_b.hud_calls.clear()
                d_b._on_max_duration_timeout(seq_m)
                self.assertIn("max_duration", [c[0] for c in plat_b.hud_calls])
                self.assertGreater(d_b._active_center_toast_until, now_box[0])

                # Advance to t=202.0 (past 1.5s auto-stop absorption, still inside 5s center protection)
                # New recording clears timed center protection immediately!
                now_box[0] = 202.0
                plat_b.hud_calls.clear()
                r_new = d_b.handle_trigger("toggle")
                self.assertTrue(r_new["ok"], r_new)
                seq_new = int(r_new["seq_id"])
                self.assertEqual(d_b._active_center_toast_until, 0.0)
                rec_calls = [kw for st_n, kw in plat_b.hud_calls if st_n == "recording"]
                self.assertTrue(rec_calls)
                self.assertIsNot(rec_calls[0].get("clear_toast"), False)

                # 2) Stale max_duration timeout (wrong seq_id) does NOT stop live recording or emit max_duration
                plat_b.hud_calls.clear()
                d_b._on_max_duration_timeout(seq_new + 99)
                self.assertNotIn("max_duration", [c[0] for c in plat_b.hud_calls])
                self.assertTrue(plat_b.is_recording)
                d_b.handle_cancel(silent_hud=True)

                # 3) shim_disconnected PTT auto-stop (uses expected_seq_id without stop_reason="max_duration")
                #    MUST NOT emit max_duration!
                now_box[0] = 210.0
                r_ptt = d_b.handle_trigger("ptt_start", from_hotkey=True, shim_instance_id=55)
                self.assertTrue(r_ptt["ok"], r_ptt)
                plat_b.hud_calls.clear()
                d_b._handle_shim_disconnected({"_shim_instance_id": 55}, wait=True)
                self.assertNotIn("max_duration", [c[0] for c in plat_b.hud_calls])
                self.assertFalse(plat_b.is_recording)
            finally:
                d_b.close()

    def test_scenario12_debounce_180ms_boundaries_and_tail_drain_arrival_ts_interleaving(self) -> None:
        """Scenario 12: Zero-baseline controllable clock_fn + blocked stop_recording() verifies
        default debounce_ms=180 (179/180/181ms arrival boundaries), explicit tail_drain_sec=0.18
        and platform defaults (0.20s macOS/Linux, 0.65s WSL), and arrival_ts arbitration for
        triggers queued during active stop drain without wedging capture state.
        """
        # 1. Verify platform default tail_drain_sec and explicit 0.18s override
        default_audio = AudioConfig()
        self.assertEqual(default_audio.effective_tail_drain_sec(platform="darwin"), DEFAULT_MACOS_TAIL_DRAIN_SEC)
        self.assertEqual(default_audio.effective_tail_drain_sec(platform="linux"), DEFAULT_LINUX_TAIL_DRAIN_SEC)
        self.assertEqual(default_audio.effective_tail_drain_sec(platform="wsl"), DEFAULT_WSL_TAIL_DRAIN_SEC)
        self.assertAlmostEqual(DEFAULT_MACOS_TAIL_DRAIN_SEC, 0.20)
        self.assertAlmostEqual(DEFAULT_LINUX_TAIL_DRAIN_SEC, 0.20)
        self.assertAlmostEqual(DEFAULT_WSL_TAIL_DRAIN_SEC, 0.65)

        explicit_audio = AudioConfig(tail_drain_sec=0.18)
        self.assertAlmostEqual(explicit_audio.effective_tail_drain_sec(platform="darwin"), 0.18)
        self.assertAlmostEqual(explicit_audio.effective_tail_drain_sec(platform="wsl"), 0.18)
        self.assertEqual(HotkeyConfig().debounce_ms, 180)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            now_box = [0.0]
            plat = _FakeB1Platform()
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="off", include_git_status=False),
                audio=AudioConfig(beep=False, tail_drain_sec=0.18),
                hotkey=HotkeyConfig(debounce_ms=180, scope="all"),
            )
            env = {"HOME": str(base), "DASHSCOPE_API_KEY": "sk-test-key"}
            rt = base / "rt"
            rt.mkdir(mode=0o700)
            d = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=_StaticASR(),
                refiner=_PassRefiner(),
                tracker=SessionTracker(home_dir=base, runtime_dir=rt, proc_root=None, env=env),
                clock_fn=lambda: now_box[0],
                paste_settle_sec=0.0,
            )
            try:
                # 2. Exact 179ms / 180ms / 181ms debounce boundaries on zero-baseline clock
                now_box[0] = 0.000
                r_s1 = d.handle_trigger("toggle")
                self.assertTrue(r_s1["ok"], r_s1)
                self.assertEqual(r_s1["state"], "recording")

                now_box[0] = 0.179
                r_deb = d.handle_trigger("toggle")
                self.assertFalse(r_deb["ok"])
                self.assertEqual(r_deb.get("ignored"), "debounced")
                self.assertTrue(plat.is_recording)

                now_box[0] = 0.180
                r_e1 = d.handle_trigger("toggle")
                self.assertTrue(r_e1["ok"], r_e1)
                self.assertFalse(plat.is_recording)

                now_box[0] = 2.000
                r_s2 = d.handle_trigger("toggle")
                self.assertTrue(r_s2["ok"], r_s2)
                now_box[0] = 2.181
                r_e2 = d.handle_trigger("toggle")
                self.assertTrue(r_e2["ok"], r_e2)
                self.assertFalse(plat.is_recording)

                # 3. Blocked stop_recording() interleaving: queued trigger is judged by enqueue
                #    arrival_ts (179ms -> debounced even when executed at +200ms; 181ms -> accepted
                #    and cleanly starts next recording without wedging state).
                for delta_ms, expect_ok in ((179, False), (181, True)):
                    with self.subTest(queued_arrival_delta_ms=delta_ms):
                        base_t = 50.000 if delta_ms == 179 else 80.000
                        now_box[0] = base_t
                        plat._stop_hook = None
                        r_start = d.handle_trigger("toggle")
                        self.assertTrue(r_start["ok"], r_start)

                        stop_entered = threading.Event()
                        stop_release = threading.Event()

                        def _block_stop() -> None:
                            stop_entered.set()
                            if not stop_release.wait(timeout=5.0):
                                raise RuntimeError("timed out waiting for stop_release")

                        plat._stop_hook = _block_stop
                        stop_result: dict[str, Any] = {}
                        queued_result: dict[str, Any] = {}
                        queued_enqueued = threading.Event()

                        # Enqueue stop at base_t + 0.500
                        now_box[0] = base_t + 0.500
                        t_stop = threading.Thread(
                            target=lambda: stop_result.update(d.handle_trigger("toggle"))
                        )
                        t_stop.start()
                        self.assertTrue(stop_entered.wait(timeout=5.0))

                        # While stop_recording() is blocked (simulating 0.18s tail drain), enqueue
                        # next toggle at base_t + 0.500 + delta_ms/1000
                        now_box[0] = base_t + 0.500 + (delta_ms / 1000.0)

                        class _NotifyDeque(type(d._capture_q)):  # type: ignore[misc]
                            def append(self, x: Any) -> None:
                                super().append(x)
                                queued_enqueued.set()

                        orig_q = d._capture_q
                        with d._capture_cv:
                            d._capture_q = _NotifyDeque(orig_q)

                        t_queued = threading.Thread(
                            target=lambda: queued_result.update(d.handle_trigger("toggle"))
                        )
                        t_queued.start()
                        self.assertTrue(queued_enqueued.wait(timeout=5.0))
                        with d._capture_cv:
                            d._capture_q = type(orig_q)(d._capture_q)

                        # Advance clock past drain & debounce (base_t + 0.700 = +200ms) BEFORE releasing stop!
                        now_box[0] = base_t + 0.700
                        stop_release.set()
                        t_stop.join(timeout=5.0)
                        t_queued.join(timeout=5.0)
                        self.assertFalse(t_stop.is_alive())
                        self.assertFalse(t_queued.is_alive())
                        self.assertTrue(stop_result.get("ok"), stop_result)

                        if expect_ok:
                            self.assertTrue(queued_result.get("ok"), queued_result)
                            self.assertEqual(queued_result.get("state"), "recording")
                            self.assertTrue(plat.is_recording)
                            plat._stop_hook = None
                            d.handle_cancel(silent_hud=True)
                            self.assertFalse(plat.is_recording)
                        else:
                            self.assertFalse(queued_result.get("ok"), queued_result)
                            self.assertEqual(queued_result.get("ignored"), "debounced")
                            self.assertFalse(plat.is_recording)
            finally:
                plat._stop_hook = None
                d.close()


if __name__ == "__main__":
    unittest.main()
