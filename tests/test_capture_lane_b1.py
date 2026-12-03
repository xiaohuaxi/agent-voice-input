"""Deterministic race & behavior tests for Phase 2B (B1 single-owner capture_lane)."""
from __future__ import annotations

import io
from pathlib import Path
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest import mock
import wave

from agent_voice_input.asr_providers import AsrResult
from agent_voice_input.audio_proc import AudioGateResult
from agent_voice_input.cancel import CancelToken, OperationCancelled, wait_event
from agent_voice_input.config import Config
from agent_voice_input.daemon import VoiceInputDaemon
from agent_voice_input.hud import STARTING_MIC_HUD_COPY, format_starting_mic_hud_text
from agent_voice_input.platform_common import (
    ForegroundWindow,
    JsonlShimMixin,
    MicrophoneUnavailableError,
    PasteOutcome,
)
from agent_voice_input.platform_linux import LinuxPlatform, _generate_sine_pcm16
from agent_voice_input.platform_macos import MacOSPlatform
from agent_voice_input.platform_wsl import WslPlatform
from agent_voice_input.refiner import RefinerResult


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
        self.start_calls = 0
        self.stop_calls = 0
        self.cancel_calls = 0
        self.is_recording = False
        self.last_audio_error = ""
        self._last_stop_recorder_lost = False
        self._recorder_lost_cb: Any = None
        self._start_hook: Any = None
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
        self.deliveries.append((text, origin_window))
        return PasteOutcome(pasted=True, clipboard=True, reason="ok")

    def hud(self, state: str, **kwargs: Any) -> None:
        self.hud_calls.append((state, dict(kwargs)))

    def beep(self, kind: str) -> None:
        self.beeps.append(kind)

    def start_listener(self, callback: Any) -> None:
        del callback

    def close(self) -> None:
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

                self.assertTrue(worker_done.wait(timeout=2.0), "event worker was blocked by capture_lane!")
                self.assertTrue(exited.wait(timeout=1.0), "start_recording did not unblock promptly on hold_cancel!")
                self.assertTrue(saw_cancelled.is_set())
                self.assertLess(worker_dispatch_elapsed[0], 0.3)
                self.assertLess(worker_dispatch_elapsed[1], 0.3)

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
                ev_th.join(timeout=1.0)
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
                th_cancel = threading.Thread(
                    target=lambda: cancel_res.update(d.handle_cancel(silent_hud=True)),
                    daemon=True,
                )
                th_cancel.start()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not sess.startup_tok.is_cancelled():
                    time.sleep(0.005)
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

    def test_recorder_lost_callback_nonblocking_and_no_legacy_forwarder_threads(self) -> None:
        """Device disconnect callback is non-blocking onto capture_lane with zero deadlock and no legacy forwarder threads."""
        with tempfile.TemporaryDirectory(prefix="avi-b1-disc-") as td:
            # 1. Verify VoiceInputDaemon._on_recorder_lost_async is non-blocking even while capture_lane is busy.
            plat = _FakeB1Platform()
            d = self._make_daemon(Path(td), plat)
            try:
                r1 = d.handle_trigger("toggle", silent_hud=True)
                self.assertTrue(r1.get("ok"), r1)
                seq1 = r1["seq_id"]

                t0 = time.monotonic()
                d._on_recorder_lost_async(seq_id=seq1)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.2)

                # capture_lane drains recorder_lost and stops the live recording cleanly.
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    with d._lock:
                        if not d._recording_active and d._capture_phase == "idle":
                            break
                    time.sleep(0.01)
                with d._lock:
                    self.assertFalse(d._recording_active)
                    self.assertEqual(d._capture_phase, "idle")
                self.assertEqual(plat.stop_calls, 1)
            finally:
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
                    self.assertLess(time.monotonic() - t0, 0.3)
                    self.assertTrue(probe1_entered.wait(timeout=2.0))

                    # Stop recording 1 while probe 1 is STILL blocked -> capture_lane must NOT stall!
                    t1 = time.monotonic()
                    r1_stop = d.handle_trigger("toggle", silent_hud=True)
                    self.assertTrue(r1_stop.get("ok"), r1_stop)
                    self.assertLess(time.monotonic() - t1, 0.3)

                    # Start recording 2 immediately while utterance 1's probe is STILL blocked!
                    t2 = time.monotonic()
                    r2_start = d.handle_trigger("toggle", ForegroundWindow(hwnd=202, process="Ghostty"), silent_hud=True)
                    self.assertTrue(r2_start.get("ok"), r2_start)
                    self.assertLess(time.monotonic() - t2, 0.3)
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
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline and not plat.deliveries:
                        time.sleep(0.01)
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
            d_fast = self._make_daemon(Path(td) / "fast", plat_fast, lang="en")
            try:
                with mock.patch.object(VoiceInputDaemon, "_STARTUP_HUD_DELAY_SEC", 0.25):
                    r_fast = d_fast.handle_trigger("toggle")
                    self.assertTrue(r_fast.get("ok"), r_fast)
                    # Sleep slightly past delay after already entering live -> timer must have been cancelled.
                    time.sleep(0.08)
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


if __name__ == "__main__":
    unittest.main()
