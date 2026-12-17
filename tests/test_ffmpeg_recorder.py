"""Unit tests for FfmpegWavRecorder dual-phase nonzero readiness, slicing, stall guard, and passive metrics."""
from __future__ import annotations

import io
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
import wave

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input.audio_proc import process_wav  # noqa: E402
from agent_voice_input.config import AudioConfig  # noqa: E402
from agent_voice_input.ffmpeg_recorder import FfmpegWavRecorder  # noqa: E402
from agent_voice_input.platform_common import MicrophoneUnavailableError  # noqa: E402


def _read_wav_pcm(wav_bytes: bytes) -> bytes:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        return wf.readframes(wf.getnframes())


class TestFfmpegRecorderNonzeroStartup(unittest.TestCase):
    def test_startup_stats_before_start_defaults(self) -> None:
        rec = FfmpegWavRecorder()
        self.assertEqual(
            rec.startup_stats(),
            {
                "first_byte_ms": None,
                "deadzone_ms": None,
                "nonzero_timeout": False,
            },
        )

    def test_hot_link_zero_deadzone_immediate_ready_and_no_trim(self) -> None:
        script = (
            "import os, struct, time\n"
            "os.write(1, struct.pack('<640h', *([1200] * 640)))\n"  # 40ms nonzero
            "time.sleep(2.0)\n"
        )
        rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
        try:
            t0 = time.monotonic()
            rec.start(
                "avfoundation",
                ":default",
                verify_startup=True,
                startup_timeout_sec=4.0,
                startup_nonzero_timeout_sec=2.0,
                trim_leading_zeros=True,
            )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5)
            stats = rec.startup_stats()
            self.assertIsNotNone(stats["first_byte_ms"])
            self.assertEqual(stats["deadzone_ms"], 0)
            self.assertFalse(stats["nonzero_timeout"])
            self.assertGreater(rec.first_chunk_ts, 0.0)
            self.assertGreaterEqual(rec.first_nonzero_ts, rec.first_chunk_ts)
            wav = rec.stop(drain_sec=0.0)
        finally:
            rec.stop(drain_sec=0.0)
        pcm = _read_wav_pcm(wav)
        self.assertEqual(len(pcm), 640 * 2)
        self.assertEqual(struct.unpack("<h", pcm[:2])[0], 1200)

    def test_cold_bt_deadzone_wait_exact_trim_and_silence_monitor_reset(self) -> None:
        # Simulate 823ms leading zeros (820ms full zero subframes + 3ms zero inside subframe 82)
        # followed by 150ms HFP connect transient (peak=230 > 104, >120ms active_sec!)
        # followed by 5.1s low-level noise (peak=20 < 104).
        # With InitialSilenceMonitor.reset() at trim_bytes (820ms), the 150ms transient sits
        # inside the fresh 0.25s ignore window and does NOT falsely latch -> "low_level" fires!
        with tempfile.TemporaryDirectory() as td:
            done_gate = Path(td) / "done.gate"
            script = (
                "import os, pathlib, struct, time\n"
                "os.write(1, b'\\x00' * 640)\n"
                "time.sleep(0.02)\n"
                "os.write(1, b'\\x00' * (40 * 640))\n"  # remaining 800ms -> 820ms zeros total
                # 3ms zeros + 150ms HFP connect transient (peak=230)
                "os.write(1, b'\\x00' * 96 + struct.pack('<2400h', *([230] * 2400)))\n"
                # 5.2s low-level floor noise (peak=20 < 104)
                "low100 = struct.pack('<1600h', *([20] * 1600))\n"
                "for _ in range(52):\n"
                "    os.write(1, low100)\n"
                f"pathlib.Path({str(done_gate)!r}).write_text('ok', encoding='utf-8')\n"
                "time.sleep(2.0)\n"
            )
            sil_events: list[str] = []
            low_evt = threading.Event()

            def _on_sil(st: str) -> None:
                sil_events.append(st)
                if st == "low_level":
                    low_evt.set()

            rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
            try:
                rec.start(
                    "avfoundation",
                    ":default",
                    verify_startup=True,
                    startup_timeout_sec=5.0,
                    startup_nonzero_timeout_sec=2.0,
                    trim_leading_zeros=True,
                    on_silence_state=_on_sil,
                    silence_floor_dbfs=-50.0,
                )
                stats = rec.startup_stats()
                self.assertEqual(stats["deadzone_ms"], 820)
                self.assertFalse(stats["nonzero_timeout"])
                self.assertGreater(rec.first_nonzero_ts, rec.first_chunk_ts)
                self.assertTrue(low_evt.wait(timeout=3.0), f"expected low_level alert, got {sil_events}")
                self.assertEqual(sil_events, ["low_level"])
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and not done_gate.exists():
                    time.sleep(0.005)
                self.assertTrue(done_gate.exists(), "child did not finish writing low-level stream")
                wav = rec.stop(drain_sec=0.0)
            finally:
                rec.stop(drain_sec=0.0)

        pcm = _read_wav_pcm(wav)
        # 820ms (26240 bytes) trimmed; remaining begins with the 3ms (96 bytes) zeros inside subframe 82 + 230 transient
        self.assertEqual(pcm[:96], b"\x00" * 96)
        self.assertEqual(struct.unpack("<h", pcm[96:98])[0], 230)
        self.assertEqual(len(pcm), 96 + 2400 * 2 + 52 * 1600 * 2)

    def test_isolated_single_sample_glitch_and_odd_byte_chunking_alignment(self) -> None:
        # 20ms zeros + 10ms single-sample glitch + 20ms zeros + 30ms real audio (value=1 = b'\x01\x00')
        # Streamed in odd-byte fragments (1, 3, 17, 319) to verify alignment never shifts!
        with tempfile.TemporaryDirectory() as td:
            done_gate = Path(td) / "done.gate"
            script = (
                "import os, pathlib, struct, time\n"
                "glitch_sf = b'\\x00' * 318 + struct.pack('<h', 1)\n"
                "real = struct.pack('<480h', *([1] * 480))\n"
                "stream = (b'\\x00' * 640) + glitch_sf + (b'\\x00' * 640) + real\n"
                "steps = (1, 3, 17, 319, 7)\n"
                "pos = 0\n"
                "i = 0\n"
                "while pos < len(stream):\n"
                "    sz = steps[i % len(steps)]\n"
                "    os.write(1, stream[pos:pos + sz])\n"
                "    pos += sz\n"
                "    i += 1\n"
                "    if i % 10 == 0:\n"
                "        time.sleep(0.002)\n"
                f"pathlib.Path({str(done_gate)!r}).write_text('ok', encoding='utf-8')\n"
                "time.sleep(2.0)\n"
            )
            rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
            try:
                rec.start(
                    "avfoundation",
                    ":default",
                    verify_startup=True,
                    startup_timeout_sec=4.0,
                    startup_nonzero_timeout_sec=2.0,
                    trim_leading_zeros=True,
                )
                stats = rec.startup_stats()
                # 20ms zeros + 10ms glitch + 20ms zeros = 50ms deadzone
                self.assertEqual(stats["deadzone_ms"], 50)
                self.assertFalse(stats["nonzero_timeout"])
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and not done_gate.exists():
                    time.sleep(0.005)
                wav = rec.stop(drain_sec=0.05)
            finally:
                rec.stop(drain_sec=0.0)

        pcm = _read_wav_pcm(wav)
        # Every sample in the trimmed 30ms (480 samples) must unpack cleanly as 1 (never 256!)
        samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
        self.assertEqual(len(samples), 480)
        self.assertTrue(all(s == 1 for s in samples))

    def test_timeout_degradation_preserves_all_zero_wav_and_silence_alert(self) -> None:
        # Continuous all-zero stream -> degrades at startup_nonzero_timeout_sec without error,
        # never trims all-zero WAV (preserves mic_no_stream), and still triggers all_zero alert.
        with tempfile.TemporaryDirectory() as td:
            go_gate = Path(td) / "go.gate"
            script = (
                "import os, pathlib, time\n"
                f"gate = pathlib.Path({str(go_gate)!r})\n"
                "os.write(1, b'\\x00' * 1600)\n"
                "for _ in range(30):\n"
                "    if gate.exists():\n"
                "        break\n"
                "    time.sleep(0.04)\n"
                "    if gate.exists():\n"
                "        break\n"
                "    os.write(1, b'\\x00' * 640)\n"
                "dl = time.monotonic() + 5.0\n"
                "while not gate.exists() and time.monotonic() < dl:\n"
                "    time.sleep(0.01)\n"
                "os.write(1, b'\\x00' * 80000)\n"
                "time.sleep(2.0)\n"
            )
            sil_events: list[str] = []
            az_evt = threading.Event()
            rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
            try:
                t0 = time.monotonic()
                rec.start(
                    "avfoundation",
                    ":default",
                    verify_startup=True,
                    startup_timeout_sec=3.0,
                    startup_nonzero_timeout_sec=0.2,
                    stall_timeout_sec=1.2,
                    trim_leading_zeros=True,
                    on_silence_state=lambda st: (sil_events.append(st), az_evt.set() if st == "all_zero" else None),
                )
                elapsed = time.monotonic() - t0
                self.assertGreaterEqual(elapsed, 0.18)
                self.assertLess(elapsed, 2.0)
                stats = rec.startup_stats()
                self.assertTrue(stats["nonzero_timeout"])
                self.assertIsNone(stats["deadzone_ms"])
                go_gate.write_text("1", encoding="utf-8")
                self.assertTrue(az_evt.wait(timeout=3.0), f"expected all_zero alert, got {sil_events}")
                self.assertEqual(sil_events, ["all_zero"])
                wav = rec.stop(drain_sec=0.0)
            finally:
                rec.stop(drain_sec=0.0)

        pcm = _read_wav_pcm(wav)
        self.assertGreater(len(pcm), 16000)
        self.assertFalse(any(pcm))
        gate = process_wav(wav, AudioConfig(), silence_trim="off")
        self.assertTrue(gate.all_zero)
        self.assertFalse(gate.passed)

    def test_burst_all_zero_early_degradation_does_not_wait_full_timeout(self) -> None:
        # Mirrors tests/test_initial_silence_alert.py:405: writes 2.375s zeros immediately then sleeps 2s.
        with tempfile.TemporaryDirectory() as td:
            done_gate = Path(td) / "done.gate"
            script = (
                "import pathlib, sys, time\n"
                "mv = memoryview(b'\\x00' * 76000)\n"
                "while mv:\n"
                "    mv = mv[sys.stdout.buffer.write(mv):]\n"
                "sys.stdout.buffer.flush()\n"
                f"pathlib.Path({str(done_gate)!r}).write_text('ok', encoding='utf-8')\n"
                "time.sleep(2.0)\n"
            )
            events: list[str] = []
            az_evt = threading.Event()

            def _on_sil(st: str) -> None:
                events.append(st)
                if st == "all_zero":
                    az_evt.set()

            rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
            try:
                t0 = time.monotonic()
                rec.start(
                    "avfoundation",
                    ":default",
                    verify_startup=True,
                    startup_timeout_sec=4.0,
                    startup_nonzero_timeout_sec=2.0,
                    stall_timeout_sec=1.2,
                    trim_leading_zeros=True,
                    on_silence_state=_on_sil,
                )
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.5)
                stats = rec.startup_stats()
                self.assertTrue(stats["nonzero_timeout"])
                self.assertIsNone(stats["deadzone_ms"])
                self.assertTrue(az_evt.wait(timeout=2.0), f"expected all_zero alert, got {events}")
                self.assertEqual(events, ["all_zero"])
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and not done_gate.exists():
                    time.sleep(0.005)
                self.assertTrue(done_gate.exists(), "child did not finish writing all-zero burst")
                wav = rec.stop(drain_sec=0.0)
            finally:
                rec.stop(drain_sec=0.0)
        self.assertEqual(len(_read_wav_pcm(wav)), 76000)

    def test_burst_all_zero_followed_by_nonzero_preserves_nonzero_timeout_and_trims(self) -> None:
        # 2250ms burst all-zero followed by 400ms nonzero audio must deterministically latch
        # nonzero_timeout=True on all_zero degradation, record deadzone_ms=2250, and trim WAV.
        # Gate voiced audio behind go_gate so OS pipe buffering (e.g. 64 KiB on Linux) cannot
        # shift read(1600) boundaries and coalesce the 72000th zero byte with voiced frames.
        with tempfile.TemporaryDirectory() as td:
            go_gate = Path(td) / "go.gate"
            done_gate = Path(td) / "done.gate"
            script = (
                "import pathlib, struct, sys, time\n"
                f"go_gate = pathlib.Path({str(go_gate)!r})\n"
                f"done_gate = pathlib.Path({str(done_gate)!r})\n"
                "def _write_all(data):\n"
                "    mv = memoryview(data)\n"
                "    while mv:\n"
                "        mv = mv[sys.stdout.buffer.write(mv):]\n"
                "    sys.stdout.buffer.flush()\n"
                "_write_all(b'\\x00' * 72000)\n"
                "dl = time.monotonic() + 5.0\n"
                "while not go_gate.exists() and time.monotonic() < dl:\n"
                "    time.sleep(0.01)\n"
                "voiced = struct.pack('<6400h', *([1200] * 6400))\n"
                "_write_all(voiced)\n"
                "done_gate.write_text('ok', encoding='utf-8')\n"
                "time.sleep(2.0)\n"
            )
            events: list[str] = []
            az_evt = threading.Event()
            active_evt = threading.Event()

            def _on_sil(st: str) -> None:
                events.append(st)
                if st == "all_zero":
                    az_evt.set()
                elif st == "active":
                    active_evt.set()

            rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
            try:
                t0 = time.monotonic()
                rec.start(
                    "avfoundation",
                    ":default",
                    verify_startup=True,
                    startup_timeout_sec=4.0,
                    startup_nonzero_timeout_sec=2.0,
                    stall_timeout_sec=1.2,
                    trim_leading_zeros=True,
                    on_silence_state=_on_sil,
                )
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.5)
                self.assertTrue(rec.startup_stats()["nonzero_timeout"])
                self.assertIsNone(rec.startup_stats()["deadzone_ms"])
                self.assertTrue(az_evt.wait(timeout=2.0), f"expected all_zero alert, got {events}")
                go_gate.write_text("1", encoding="utf-8")
                self.assertTrue(active_evt.wait(timeout=3.0), f"expected active after all_zero, got {events}")
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and not done_gate.exists():
                    time.sleep(0.005)
                self.assertTrue(done_gate.exists(), "child did not finish writing voiced audio")
                stats = rec.startup_stats()
                self.assertTrue(stats["nonzero_timeout"])
                self.assertEqual(stats["deadzone_ms"], 2250)
                self.assertEqual(events, ["all_zero", "active"])
                wav = rec.stop(drain_sec=0.0)
            finally:
                rec.stop(drain_sec=0.0)

        pcm = _read_wav_pcm(wav)
        self.assertEqual(len(pcm), 12800)
        samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
        self.assertTrue(all(s == 1200 for s in samples))

    def test_stalled_zero_stream_never_degrades_and_fails_on_stall_timeout(self) -> None:
        # Writes one zero chunk then hangs >= 0.5s with no new bytes and no EOF -> must NOT degrade to ready!
        script = (
            "import os, time\n"
            "os.write(1, b'\\x00' * 320)\n"
            "time.sleep(5.0)\n"
        )
        rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
        try:
            with self.assertRaises(MicrophoneUnavailableError) as ctx:
                rec.start(
                    "avfoundation",
                    ":default",
                    verify_startup=True,
                    startup_timeout_sec=3.0,
                    startup_nonzero_timeout_sec=0.6,
                    stall_timeout_sec=0.8,
                    has_known_input=True,
                )
            self.assertEqual(ctx.exception.reason_code, "mic_unavailable")
            self.assertIn("stream_stalled", rec.last_stderr)
            self.assertFalse(rec.startup_stats()["nonzero_timeout"])
        finally:
            rec.stop(drain_sec=0.0)

    def test_waiting_phase_eof_raises_startup_error(self) -> None:
        script = (
            "import os, sys\n"
            "os.write(1, b'\\x00' * 640)\n"
            "sys.exit(0)\n"
        )
        rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
        try:
            with self.assertRaises(MicrophoneUnavailableError) as ctx:
                rec.start(
                    "avfoundation",
                    ":default",
                    verify_startup=True,
                    startup_timeout_sec=3.0,
                    startup_nonzero_timeout_sec=1.2,
                    has_known_input=True,
                )
            self.assertEqual(ctx.exception.reason_code, "mic_unavailable")
            self.assertEqual(rec.last_stderr, "startup_eof_rc0")
        finally:
            rec.stop(drain_sec=0.0)

    def test_waiting_phase_abort_wakes_immediately_and_cleans_up(self) -> None:
        script = (
            "import os, time\n"
            "os.write(1, b'\\x00' * 320)\n"
            "time.sleep(30.0)\n"
        )
        rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
        abort_stop = threading.Event()
        abort_ts: list[float] = []

        def _abort_in_phase2() -> None:
            dl = time.monotonic() + 5.0
            while not abort_stop.is_set() and time.monotonic() < dl:
                if rec.first_chunk_ts > 0.0:
                    abort_ts.append(time.monotonic())
                    rec.abort()
                    return
                time.sleep(0.005)

        abort_th = threading.Thread(target=_abort_in_phase2, daemon=True)
        abort_th.start()
        try:
            with self.assertRaises(MicrophoneUnavailableError):
                rec.start(
                    "avfoundation",
                    ":default",
                    verify_startup=True,
                    startup_timeout_sec=6.0,
                    startup_nonzero_timeout_sec=3.0,
                    has_known_input=True,
                )
            self.assertTrue(abort_ts, "abort thread did not observe Phase 2 nonzero wait")
            elapsed = time.monotonic() - abort_ts[0]
            self.assertLess(elapsed, 2.5)
            self.assertFalse(rec.is_running)
        finally:
            abort_stop.set()
            abort_th.join(timeout=3.0)
            rec.stop(drain_sec=0.0)

    def test_passive_mode_zero_wait_measures_deadzone_without_trimming(self) -> None:
        # Linux / WSL pulse mode: startup_nonzero_timeout_sec=0.0, trim_leading_zeros=False
        with tempfile.TemporaryDirectory() as td:
            go_gate = Path(td) / "go.gate"
            script = (
                "import os, pathlib, struct, time\n"
                f"gate = pathlib.Path({str(go_gate)!r})\n"
                "os.write(1, b'\\x00' * 6400)\n"  # 200ms leading zeros
                "dl = time.monotonic() + 5.0\n"
                "while not gate.exists() and time.monotonic() < dl:\n"
                "    time.sleep(0.01)\n"
                "os.write(1, struct.pack('<640h', *([800] * 640)))\n"  # 40ms nonzero
                "time.sleep(2.0)\n"
            )
            rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script])
            try:
                t0 = time.monotonic()
                rec.start(
                    "pulse",
                    "default",
                    verify_startup=True,
                    startup_timeout_sec=3.0,
                    startup_nonzero_timeout_sec=0.0,
                    trim_leading_zeros=False,
                )
                # Returns immediately on first 2 zero bytes before go_gate releases the nonzero chunk
                self.assertLess(time.monotonic() - t0, 1.5)
                self.assertIsNone(rec.startup_stats()["deadzone_ms"])
                go_gate.write_text("1", encoding="utf-8")
                # Wait for passive nonzero scan to catch the gated nonzero chunk
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and rec.startup_stats()["deadzone_ms"] is None:
                    time.sleep(0.01)
                stats = rec.startup_stats()
                self.assertEqual(stats["deadzone_ms"], 200)
                self.assertFalse(stats["nonzero_timeout"])
                wav = rec.stop(drain_sec=0.0)
            finally:
                rec.stop(drain_sec=0.0)
        # Passive mode must NOT trim the 200ms leading zeros
        pcm = _read_wav_pcm(wav)
        self.assertEqual(len(pcm), 6400 + 640 * 2)
        self.assertEqual(pcm[:6400], b"\x00" * 6400)


if __name__ == "__main__":
    unittest.main()
