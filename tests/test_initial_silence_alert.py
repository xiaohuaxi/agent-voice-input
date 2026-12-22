"""Unit and integration tests for initial recording silence alerts across platforms."""
from __future__ import annotations

import contextlib
import math
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input import hud as hud_mod  # noqa: E402
from agent_voice_input.audio_proc import list_failed_audios, pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    AsrConfig,
    AudioConfig,
    Config,
    HotkeyConfig,
    RefinerConfig,
    UiConfig,
)
from agent_voice_input.daemon import VoiceInputDaemon  # noqa: E402
from agent_voice_input.ffmpeg_recorder import (  # noqa: E402
    FfmpegWavRecorder,
    InitialSilenceMonitor,
    silence_peak_threshold,
)
from agent_voice_input.hud import (  # noqa: E402
    INITIAL_SILENCE_ALL_ZERO_HUD_COPY,
    INITIAL_SILENCE_LOW_LEVEL_HUD_COPY,
    format_initial_silence_hud_text,
)
from agent_voice_input.inline_hotwords import (  # noqa: E402
    InlineHotwordOp,
    InlineHotwordParseResult,
)
from agent_voice_input.linux_env import LinuxSession  # noqa: E402
from agent_voice_input.llm_common import AsrResult  # noqa: E402
from agent_voice_input.platform_common import (  # noqa: E402
    ForegroundWindow,
    PasteOutcome,
    invoke_silence_alert_callback,
)
from agent_voice_input.platform_linux import LinuxPlatform  # noqa: E402
from agent_voice_input.platform_macos import MacOSPlatform  # noqa: E402
from agent_voice_input.platform_wsl import WslPlatform  # noqa: E402
from agent_voice_input.refiner_core import BaseRefiner, RefinerResult  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402


def _pcm_const(sample_val: int, duration_ms: int, sample_rate: int = 16000) -> bytes:
    n = int(round(sample_rate * duration_ms / 1000.0))
    return struct.pack(f"<{n}h", *([sample_val] * n))


class _DummyAsr:
    provider_name = "dashscope"

    def transcribe(self, wav_bytes: bytes, *, language: str = "", prompt: str = "", cancel_token=None) -> str:
        del wav_bytes, language, prompt, cancel_token
        return "hello"


class _FakeDaemonPlatform:
    """Minimal platform double supporting silence alert callback and HUD call recording."""

    def __init__(self, *, support_silence_cb: bool = True, wav_bytes: bytes = b"") -> None:
        self.hud_calls: list[tuple[str, dict[str, object]]] = []
        self.silence_cb = None
        self.wav_bytes = wav_bytes
        self.recording = False
        self.last_audio_error = ""
        self._last_stop_recorder_lost = False
        if support_silence_cb:
            self.set_silence_alert_callback = self._set_silence_cb

    def _set_silence_cb(self, cb) -> None:
        self.silence_cb = cb

    def get_foreground_window(self) -> ForegroundWindow:
        return ForegroundWindow(hwnd=1, process="Ghostty", title="term")

    def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
        del window
        return True

    def start_recording(self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token=None) -> None:
        del runtime_dir, loopback, seq_id, cancel_token
        self.recording = True

    def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
        del drain
        self.recording = False
        return self.wav_bytes, "fake"

    def cancel_recording(self) -> None:
        self.recording = False

    def hud(self, state: str, **kwargs: object) -> None:
        self.hud_calls.append((state, dict(kwargs)))

    def beep(self, kind: str) -> None:
        del kind

    def deliver_text(self, text: str, seq_id: int, target_hwnd: int = 0, **kwargs: object) -> PasteOutcome:
        del text, seq_id, target_hwnd, kwargs
        return PasteOutcome(pasted=True, clipboard=False, reason="ok", fg_process="Ghostty")

    def close(self, *, deadline: float | None = None) -> None:
        self.recording = False


class TestInitialSilenceHudCopy(unittest.TestCase):
    def test_bilingual_copy_and_exports(self) -> None:
        self.assertIn("INITIAL_SILENCE_ALL_ZERO_HUD_COPY", hud_mod.__all__)
        self.assertIn("INITIAL_SILENCE_LOW_LEVEL_HUD_COPY", hud_mod.__all__)
        self.assertIn("format_initial_silence_hud_text", hud_mod.__all__)
        self.assertEqual(hud_mod.hud_layer_for_state("initial_silence"), "toast")
        self.assertTrue(hud_mod.is_toast_hud_state("initial_silence"))
        self.assertEqual(hud_mod.default_hud_duration_ms("initial_silence"), 0)
        self.assertEqual(hud_mod.default_hud_duration_ms(" INITIAL_SILENCE "), 0)
        self.assertEqual(hud_mod.default_hud_duration_ms("mic_no_stream"), 4500)
        self.assertEqual(
            hud_mod.format_hud_text("initial_silence", "zh"),
            INITIAL_SILENCE_LOW_LEVEL_HUD_COPY[0],
        )
        self.assertEqual(
            hud_mod.format_hud_text("initial_silence", "en"),
            INITIAL_SILENCE_LOW_LEVEL_HUD_COPY[1],
        )
        self.assertEqual(
            format_initial_silence_hud_text("all_zero", lang="zh"),
            INITIAL_SILENCE_ALL_ZERO_HUD_COPY[0],
        )
        self.assertEqual(
            format_initial_silence_hud_text("ALL_ZERO", lang="en"),
            INITIAL_SILENCE_ALL_ZERO_HUD_COPY[1],
        )
        self.assertEqual(
            format_initial_silence_hud_text("low_level", lang="zh"),
            INITIAL_SILENCE_LOW_LEVEL_HUD_COPY[0],
        )
        self.assertEqual(
            format_initial_silence_hud_text("low_level", lang="en"),
            INITIAL_SILENCE_LOW_LEVEL_HUD_COPY[1],
        )
        # Fallback unknown/empty reason defaults to gentle low_level copy
        self.assertEqual(
            format_initial_silence_hud_text("", lang="zh"),
            INITIAL_SILENCE_LOW_LEVEL_HUD_COPY[0],
        )
        self.assertEqual(
            format_initial_silence_hud_text("other", lang=""),
            INITIAL_SILENCE_LOW_LEVEL_HUD_COPY[1],
        )


class TestInitialSilenceMonitor(unittest.TestCase):
    def test_peak_threshold_math_and_clamping(self) -> None:
        self.assertEqual(silence_peak_threshold(-50.0), 104)
        self.assertEqual(silence_peak_threshold(-40.0), 328)
        self.assertEqual(silence_peak_threshold(-60.0), 33)
        self.assertEqual(silence_peak_threshold(-200.0), 1)
        self.assertEqual(silence_peak_threshold(10.0), 32767)
        self.assertEqual(silence_peak_threshold(float("nan")), 104)
        self.assertEqual(silence_peak_threshold(float("inf")), 104)

    def test_skip_initial_bounce_all_zero_then_no_dup_then_active_and_latch(self) -> None:
        mon = InitialSilenceMonitor(floor_dbfs=-50.0)
        self.assertEqual(mon.peak_threshold, 104)
        self.assertFalse(mon.latched)

        # Empty chunk is a no-op
        self.assertIsNone(mon.feed(b""))

        loud50 = _pcm_const(4000, 50)
        zero50 = b"\x00" * 1600
        low50 = _pcm_const(25, 50)  # well below 104

        # First 250ms loud mechanical key bounce must be completely ignored and NOT latch
        for _ in range(5):
            self.assertIsNone(mon.feed(loud50))
        self.assertFalse(mon.latched)

        # Next 1.95s all zero -> still no alert
        for _ in range(39):
            self.assertIsNone(mon.feed(zero50))
        # Reaching 2.0s continuous all-zero triggers "all_zero" once
        self.assertEqual(mon.feed(zero50), "all_zero")

        # Subsequent low-level noise past 5.0s must NOT trigger a second "low_level" toast
        for _ in range(120):
            self.assertIsNone(mon.feed(low50))

        # Short click (100ms < 120ms) must NOT clear alert or latch
        for _ in range(2):
            self.assertIsNone(mon.feed(loud50))
        self.assertFalse(mon.latched)

        # Third 50ms loud chunk (150ms >= 120ms) triggers "active" once and permanently latches
        self.assertEqual(mon.feed(loud50), "active")
        self.assertTrue(mon.latched)

        # Subsequent 20s of silence must NEVER fire again
        for _ in range(400):
            self.assertIsNone(mon.feed(zero50))

    def test_tier2_low_level_at_5s_and_custom_floor_dbfs(self) -> None:
        # Custom -30 dBFS -> peak threshold ~1036
        mon = InitialSilenceMonitor(floor_dbfs=-30.0)
        self.assertEqual(mon.peak_threshold, 1036)

        # Chunk straddling the 250ms boundary: 200ms loud + 100ms low (50ms ignored, 50ms monitored)
        self.assertIsNone(mon.feed(_pcm_const(5000, 200)))
        self.assertIsNone(mon.feed(_pcm_const(5000, 50) + _pcm_const(500, 50)))
        self.assertFalse(mon.latched)

        # 500 is below 1036 -> treated as low-level noise; 4.90s more = 4.95s monitored (no alert at 2.0s!)
        mid50 = _pcm_const(500, 50)
        for _ in range(98):
            self.assertIsNone(mon.feed(mid50))
        # Reaching 5.0s triggers "low_level"
        self.assertEqual(mon.feed(mid50), "low_level")
        # Further low-level chunks emit nothing
        self.assertIsNone(mon.feed(mid50))

        # Speaking with extreme negative sample (-32768) for 120ms triggers "active" and latches
        neg60 = _pcm_const(-32768, 60)
        self.assertIsNone(mon.feed(neg60))
        self.assertEqual(mon.feed(neg60), "active")
        self.assertTrue(mon.latched)

    def test_normal_immediate_speech_emits_zero_events_and_latches(self) -> None:
        mon = InitialSilenceMonitor(floor_dbfs=-50.0)
        loud50 = _pcm_const(3000, 50)
        zero50 = b"\x00" * 1600
        # 5 chunks ignored (250ms) + 3 chunks speech (150ms >= 120ms) -> 0 events, latched
        for _ in range(8):
            self.assertIsNone(mon.feed(loud50))
        self.assertTrue(mon.latched)
        # Mid-sentence 20s pause never alerts
        for _ in range(400):
            self.assertIsNone(mon.feed(zero50))

    def test_chunk_framing_invariance_and_short_transient_rejection(self) -> None:
        # 250ms ignored + 40ms silence + 80ms loud transient + 2.0s silence:
        # In old whole-chunk attribution, 50ms chunks turned 80ms transient into 150ms and latched!
        # With fixed 10ms subframes, 1B / 13B / 10ms (320B) / 50ms (1600B) MUST all agree:
        # do NOT latch on the 80ms click, emit "all_zero" once, then emit "active" on 120ms speech.
        stream = (
            _pcm_const(0, 250)
            + _pcm_const(0, 40)
            + _pcm_const(3500, 80)
            + _pcm_const(0, 2000)
            + _pcm_const(3500, 120)
        )
        for chunk_sz in (1, 13, 320, 1600):
            mon = InitialSilenceMonitor(floor_dbfs=-50.0)
            events: list[str] = []
            for pos in range(0, len(stream), chunk_sz):
                ev = mon.feed(stream[pos : pos + chunk_sz])
                if ev is not None:
                    events.append(ev)
            self.assertEqual(
                events,
                ["all_zero", "active"],
                f"mismatch for chunk_sz={chunk_sz}: {events}",
            )
            self.assertTrue(mon.latched)

    def test_odd_byte_carry_over_preserves_pcm16_alignment(self) -> None:
        # Sample value 1 in LE is b"\x01\x00" (well below peak_threshold=104).
        # Dropping a single odd trailing byte would shift every subsequent sample to b"\x00\x01" = 256 (>= 104)
        # and spuriously latch! Verify odd slicing preserves exact alignment and triggers low_level at 5.0s.
        stream = _pcm_const(1, 250 + 5000)
        mon = InitialSilenceMonitor(floor_dbfs=-50.0)
        events: list[str] = []
        # Feed 1 byte first, then odd 319-byte and 17-byte slices across the entire stream
        pos = 0
        steps = (1, 319, 17, 639, 321)
        si = 0
        while pos < len(stream):
            sz = steps[si % len(steps)]
            si += 1
            ev = mon.feed(stream[pos : pos + sz])
            if ev is not None:
                events.append(ev)
            pos += sz
        self.assertEqual(events, ["low_level"])
        self.assertFalse(mon.latched)

    def test_partial_subframe_ignore_and_single_call_alert_plus_latch(self) -> None:
        # ignore_sec=0.025 splits inside the 3rd 10ms subframe (5ms ignored, 5ms monitored)
        mon = InitialSilenceMonitor(
            floor_dbfs=-50.0,
            ignore_sec=0.025,
            active_sec=0.02,
            all_zero_sec=0.04,
            low_level_sec=0.10,
        )
        # 25ms loud (ignored) + 45ms zero -> triggers all_zero
        self.assertEqual(mon.feed(_pcm_const(4000, 25) + _pcm_const(0, 45)), "all_zero")
        self.assertFalse(mon.latched)
        # Latch via remainder-completed subframe
        loud20 = _pcm_const(4000, 20)
        self.assertIsNone(mon.feed(loud20[:100]))
        self.assertEqual(mon.feed(loud20[100:]), "active")
        self.assertTrue(mon.latched)

        # If a single feed() call spans both alert threshold and speech latch before any alert
        # was delivered to caller, latch silently without emitting a stray "active".
        mon2 = InitialSilenceMonitor(
            floor_dbfs=-50.0,
            ignore_sec=0.0,
            active_sec=0.02,
            all_zero_sec=0.02,
            low_level_sec=0.10,
        )
        self.assertIsNone(mon2.feed(_pcm_const(0, 30) + _pcm_const(4000, 30)))
        self.assertTrue(mon2.latched)

    def test_reset_clears_state_and_protects_post_deadzone_transient(self) -> None:
        mon = InitialSilenceMonitor(floor_dbfs=-50.0)
        # Feed 820ms zeros (consumes entire 0.25s ignore window) + odd remainder byte
        self.assertIsNone(mon.feed(b"\x00" * (820 * 32 + 1)))
        self.assertFalse(mon.latched)
        self.assertEqual(mon.alerted, "")

        # Reset at confirmed nonzero boundary restores fresh 0.25s ignore window & clears remainder
        mon.reset()
        # 150ms HFP connect transient (peak=230 > 104, > 120ms active_sec) must be absorbed by 0.25s ignore window
        self.assertIsNone(mon.feed(_pcm_const(230, 150)))
        self.assertFalse(mon.latched)
        # 100ms remaining ignore + 4.95s low-level noise -> no alert yet
        self.assertIsNone(mon.feed(_pcm_const(20, 100)))
        self.assertIsNone(mon.feed(_pcm_const(20, 4950)))
        # Reaching 5.0s monitored emits "low_level" cleanly
        self.assertEqual(mon.feed(_pcm_const(20, 50)), "low_level")
        self.assertEqual(mon.alerted, "low_level")
        self.assertFalse(mon.latched)
        # Reset even after alert+latch restores clean slate
        self.assertEqual(mon.feed(_pcm_const(4000, 120)), "active")
        self.assertTrue(mon.latched)
        mon.reset()
        self.assertFalse(mon.latched)
        self.assertEqual(mon.alerted, "")


class TestFfmpegRecorderSilenceCallback(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX-only: FfmpegWavRecorder subprocess pipeline")
    def test_ffmpeg_recorder_fires_all_zero_then_active_and_isolates_callback_error(self) -> None:
        script = (
            "import sys, struct, time\n"
            "out = sys.stdout.buffer\n"
            "out.write(struct.pack('<4000h', *([3000]*4000)))\n"  # 250ms bounce
            "out.flush()\n"
            "out.write(b'\\x00' * (32000 * 2))\n"  # 2.0s all-zero -> all_zero
            "out.flush()\n"
            "out.write(struct.pack('<2400h', *([4000]*2400)))\n"  # 150ms speech -> active
            "out.flush()\n"
            "time.sleep(0.15)\n"
        )
        events: list[str] = []
        done_evt = threading.Event()

        def _on_sil(st: str) -> None:
            events.append(st)
            if st == "active":
                done_evt.set()
            raise RuntimeError("simulated callback error")

        rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
        try:
            rec.start(
                "avfoundation",
                ":default",
                verify_startup=True,
                startup_timeout_sec=3.0,
                on_silence_state=_on_sil,
                silence_floor_dbfs=-50.0,
            )
            self.assertTrue(done_evt.wait(timeout=3.0), f"expected all_zero+active, got {events}")
            wav = rec.stop(drain_sec=0.0)
        finally:
            rec.stop(drain_sec=0.0)
        self.assertEqual(events, ["all_zero", "active"])
        self.assertGreater(len(wav), 44)


class TestPlatformSilenceRouting(unittest.TestCase):
    def test_invoke_silence_alert_callback_handles_none_and_exceptions(self) -> None:
        invoke_silence_alert_callback(None, 1, "all_zero")
        called: list[tuple[int | None, str]] = []

        def _boom(seq_id: int | None, state: str) -> None:
            called.append((seq_id, state))
            raise ValueError("cb fail")

        invoke_silence_alert_callback(_boom, 7, "low_level")
        self.assertEqual(called, [(7, "low_level")])

    @unittest.skipIf(os.name == "nt", "POSIX-only: MacOSPlatform and FfmpegWavRecorder routing")
    def test_macos_initial_start_attaches_silence_and_respawn_does_not(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            cfg = Config(audio=AudioConfig(floor_dbfs=-45.0, tail_drain_sec=0.0))
            probe_st = {
                "hal_ok": True,
                "has_input": True,
                "input_count": 1,
                "default_uid": "mic-1",
                "default_name": "Built-in Mic",
                "default_name_unique": True,
                "alive_uids": ["mic-1"],
                "mic_auth": "authorized",
            }
            plat = MacOSPlatform(
                cfg,
                env={"HOME": td},
                cache_dir=Path(td) / "cache",
                self_check_fn=lambda: dict(probe_st),
            )
            plat._shim_disabled = True
            seen: list[tuple[int | None, str]] = []
            seen_evt = threading.Event()
            plat.set_silence_alert_callback(
                lambda s, st: (seen.append((s, st)), seen_evt.set() if st == "all_zero" else None)
            )

            # 1) Initial recording fires silence alert with seq_id=11
            zero_script = (
                "import sys, time\n"
                "out = sys.stdout.buffer\n"
                "out.write(b'\\x00' * 76000)\n"  # 2.375s zeros (>0.25 + 2.0)
                "out.flush()\n"
                "time.sleep(2.0)\n"
            )
            plat._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", zero_script]
            )
            try:
                plat.start_recording(rt, seq_id=11)
                self.assertTrue(seen_evt.wait(timeout=3.0))
                self.assertEqual(seen, [(11, "all_zero")])
                cur_sess = plat._cur_session
                plat.stop_recording(drain=False)
                # Stale session callback after stop must be ignored
                assert cur_sess is not None
                plat._on_recorder_silence_state(cur_sess, "active")
                self.assertEqual(seen, [(11, "all_zero")])

                # 2) Loopback recording must NOT attach on_silence_state
                captured_kw: list[dict[str, object]] = []
                orig_start = FfmpegWavRecorder.start

                def _spy_start(self_rec, *args, **kw):
                    captured_kw.append(dict(kw))
                    return orig_start(self_rec, *args, **kw)

                with mock.patch.object(FfmpegWavRecorder, "start", _spy_start):
                    plat.start_recording(rt, loopback=True, seq_id=12)
                    plat.stop_recording(drain=False)
                self.assertNotIn("on_silence_state", captured_kw[-1])
                self.assertEqual(float(captured_kw[-1].get("startup_nonzero_timeout_sec", 0.0)), 0.0)
                self.assertFalse(bool(captured_kw[-1].get("trim_leading_zeros", False)))

                # 3) Mid-recording hot-plug respawn_rec must NOT attach on_silence_state
                captured_kw.clear()
                plat._shim_disabled = False
                call_n = [0]
                respawn_exit_gate = rt / "respawn_exit.gate"

                def _respawn_cmd(_f: str, _s: str) -> list[str]:
                    call_n[0] += 1
                    if call_n[0] == 1:
                        # First stream emits short loud PCM then exits once gate is released -> triggers respawn
                        return [
                            sys.executable,
                            "-u",
                            "-c",
                            (
                                "import pathlib, struct, sys, time\n"
                                "sys.stdout.buffer.write(struct.pack('<800h', *([1000]*800)))\n"
                                "sys.stdout.buffer.flush()\n"
                                f"gate = pathlib.Path({str(respawn_exit_gate)!r})\n"
                                "dl = time.monotonic() + 5.0\n"
                                "while not gate.exists() and time.monotonic() < dl:\n"
                                "    time.sleep(0.005)\n"
                            ),
                        ]
                    return [
                        sys.executable,
                        "-u",
                        "-c",
                        "import sys, time; sys.stdout.buffer.write(b'\\x00' * 80000); sys.stdout.buffer.flush(); time.sleep(2.0)",
                    ]

                recov_evt = threading.Event()
                unexpected_alert_evt = threading.Event()
                plat.set_recorder_recovered_callback(lambda gap_ms, seq_id=None: recov_evt.set())
                plat.set_silence_alert_callback(
                    lambda seq_id, status: (seen.append((seq_id, status)), unexpected_alert_evt.set())
                )
                plat._ff_rec = FfmpegWavRecorder(cmd_factory=_respawn_cmd)
                seen.clear()
                with mock.patch.object(plat, "_query_live_audio_status", return_value=dict(probe_st)):
                    with mock.patch.object(FfmpegWavRecorder, "start", _spy_start):
                        plat.start_recording(rt, seq_id=13)
                        respawn_exit_gate.write_text("go", encoding="utf-8")
                        self.assertTrue(recov_evt.wait(timeout=4.0), "expected respawn recovery")
                        self.assertFalse(
                            unexpected_alert_evt.wait(timeout=0.08),
                            "respawn stream must never emit initial silence alerts",
                        )
                        plat.stop_recording(drain=False)
                self.assertGreaterEqual(len(captured_kw), 2)
                self.assertIn("on_silence_state", captured_kw[0])
                self.assertEqual(captured_kw[0].get("silence_floor_dbfs"), -45.0)
                self.assertEqual(captured_kw[0].get("startup_nonzero_timeout_sec"), 1.2)
                self.assertIs(captured_kw[0].get("trim_leading_zeros"), True)
                self.assertNotIn("on_silence_state", captured_kw[1])
                self.assertEqual(float(captured_kw[1].get("startup_nonzero_timeout_sec", 0.0)), 0.0)
                self.assertFalse(bool(captured_kw[1].get("trim_leading_zeros", False)))
                self.assertEqual(seen, [], "respawn stream must never emit initial silence alerts")
            finally:
                plat.close()

    @unittest.skipIf(os.name == "nt", "POSIX-only: LinuxPlatform and FfmpegWavRecorder routing")
    def test_linux_start_recording_attaches_silence_and_blocks_stale_gen(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            cfg = Config(audio=AudioConfig(floor_dbfs=-48.0, tail_drain_sec=0.0))
            plat = LinuxPlatform(
                cfg,
                env={"HOME": td, "XDG_SESSION_TYPE": "x11"},
                session=LinuxSession(kind="x11", desktop="gnome", reason="test"),
            )
            seen: list[tuple[int | None, str]] = []
            seen_evt = threading.Event()
            plat.set_silence_alert_callback(
                lambda s, st: (seen.append((s, st)), seen_evt.set() if st == "all_zero" else None)
            )
            zero_script = (
                "import sys, time\n"
                "sys.stdout.buffer.write(b'\\x00' * 76000)\n"
                "sys.stdout.buffer.flush()\n"
                "time.sleep(2.0)\n"
            )
            plat._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", zero_script]
            )
            try:
                with mock.patch.object(
                    plat, "_resolve_effective_audio_source", return_value=("default", False, True)
                ):
                    plat.start_recording(rt, seq_id=21)
                    self.assertTrue(seen_evt.wait(timeout=3.0))
                    self.assertEqual(seen, [(21, "all_zero")])
                    cur_gen = plat._rec_gen
                    # Stale generation ignored
                    plat._on_recorder_silence_state(cur_gen - 1, 20, "low_level")
                    self.assertEqual(seen, [(21, "all_zero")])
                    plat.stop_recording(drain=False)
                    # After stop, callback for old gen ignored
                    plat._on_recorder_silence_state(cur_gen, 21, "active")
                    self.assertEqual(seen, [(21, "all_zero")])
            finally:
                plat.close()

    @unittest.skipIf(os.name == "nt", "POSIX-only: WslPlatform and FfmpegWavRecorder routing")
    def test_wsl_wasapi_events_rec_gen_gating_unlocked_callback_and_pulse_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            cfg = Config(audio=AudioConfig(wsl_source="wasapi", floor_dbfs=-46.0, tail_drain_sec=0.0))
            plat = WslPlatform(cfg, env={"HOME": td})
            seen: list[tuple[int | None, str, bool]] = []

            def _cb(seq_id: int | None, state: str) -> None:
                # Verify _winmm_state_lock is NOT held when callback runs
                lock_was_free = plat._winmm_state_lock.acquire(blocking=False)
                if lock_was_free:
                    plat._winmm_state_lock.release()
                seen.append((seq_id, state, lock_was_free))

            plat.set_silence_alert_callback(_cb)
            sent_reqs: list[dict[str, object]] = []
            try:
                with (
                    mock.patch.object(plat, "_ensure_shim", return_value=True),
                    mock.patch.object(plat, "_current_shim_writer", return_value=object()),
                    mock.patch.object(
                        plat,
                        "_shim_rpc",
                        side_effect=lambda req, **kw: (sent_reqs.append(dict(req)), {"ok": True})[1],
                    ),
                ):
                    plat.start_recording(rt, seq_id=31)
                self.assertEqual(len(sent_reqs), 1)
                self.assertEqual(sent_reqs[0]["cmd"], "rec_start")
                self.assertEqual(sent_reqs[0]["floor_dbfs"], -46.0)
                self.assertEqual(
                    sent_reqs[0]["silence_peak_threshold"], silence_peak_threshold(-46.0)
                )
                cur_gen = plat._winmm_gen

                # Invalid/stale events must be ignored
                plat._on_shim_internal_event({"event": "rec_silent", "reason": "all_zero", "rec_gen": 0})
                plat._on_shim_internal_event({"event": "rec_silent", "reason": "all_zero", "rec_gen": cur_gen + 1})
                plat._on_shim_internal_event({"event": "rec_silent", "reason": "bogus", "rec_gen": cur_gen})
                plat._on_shim_internal_event({"event": "rec_audio_active", "rec_gen": 0})
                plat._on_shim_internal_event({"event": "rec_audio_active", "rec_gen": cur_gen + 1})
                self.assertEqual(seen, [])

                # Matching rec_gen events are forwarded outside lock
                plat._on_shim_internal_event({"event": "rec_silent", "reason": "all_zero", "rec_gen": cur_gen})
                plat._on_shim_internal_event({"event": "rec_silent", "reason": "low_level", "rec_gen": cur_gen})
                plat._on_shim_internal_event({"event": "rec_audio_active", "rec_gen": cur_gen})
                self.assertEqual(
                    seen,
                    [
                        (31, "all_zero", True),
                        (31, "low_level", True),
                        (31, "active", True),
                    ],
                )

                # Pulse mode path reuses FfmpegWavRecorder and enforces rec_gen
                seen.clear()
                pulse_evt = threading.Event()
                plat.set_silence_alert_callback(
                    lambda s, st: (seen.append((s, st, True)), pulse_evt.set() if st == "all_zero" else None)
                )
                plat._use_winmm = False
                zero_script = (
                    "import sys, time\n"
                    "sys.stdout.buffer.write(b'\\x00' * 76000)\n"
                    "sys.stdout.buffer.flush()\n"
                    "time.sleep(2.0)\n"
                )
                plat._ff_rec = FfmpegWavRecorder(
                    cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", zero_script]
                )
                with mock.patch.object(plat, "_start_level_streamer"):
                    plat.start_recording(rt, seq_id=32)
                    self.assertTrue(pulse_evt.wait(timeout=3.0))
                    self.assertEqual(seen, [(32, "all_zero", True)])
                    p_gen = plat._winmm_gen
                    plat._fire_pulse_silence_state(p_gen - 1, 31, "low_level")
                    self.assertEqual(seen, [(32, "all_zero", True)])
                    plat.stop_recording(drain=False)
                    plat._fire_pulse_silence_state(p_gen, 32, "active")
                    self.assertEqual(seen, [(32, "all_zero", True)])
            finally:
                plat.close()

    @unittest.skipIf(os.name == "nt", "POSIX-only: WslPlatform startup handshake")
    def test_wsl_buffers_early_silence_during_startup_handshake(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            cfg = Config(audio=AudioConfig(wsl_source="wasapi", tail_drain_sec=0.0))
            plat = WslPlatform(cfg, env={"HOME": td})
            seen: list[tuple[int | None, str]] = []
            plat.set_silence_alert_callback(lambda s, st: seen.append((s, st)))
            try:
                # Case 1: rec_silent arrives while _winmm_starting -> buffered and flushed on ok
                def _rpc_emit_silent(req, **kw):
                    del kw
                    plat._on_shim_internal_event(
                        {"event": "rec_silent", "reason": "all_zero", "rec_gen": req["rec_gen"]}
                    )
                    self.assertEqual(seen, [])
                    return {"ok": True}

                with (
                    mock.patch.object(plat, "_ensure_shim", return_value=True),
                    mock.patch.object(plat, "_current_shim_writer", return_value=object()),
                    mock.patch.object(plat, "_shim_rpc", side_effect=_rpc_emit_silent),
                ):
                    plat.start_recording(rt, seq_id=41)
                self.assertEqual(seen, [(41, "all_zero")])

                # Case 2: rec_silent then rec_audio_active during _winmm_starting -> cleared, nothing emitted
                seen.clear()

                def _rpc_emit_silent_then_active(req, **kw):
                    del kw
                    g = req["rec_gen"]
                    plat._on_shim_internal_event({"event": "rec_silent", "reason": "low_level", "rec_gen": g})
                    plat._on_shim_internal_event({"event": "rec_audio_active", "rec_gen": g})
                    return {"ok": True}

                with (
                    mock.patch.object(plat, "_ensure_shim", return_value=True),
                    mock.patch.object(plat, "_current_shim_writer", return_value=object()),
                    mock.patch.object(plat, "_shim_rpc", side_effect=_rpc_emit_silent_then_active),
                ):
                    plat.start_recording(rt, seq_id=42)
                self.assertEqual(seen, [])
            finally:
                plat.close()

    @unittest.skipIf(os.name == "nt", "POSIX-only: WslPlatform, LinuxPlatform, and FfmpegWavRecorder routing")
    def test_explicit_monitor_source_bypasses_silence_detection_on_wsl_and_linux(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            captured_kw: list[dict[str, object]] = []
            orig_start = FfmpegWavRecorder.start
            dummy_script = "import sys, time; sys.stdout.buffer.write(b'\\x00'*3200); sys.stdout.buffer.flush(); time.sleep(0.5)"

            def _spy_start(self_rec, *args, **kw):
                captured_kw.append(dict(kw))
                return orig_start(self_rec, *args, **kw)

            # 1) WSL Pulse mode with explicit AGENT_VOICE_INPUT_PULSE_SOURCE=RDPSink.monitor
            wsl_cfg = Config(audio=AudioConfig(wsl_source="pulse", tail_drain_sec=0.0))
            wsl_plat = WslPlatform(
                wsl_cfg,
                env={"HOME": td, "AGENT_VOICE_INPUT_PULSE_SOURCE": "RDPSink.monitor"},
            )
            wsl_plat._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", dummy_script]
            )
            try:
                with (
                    mock.patch.object(wsl_plat, "_start_level_streamer"),
                    mock.patch.object(FfmpegWavRecorder, "start", _spy_start),
                ):
                    wsl_plat.start_recording(rt, loopback=False, seq_id=51)
                    wsl_plat.stop_recording(drain=False)
                self.assertEqual(len(captured_kw), 1)
                self.assertNotIn("on_silence_state", captured_kw[-1])
            finally:
                wsl_plat.close()

            # 2) Linux PulseAudio with explicit *.monitor source
            captured_kw.clear()
            linux_cfg = Config(audio=AudioConfig(tail_drain_sec=0.0))
            linux_plat = LinuxPlatform(
                linux_cfg,
                env={"HOME": td, "XDG_SESSION_TYPE": "x11"},
                session=LinuxSession(kind="x11", desktop="gnome", reason="test"),
            )
            linux_plat._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", dummy_script]
            )
            try:
                with (
                    mock.patch.object(
                        linux_plat,
                        "_resolve_effective_audio_source",
                        return_value=("alsa_output.pci.analog-stereo.monitor", False, True),
                    ),
                    mock.patch.object(FfmpegWavRecorder, "start", _spy_start),
                ):
                    linux_plat.start_recording(rt, loopback=False, seq_id=52)
                    linux_plat.stop_recording(drain=False)
                self.assertEqual(len(captured_kw), 1)
                self.assertNotIn("on_silence_state", captured_kw[-1])
            finally:
                linux_plat.close()


class TestDaemonInitialSilenceHud(unittest.TestCase):
    def _make_daemon(self, td: str, plat: _FakeDaemonPlatform, *, lang: str = "zh") -> VoiceInputDaemon:
        rt = Path(td) / "rt"
        rt.mkdir(exist_ok=True)
        empty_proc = Path(td) / "proc"
        empty_proc.mkdir(exist_ok=True)
        cfg = Config(
            asr=AsrConfig(provider="dashscope"),
            refiner=RefinerConfig(provider="off", include_git_status=False),
            audio=AudioConfig(beep=False, tail_drain_sec=0.0),
            hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            ui=UiConfig(language=lang),
        )
        tracker = SessionTracker(env={"HOME": td}, runtime_dir=rt, proc_root=empty_proc)
        return VoiceInputDaemon(
            cfg,
            env={"HOME": td, "DASHSCOPE_API_KEY": "sk-test-key"},
            runtime_dir=rt,
            platform=plat,
            asr_provider=_DummyAsr(),
            tracker=tracker,
            paste_settle_sec=0.0,
        )

    def test_fake_platform_without_setter_still_works(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = _FakeDaemonPlatform(support_silence_cb=False)
            daemon = self._make_daemon(td, plat)
            try:
                self.assertIsNone(plat.silence_cb)
            finally:
                daemon.close()

    def test_seq_id_gating_active_hide_and_other_toast_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = _FakeDaemonPlatform(support_silence_cb=True)
            daemon = self._make_daemon(td, plat, lang="zh")
            try:
                self.assertIsNotNone(plat.silence_cb)
                res = daemon.handle_trigger("toggle")
                self.assertTrue(res["ok"])
                seq1 = int(res["seq_id"])
                plat.hud_calls.clear()

                # Stale/invalid callbacks ignored
                plat.silence_cb(None, "all_zero")
                plat.silence_cb(seq1 + 99, "all_zero")
                plat.silence_cb(seq1, "unknown_state")
                self.assertEqual(plat.hud_calls, [])

                # Active recording receives all_zero -> shows persistent initial_silence toast with custom text
                plat.silence_cb(seq1, "all_zero")
                self.assertEqual(len(plat.hud_calls), 1)
                st, kw = plat.hud_calls[0]
                self.assertEqual(st, "initial_silence")
                self.assertEqual(kw["text"], INITIAL_SILENCE_ALL_ZERO_HUD_COPY[0])
                self.assertNotIn("duration_ms", kw)
                self.assertEqual(kw["layer"], "toast")
                self.assertIs(kw["clear_main"], False)

                # Speech resumes -> hides toast exactly once
                plat.silence_cb(seq1, "active")
                plat.silence_cb(seq1, "active")
                self.assertEqual([c[0] for c in plat.hud_calls], ["initial_silence", "hide_toast"])

                # Show low_level toast, then non-center toasts (audio_recovered / copied) arrive ->
                # v0.27.13 single-toast protection suppresses non-center toasts during active initial_silence,
                # so initial_silence stays protected until active or stop cleanly dismisses it via hide_toast!
                plat.hud_calls.clear()
                plat.silence_cb(seq1, "low_level")
                self.assertEqual(plat.hud_calls[0][0], "initial_silence")
                self.assertEqual(plat.hud_calls[0][1]["text"], INITIAL_SILENCE_LOW_LEVEL_HUD_COPY[0])
                self.assertNotIn("duration_ms", plat.hud_calls[0][1])

                daemon._hud("audio_recovered", clear_main=False)
                self.assertEqual([c[0] for c in plat.hud_calls], ["initial_silence"])
                plat.silence_cb(seq1, "active")
                self.assertEqual([c[0] for c in plat.hud_calls], ["initial_silence", "hide_toast"])

                # Also verify copied toast is suppressed while low_level is active, and stop dismisses low_level
                plat.hud_calls.clear()
                plat.silence_cb(seq1, "low_level")
                daemon._hud("copied", text="copied!", layer="toast", clear_main=False)
                self.assertEqual([c[0] for c in plat.hud_calls], ["initial_silence"])
                daemon.handle_trigger("toggle")  # stop recording
                self.assertIn("hide_toast", [c[0] for c in plat.hud_calls])
            finally:
                daemon.close()

    def test_stop_cancel_recorder_lost_and_shutdown_dismiss_active_silence_toast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = _FakeDaemonPlatform(support_silence_cb=True)
            daemon = self._make_daemon(td, plat, lang="en")
            try:
                # 1) Normal stop dismisses active silence toast
                seq1 = int(daemon.handle_trigger("toggle")["seq_id"])
                plat.hud_calls.clear()
                plat.silence_cb(seq1, "all_zero")
                self.assertEqual(plat.hud_calls[0][1]["text"], INITIAL_SILENCE_ALL_ZERO_HUD_COPY[1])
                daemon.handle_trigger("toggle")
                self.assertIn("hide_toast", [c[0] for c in plat.hud_calls])
                # Drain seq1's background empty-audio commit + HUD emit before starting seq2,
                # otherwise seq1's late "empty" toast can race with seq2's silence toast slot.
                drain_dl = time.monotonic() + 2.0
                while time.monotonic() < drain_dl and daemon.last_result.get("seq_id") != seq1:
                    time.sleep(0.005)
                self.assertEqual(daemon.last_result.get("seq_id"), seq1)
                with daemon._hud_lock:
                    pass

                # 2) Cancel dismisses active silence toast
                seq2 = int(daemon.handle_trigger("toggle")["seq_id"])
                plat.hud_calls.clear()
                plat.silence_cb(seq2, "low_level")
                daemon.handle_cancel(silent_hud=True)
                self.assertIn("hide_toast", [c[0] for c in plat.hud_calls])

                # 3) Loopback and silent_hud recordings never show silence toast
                seq3 = int(daemon.handle_trigger("toggle", loopback=True)["seq_id"])
                plat.hud_calls.clear()
                plat.silence_cb(seq3, "all_zero")
                self.assertEqual(plat.hud_calls, [])
                daemon.handle_cancel(silent_hud=True)

                seq4 = int(daemon.handle_trigger("toggle", silent_hud=True)["seq_id"])
                plat.hud_calls.clear()
                plat.silence_cb(seq4, "all_zero")
                self.assertEqual(plat.hud_calls, [])
                daemon.handle_cancel(silent_hud=True)

                # 4) Recorder lost dismisses active silence toast
                seq5 = int(daemon.handle_trigger("toggle")["seq_id"])
                plat.hud_calls.clear()
                plat.silence_cb(seq5, "all_zero")
                daemon._on_recorder_lost(seq_id=seq5)
                self.assertIn("hide_toast", [c[0] for c in plat.hud_calls])

                # 5) Max-duration auto-stop dismisses active persistent silence toast
                daemon._recorder_lost_ts = -1e9
                r_max = daemon.handle_trigger("toggle")
                self.assertTrue(r_max["ok"], f"expected start ok, got {r_max}")
                seq_max = int(r_max["seq_id"])
                plat.hud_calls.clear()
                plat.silence_cb(seq_max, "all_zero")
                self.assertEqual(plat.hud_calls[0][0], "initial_silence")
                daemon._on_max_duration_timeout(seq_max)
                self.assertIn("hide_toast", [c[0] for c in plat.hud_calls])
                drain_dl = time.monotonic() + 2.0
                while time.monotonic() < drain_dl and daemon.last_result.get("seq_id") != seq_max:
                    time.sleep(0.005)
                self.assertEqual(daemon.last_result.get("seq_id"), seq_max)
                with daemon._hud_lock:
                    pass

                # 6) PTT shim disconnect auto-stop dismisses active persistent silence toast
                daemon._auto_stop_ts = -1e9
                r_ptt = daemon.handle_trigger("ptt_start", from_hotkey=True, shim_instance_id=77)
                self.assertTrue(r_ptt["ok"], f"expected ptt_start ok, got {r_ptt}")
                seq_ptt = int(r_ptt["seq_id"])
                plat.hud_calls.clear()
                plat.silence_cb(seq_ptt, "low_level")
                self.assertEqual(plat.hud_calls[0][0], "initial_silence")
                daemon._handle_shim_disconnected({"_shim_instance_id": 77}, wait=True)
                self.assertIn("hide_toast", [c[0] for c in plat.hud_calls])
                drain_dl = time.monotonic() + 2.0
                while time.monotonic() < drain_dl and daemon.last_result.get("seq_id") != seq_ptt:
                    time.sleep(0.005)
                self.assertEqual(daemon.last_result.get("seq_id"), seq_ptt)
                with daemon._hud_lock:
                    pass

                # 7) Daemon close() / shutdown dismisses active silence toast
                daemon._recorder_lost_ts = -1e9
                daemon._auto_stop_ts = -1e9
                r6 = daemon.handle_trigger("toggle")
                self.assertTrue(r6["ok"], f"expected start ok, got {r6}")
                seq6 = int(r6["seq_id"])
                plat.hud_calls.clear()
                plat.silence_cb(seq6, "low_level")
                self.assertEqual(plat.hud_calls[0][0], "initial_silence")
            finally:
                daemon.close()
            self.assertIn("hide_toast", [c[0] for c in plat.hud_calls])

    def test_brief_recovery_dismisses_old_silence_toast_without_clobbering_other_toasts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = _FakeDaemonPlatform(support_silence_cb=True)
            daemon = self._make_daemon(td, plat, lang="zh")
            try:
                seq1 = int(daemon.handle_trigger("toggle")["seq_id"])
                plat.hud_calls.clear()
                plat.silence_cb(seq1, "all_zero")
                self.assertEqual(plat.hud_calls[0][0], "initial_silence")

                # Brief recovery (gap_ms < 250) skips audio_recovered toast AND dismisses stale silence toast
                daemon._on_recorder_recovered(gap_ms=80, seq_id=seq1)
                self.assertEqual([c[0] for c in plat.hud_calls], ["initial_silence", "hide_toast"])

                # Under v0.27.13 center-alert protection, non-center copied toast is suppressed during active
                # initial_silence, so brief recovery (gap_ms < 250) still cleanly dismisses initial_silence.
                plat.hud_calls.clear()
                plat.silence_cb(seq1, "low_level")
                daemon._hud("copied", text="copied", layer="toast", clear_main=False)
                daemon._on_recorder_recovered(gap_ms=50, seq_id=seq1)
                self.assertEqual([c[0] for c in plat.hud_calls], ["initial_silence", "hide_toast"])
            finally:
                daemon.close()

    def test_daemon_buffers_silence_during_startup_until_live_and_clears_on_active(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = _FakeDaemonPlatform(support_silence_cb=True)
            daemon = self._make_daemon(td, plat, lang="zh")
            try:
                # Case 1: silence event fires inside start_recording() before live HUD sync -> flushed on live
                orig_start = plat.start_recording

                def _start_with_early_silence(runtime_dir, *, loopback=False, seq_id=None, cancel_token=None):
                    orig_start(runtime_dir, loopback=loopback, seq_id=seq_id, cancel_token=cancel_token)
                    plat.silence_cb(seq_id, "all_zero")

                plat.start_recording = _start_with_early_silence
                res = daemon.handle_trigger("toggle")
                self.assertTrue(res["ok"])
                seq1 = int(res["seq_id"])
                states = [c[0] for c in plat.hud_calls]
                self.assertIn("recording", states)
                self.assertIn("initial_silence", states)
                # Toast must be emitted AFTER main recording HUD (not wiped by clear_toast_on_main_enter!)
                self.assertGreater(states.index("initial_silence"), states.index("recording"))
                # Subsequent active hides it cleanly
                plat.hud_calls.clear()
                plat.silence_cb(seq1, "active")
                self.assertEqual([c[0] for c in plat.hud_calls], ["hide_toast"])
                daemon.handle_cancel(silent_hud=True)

                # Case 2: silence followed by active during start_recording() -> nothing flushed
                plat.hud_calls.clear()

                def _start_with_early_silence_then_active(runtime_dir, *, loopback=False, seq_id=None, cancel_token=None):
                    orig_start(runtime_dir, loopback=loopback, seq_id=seq_id, cancel_token=cancel_token)
                    plat.silence_cb(seq_id, "low_level")
                    plat.silence_cb(seq_id, "active")

                plat.start_recording = _start_with_early_silence_then_active
                res2 = daemon.handle_trigger("toggle")
                self.assertTrue(res2["ok"])
                self.assertNotIn("initial_silence", [c[0] for c in plat.hud_calls])
                daemon.handle_cancel(silent_hud=True)
            finally:
                daemon.close()

    def test_shutdown_sets_stop_evt_before_dismissing_silence_toast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = _FakeDaemonPlatform(support_silence_cb=True)
            daemon = self._make_daemon(td, plat, lang="zh")
            stop_states_on_hide: list[bool] = []
            orig_hud = plat.hud

            def _spy_hud(state: str, **kwargs: object) -> None:
                if state == "hide_toast":
                    stop_states_on_hide.append(daemon._stop_evt.is_set())
                orig_hud(state, **kwargs)

            plat.hud = _spy_hud
            try:
                seq1 = int(daemon.handle_trigger("toggle")["seq_id"])
                plat.silence_cb(seq1, "all_zero")
                stop_states_on_hide.clear()
            finally:
                daemon.close()
            self.assertEqual(stop_states_on_hide, [True])

    def test_scenario1_background_completions_never_clobber_active_initial_silence(self) -> None:
        """Scenario 1: Background A blocks in Stage 2 (or Stage 1 for error/error_retry) while B
        shows centered persistent initial_silence; releasing A across copied / refiner_fallback /
        inline_hotwords done / error / error_retry never clobbers B's initial_silence, A finishes
        completely (including failed/ stashing and personal.txt updates), and B active emits
        hide_toast exactly once.
        """
        sr = 16000
        voiced_samples = [
            int(10000 * math.sin(2.0 * math.pi * 260.0 * i / sr))
            for i in range(int(sr * 0.4))
        ]
        voiced_wav = pack_pcm16_mono_wav(voiced_samples, sample_rate=sr)

        variants = (
            "copied",
            "refiner_fallback",
            "inline_hotwords_done",
            "error",
            "error_retry",
        )
        for variant in variants:
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as td:
                base = Path(td)
                rt = base / "rt"
                rt.mkdir(mode=0o700)
                home = base / "home"
                home.mkdir(mode=0o700)
                empty_proc = base / "proc"
                empty_proc.mkdir(mode=0o700)

                entered_a = threading.Event()
                release_a = threading.Event()
                done_a = threading.Event()

                class _ScenarioAsr:
                    provider_name = "dashscope"

                    def transcribe(
                        self,
                        wav_bytes: bytes,
                        context: object = None,
                        *,
                        is_cancelled: object = None,
                        cancel_token: object = None,
                    ) -> AsrResult:
                        del wav_bytes, context, is_cancelled, cancel_token
                        if variant in ("error", "error_retry"):
                            entered_a.set()
                            self.assert_true_wait(release_a)
                            raise RuntimeError("injected_asr_outage")
                        if variant == "inline_hotwords_done":
                            return AsrResult(
                                text="把 Zentrix 加进个人词库",
                                provider="dashscope",
                                model="dummy-asr",
                                latency_ms=1,
                            )
                        return AsrResult(
                            text="hello from background utterance A",
                            provider="dashscope",
                            model="dummy-asr",
                            latency_ms=1,
                        )

                    @staticmethod
                    def assert_true_wait(ev: threading.Event) -> None:
                        if not ev.wait(timeout=5.0):
                            raise RuntimeError("timed out waiting for release_a")

                class _ScenarioRefiner(BaseRefiner):
                    provider_name = "deepseek"

                    def refine(self, asr_text: object, **kwargs: object) -> RefinerResult:
                        del kwargs
                        raw_draft = getattr(asr_text, "text", str(asr_text))
                        entered_a.set()
                        if not release_a.wait(timeout=5.0):
                            raise RuntimeError("timed out waiting for release_a")
                        if variant == "refiner_fallback":
                            return RefinerResult(
                                text=str(raw_draft),
                                provider="deepseek",
                                model="dummy-refiner",
                                latency_ms=2,
                                used_fallback="asr_draft",
                                warning="refiner_timeout",
                            )
                        if variant == "inline_hotwords_done":
                            return RefinerResult(
                                text="",
                                provider="deepseek",
                                model="dummy-refiner",
                                latency_ms=2,
                                inline_hotwords=InlineHotwordParseResult(
                                    kind="pure_command",
                                    clean_body="",
                                    ops=(InlineHotwordOp(op="add_term", term="Zentrix"),),
                                    had_sentinel=True,
                                ),
                            )
                        return RefinerResult(
                            text="Refined A output",
                            provider="deepseek",
                            model="dummy-refiner",
                            latency_ms=2,
                        )

                    def close(self) -> None:
                        pass

                class _ScenarioPlatform(_FakeDaemonPlatform):
                    def __init__(self) -> None:
                        super().__init__(support_silence_cb=True, wav_bytes=voiced_wav)
                        self.deliveries: list[str] = []

                    def deliver_text(
                        self,
                        text: str,
                        seq_id: int,
                        target_hwnd: int = 0,
                        **kwargs: object,
                    ) -> PasteOutcome:
                        del seq_id, target_hwnd, kwargs
                        self.deliveries.append(text)
                        if variant == "copied":
                            return PasteOutcome(
                                pasted=False,
                                clipboard=True,
                                reason="focus_changed",
                                fg_process="Notes",
                            )
                        return PasteOutcome(
                            pasted=True,
                            clipboard=False,
                            reason="ok",
                            fg_process="Ghostty",
                        )

                plat = _ScenarioPlatform()
                env = {
                    "HOME": str(home),
                    "DASHSCOPE_API_KEY": "sk-test-key",
                    "DEEPSEEK_API_KEY": "sk-test-ds",
                }
                cfg = Config(
                    asr=AsrConfig(provider="dashscope"),
                    refiner=RefinerConfig(provider="deepseek", include_git_status=False),
                    audio=AudioConfig(beep=False, tail_drain_sec=0.0),
                    hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
                    ui=UiConfig(language="zh"),
                )
                tracker = SessionTracker(env=env, runtime_dir=rt, proc_root=empty_proc)
                daemon = VoiceInputDaemon(
                    cfg,
                    env=env,
                    runtime_dir=rt,
                    platform=plat,
                    asr_provider=_ScenarioAsr(),
                    refiner=_ScenarioRefiner(),
                    tracker=tracker,
                    paste_settle_sec=0.0,
                )
                orig_publish = daemon._publish_utterance_outcome
                orig_emit = daemon._emit_hud_calls_unlocked
                planned_hud_states: list[str] = []

                def _spy_emit(calls):
                    for call in calls:
                        planned_hud_states.append(str(call[0]))
                    return orig_emit(calls)

                def _spy_publish(task, st, outcome):
                    try:
                        return orig_publish(task, st, outcome)
                    finally:
                        if task.seq_id == 1:
                            done_a.set()

                daemon._emit_hud_calls_unlocked = _spy_emit  # type: ignore[method-assign]
                daemon._publish_utterance_outcome = _spy_publish  # type: ignore[method-assign]
                save_cm = (
                    mock.patch("agent_voice_input.daemon.save_failed_audio", return_value=None)
                    if variant == "error"
                    else contextlib.nullcontext()
                )
                try:
                    with save_cm:
                        # Start & stop utterance A -> blocks in Stage 2 (or Stage 1 for error variants)
                        r_a1 = daemon.handle_trigger("toggle")
                        self.assertTrue(r_a1["ok"], r_a1)
                        seq_a = int(r_a1["seq_id"])
                        r_a2 = daemon.handle_trigger("toggle")
                        self.assertTrue(r_a2["ok"], r_a2)
                        self.assertTrue(entered_a.wait(timeout=5.0), f"{variant}: A did not reach barrier")

                        # Start utterance B and raise persistent centered initial_silence
                        r_b1 = daemon.handle_trigger("toggle")
                        self.assertTrue(r_b1["ok"], r_b1)
                        seq_b = int(r_b1["seq_id"])
                        plat.hud_calls.clear()
                        planned_hud_states.clear()
                        plat.silence_cb(seq_b, "all_zero")
                        self.assertEqual([c[0] for c in plat.hud_calls], ["initial_silence"])

                        # Release A and wait deterministically for A's full commit + HUD emission
                        release_a.set()
                        self.assertTrue(done_a.wait(timeout=5.0), f"{variant}: A did not finish publishing")
                        with daemon._hud_lock:
                            pass

                        # Verify B's initial_silence was NEVER clobbered by any non-center toast or hide_toast
                        after_a_calls = list(plat.hud_calls)
                        disallowed_states = {
                            "copied",
                            "refiner_fallback",
                            "done",
                            "error",
                            "error_retry",
                            "hide_toast",
                            "hide_all",
                        }
                        for st_name, kw in after_a_calls[1:]:
                            self.assertNotIn(
                                st_name,
                                disallowed_states,
                                f"{variant}: background A emitted {st_name!r} ({kw!r}) during B initial_silence",
                            )
                            if st_name in ("recording", "processing", "recognizing", "refining"):
                                self.assertIs(
                                    kw.get("clear_toast"),
                                    False,
                                    f"{variant}: main HUD {st_name!r} must pass clear_toast=False during initial_silence",
                                )

                        # Verify A's actual side effects completed normally and the suppressed
                        # toast event actually reached _emit_hud_calls_unlocked before suppression
                        self.assertEqual(daemon.last_result.get("seq_id"), seq_a)
                        if variant == "copied":
                            self.assertIn("copied", planned_hud_states)
                            self.assertEqual(daemon.last_result.get("delivery_status"), "copied")
                            self.assertEqual(plat.deliveries, ["Refined A output"])
                        elif variant == "refiner_fallback":
                            self.assertIn("refiner_fallback", planned_hud_states)
                            self.assertEqual(daemon.last_result.get("refiner_fallback"), "asr_draft")
                            self.assertEqual(plat.deliveries, ["hello from background utterance A"])
                        elif variant == "inline_hotwords_done":
                            self.assertIn("done", planned_hud_states)
                            hw_file = home / ".agent-voice-input" / "hotwords" / "personal.txt"
                            self.assertTrue(hw_file.is_file(), "inline hotword must still persist personal.txt")
                            self.assertIn("Zentrix", hw_file.read_text(encoding="utf-8"))
                            self.assertEqual(plat.deliveries, [])
                        elif variant == "error_retry":
                            self.assertIn("error_retry", planned_hud_states)
                            self.assertFalse(daemon.last_result.get("ok"))
                            self.assertEqual(len(list_failed_audios(rt)), 1)
                        elif variant == "error":
                            self.assertIn("error", planned_hud_states)
                            self.assertFalse(daemon.last_result.get("ok"))
                            self.assertEqual(list_failed_audios(rt), [])

                        # B receives speech active -> emits hide_toast exactly once (second active is no-op)
                        plat.hud_calls.clear()
                        plat.silence_cb(seq_b, "active")
                        plat.silence_cb(seq_b, "active")
                        self.assertEqual([c[0] for c in plat.hud_calls], ["hide_toast"])
                        daemon.handle_cancel(silent_hud=True)
                finally:
                    daemon.close()

    def test_scenario2_protection_main_updates_deferred_paste_recovery_stale_and_shutdown(self) -> None:
        """Scenario 2: Under active center protection, main-slot updates (bg_count, startup wait,
        recognizing/refining) preserve clear_toast=False, _on_deferred_pasted_after respects
        protection, short & long _on_recorder_recovered clear same-seq initial_silence first,
        stale-seq active is ignored, and cancel/shutdown clean all protection state.
        """
        with tempfile.TemporaryDirectory() as td:
            now_box = [100.0]
            plat = _FakeDaemonPlatform(support_silence_cb=True)
            daemon = self._make_daemon(td, plat, lang="zh")
            daemon.clock_fn = lambda: now_box[0]
            try:
                # 1) Start recording and activate initial_silence
                seq1 = int(daemon.handle_trigger("toggle")["seq_id"])
                plat.hud_calls.clear()
                plat.silence_cb(seq1, "all_zero")
                self.assertEqual([c[0] for c in plat.hud_calls], ["initial_silence"])

                # Main-slot updates during initial_silence (bg_count refresh, startup wait processing,
                # recognizing -> refining) MUST all pass clear_toast=False
                plat.hud_calls.clear()
                with daemon._hud_lock:
                    daemon._emit_hud_calls_unlocked(
                        [
                            ("recording", "", 0, "main", None, False, 2),
                            ("processing", "启动中…", 0, "main", None, True, 0),
                            ("recognizing", "", 0, "main", None, None, 0),
                            ("refining", "", 0, "main", None, None, 0),
                        ]
                    )
                self.assertEqual(
                    [c[0] for c in plat.hud_calls],
                    ["recording", "processing", "recognizing", "refining"],
                )
                for st_name, kw in plat.hud_calls:
                    self.assertIs(
                        kw.get("clear_toast"),
                        False,
                        f"{st_name} must force clear_toast=False while initial_silence is protected",
                    )

                # Stale-seq active MUST NOT dismiss current initial_silence
                plat.hud_calls.clear()
                plat.silence_cb(seq1 + 99, "active")
                self.assertEqual(plat.hud_calls, [])
                self.assertEqual(daemon._initial_silence_toast_seq, seq1)

                # Long gap (>=250ms) _on_recorder_recovered clears same-seq initial_silence first
                # and then emits audio_recovered (not suppressed by the just-cleared silence)
                plat.hud_calls.clear()
                daemon._on_recorder_recovered(gap_ms=420, seq_id=seq1)
                self.assertIsNone(daemon._initial_silence_toast_seq)
                self.assertEqual([c[0] for c in plat.hud_calls], ["audio_recovered"])

                # Short gap (<250ms) _on_recorder_recovered clears same-seq initial_silence via hide_toast
                plat.hud_calls.clear()
                plat.silence_cb(seq1, "low_level")
                self.assertEqual([c[0] for c in plat.hud_calls], ["initial_silence"])
                plat.hud_calls.clear()
                daemon._on_recorder_recovered(gap_ms=100, seq_id=seq1)
                self.assertIsNone(daemon._initial_silence_toast_seq)
                self.assertEqual([c[0] for c in plat.hud_calls], ["hide_toast"])

                # Cancel clears active silence toast
                plat.hud_calls.clear()
                plat.silence_cb(seq1, "all_zero")
                daemon.handle_cancel(silent_hud=True)
                self.assertIsNone(daemon._initial_silence_toast_seq)
                self.assertIn("hide_toast", [c[0] for c in plat.hud_calls])

                # 2) _on_deferred_pasted_after goes through _emit_hud_calls_unlocked and respects
                #    timed center alert protection (no clear_toast=True clobbering!)
                plat.hud_calls.clear()
                daemon._hud("max_duration", clear_main=False)
                self.assertEqual([c[0] for c in plat.hud_calls], ["max_duration"])
                self.assertGreater(daemon._active_center_toast_until, now_box[0])

                # Case A: main_visible=False -> deferred paste sends ("done", ..., clear_toast=True),
                # which MUST be forced to clear_toast=False under active timed center protection!
                plat.hud_calls.clear()
                daemon._on_deferred_pasted_after(seq1, ForegroundWindow(hwnd=1, process="Ghostty"))
                self.assertEqual(len(plat.hud_calls), 1)
                self.assertEqual(plat.hud_calls[0][0], "done")
                self.assertIs(plat.hud_calls[0][1].get("clear_toast"), False)

                # Case B: main_visible=True -> deferred paste sends layer="toast", which MUST be
                # suppressed completely during timed center protection!
                plat.hud_calls.clear()
                with daemon._hud_lock:
                    daemon._last_main_hud = daemon._last_main_hud.__class__(state="refining")
                daemon._on_deferred_pasted_after(seq1, ForegroundWindow(hwnd=1, process="Ghostty"))
                self.assertEqual(plat.hud_calls, [])

                # 3) Shutdown clears timed center protection cleanly with hide_toast
                plat.hud_calls.clear()
            finally:
                daemon.close()
            self.assertIn("hide_toast", [c[0] for c in plat.hud_calls])
            self.assertEqual(daemon._active_center_toast_until, 0.0)
            self.assertIsNone(daemon._initial_silence_toast_seq)

    def test_recorder_recovered_never_overwrites_cancelled_under_interleaving(self) -> None:
        """MF-1 regression: _on_recorder_recovered acquires _hud_lock -> _lock atomically so a
        long-gap recovery callback racing against recording cancel can NEVER emit audio_recovered
        after cancelled.
        """
        with tempfile.TemporaryDirectory() as td:
            plat = _FakeDaemonPlatform(support_silence_cb=True)
            daemon = self._make_daemon(td, plat, lang="zh")
            try:
                seq1 = int(daemon.handle_trigger("toggle")["seq_id"])
                plat.silence_cb(seq1, "all_zero")
                plat.hud_calls.clear()

                # Intercept cancel_recording() (which runs right after _cancel_active_recording_locked
                # marks _recording_active=False and before _sync_hud emits "cancelled") to launch a
                # concurrent long-gap recovery callback for seq1.
                rec_thread_done = threading.Event()
                rec_thread_box: list[threading.Thread] = []
                orig_cancel_rec = plat.cancel_recording

                def _interleaving_cancel_rec() -> None:
                    orig_cancel_rec()
                    th = threading.Thread(
                        target=lambda: (
                            daemon._on_recorder_recovered(gap_ms=420, seq_id=seq1),
                            rec_thread_done.set(),
                        ),
                        daemon=True,
                    )
                    rec_thread_box.append(th)
                    th.start()
                    self.assertTrue(rec_thread_done.wait(timeout=3.0))

                plat.cancel_recording = _interleaving_cancel_rec  # type: ignore[method-assign]
                res = daemon.handle_cancel(silent_hud=False)
                self.assertTrue(res["ok"], res)
                for th in rec_thread_box:
                    th.join(timeout=2.0)

                states = [c[0] for c in plat.hud_calls]
                self.assertIn("cancelled", states)
                self.assertNotIn("audio_recovered", states)
                self.assertIsNone(daemon._initial_silence_toast_seq)

                # Also verify: holding _hud_lock while recording is cancelled blocks _on_recorder_recovered
                # until _hud_lock releases, at which point re-checking _lock sees inactive recording.
                seq2 = int(daemon.handle_trigger("toggle")["seq_id"])
                plat.hud_calls.clear()
                rec_entered = threading.Event()
                rec_done2 = threading.Event()
                with daemon._hud_lock:
                    th2 = threading.Thread(
                        target=lambda: (
                            rec_entered.set(),
                            daemon._on_recorder_recovered(gap_ms=500, seq_id=seq2),
                            rec_done2.set(),
                        ),
                        daemon=True,
                    )
                    th2.start()
                    self.assertTrue(rec_entered.wait(timeout=3.0))
                    # Cancel recording state while _hud_lock is held
                    with daemon._lock:
                        daemon._recording_active = False
                        daemon._capture_phase = "idle"
                self.assertTrue(rec_done2.wait(timeout=3.0))
                th2.join(timeout=2.0)
                self.assertEqual(plat.hud_calls, [])
            finally:
                daemon.close()

    def test_background_pipeline_cancel_preserves_timed_center_alert_protection(self) -> None:
        """MF-2 regression: cancelling a background pipeline task must NOT clear
        _active_center_toast_until or preempt an active centered alert (e.g., max_duration
        from a newer recording), matching docs/architecture/daemon-and-pipeline.md.
        """
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rt = base / "rt"
            home = base / "home"
            empty_proc = base / "empty_proc"
            rt.mkdir(mode=0o700)
            home.mkdir(mode=0o700)
            empty_proc.mkdir(mode=0o700)
            now_box = [200.0]
            voiced_wav = pack_pcm16_mono_wav(
                [int(8000 * math.sin(2.0 * math.pi * 440.0 * i / 16000)) for i in range(9600)],
                sample_rate=16000,
            )
            entered_a = threading.Event()
            release_a = threading.Event()

            class _BlockingAsr:
                provider_name = "dashscope"

                def transcribe(self, wav_bytes: bytes, *, context=None, cancel_token=None, **kwargs):
                    del wav_bytes, context, kwargs
                    entered_a.set()
                    while not release_a.is_set():
                        if cancel_token is not None and cancel_token.is_cancelled():
                            cancel_token.raise_if_cancelled()
                        release_a.wait(timeout=0.02)
                    return AsrResult(text="task A", provider="dashscope", model="dummy", latency_ms=1)

            plat = _FakeDaemonPlatform(support_silence_cb=True, wav_bytes=voiced_wav)
            env = {"HOME": str(home), "DASHSCOPE_API_KEY": "sk-test-key"}
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="off", include_git_status=False),
                audio=AudioConfig(beep=False, tail_drain_sec=0.0),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
                ui=UiConfig(language="zh"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=_BlockingAsr(),
                tracker=SessionTracker(env=env, runtime_dir=rt, proc_root=empty_proc),
                clock_fn=lambda: now_box[0],
                paste_settle_sec=0.0,
            )
            try:
                # 1. Start & stop utterance A -> blocks in Stage 1 ASR
                r_a1 = daemon.handle_trigger("toggle")
                self.assertTrue(r_a1["ok"], r_a1)
                seq_a = int(r_a1["seq_id"])
                r_a2 = daemon.handle_trigger("toggle")
                self.assertTrue(r_a2["ok"], r_a2)
                self.assertTrue(entered_a.wait(timeout=5.0), "A did not reach Stage 1 ASR")

                # 2. Start utterance B and trigger max_duration centered alert (protected for 5s)
                r_b1 = daemon.handle_trigger("toggle")
                self.assertTrue(r_b1["ok"], r_b1)
                seq_b = int(r_b1["seq_id"])
                plat.hud_calls.clear()
                daemon._on_max_duration_timeout(seq_b)
                self.assertIn("max_duration", [c[0] for c in plat.hud_calls])
                protected_until = daemon._active_center_toast_until
                self.assertGreater(protected_until, now_box[0])

                # 3. Cancel background task A explicitly during B's max_duration protection window
                now_box[0] = 201.0
                plat.hud_calls.clear()
                cancel_res = daemon.handle_cancel(seq_id=seq_a, silent_hud=False)
                self.assertTrue(cancel_res["ok"], cancel_res)
                self.assertIn(seq_a, cancel_res["cancelled_ids"])

                # _active_center_toast_until MUST remain intact and "cancelled" MUST NOT clobber max_duration
                self.assertEqual(daemon._active_center_toast_until, protected_until)
                emitted_states = [c[0] for c in plat.hud_calls]
                self.assertNotIn("cancelled", emitted_states)
                self.assertNotIn("hide_toast", emitted_states)
                self.assertNotIn("hide_all", emitted_states)
            finally:
                release_a.set()
                daemon.close()


class TestWinShimAsciiAndProtocol(unittest.TestCase):
    def test_win_shim_files_are_strictly_7bit_ascii(self) -> None:
        pkg_dir = Path(__file__).resolve().parents[1] / "src" / "agent_voice_input"
        targets = [pkg_dir / "win_shim.ps1", *sorted((pkg_dir / "win_shim").glob("*.cs"))]
        self.assertGreater(len(targets), 1)
        for path in targets:
            raw = path.read_bytes()
            non_ascii = [(idx, b) for idx, b in enumerate(raw) if b >= 0x80]
            self.assertEqual(
                non_ascii,
                [],
                f"{path.name} contains non-ASCII bytes: {non_ascii[:5]}",
            )

        ps_text = (pkg_dir / "win_shim.ps1").read_text(encoding="ascii")
        self.assertIn('event = "rec_silent"', ps_text)
        self.assertIn('event = "rec_audio_active"', ps_text)
        self.assertIn("silence_peak_threshold", ps_text)
        self.assertIn("ComputeSilencePeakThreshold", ps_text)


if __name__ == "__main__":
    unittest.main()
