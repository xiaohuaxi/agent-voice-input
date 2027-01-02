"""Unit tests for capture-startup diagnostic fields, diagnose.py allowlists, and daemon propagation."""
from __future__ import annotations

import json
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

from agent_voice_input.audio_proc import pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.config import AudioConfig, Config, RefinerConfig  # noqa: E402
from agent_voice_input.control_ipc import DIAG_FILENAME  # noqa: E402
from agent_voice_input.daemon import VoiceInputDaemon  # noqa: E402
from agent_voice_input.daemon_pipeline import PipelineResult, build_pipeline_summary  # noqa: E402
from agent_voice_input.diagnose import (  # noqa: E402
    _DIAG_BOOL_FIELDS,
    _DIAG_NUMERIC_FIELDS,
    _sanitize_diag_record,
)
from agent_voice_input.ffmpeg_recorder import FfmpegWavRecorder  # noqa: E402
from agent_voice_input.linux_env import LinuxSession  # noqa: E402
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome  # noqa: E402
from agent_voice_input.platform_linux import LinuxPlatform  # noqa: E402
from agent_voice_input.platform_macos import MACOS_STARTUP_HUD_DELAY_SEC, MacOSPlatform  # noqa: E402
from agent_voice_input.refiner import create_refiner  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402


def _voiced_wav(duration_ms: int = 500, sample_val: int = 4000) -> bytes:
    n = int(round(16000 * duration_ms / 1000.0))
    return pack_pcm16_mono_wav(struct.pack(f"<{n}h", *([sample_val] * n)))


class _StubAsr:
    provider_name = "dashscope"

    def __init__(self, text: str = "hello world") -> None:
        self._text = text

    def transcribe(self, wav_bytes: bytes, *, language: str = "", prompt: str = "", cancel_token=None) -> str:
        del wav_bytes, language, prompt, cancel_token
        return self._text


class _FakeStartupPlatform:
    def __init__(
        self,
        *,
        wav_bytes: bytes,
        live_stats: dict[str, object],
        post_stop_stats: dict[str, object] | None = None,
        startup_hud_delay_sec: float | None = None,
    ) -> None:
        self._wav_bytes = wav_bytes
        self._live_stats = dict(live_stats)
        self._post_stop_stats = dict(post_stop_stats) if post_stop_stats is not None else None
        self._stopped = False
        self.last_audio_error = ""
        self._last_stop_recorder_lost = False
        self._lost_cb = None
        self.hud_calls: list[tuple[str, dict[str, object]]] = []
        if startup_hud_delay_sec is not None:
            self.startup_hud_delay_sec = startup_hud_delay_sec

    def set_recorder_lost_callback(self, cb) -> None:
        self._lost_cb = cb

    def startup_stats(self) -> dict[str, object]:
        if self._stopped and self._post_stop_stats is not None:
            return dict(self._post_stop_stats)
        return dict(self._live_stats)

    def get_foreground_window(self) -> ForegroundWindow:
        return ForegroundWindow(hwnd=1, process="Ghostty", title="term")

    def resolve_foreground_window(self, win: ForegroundWindow | None = None) -> ForegroundWindow:
        return win if win is not None else self.get_foreground_window()

    def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
        del window
        return True

    def start_recording(
        self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token=None
    ) -> None:
        del runtime_dir, loopback, seq_id, cancel_token
        self._stopped = False

    def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
        del drain
        self._stopped = True
        return self._wav_bytes, "avfoundation"

    def cancel_recording(self) -> None:
        self._stopped = True

    def hud(self, state: str, **kwargs: object) -> None:
        self.hud_calls.append((state, dict(kwargs)))

    def beep(self, kind: str) -> None:
        del kind

    def deliver_text(self, text: str, seq_id: int, target_hwnd: int = 0, **kwargs: object) -> PasteOutcome:
        del text, seq_id, target_hwnd, kwargs
        return PasteOutcome(pasted=True, clipboard=False, reason="ok", fg_process="Ghostty")

    def close(self, *, deadline: float | None = None) -> None:
        del deadline


class TestDiagnoseStartupFields(unittest.TestCase):
    def test_diagnose_allowlist_and_sanitize_startup_metrics(self) -> None:
        for k in ("rec_start_ms", "startup_first_byte_ms", "startup_deadzone_ms", "startup_reopen_count"):
            self.assertIn(k, _DIAG_NUMERIC_FIELDS)
        self.assertIn("startup_nonzero_timeout", _DIAG_BOOL_FIELDS)

        raw = {
            "seq_id": 5,
            "ok": True,
            "rec_start_ms": 612,
            "startup_first_byte_ms": 180,
            "startup_deadzone_ms": 420,
            "startup_reopen_count": 1,
            "startup_nonzero_timeout": True,
            "unknown_secret_field": "must_be_dropped",
        }
        clean = _sanitize_diag_record(raw, lambda s: s)
        self.assertEqual(clean["rec_start_ms"], 612)
        self.assertEqual(clean["startup_first_byte_ms"], 180)
        self.assertEqual(clean["startup_deadzone_ms"], 420)
        self.assertEqual(clean["startup_reopen_count"], 1)
        self.assertIs(clean["startup_nonzero_timeout"], True)
        self.assertNotIn("unknown_secret_field", clean)

        # Reject invalid types (bool for numeric, non-bool for bool)
        bad = {
            "rec_start_ms": True,
            "startup_first_byte_ms": "180",
            "startup_deadzone_ms": False,
            "startup_reopen_count": True,
            "startup_nonzero_timeout": 1,
        }
        clean_bad = _sanitize_diag_record(bad, lambda s: s)
        self.assertNotIn("rec_start_ms", clean_bad)
        self.assertNotIn("startup_first_byte_ms", clean_bad)
        self.assertNotIn("startup_deadzone_ms", clean_bad)
        self.assertNotIn("startup_reopen_count", clean_bad)
        self.assertNotIn("startup_nonzero_timeout", clean_bad)

        # startup_reopen_count strictly enforces positive non-bool integers (sparse contract)
        for bad_reopen in (None, False, True, 0, -1, 1.0, 1.5, "1"):
            cleaned = _sanitize_diag_record({"startup_reopen_count": bad_reopen}, lambda s: s)
            self.assertNotIn("startup_reopen_count", cleaned, msg=f"bad_reopen={bad_reopen!r}")
        self.assertEqual(
            _sanitize_diag_record({"startup_reopen_count": 2}, lambda s: s).get("startup_reopen_count"),
            2,
        )

    def test_build_pipeline_summary_sparse_startup_fields(self) -> None:
        res = PipelineResult(seq_id=1, ok=True, audio_source="avfoundation", final_text="hi")
        s_normal = build_pipeline_summary(
            1,
            res,
            rec_start_ms=480,
            startup_first_byte_ms=120,
            startup_deadzone_ms=0,
            startup_nonzero_timeout=False,
            startup_reopen_count=0,
        )
        self.assertEqual(s_normal["rec_start_ms"], 480)
        self.assertEqual(s_normal["startup_first_byte_ms"], 120)
        self.assertEqual(s_normal["startup_deadzone_ms"], 0)
        self.assertNotIn("startup_nonzero_timeout", s_normal)
        self.assertNotIn("startup_reopen_count", s_normal)

        s_timeout = build_pipeline_summary(
            2,
            res,
            rec_start_ms=1350,
            startup_first_byte_ms=140,
            startup_deadzone_ms=None,
            startup_nonzero_timeout=True,
            startup_reopen_count=1,
        )
        self.assertEqual(s_timeout["rec_start_ms"], 1350)
        self.assertEqual(s_timeout["startup_first_byte_ms"], 140)
        self.assertNotIn("startup_deadzone_ms", s_timeout)
        self.assertIs(s_timeout["startup_nonzero_timeout"], True)
        self.assertEqual(s_timeout["startup_reopen_count"], 1)

    def test_daemon_normal_stop_and_recorder_lost_write_startup_metrics_to_diag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            cfg = Config(audio=AudioConfig(tail_drain_sec=0.0), refiner=RefinerConfig(provider="off"))
            plat = _FakeStartupPlatform(
                wav_bytes=_voiced_wav(500),
                live_stats={"first_byte_ms": 155, "deadzone_ms": 340, "nonzero_timeout": False},
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_StubAsr("hello"),
                refiner=create_refiner(cfg),
                tracker=SessionTracker(home_dir=Path(td), env={"HOME": td}, runtime_dir=rt, proc_root=Path(td) / "np"),
            )
            try:
                # 1) Normal stop path
                r_start = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertTrue(r_start["ok"])
                daemon._last_trigger_ts = -1e9
                r_stop = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertTrue(r_stop["ok"])
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and daemon.state != "idle":
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")

                # 2) recorder_lost path (timeout degradation then recovery -> deadzone_ms backfilled, startup_nonzero_timeout=True)
                plat._live_stats = {"first_byte_ms": 190, "deadzone_ms": None, "nonzero_timeout": True}
                plat._post_stop_stats = {"first_byte_ms": 190, "deadzone_ms": 1800, "nonzero_timeout": True}
                daemon._last_trigger_ts = -1e9
                r_start2 = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertTrue(r_start2["ok"])
                seq2 = int(r_start2["seq_id"])
                daemon._on_recorder_lost(seq_id=seq2)
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and (
                    daemon.state != "idle" or daemon.last_result.get("seq_id") != seq2
                ):
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")

                # 3) recorder_lost early gate-failed path (mic_disconnected)
                plat._wav_bytes = b""
                plat._live_stats = {"first_byte_ms": 110, "deadzone_ms": 260, "nonzero_timeout": False}
                plat._post_stop_stats = None
                daemon._last_trigger_ts = -1e9
                daemon._recorder_lost_ts = -1e9
                r_start3 = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertEqual(r_start3.get("state"), "recording")
                seq3 = int(r_start3["seq_id"])
                daemon._on_recorder_lost(seq_id=seq3)
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and (
                    daemon.state != "idle" or daemon.last_result.get("seq_id") != seq3
                ):
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")
            finally:
                daemon.close()

            lines = [
                json.loads(ln)
                for ln in (rt / DIAG_FILENAME).read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(lines), 3)
            # Record 1: normal stop
            self.assertIn("rec_start_ms", lines[0])
            self.assertEqual(lines[0]["startup_first_byte_ms"], 155)
            self.assertEqual(lines[0]["startup_deadzone_ms"], 340)
            self.assertNotIn("startup_nonzero_timeout", lines[0])
            # Record 2: recorder_lost + timeout degradation then recovery -> deadzone_ms backfilled + startup_nonzero_timeout kept
            self.assertIn("rec_start_ms", lines[1])
            self.assertEqual(lines[1]["startup_first_byte_ms"], 190)
            self.assertEqual(lines[1]["startup_deadzone_ms"], 1800)
            self.assertIs(lines[1]["startup_nonzero_timeout"], True)
            self.assertIs(lines[1]["capture_interrupted"], True)
            # Record 3: recorder_lost early mic_disconnected
            self.assertIn("rec_start_ms", lines[2])
            self.assertEqual(lines[2]["startup_first_byte_ms"], 110)
            self.assertEqual(lines[2]["startup_deadzone_ms"], 260)
            self.assertEqual(lines[2]["skipped_reason"], "mic_disconnected")

            # Verify every record passes _sanitize_diag_record preserving startup metrics
            for rec in lines:
                san = _sanitize_diag_record(rec, lambda s: s)
                self.assertEqual(san.get("rec_start_ms"), rec.get("rec_start_ms"))
                self.assertEqual(san.get("startup_first_byte_ms"), rec.get("startup_first_byte_ms"))
                self.assertEqual(san.get("startup_deadzone_ms"), rec.get("startup_deadzone_ms"))
                self.assertEqual(san.get("startup_nonzero_timeout"), rec.get("startup_nonzero_timeout"))

    def test_timeout_degradation_backfills_deadzone_when_recovered_and_omits_when_all_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            cfg = Config(audio=AudioConfig(tail_drain_sec=0.0), refiner=RefinerConfig(provider="off"))
            plat = _FakeStartupPlatform(
                wav_bytes=_voiced_wav(500),
                live_stats={"first_byte_ms": 140, "deadzone_ms": None, "nonzero_timeout": True},
                post_stop_stats={"first_byte_ms": 140, "deadzone_ms": 1400, "nonzero_timeout": True},
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_StubAsr("recovered"),
                refiner=create_refiner(cfg),
                tracker=SessionTracker(home_dir=Path(td), env={"HOME": td}, runtime_dir=rt, proc_root=Path(td) / "np"),
            )
            try:
                # 1) Normal stop: 1400ms all-zero timeout degradation then speech recovery
                r_start = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertTrue(r_start["ok"])
                daemon._last_trigger_ts = -1e9
                r_stop = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertTrue(r_stop["ok"])
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and daemon.state != "idle":
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")

                # 2) Normal stop: entire stream stays all-zero -> startup_deadzone_ms stays omitted
                plat._wav_bytes = pack_pcm16_mono_wav(b"\x00" * 32000)
                plat._live_stats = {"first_byte_ms": 140, "deadzone_ms": None, "nonzero_timeout": True}
                plat._post_stop_stats = {"first_byte_ms": 140, "deadzone_ms": None, "nonzero_timeout": True}
                daemon._last_trigger_ts = -1e9
                r_start2 = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertTrue(r_start2["ok"])
                seq2 = int(r_start2["seq_id"])
                daemon._last_trigger_ts = -1e9
                r_stop2 = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertTrue(r_stop2["ok"])
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and (
                    daemon.state != "idle" or daemon.last_result.get("seq_id") != seq2
                ):
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")

                # 3) recorder_lost: entire stream stays all-zero -> startup_deadzone_ms stays omitted
                plat._wav_bytes = b""
                daemon._last_trigger_ts = -1e9
                daemon._recorder_lost_ts = -1e9
                r_start3 = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertTrue(r_start3["ok"])
                seq3 = int(r_start3["seq_id"])
                daemon._on_recorder_lost(seq_id=seq3)
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and (
                    daemon.state != "idle" or daemon.last_result.get("seq_id") != seq3
                ):
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")
            finally:
                daemon.close()

            lines = [
                json.loads(ln)
                for ln in (rt / DIAG_FILENAME).read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(lines), 3)
            self.assertEqual(lines[0]["startup_first_byte_ms"], 140)
            self.assertEqual(lines[0]["startup_deadzone_ms"], 1400)
            self.assertIs(lines[0]["startup_nonzero_timeout"], True)

            self.assertEqual(lines[1]["startup_first_byte_ms"], 140)
            self.assertNotIn("startup_deadzone_ms", lines[1])
            self.assertIs(lines[1]["startup_nonzero_timeout"], True)

            self.assertEqual(lines[2]["startup_first_byte_ms"], 140)
            self.assertNotIn("startup_deadzone_ms", lines[2])
            self.assertIs(lines[2]["startup_nonzero_timeout"], True)

    @unittest.skipIf(os.name == "nt", "POSIX-only: LinuxPlatform and FfmpegWavRecorder PulseAudio path")
    def test_linux_pulse_passive_deadzone_propagates_to_diag_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            cfg = Config(audio=AudioConfig(tail_drain_sec=0.0), refiner=RefinerConfig(provider="off"))
            plat = LinuxPlatform(
                cfg,
                env={"HOME": td, "XDG_SESSION_TYPE": "x11"},
                session=LinuxSession(kind="x11", desktop="gnome", reason="test"),
            )
            script = (
                "import os, struct, time\n"
                "os.write(1, b'\\x00' * 9600)\n"  # 300ms leading zeros
                "time.sleep(0.06)\n"
                "os.write(1, struct.pack('<8000h', *([3500] * 8000)))\n"  # 500ms voiced
                "time.sleep(2.0)\n"
            )
            plat._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: [sys.executable, "-u", "-c", script]
            )
            plat.hud = lambda *_a, **_kw: None  # type: ignore[method-assign]
            plat.beep = lambda *_a, **_kw: None  # type: ignore[method-assign]
            plat.deliver_text = lambda *_a, **_kw: PasteOutcome(True, False, "ok", "term")  # type: ignore[method-assign]
            plat.resolve_foreground_window = lambda win=None: ForegroundWindow(1, "kitty", "term")  # type: ignore[method-assign]
            plat.is_allowed_terminal = lambda _w: True  # type: ignore[method-assign]
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_StubAsr("linux passive"),
                refiner=create_refiner(cfg),
                tracker=SessionTracker(home_dir=Path(td), env={"HOME": td}, runtime_dir=rt, proc_root=Path(td) / "np"),
            )
            try:
                with mock.patch.object(
                    plat, "_resolve_effective_audio_source", return_value=("default", False, True)
                ):
                    r_start = daemon.handle_trigger("toggle", ForegroundWindow(1, "kitty", "term"))
                    self.assertTrue(r_start["ok"])
                    # Wait for the delayed nonzero audio to arrive while recording
                    dl = time.monotonic() + 2.0
                    while time.monotonic() < dl and plat.startup_stats().get("deadzone_ms") is None:
                        time.sleep(0.01)
                    daemon._last_trigger_ts = -1e9
                    r_stop = daemon.handle_trigger("toggle", ForegroundWindow(1, "kitty", "term"))
                    self.assertTrue(r_stop["ok"])
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and daemon.state != "idle":
                        time.sleep(0.01)
                    self.assertEqual(daemon.state, "idle")
            finally:
                daemon.close()

            lines = [
                json.loads(ln)
                for ln in (rt / DIAG_FILENAME).read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0]["startup_deadzone_ms"], 300)
            self.assertNotIn("startup_nonzero_timeout", lines[0])
            self.assertIn("rec_start_ms", lines[0])
            self.assertIn("startup_first_byte_ms", lines[0])

    def test_startup_hud_delay_macos_vs_other_platforms_and_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            self.assertEqual(VoiceInputDaemon._STARTUP_HUD_DELAY_SEC, 1.2)
            self.assertEqual(MACOS_STARTUP_HUD_DELAY_SEC, 1.0)
            self.assertEqual(MacOSPlatform.startup_hud_delay_sec, 1.0)

            mac_plat = _FakeStartupPlatform(
                wav_bytes=_voiced_wav(400),
                live_stats={},
                startup_hud_delay_sec=MACOS_STARTUP_HUD_DELAY_SEC,
            )
            linux_plat = _FakeStartupPlatform(wav_bytes=_voiced_wav(400), live_stats={})
            d_mac = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=mac_plat,
                asr_provider=_StubAsr("ok"),
                refiner=create_refiner(cfg),
                tracker=SessionTracker(home_dir=Path(td), env={"HOME": td}, runtime_dir=rt, proc_root=Path(td) / "np"),
            )
            d_lin = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=linux_plat,
                asr_provider=_StubAsr("ok"),
                refiner=create_refiner(cfg),
                tracker=SessionTracker(home_dir=Path(td), env={"HOME": td}, runtime_dir=rt, proc_root=Path(td) / "np"),
            )
            try:
                self.assertAlmostEqual(d_mac._effective_startup_hud_delay_sec(loopback=False), 1.0)
                self.assertAlmostEqual(d_mac._effective_startup_hud_delay_sec(loopback=True), 1.2)
                self.assertAlmostEqual(d_lin._effective_startup_hud_delay_sec(loopback=False), 1.2)
                self.assertAlmostEqual(d_lin._effective_startup_hud_delay_sec(loopback=True), 1.2)
            finally:
                d_mac.close()
                d_lin.close()

    def test_startup_reopen_count_success_failure_lost_and_no_cross_gen_leak(self) -> None:
        from agent_voice_input.llm_common import AsrResult
        from agent_voice_input.platform_common import MicrophoneUnavailableError

        class _OkAsr:
            provider_name = "stub"

            def __init__(self, text: str) -> None:
                self._text = text

            def transcribe(self, wav_bytes: bytes, context: Any = None, **kw: Any) -> AsrResult:
                del wav_bytes, context, kw
                return AsrResult(text=self._text, provider="stub", model="stub-1", latency_ms=10)

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            cfg = Config(audio=AudioConfig(tail_drain_sec=0.0), refiner=RefinerConfig(provider="off"))
            plat = _FakeStartupPlatform(
                wav_bytes=_voiced_wav(500),
                live_stats={"first_byte_ms": 210, "deadzone_ms": 180, "nonzero_timeout": False, "reopen_count": 1},
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_OkAsr("healed"),
                refiner=create_refiner(cfg),
                tracker=SessionTracker(home_dir=Path(td), env={"HOME": td}, runtime_dir=rt, proc_root=Path(td) / "np"),
            )
            try:
                # 1) Normal stop with startup_reopen_count=1
                self.assertTrue(daemon.handle_trigger("toggle", plat.get_foreground_window())["ok"])
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", plat.get_foreground_window())["ok"])
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and daemon.state != "idle":
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")

                # 2) Startup failure carrying exception attribute startup_reopen_count=1
                orig_start = plat.start_recording

                def _fail_after_reopen(*_a: Any, **_k: Any) -> None:
                    exc = MicrophoneUnavailableError(
                        "microphone produced no audio frames (mic_busy:wasapi_startup_no_frames)",
                        reason_code="mic_no_stream",
                        hud_state="mic_no_stream",
                    )
                    setattr(exc, "startup_reopen_count", 1)
                    raise exc

                plat.start_recording = _fail_after_reopen  # type: ignore[method-assign]
                daemon._last_trigger_ts = -1e9
                r_fail = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertFalse(r_fail["ok"])
                self.assertEqual(r_fail.get("skipped_reason"), "mic_no_stream")
                plat.start_recording = orig_start  # type: ignore[method-assign]

                # 3) Next normal recording without reopen must NOT leak startup_reopen_count across generations
                plat._live_stats = {"first_byte_ms": 130, "deadzone_ms": 140, "nonzero_timeout": False}
                plat._post_stop_stats = None
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", plat.get_foreground_window())["ok"])
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", plat.get_foreground_window())["ok"])
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and daemon.state != "idle":
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")

                # 4) recorder_lost early gate-failed path with startup_reopen_count=1
                plat._wav_bytes = b""
                plat._live_stats = {"first_byte_ms": 150, "deadzone_ms": 90, "nonzero_timeout": False, "reopen_count": 1}
                daemon._last_trigger_ts = -1e9
                r_s4 = daemon.handle_trigger("toggle", plat.get_foreground_window())
                self.assertEqual(r_s4.get("state"), "recording")
                seq4 = int(r_s4["seq_id"])
                daemon._on_recorder_lost(seq_id=seq4)
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and (
                    daemon.state != "idle" or daemon.last_result.get("seq_id") != seq4
                ):
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")
            finally:
                daemon.close()

            lines = [
                json.loads(ln)
                for ln in (rt / DIAG_FILENAME).read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(lines), 4)
            self.assertEqual(lines[0]["startup_reopen_count"], 1)
            self.assertNotIn("startup_nonzero_timeout", lines[0])
            self.assertFalse(lines[1]["ok"])
            self.assertEqual(lines[1]["skipped_reason"], "mic_no_stream")
            self.assertEqual(lines[1]["startup_reopen_count"], 1)
            self.assertTrue(lines[2]["ok"])
            self.assertNotIn("startup_reopen_count", lines[2])
            self.assertEqual(lines[3]["skipped_reason"], "mic_disconnected")
            self.assertEqual(lines[3]["startup_reopen_count"], 1)

    def test_inline_command_delivery_ok_flags_and_diag_allowlist(self) -> None:
        from agent_voice_input.diagnose import (
            _is_record_delivered_ok,
            diagnose_record_flags,
            summarize_diag_records,
        )

        rec_pure = {
            "seq_id": 1,
            "ok": True,
            "mode": "general",
            "pasted": False,
            "clipboard": False,
            "dry_run": False,
            "paste_reason": "inline_command",
            "delivery_status": "inline_command",
            "asr_ms": 300,
            "refine_ms": 400,
            "total_ms": 750,
            "inline_hotwords_kind": "pure_command",
            "inline_hotwords_ops": 1,
            "inline_hotwords_changed": True,
            "inline_hotwords_error": False,
        }
        san = _sanitize_diag_record(rec_pure, lambda s: s)
        self.assertEqual(san["delivery_status"], "inline_command")
        self.assertEqual(san["inline_hotwords_kind"], "pure_command")
        self.assertEqual(san["inline_hotwords_ops"], 1)
        self.assertIs(san["inline_hotwords_changed"], True)
        self.assertIs(san["inline_hotwords_error"], False)

        # Delivered OK, zero SKIP flags, counted as ok_count in summary
        self.assertTrue(_is_record_delivered_ok(san))
        self.assertEqual(diagnose_record_flags(san, is_first_for_session=True), [])
        summary = summarize_diag_records([{**san, "diag_flags": []}])
        self.assertEqual(summary["ok_count"], 1)
        self.assertEqual(summary["failed_or_skipped"], 0)

        # Legacy record with empty delivery_status + paste_reason="inline_command" is also delivered OK
        rec_legacy = {**rec_pure, "delivery_status": ""}
        self.assertTrue(_is_record_delivered_ok(rec_legacy))
        self.assertFalse(_is_record_delivered_ok({**rec_pure, "ok": False}))

        # Invalid enum value for inline_hotwords_kind is blanked; wrong types are dropped
        san_bad = _sanitize_diag_record(
            {
                "delivery_status": "inline_command",
                "inline_hotwords_kind": "bogus_kind",
                "inline_hotwords_ops": "not-an-int",
                "inline_hotwords_changed": "yes",
                "inline_hotwords_error": 1,
                "inline_hotword_reasons": [
                    "ungrounded",
                    "short_ascii_alias",
                    "ungrounded",
                    "SecretTerm",
                    "qdrant",
                    "bad reason!",
                    123,
                    "protected",
                    "suppressed",
                    "duplicate",
                    "conflict",
                    "max_aliases",
                    "secret_blocked",
                    "invalid_op",
                    "write_error",
                ],
            },
            lambda s: s,
        )
        self.assertEqual(san_bad["inline_hotwords_kind"], "")
        self.assertNotIn("inline_hotwords_ops", san_bad)
        self.assertNotIn("inline_hotwords_changed", san_bad)
        self.assertNotIn("inline_hotwords_error", san_bad)
        # Strict allowlist: deduped, capped at 8, drops non-whitelisted / term text / non-strings
        self.assertEqual(
            san_bad["inline_hotword_reasons"],
            [
                "ungrounded",
                "short_ascii_alias",
                "protected",
                "suppressed",
                "duplicate",
                "conflict",
                "max_aliases",
                "secret_blocked",
            ],
        )
        # Empty/all-invalid inline_hotword_reasons is omitted sparsely
        san_empty = _sanitize_diag_record(
            {
                "delivery_status": "inline_command",
                "inline_hotword_reasons": ["SecretTerm", "not_a_valid_code"],
            },
            lambda s: s,
        )
        self.assertNotIn("inline_hotword_reasons", san_empty)
        # Additional redact_fn guard runs BEFORE truncation to 8 items (9 valid codes with #1 redacted -> 8 remain)
        san_redacted_hw = _sanitize_diag_record(
            {
                "delivery_status": "inline_command",
                "inline_hotword_reasons": ["secret_blocked", "ungrounded", "secret_blocked"],
            },
            lambda s: "[REDACTED]" if s == "secret_blocked" else s,
        )
        self.assertEqual(san_redacted_hw["inline_hotword_reasons"], ["ungrounded"])

        nine_valid = [
            "secret_blocked",
            "ungrounded",
            "short_ascii_alias",
            "protected",
            "suppressed",
            "duplicate",
            "conflict",
            "max_aliases",
            "invalid_op",
        ]
        san_nine_redacted = _sanitize_diag_record(
            {
                "delivery_status": "inline_command",
                "inline_hotword_reasons": nine_valid,
            },
            lambda s: "[REDACTED]" if s == "secret_blocked" else s,
        )
        self.assertEqual(san_nine_redacted["inline_hotword_reasons"], nine_valid[1:])

    def test_diag_and_transcripts_producer_consumer_roundtrip(self) -> None:
        from agent_voice_input.audio_proc import AudioGateResult, append_transcript_record
        from agent_voice_input.control_ipc import append_diag_record
        from agent_voice_input.daemon_pipeline import _build_transcript_archive_record
        from agent_voice_input.diagnose import collect_live_diagnostics
        from agent_voice_input.llm_common import AsrResult
        from agent_voice_input.refiner_core import RefinerResult

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            tr_dir = root / "avi" / "transcripts"
            env = {
                "HOME": str(root),
                "AGENT_VOICE_INPUT_HOME": str(root / "avi"),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
            }
            res = PipelineResult(
                ok=True,
                seq_id=7,
                mode="agent",
                gate=AudioGateResult(
                    passed=True,
                    reason="ok",
                    wav_bytes=b"",
                    duration_sec=1.2,
                    voiced_sec=1.0,
                    rms_dbfs=-20.0,
                    gain_db=0.0,
                ),
                asr=AsrResult(text="raw draft text", provider="openai", model="gpt-transcribe", latency_ms=120),
                refined=RefinerResult(
                    text="Refined output text.",
                    provider="openai",
                    model="gpt-4o-mini",
                    latency_ms=80,
                    input_tokens=100,
                    cached_input_tokens=80,
                ),
                final_text="Refined output text.",
                paste=PasteOutcome(pasted=True, clipboard=True, reason="ok", fg_process="Ghostty"),
                total_ms=210,
                utterance_id="20261220_080000_000_abcd",
                record_ts_iso="2026-12-20T08:00:00+00:00",
            )
            summary = build_pipeline_summary(7, res, dry_run=False)
            append_diag_record(rt, summary)
            diag = collect_live_diagnostics(Config(), env=env, runtime_dir=rt, last=5)
            recent = diag["recent_results"]
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0]["seq_id"], 7)
            self.assertEqual(recent[0]["refiner_provider"], "openai")
            self.assertEqual(recent[0]["cache_hit_pct"], 80.0)
            self.assertNotIn("raw draft text", json.dumps(diag))
            self.assertNotIn("Refined output text.", json.dumps(diag))

            rec = _build_transcript_archive_record(
                res,
                utterance_id="20261220_080000_000_abcd",
                ts_iso="2026-12-20T08:00:00+00:00",
                env=env,
                cfg=Config(),
                version="0.36.4",
                build_id="deadbeef",
            )
            tr_path = append_transcript_record(tr_dir, rec, now_ts=1797753600.0)
            self.assertIsNotNone(tr_path)
            assert tr_path is not None
            rows = [json.loads(ln) for ln in tr_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(rows[0]), 16)
            self.assertEqual(rows[0]["final"], "Refined output text.")
            self.assertEqual(rows[0]["refiner_provider"], "openai")


class TestDiagnoseAndStatusHumanPresentation(unittest.TestCase):
    def test_diagnose_record_flags_surface_retries_wait_and_inline_reasons_for_ok_failed_and_cancelled(
        self,
    ) -> None:
        from agent_voice_input.diagnose import diagnose_record_flags

        # 1. Delivered-ok utterance with retries (> len(reasons)), lock wait, queue wait, and secret_blocked
        eight_reasons = [
            "http_502",
            "http_502",
            "http_503",
            "http_503",
            "http_504",
            "transport_eof",
            "transport_reset",
            "http_429",
        ]
        flags_ok = diagnose_record_flags(
            {
                "ok": True,
                "mode": "general",
                "asr_ms": 500,
                "refine_ms": 1800,
                "asr_retries": 10,
                "asr_retry_reasons": eight_reasons,
                "refiner_lock_wait_ms": 1420,
                "queue_wait_ms": 800,
                "inline_hotwords_kind": "mixed",
                "inline_hotwords_ops": 0,
                "inline_hotwords_changed": False,
                "inline_hotword_reasons": ["secret_blocked"],
            },
            is_first_for_session=True,
        )
        self.assertIn(
            "ASR_RETRY(10:http_502,http_502,http_503,http_503,http_504,transport_eof,transport_reset,http_429,+2)",
            flags_ok,
        )
        self.assertIn("LOCK_WAIT(1420ms)", flags_ok)
        self.assertIn("QUEUE_WAIT(800ms)", flags_ok)
        self.assertIn("INLINE_HW_REJECT(secret_blocked)", flags_ok)

        # 2. Failed utterance preserves ASR retry reasons and significant queue wait (early return must not swallow clues)
        flags_fail = diagnose_record_flags(
            {
                "ok": False,
                "skipped_reason": "asr_error",
                "asr_retries": 2,
                "asr_retry_reasons": ["http_502", "transport_eof"],
                "queue_wait_ms": 650,
            },
            is_first_for_session=True,
        )
        self.assertEqual(
            flags_fail,
            ["SKIP(asr_error)", "ASR_RETRY(2:http_502,transport_eof)", "QUEUE_WAIT(650ms)"],
        )

        # 3. Cancelled utterance during significant refiner lock/queue wait preserves clues
        flags_cancel = diagnose_record_flags(
            {
                "ok": False,
                "skipped_reason": "cancelled",
                "asr_retries": 1,
                "asr_retry_reasons": ["http_503"],
                "refiner_lock_wait_ms": 620,
                "queue_wait_ms": 520,
            },
            is_first_for_session=True,
        )
        self.assertEqual(
            flags_cancel,
            ["SKIP(cancelled)", "ASR_RETRY(1:http_503)", "LOCK_WAIT(620ms)", "QUEUE_WAIT(520ms)"],
        )

        # 4. Legacy asr_retries without reasons & synthetic reasons without asr_retries
        self.assertEqual(
            diagnose_record_flags({"ok": True, "mode": "general", "asr_retries": 3}, is_first_for_session=True),
            ["ASR_RETRY(3)"],
        )
        self.assertEqual(
            diagnose_record_flags(
                {"ok": True, "mode": "general", "asr_retry_reasons": ["http_502"]},
                is_first_for_session=True,
            ),
            ["ASR_RETRY(1:http_502)"],
        )

        # 5. Inline hotwords write_error deduplication vs mixed rejection + write_error
        self.assertEqual(
            diagnose_record_flags(
                {
                    "ok": True,
                    "mode": "general",
                    "delivery_status": "inline_command",
                    "inline_hotwords_kind": "pure_command",
                    "inline_hotwords_ops": 1,
                    "inline_hotwords_changed": False,
                    "inline_hotwords_error": True,
                    "inline_hotword_reasons": ["write_error"],
                },
                is_first_for_session=True,
            ),
            ["INLINE_HW_ERROR"],
        )
        self.assertEqual(
            diagnose_record_flags(
                {
                    "ok": True,
                    "mode": "general",
                    "inline_hotwords_kind": "mixed",
                    "inline_hotwords_ops": 1,
                    "inline_hotwords_changed": False,
                    "inline_hotwords_error": True,
                    "inline_hotword_reasons": ["ungrounded", "write_error"],
                },
                is_first_for_session=True,
            ),
            ["INLINE_HW_ERROR", "INLINE_HW_REJECT(ungrounded)"],
        )

        # 5b. Informational folded_remove_add is NEVER flagged as INLINE_HW_REJECT,
        #     while co-occurring real rejections or write_error still surface properly.
        folded_rec = {
            "ok": True,
            "mode": "general",
            "delivery_status": "inline_command",
            "inline_hotwords_kind": "pure_command",
            "inline_hotwords_ops": 1,
            "inline_hotwords_changed": True,
            "inline_hotwords_error": False,
            "inline_hotword_reasons": ["folded_remove_add"],
        }
        self.assertEqual(diagnose_record_flags(folded_rec, is_first_for_session=True), [])
        self.assertEqual(
            diagnose_record_flags(
                {
                    **folded_rec,
                    "inline_hotword_reasons": ["folded_remove_add", "conflict"],
                },
                is_first_for_session=True,
            ),
            ["INLINE_HW_REJECT(conflict)"],
        )
        self.assertEqual(
            diagnose_record_flags(
                {
                    **folded_rec,
                    "inline_hotwords_changed": False,
                    "inline_hotwords_error": True,
                    "inline_hotword_reasons": ["folded_remove_add", "write_error"],
                },
                is_first_for_session=True,
            ),
            ["INLINE_HW_ERROR"],
        )
        from agent_voice_input.diagnose import summarize_diag_records

        folded_annotated = {
            **folded_rec,
            "diag_flags": diagnose_record_flags(folded_rec, is_first_for_session=True),
        }
        folded_summary = summarize_diag_records([folded_annotated])
        self.assertEqual(folded_summary["inline_hotword_reason_counts"], {"folded_remove_add": 1})
        self.assertEqual(folded_summary["flag_counts"], {})

        # 6. Normal pure_command / mixed with no rejections or write errors keeps ZERO anomaly flags,
        #    even with ordinary thread-scheduling queue_wait_ms / refiner_lock_wait_ms (< 500ms).
        from agent_voice_input.diagnose import _SLOW_LOCK_WAIT_MS, _SLOW_QUEUE_WAIT_MS

        self.assertEqual(_SLOW_LOCK_WAIT_MS, 500)
        self.assertEqual(_SLOW_QUEUE_WAIT_MS, 500)
        for kind in ("pure_command", "mixed"):
            for q_ms, l_ms in ((0, 0), (1, 0), (55, 20), (499, 499)):
                self.assertEqual(
                    diagnose_record_flags(
                        {
                            "ok": True,
                            "mode": "general",
                            "delivery_status": "inline_command" if kind == "pure_command" else "pasted",
                            "inline_hotwords_kind": kind,
                            "inline_hotwords_ops": 1,
                            "inline_hotwords_changed": True,
                            "inline_hotwords_error": False,
                            "queue_wait_ms": q_ms,
                            "refiner_lock_wait_ms": l_ms,
                        },
                        is_first_for_session=True,
                    ),
                    [],
                )
        # Significant wait (>= 500ms) reliably triggers LOCK_WAIT / QUEUE_WAIT flags
        self.assertEqual(
            diagnose_record_flags(
                {
                    "ok": True,
                    "mode": "general",
                    "delivery_status": "inline_command",
                    "inline_hotwords_kind": "pure_command",
                    "inline_hotwords_ops": 1,
                    "inline_hotwords_changed": True,
                    "inline_hotwords_error": False,
                    "queue_wait_ms": 500,
                    "refiner_lock_wait_ms": 500,
                },
                is_first_for_session=True,
            ),
            ["LOCK_WAIT(500ms)", "QUEUE_WAIT(500ms)"],
        )

        # 7. Forged / non-allowlisted strings, non-list scalars, booleans, and NaN/Inf are filtered safely
        flags_untrusted = diagnose_record_flags(
            {
                "ok": True,
                "mode": "general",
                "asr_retries": True,
                "asr_retry_reasons": ["SecretTerm", "https://evil.example/x", "json_error_free_text", "http_502", 123],
                "refiner_lock_wait_ms": float("nan"),
                "queue_wait_ms": "999",
                "inline_hotword_reasons": ["PrivateAlias", "bad reason!", "secret_blocked"],
            },
            is_first_for_session=True,
        )
        self.assertEqual(flags_untrusted, ["ASR_RETRY(1:http_502)", "INLINE_HW_REJECT(secret_blocked)"])
        self.assertEqual(
            diagnose_record_flags(
                {
                    "ok": True,
                    "mode": "general",
                    "asr_retry_reasons": "http_502",
                    "inline_hotword_reasons": "secret_blocked",
                    "refiner_lock_wait_ms": True,
                    "queue_wait_ms": float("inf"),
                },
                is_first_for_session=True,
            ),
            [],
        )

    def test_collect_summarize_and_markdown_human_presentation_and_privacy(self) -> None:
        from agent_voice_input.control_ipc import append_diag_record
        from agent_voice_input.diagnose import (
            collect_live_diagnostics,
            format_live_diagnostics_markdown,
        )

        eight_reasons = [
            "http_502",
            "http_502",
            "http_503",
            "http_503",
            "http_504",
            "transport_eof",
            "transport_reset",
            "http_429",
        ]
        with tempfile.TemporaryDirectory(prefix="avi-diag-p1-") as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            env = {
                "HOME": str(root / "home"),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
            }
            # 1) Ok record with 10 retries (8 reasons), lock_wait_ms included in refine_ms, and queue_wait_ms
            append_diag_record(
                rt,
                {
                    "ts": 1700003000.0,
                    "seq_id": 1,
                    "ok": True,
                    "mode": "general",
                    "asr_ms": 900,
                    "refine_ms": 1800,
                    "refiner_lock_wait_ms": 1420,
                    "queue_wait_ms": 800,
                    "total_ms": 2800,
                    "asr_retries": 10,
                    "asr_retry_reasons": [*eight_reasons, "SecretRetryLeak"],
                    "draft": "PRIVATE_DRAFT_SHOULD_NOT_LEAK",
                },
            )
            # 2) Cancelled record during significant refiner lock/queue wait with 1 retry
            append_diag_record(
                rt,
                {
                    "ts": 1700003010.0,
                    "seq_id": 2,
                    "ok": False,
                    "mode": "general",
                    "skipped_reason": "cancelled",
                    "asr_ms": 300,
                    "refine_ms": 620,
                    "refiner_lock_wait_ms": 620,
                    "queue_wait_ms": 520,
                    "total_ms": 950,
                    "asr_retries": 1,
                    "asr_retry_reasons": ["http_503"],
                },
            )
            # 3) Normal pure_command with typical scheduling wait (must keep zero anomaly flags, informational badge & numeric stats preserved)
            append_diag_record(
                rt,
                {
                    "ts": 1700003020.0,
                    "seq_id": 3,
                    "ok": True,
                    "mode": "general",
                    "delivery_status": "inline_command",
                    "paste_reason": "inline_command",
                    "pasted": False,
                    "clipboard": False,
                    "asr_ms": 250,
                    "refine_ms": 350,
                    "refiner_lock_wait_ms": 20,
                    "queue_wait_ms": 55,
                    "total_ms": 620,
                    "inline_hotwords_kind": "pure_command",
                    "inline_hotwords_ops": 1,
                    "inline_hotwords_changed": True,
                    "inline_hotwords_error": False,
                },
            )
            # 4) Mixed utterance with secret_blocked + write_error + forged reason
            append_diag_record(
                rt,
                {
                    "ts": 1700003030.0,
                    "seq_id": 4,
                    "ok": True,
                    "mode": "general",
                    "delivery_status": "pasted",
                    "asr_ms": 280,
                    "refine_ms": 320,
                    "total_ms": 650,
                    "inline_hotwords_kind": "mixed",
                    "inline_hotwords_ops": 1,
                    "inline_hotwords_changed": False,
                    "inline_hotwords_error": True,
                    "inline_hotword_reasons": ["secret_blocked", "write_error", "ForgedHotwordTerm"],
                },
            )

            payload = collect_live_diagnostics(Config(), env, runtime_dir=rt, last=10)
            stats = payload["summary"]
            self.assertEqual(stats["asr_retry_records"], 2)
            self.assertEqual(stats["asr_retries_total"], 11)
            self.assertEqual(stats["asr_retry_reason_counts"]["http_503"], 3)
            self.assertEqual(stats["asr_retry_reason_counts"]["http_502"], 2)
            self.assertEqual(stats["refiner_lock_wait_records"], 3)
            self.assertEqual(stats["refiner_lock_wait_ms_max"], 1420)
            self.assertEqual(stats["refiner_lock_wait_ms_p50"], 620.0)
            self.assertEqual(stats["queue_wait_records"], 3)
            self.assertEqual(stats["queue_wait_ms_max"], 800)
            self.assertEqual(stats["flag_counts"].get("LOCK_WAIT"), 2)
            self.assertEqual(stats["flag_counts"].get("QUEUE_WAIT"), 2)
            self.assertEqual(stats["inline_hotwords_records"], 2)
            self.assertEqual(stats["inline_hotwords_ops_total"], 2)
            self.assertEqual(stats["inline_hotwords_changed_count"], 1)
            self.assertEqual(stats["inline_hotwords_error_count"], 1)
            self.assertEqual(stats["inline_hotword_reason_counts"], {"secret_blocked": 1, "write_error": 1})

            # Normal pure_command with ordinary scheduling waits keeps empty diag_flags
            self.assertEqual(payload["recent_results"][2]["diag_flags"], [])
            # Cancelled record with real slow waits keeps retry + lock_wait + queue_wait flags
            self.assertEqual(
                payload["recent_results"][1]["diag_flags"],
                ["SKIP(cancelled)", "ASR_RETRY(1:http_503)", "LOCK_WAIT(620ms)", "QUEUE_WAIT(520ms)"],
            )

            md = format_live_diagnostics_markdown(payload)
            # Preserves 14-column header
            self.assertIn(
                "| Seq | Time | Session | Audio(s) | Sync | ASR | Init | Refine | Deliv | Total(ms) | Ctx(ch/chr) | In / Cached (Hit%) | Rsn | Flags |",
                md,
            )
            # Summary bullets clearly surface retries, lock_wait (included in refine_ms), queue_wait, and inline hotwords
            self.assertIn("- ASR Retries: `11` total across `2` utterance(s)", md)
            self.assertIn("`+2 untagged/capped`", md)
            self.assertIn("- Wait Breakdown:", md)
            self.assertIn("included in `Refine`/`refine_ms`", md)
            self.assertIn("max=`1420ms`", md)
            self.assertIn("enqueue-to-worker wait", md)
            self.assertIn("max=`800ms`", md)
            self.assertIn(
                "- Inline Hotwords: `2` utterance(s), parsed_ops=`2`, changed=`1`, errors=`1`, reasons=(`secret_blocked=1`, `write_error=1`)",
                md,
            )
            # Table cells show incl. lock wait (including sub-threshold wait) and informational hw badge
            self.assertIn("| 1800 (incl. lock 1420) |", md)
            self.assertIn("| 620 (incl. lock 620) |", md)
            self.assertIn("| 350 (incl. lock 20) |", md)
            self.assertIn("| OK [hw:pure_command ops=1 changed] |", md)
            self.assertIn(
                "| INLINE_HW_ERROR, INLINE_HW_REJECT(secret_blocked) [hw:mixed ops=1 unchanged] |",
                md,
            )
            # Zero privacy leakage & no telemetry wording
            serialized = json.dumps(payload, ensure_ascii=False)
            for forbidden in ("SecretRetryLeak", "PRIVATE_DRAFT_SHOULD_NOT_LEAK", "ForgedHotwordTerm"):
                self.assertNotIn(forbidden, serialized)
                self.assertNotIn(forbidden, md)
            self.assertNotIn("telemetry", md.lower())
            self.assertNotIn("遥测", md)

        # Direct format_live_diagnostics_markdown with forged summary reason keys & legacy retries without reasons
        hand_md = format_live_diagnostics_markdown(
            {
                "version": "0.36.4",
                "diag_elapsed_ms": 2,
                "requested_last": 1,
                "daemon": {
                    "online": False,
                    "state": "stopped",
                    "pid": None,
                    "pending_count": 0,
                    "shim_ok": None,
                    "asr_provider": "openrouter",
                    "asr_model": "stt",
                    "refiner_provider": "off",
                    "refiner_model": "",
                    "refiner_effort": "",
                },
                "pipeline": {},
                "summary": {
                    "total": 1,
                    "ok_count": 1,
                    "failed_or_skipped": 0,
                    "fallback_count": 0,
                    "asr_retry_records": 1,
                    "asr_retries_total": 2,
                    "asr_retry_reason_counts": {"EvilFreeText": 5, "https://leak.test": 2},
                    "inline_hotwords_records": 1,
                    "inline_hotwords_ops_total": 0,
                    "inline_hotwords_changed_count": 0,
                    "inline_hotword_reason_counts": {"SecretTerm": 3, "ungrounded": 1},
                },
                "session_match": {"matched": False},
                "storage": {"diag_kb": 0.1, "failed_audio_count": 0, "newest_failed_at": ""},
                "recent_results": [{"seq_id": 1, "session_tag": "none", "diag_flags": ["ASR_RETRY(2)"]}],
                "daemon_log_tail": "",
            }
        )
        self.assertIn("- ASR Retries: `2` total across `1` utterance(s)", hand_md)
        self.assertIn("reasons=(`ungrounded=1`)", hand_md)
        self.assertNotIn("EvilFreeText", hand_md)
        self.assertNotIn("https://leak.test", hand_md)
        self.assertNotIn("SecretTerm", hand_md)

    def test_cli_status_and_history_brief_surface_and_filter_new_diag_fields(self) -> None:
        from contextlib import redirect_stdout
        import io
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.control_ipc import append_diag_record

        # 1. Compact single-line brief for ok record with all 4 signals
        brief_ok = cli_mod._format_last_result_brief(
            {
                "seq_id": 12,
                "ok": True,
                "delivery_status": "pasted",
                "total_ms": 2400,
                "queue_wait_ms": 800,
                "refiner_lock_wait_ms": 1420,
                "asr_retries": 1,
                "asr_retry_reasons": ["http_502"],
                "inline_hotword_reasons": ["secret_blocked"],
            }
        )
        self.assertEqual(
            brief_ok,
            "#12 ok pasted 2400ms queue=800ms lock=1420ms asr_retries=1(http_502) hw_reasons=secret_blocked",
        )

        # 2. Retry count always trusts asr_retries (> len(asr_retry_reasons)); legacy retries without reasons; hw_error fallback
        eight_reasons = [
            "http_502",
            "http_502",
            "http_503",
            "http_503",
            "http_504",
            "transport_eof",
            "transport_reset",
            "http_429",
        ]
        brief_many = cli_mod._format_last_result_brief(
            {
                "seq_id": 13,
                "ok": True,
                "delivery_status": "pasted",
                "total_ms": 3100,
                "asr_retries": 10,
                "asr_retry_reasons": eight_reasons,
                "inline_hotwords_error": True,
            }
        )
        self.assertIn(
            "asr_retries=10(http_502,http_502,http_503,http_503,http_504,transport_eof,transport_reset,http_429,+2)",
            brief_many,
        )
        self.assertIn("hw_error", brief_many)

        brief_legacy = cli_mod._format_last_result_brief(
            {
                "seq_id": 14,
                "ok": False,
                "skipped_reason": "cancelled",
                "total_ms": 140,
                "queue_wait_ms": 250,
                "refiner_lock_wait_ms": 140,
                "asr_retries": 2,
            }
        )
        self.assertEqual(brief_legacy, "#14 cancelled 140ms queue=250ms lock=140ms asr_retries=2")

        # 3. Forged / untrusted strings, wrong types, and non-list scalars are strictly stripped
        brief_forged = cli_mod._format_last_result_brief(
            {
                "seq_id": 15,
                "ok": True,
                "delivery_status": "pasted",
                "total_ms": 300,
                "queue_wait_ms": True,
                "refiner_lock_wait_ms": float("nan"),
                "asr_retries": False,
                "asr_retry_reasons": ["SecretTerm", "https://evil.example", "http_503", 99],
                "inline_hotword_reasons": ["PrivateAlias", "bad code!", "ungrounded"],
            }
        )
        self.assertEqual(brief_forged, "#15 ok pasted 300ms asr_retries=1(http_503) hw_reasons=ungrounded")
        for forbidden in ("SecretTerm", "https://evil.example", "PrivateAlias", "bad code!"):
            self.assertNotIn(forbidden, brief_forged)

        brief_scalar = cli_mod._format_last_result_brief(
            {
                "seq_id": 16,
                "ok": True,
                "delivery_status": "pasted",
                "total_ms": 200,
                "asr_retry_reasons": "http_502",
                "inline_hotword_reasons": "secret_blocked",
            }
        )
        self.assertEqual(brief_scalar, "#16 ok pasted 200ms")

        # 4. End-to-end human `status --history 5` (offline) surfaces new fields & strips forged strings
        with tempfile.TemporaryDirectory(prefix="avi-status-p1-") as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            home = Path(td) / "home"
            home.mkdir(mode=0o700)
            append_diag_record(
                rt,
                {
                    "id": "u-p1-hist-1",
                    "seq_id": 21,
                    "ok": False,
                    "skipped_reason": "cancelled",
                    "total_ms": 500,
                    "queue_wait_ms": 300,
                    "refiner_lock_wait_ms": 480,
                    "asr_retries": 1,
                    "asr_retry_reasons": ["http_502", "ForgedRetryText"],
                    "inline_hotword_reasons": ["secret_blocked", "ForgedHwText"],
                },
            )
            buf = io.StringIO()
            env = {
                "AGENT_VOICE_INPUT_HOME": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AGENT_VOICE_INPUT_CONFIG": "",
            }
            with (
                mock.patch.dict("os.environ", env, clear=False),
                mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status",
                    return_value={"ok": False, "state": "stopped"},
                ),
                redirect_stdout(buf),
            ):
                rc = cli_mod.main(["status", "--history", "5"])
            self.assertEqual(rc, 1)
            out = buf.getvalue()
            self.assertIn(
                "#21 cancelled 500ms queue=300ms lock=480ms asr_retries=1(http_502) hw_reasons=secret_blocked",
                out,
            )
            self.assertNotIn("ForgedRetryText", out)
            self.assertNotIn("ForgedHwText", out)

    def test_gemini_block_reason_allowlist_and_diagnose_privacy(self) -> None:
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.asr_base import AsrError
        from agent_voice_input.asr_providers import create_asr_provider
        from agent_voice_input.config import RefinerConfig, resolve_credentials
        from agent_voice_input.control_ipc import (
            append_diag_record,
            build_daemon_status_response,
            merge_recent_results,
            read_diag_history,
        )
        from agent_voice_input.diagnose import (
            collect_live_diagnostics,
            format_live_diagnostics_markdown,
        )
        from agent_voice_input.http_transport import HttpResponse
        from agent_voice_input.llm_common import (
            sanitize_gemini_block_reason,
            sanitize_gemini_blocked_text,
        )
        from agent_voice_input.refiner import GeminiRefiner, probe_api_key_refiner_inference
        from contextlib import redirect_stdout
        import io

        # 1. Direct sanitizer allowlist checks (standard enums pass; free text & non-str -> UNKNOWN)
        self.assertEqual(sanitize_gemini_block_reason("SAFETY"), "SAFETY")
        self.assertEqual(sanitize_gemini_block_reason(" safety "), "SAFETY")
        self.assertEqual(sanitize_gemini_block_reason("PROHIBITED_CONTENT"), "PROHIBITED_CONTENT")
        self.assertEqual(sanitize_gemini_block_reason("MODEL_ARMOR"), "MODEL_ARMOR")
        self.assertEqual(sanitize_gemini_block_reason("NO_CANDIDATES"), "NO_CANDIDATES")
        self.assertEqual(sanitize_gemini_block_reason("SampleName"), "UNKNOWN")
        self.assertEqual(sanitize_gemini_block_reason(""), "UNKNOWN")
        self.assertEqual(sanitize_gemini_block_reason(None), "UNKNOWN")
        self.assertEqual(sanitize_gemini_block_reason(42), "UNKNOWN")

        # Shared text sanitizer handles normal strings, enums, and LF/CRLF multiline payloads
        self.assertEqual(sanitize_gemini_blocked_text("plain error"), "plain error")
        self.assertEqual(
            sanitize_gemini_blocked_text("Gemini generateContent blocked (SAFETY)"),
            "Gemini generateContent blocked (SAFETY)",
        )
        self.assertEqual(
            sanitize_gemini_blocked_text("Gemini generateContent blocked (X\nSample)"),
            "Gemini generateContent blocked (UNKNOWN)",
        )
        self.assertEqual(
            sanitize_gemini_blocked_text("Gemini generateContent blocked (X\r\nSample)"),
            "Gemini generateContent blocked (UNKNOWN)",
        )
        self.assertEqual(
            sanitize_gemini_blocked_text("Gemini generateContent blocked (X\nSample"),
            "Gemini generateContent blocked (UNKNOWN)",
        )
        self.assertEqual(
            sanitize_gemini_blocked_text("Gemini generateContent blocked (SAFETY)\nSample"),
            "Gemini generateContent blocked (UNKNOWN)",
        )

        env = {"GEMINI_API_KEY": "test-gem-key-123456"}
        wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80\x3e\x00\x00\x00\x7d\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"

        # 2. Gemini ASR clamps free-text promptFeedback.blockReason to UNKNOWN while preserving SAFETY
        cfg_asr = Config()
        cfg_asr.asr.provider = "gemini"
        for raw_reason, expected in (("SampleName", "UNKNOWN"), ("SAFETY", "SAFETY")):
            body = json.dumps({"promptFeedback": {"blockReason": raw_reason}}).encode("utf-8")
            prov = create_asr_provider(
                cfg_asr,
                resolve_credentials(cfg_asr, env),
                env=env,
                transport=lambda _r, _b=body: HttpResponse(200, {"content-type": "application/json"}, _b),
                sleep_fn=lambda _s: None,
            )
            with self.assertRaises(AsrError) as cm:
                prov.transcribe(wav_bytes)
            err_msg = str(cm.exception)
            self.assertIn(f"Gemini generateContent blocked ({expected})", err_msg)
            if expected == "UNKNOWN":
                self.assertNotIn("SampleName", err_msg)

        # 3. Gemini Refiner & live probe clamp free-text blockReason to UNKNOWN while preserving SAFETY
        cfg_ref = Config(refiner=RefinerConfig(provider="gemini", max_retries=0))
        creds_ref = resolve_credentials(cfg_ref, env)
        for raw_reason, expected in (("SampleName", "UNKNOWN"), ("SAFETY", "SAFETY")):
            body = json.dumps({"promptFeedback": {"blockReason": raw_reason}}).encode("utf-8")
            ref_res = GeminiRefiner(
                cfg_ref,
                creds_ref,
                env=env,
                transport=lambda _r, _b=body: HttpResponse(200, {"content-type": "application/json"}, _b),
                sleep_fn=lambda _s: None,
            ).refine("原始口述内容")
            self.assertEqual(ref_res.used_fallback, "asr_draft")
            self.assertIn(f"Gemini generateContent blocked ({expected})", ref_res.warning)
            if expected == "UNKNOWN":
                self.assertNotIn("SampleName", ref_res.warning)

            st_probe, _ms, msg_probe = probe_api_key_refiner_inference(
                provider="gemini",
                cfg=cfg_ref,
                creds=creds_ref,
                env=env,
                base_url="",
                api_key=env["GEMINI_API_KEY"],
                target_model="gemini-2.5-flash",
                transport=lambda _r, _b=body: HttpResponse(200, {"content-type": "application/json"}, _b),
            )
            self.assertEqual(st_probe, "FAIL")
            self.assertIn(f"Gemini generateContent blocked ({expected})", msg_probe)
            if expected == "UNKNOWN":
                self.assertNotIn("SampleName", msg_probe)

        # 4. Legacy diag.jsonl records & direct Markdown rendering clamp dirty blockReason text
        with tempfile.TemporaryDirectory(prefix="avi-diag-h1-") as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            diag_env = {
                "HOME": str(root / "home"),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
            }
            append_diag_record(
                rt,
                {
                    "ts": 1700004000.0,
                    "seq_id": 1,
                    "ok": False,
                    "skipped_reason": "error",
                    "error": "Gemini generateContent blocked (SampleName)",
                },
            )
            append_diag_record(
                rt,
                {
                    "ts": 1700004010.0,
                    "seq_id": 2,
                    "ok": True,
                    "mode": "general",
                    "refiner_fallback": "asr_draft",
                    "refiner_warning": "Gemini generateContent blocked (SampleName) trailing",
                },
            )
            append_diag_record(
                rt,
                {
                    "ts": 1700004020.0,
                    "seq_id": 3,
                    "ok": False,
                    "skipped_reason": "error",
                    "error": "Gemini generateContent blocked (SAFETY)",
                },
            )
            payload = collect_live_diagnostics(Config(), diag_env, runtime_dir=rt, last=10)
            md = format_live_diagnostics_markdown(payload)
            serialized = json.dumps(payload, ensure_ascii=False)
            self.assertIn("Gemini generateContent blocked (UNKNOWN)", serialized)
            self.assertIn("Gemini generateContent blocked (UNKNOWN)", md)
            self.assertIn("Gemini generateContent blocked (SAFETY)", md)
            self.assertNotIn("SampleName", serialized)
            self.assertNotIn("SampleName", md)
            self.assertNotIn("trailing", serialized)
            self.assertNotIn("trailing", md)

        # Direct format_live_diagnostics_markdown with unsanitized legacy payload (incl. LF & CRLF multiline)
        direct_md = format_live_diagnostics_markdown(
            {
                "version": "0.36.4",
                "diag_elapsed_ms": 1,
                "requested_last": 4,
                "daemon": {
                    "online": False,
                    "state": "stopped",
                    "pid": None,
                    "pending_count": 0,
                    "shim_ok": None,
                    "asr_provider": "gemini",
                    "asr_model": "gemini-2.5-flash",
                    "refiner_provider": "off",
                    "refiner_model": "",
                    "refiner_effort": "",
                },
                "pipeline": {},
                "summary": {"total": 4, "ok_count": 0, "failed_or_skipped": 4, "fallback_count": 0},
                "session_match": {"matched": False},
                "storage": {"diag_kb": 0.1, "failed_audio_count": 0, "newest_failed_at": ""},
                "recent_results": [
                    {
                        "seq_id": 1,
                        "session_tag": "none",
                        "diag_flags": ["SKIP(error)"],
                        "error": "Gemini generateContent blocked (SampleName)",
                    },
                    {
                        "seq_id": 2,
                        "session_tag": "none",
                        "diag_flags": ["SKIP(error)"],
                        "error": "Gemini generateContent blocked (X\nSampleLF)",
                    },
                    {
                        "seq_id": 3,
                        "session_tag": "none",
                        "diag_flags": ["SKIP(error)"],
                        "refiner_warning": "Gemini generateContent blocked (X\r\nSampleCRLF)",
                    },
                    {
                        "seq_id": 4,
                        "session_tag": "none",
                        "diag_flags": ["SKIP(error)"],
                        "error": "Gemini generateContent blocked (SAFETY)",
                    },
                ],
                "daemon_log_tail": "",
            }
        )
        self.assertEqual(direct_md.count("Gemini generateContent blocked (UNKNOWN)"), 3)
        self.assertIn("Gemini generateContent blocked (SAFETY)", direct_md)
        for leaked in ("SampleName", "SampleLF", "SampleCRLF"):
            self.assertNotIn(leaked, direct_md)

        # 5. H1-R1: Online build_daemon_status_response, merge/read helpers, and online/offline status --history --json
        with tempfile.TemporaryDirectory(prefix="avi-status-h1r1-") as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            home = root / "home"
            home.mkdir(mode=0o700)
            append_diag_record(
                rt,
                {
                    "id": "u-h1r1-1",
                    "ts": 1700005000.0,
                    "seq_id": 1,
                    "ok": False,
                    "skipped_reason": "error",
                    "error": "Gemini generateContent blocked (SampleName)",
                },
            )
            append_diag_record(
                rt,
                {
                    "id": "u-h1r1-2",
                    "ts": 1700005010.0,
                    "seq_id": 2,
                    "ok": True,
                    "refiner_warning": "Gemini generateContent blocked (X\r\nSampleWarn)",
                    "audio_error": "Gemini generateContent blocked (SampleAudio)",
                },
            )
            append_diag_record(
                rt,
                {
                    "id": "u-h1r1-3",
                    "ts": 1700005020.0,
                    "seq_id": 3,
                    "ok": False,
                    "skipped_reason": "error",
                    "error": "Gemini generateContent blocked (SAFETY)",
                },
            )

            disk_hist = read_diag_history(rt, limit=5)
            self.assertEqual(len(disk_hist), 3)
            self.assertEqual(disk_hist[0]["error"], "Gemini generateContent blocked (UNKNOWN)")
            self.assertEqual(disk_hist[1]["refiner_warning"], "Gemini generateContent blocked (UNKNOWN)")
            self.assertEqual(disk_hist[1]["audio_error"], "Gemini generateContent blocked (UNKNOWN)")
            self.assertEqual(disk_hist[2]["error"], "Gemini generateContent blocked (SAFETY)")

            orig_last = {
                "id": "u-h1r1-mem-last",
                "ts": 1700005030.0,
                "seq_id": 4,
                "ok": False,
                "skipped_reason": "error",
                "error": "Gemini generateContent blocked (SampleMemLast)",
                "refiner_warning": "Gemini generateContent blocked (X\nSampleMemWarn)",
                "audio_error": "Gemini generateContent blocked (SampleMemAudio)",
            }
            orig_mem = [dict(orig_last)]
            merged = merge_recent_results(orig_mem, disk_hist, limit=5)
            self.assertEqual(merged[-1]["error"], "Gemini generateContent blocked (UNKNOWN)")
            self.assertEqual(merged[-1]["refiner_warning"], "Gemini generateContent blocked (UNKNOWN)")
            self.assertEqual(merged[-1]["audio_error"], "Gemini generateContent blocked (UNKNOWN)")
            # Original caller dicts must remain unmutated
            self.assertEqual(orig_mem[0]["error"], "Gemini generateContent blocked (SampleMemLast)")

            online_resp = build_daemon_status_response(
                runtime_dir=rt,
                req={"cmd": "status", "history": 5},
                build_id="deadbeefcafe",
                state="idle",
                seq_id=4,
                pending_count=0,
                active_pipeline={
                    "asr": {"provider": "gemini", "model": "gemini-2.5-flash", "ready": True},
                    "refiner": {"provider": "gemini", "model": "gemini-2.5-flash", "ready": True},
                },
                resolved_refiner_provider="gemini",
                shim_ok=True,
                shim_error="",
                last_result=orig_last,
                remote_hosts=None,
                mem_recent_results=orig_mem,
            )
            self.assertEqual(orig_last["error"], "Gemini generateContent blocked (SampleMemLast)")
            self.assertEqual(online_resp["last_result"]["error"], "Gemini generateContent blocked (UNKNOWN)")
            self.assertEqual(
                online_resp["last_result"]["refiner_warning"],
                "Gemini generateContent blocked (UNKNOWN)",
            )
            self.assertEqual(
                online_resp["last_result"]["audio_error"],
                "Gemini generateContent blocked (UNKNOWN)",
            )
            online_blob = json.dumps(online_resp, ensure_ascii=False)
            self.assertIn("Gemini generateContent blocked (SAFETY)", online_blob)
            for leaked in (
                "SampleName",
                "SampleWarn",
                "SampleAudio",
                "SampleMemLast",
                "SampleMemWarn",
                "SampleMemAudio",
            ):
                self.assertNotIn(leaked, online_blob)

            status_env = {
                "AGENT_VOICE_INPUT_HOME": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AGENT_VOICE_INPUT_CONFIG": "",
            }
            # Online CLI `status --history 5 --json`
            buf_online = io.StringIO()
            with (
                mock.patch.dict("os.environ", status_env, clear=False),
                mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status",
                    return_value=online_resp,
                ),
                redirect_stdout(buf_online),
            ):
                rc_on = cli_mod.main(["status", "--history", "5", "--json"])
            self.assertEqual(rc_on, 0)
            on_json_text = buf_online.getvalue()
            on_parsed = json.loads(on_json_text)
            self.assertEqual(on_parsed["last_result"]["error"], "Gemini generateContent blocked (UNKNOWN)")
            self.assertEqual(len(on_parsed["recent_results"]), 4)
            for leaked in ("SampleName", "SampleWarn", "SampleAudio", "SampleMemLast"):
                self.assertNotIn(leaked, on_json_text)

            # Offline CLI `status --history 5 --json`
            buf_offline = io.StringIO()
            with (
                mock.patch.dict("os.environ", status_env, clear=False),
                mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status",
                    return_value={"ok": False, "state": "stopped"},
                ),
                redirect_stdout(buf_offline),
            ):
                rc_off = cli_mod.main(["status", "--history", "5", "--json"])
            self.assertEqual(rc_off, 1)
            off_json_text = buf_offline.getvalue()
            off_parsed = json.loads(off_json_text)
            self.assertEqual(off_parsed["last_result"]["error"], "Gemini generateContent blocked (SAFETY)")
            self.assertEqual(
                off_parsed["recent_results"][0]["error"],
                "Gemini generateContent blocked (UNKNOWN)",
            )
            self.assertEqual(
                off_parsed["recent_results"][1]["refiner_warning"],
                "Gemini generateContent blocked (UNKNOWN)",
            )
            self.assertEqual(
                off_parsed["recent_results"][1]["audio_error"],
                "Gemini generateContent blocked (UNKNOWN)",
            )
            for leaked in ("SampleName", "SampleWarn", "SampleAudio"):
                self.assertNotIn(leaked, off_json_text)


class TestWave1BCliAndDiagnoseUX(unittest.TestCase):
    def test_status_failed_audio_count_online_offline_and_safety(self) -> None:
        from contextlib import redirect_stdout
        import io
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.audio_proc import FAILED_AUDIO_MAX_AGE_SEC, save_failed_audio

        with tempfile.TemporaryDirectory(prefix="avi-status-failed-") as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            home = root / "home"
            home.mkdir(mode=0o700)
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_HOME": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AGENT_VOICE_INPUT_CONFIG": "",
            }

            # 1. No failed/ dir -> count 0, no Failed line, and failed/ must NOT be created
            for online, expected_rc in ((False, 1), (True, 0)):
                fake_resp = (
                    {"ok": True, "pid": 1234, "state": "idle", "version": "0.36.4", "pending_count": 0}
                    if online
                    else {"ok": False, "state": "stopped"}
                )
                buf_j = io.StringIO()
                buf_h = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("agent_voice_input.control_ipc.probe_daemon_status", side_effect=lambda *a, **k: dict(fake_resp)),
                ):
                    with redirect_stdout(buf_j):
                        rc_j = cli_mod.main(["status", "--json"])
                    with redirect_stdout(buf_h):
                        rc_h = cli_mod.main(["status"])
                self.assertEqual(rc_j, expected_rc)
                self.assertEqual(rc_h, expected_rc)
                self.assertEqual(json.loads(buf_j.getvalue())["failed_audio_count"], 0)
                self.assertNotIn("Failed", buf_h.getvalue())
            self.assertFalse((rt / "failed").exists())

            # 2. Stage 2 valid WAVs + 1 expired WAV + 1 empty + 1 hidden -> count must be 2
            wav = _voiced_wav(400)
            p1 = save_failed_audio(wav, rt, label="first")
            p2 = save_failed_audio(wav, rt, label="second")
            self.assertIsNotNone(p1)
            self.assertIsNotNone(p2)
            fdir = rt / "failed"
            expired = fdir / "20200101_000000_expired.wav"
            expired.write_bytes(wav)
            old_ts = time.time() - FAILED_AUDIO_MAX_AGE_SEC - 120.0
            os.utime(expired, (old_ts, old_ts))
            (fdir / "empty.wav").write_bytes(b"")
            (fdir / ".hidden.wav").write_bytes(wav)

            for online, expected_rc in ((True, 0), (False, 1)):
                fake_resp = (
                    {"ok": True, "pid": 2345, "state": "idle", "version": "0.36.4", "pending_count": 0}
                    if online
                    else {"ok": False, "state": "stopped"}
                )
                buf_j = io.StringIO()
                buf_h = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("agent_voice_input.control_ipc.probe_daemon_status", side_effect=lambda *a, **k: dict(fake_resp)),
                ):
                    with redirect_stdout(buf_j):
                        rc_j = cli_mod.main(["status", "--json"])
                    with redirect_stdout(buf_h):
                        rc_h = cli_mod.main(["status"])
                self.assertEqual(rc_j, expected_rc)
                self.assertEqual(rc_h, expected_rc)
                self.assertEqual(json.loads(buf_j.getvalue())["failed_audio_count"], 2)
                human = buf_h.getvalue()
                self.assertIn("Failed    2 recoverable recording(s) (run 'agent-voice-input retry -l')", human)
                self.assertNotIn(p1.name, human)  # type: ignore[union-attr]
                self.assertNotIn(str(fdir), human)

            # 3. Symlinked failed/ directory degrades safely to 0 on POSIX
            if os.name != "nt":
                rt_sym = root / "rt_sym"
                rt_sym.mkdir(mode=0o700)
                os.symlink(str(fdir), str(rt_sym / "failed"))
                env_sym = {**env, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_sym)}
                buf_sym = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env_sym, clear=True),
                    mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                    redirect_stdout(buf_sym),
                ):
                    cli_mod.main(["status", "--json"])
                self.assertEqual(json.loads(buf_sym.getvalue())["failed_audio_count"], 0)

    def test_status_history_human_shows_all_requested_records_without_5_cap(self) -> None:
        from contextlib import redirect_stdout
        import io
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.control_ipc import append_diag_record

        with tempfile.TemporaryDirectory(prefix="avi-status-hist12-") as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            home = root / "home"
            home.mkdir(mode=0o700)
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_HOME": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AGENT_VOICE_INPUT_CONFIG": "",
            }
            recs_12 = [
                {
                    "id": f"u-hist-{i}",
                    "ts": 1700009000.0 + i,
                    "seq_id": i,
                    "ok": True,
                    "delivery_status": "pasted",
                    "total_ms": 100 + i,
                }
                for i in range(1, 13)
            ]
            for r in recs_12:
                append_diag_record(rt, r)

            def _fake_online_probe(_rt, *, timeout_sec=8.0, history=None):
                del timeout_sec
                out = {"ok": True, "pid": 5678, "state": "idle", "version": "0.36.4", "pending_count": 0}
                if history is not None:
                    out["recent_results"] = recs_12[-history:] if history > 0 else []
                    out["last_result"] = recs_12[-1]
                return out

            for mode, probe_fn, exp_rc in (
                ("online", _fake_online_probe, 0),
                ("offline", lambda *_a, **_kw: {"ok": False, "state": "stopped"}, 1),
            ):
                with self.subTest(mode=mode), mock.patch.dict(os.environ, env, clear=True), mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status", side_effect=probe_fn
                ):
                    # --history 20 -> all 12 records rendered including earliest #1
                    buf_20 = io.StringIO()
                    with redirect_stdout(buf_20):
                        rc_20 = cli_mod.main(["status", "--history", "20"])
                    self.assertEqual(rc_20, exp_rc)
                    out_20 = buf_20.getvalue()
                    self.assertIn("History   12 record(s) (latest 12):", out_20)
                    for i in range(1, 13):
                        self.assertIn(f"#{i} ok pasted {100 + i}ms", out_20)

                    # --history (default const=10) -> records #3..#12
                    buf_def = io.StringIO()
                    with redirect_stdout(buf_def):
                        cli_mod.main(["status", "--history"])
                    out_def = buf_def.getvalue()
                    self.assertIn("History   10 record(s) (latest 10):", out_def)
                    self.assertNotIn("#1 ok pasted", out_def)
                    self.assertNotIn("#2 ok pasted", out_def)
                    self.assertIn("#3 ok pasted 103ms", out_def)
                    self.assertIn("#12 ok pasted 112ms", out_def)

                    # --history 7 -> records #6..#12
                    buf_7 = io.StringIO()
                    with redirect_stdout(buf_7):
                        cli_mod.main(["status", "--history", "7"])
                    out_7 = buf_7.getvalue()
                    self.assertIn("History   7 record(s) (latest 7):", out_7)
                    self.assertIn("#6 ok pasted 106ms", out_7)
                    self.assertNotIn("#5 ok pasted", out_7)

                    # --history 0 -> empty history notice
                    buf_0 = io.StringIO()
                    with redirect_stdout(buf_0):
                        cli_mod.main(["status", "--history", "0"])
                    self.assertIn("0 recent records", buf_0.getvalue())

                    # without --history -> no History section and no recent_results in JSON
                    buf_plain_h = io.StringIO()
                    with redirect_stdout(buf_plain_h):
                        cli_mod.main(["status"])
                    self.assertNotIn("History", buf_plain_h.getvalue())
                    buf_plain_j = io.StringIO()
                    with redirect_stdout(buf_plain_j):
                        cli_mod.main(["status", "--json"])
                    self.assertNotIn("recent_results", json.loads(buf_plain_j.getvalue()))

    def test_diagnose_config_drift_online_offline_legacy_and_error_semantics(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        import io
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.config import compute_config_signature, resolve_config_source_path
        from agent_voice_input.diagnose import (
            collect_live_diagnostics,
            format_live_diagnostics_markdown,
        )

        with tempfile.TemporaryDirectory(prefix="avi-diag-cfgdrift-") as td:
            root = Path(td)
            home = root / "home"
            home.mkdir(mode=0o700)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            cfg_file = root / "custom.toml"
            cfg_file.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_HOME": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
            }
            orig_sig = compute_config_signature(str(cfg_file), env)
            orig_path = resolve_config_source_path(str(cfg_file), env)

            # Mutate config file content -> same source path, different signature
            cfg_file.write_text('[refiner]\nprovider = "off"\n[audio]\ntail_drain_sec = 0.25\n', encoding="utf-8")
            new_sig = compute_config_signature(str(cfg_file), env)
            self.assertNotEqual(orig_sig, new_sig)

            online_base = {
                "ok": True,
                "pid": 7777,
                "state": "idle",
                "version": "0.36.4",
                "pending_count": 0,
                "shim_ok": True,
                "config_sig": orig_sig,
                "config_path": orig_path,
                "recent_results": [],
            }

            # 1. Online + explicit --config custom.toml modified -> config_drift=True, config_explicit=True,
            #    Markdown preserves --config <path> without leaking the actual path
            buf_j = io.StringIO()
            buf_m = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.diagnose.probe_daemon_status", side_effect=lambda *a, **k: dict(online_base)),
            ):
                with redirect_stdout(buf_j):
                    rc_j = cli_mod.main(["--config", str(cfg_file), "diagnose", "--json"])
                with redirect_stdout(buf_m):
                    rc_m = cli_mod.main(["--config", str(cfg_file), "diagnose"])
            self.assertEqual(rc_j, 0)
            self.assertEqual(rc_m, 0)
            data_drift = json.loads(buf_j.getvalue())
            self.assertIs(data_drift["daemon"]["config_drift"], True)
            self.assertIs(data_drift["daemon"]["config_explicit"], True)
            self.assertEqual(
                data_drift["daemon"]["config_drift_reason"],
                "config.toml/.env changed since daemon start",
            )
            self.assertNotIn(str(cfg_file), json.dumps(data_drift))
            md_drift = buf_m.getvalue()
            self.assertIn(
                "- Config Drift: `config.toml/.env changed since daemon start` — run `agent-voice-input restart --config <path>`",
                md_drift,
            )
            self.assertNotIn(str(cfg_file), md_drift)

            # 1b. Online + default config.toml modified (no --config / AGENT_VOICE_INPUT_CONFIG) ->
            #     config_explicit=False, Markdown suggests plain `agent-voice-input restart`
            default_cfg_file = home / "config.toml"
            default_cfg_file.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            default_orig_sig = compute_config_signature(None, env)
            default_orig_path = resolve_config_source_path(None, env)
            default_cfg_file.write_text(
                '[refiner]\nprovider = "off"\n[audio]\ntail_drain_sec = 0.25\n', encoding="utf-8"
            )
            online_default_drift = {
                **online_base,
                "config_sig": default_orig_sig,
                "config_path": default_orig_path,
            }
            buf_def_j = io.StringIO()
            buf_def_m = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch(
                    "agent_voice_input.diagnose.probe_daemon_status",
                    side_effect=lambda *a, **k: dict(online_default_drift),
                ),
            ):
                with redirect_stdout(buf_def_j):
                    rc_def_j = cli_mod.main(["diagnose", "--json"])
                with redirect_stdout(buf_def_m):
                    rc_def_m = cli_mod.main(["diagnose"])
            self.assertEqual(rc_def_j, 0)
            self.assertEqual(rc_def_m, 0)
            data_def_drift = json.loads(buf_def_j.getvalue())
            self.assertIs(data_def_drift["daemon"]["config_drift"], True)
            self.assertIs(data_def_drift["daemon"]["config_explicit"], False)
            self.assertIn(
                "- Config Drift: `config.toml/.env changed since daemon start` — run `agent-voice-input restart`",
                buf_def_m.getvalue(),
            )
            self.assertNotIn("--config <path>", buf_def_m.getvalue())

            # 1c. Online + AGENT_VOICE_INPUT_CONFIG pointing to custom.toml modified ->
            #     config_explicit=True, Markdown preserves --config <path>
            env_with_cfg = {**env, "AGENT_VOICE_INPUT_CONFIG": str(cfg_file)}
            buf_env_m = io.StringIO()
            with (
                mock.patch.dict(os.environ, env_with_cfg, clear=True),
                mock.patch("agent_voice_input.diagnose.probe_daemon_status", return_value=dict(online_base)),
                redirect_stdout(buf_env_m),
            ):
                rc_env_m = cli_mod.main(["diagnose"])
            self.assertEqual(rc_env_m, 0)
            self.assertIn(
                "- Config Drift: `config.toml/.env changed since daemon start` — run `agent-voice-input restart --config <path>`",
                buf_env_m.getvalue(),
            )
            self.assertNotIn(str(cfg_file), buf_env_m.getvalue())

            # 2. Online + different config source path -> config source differs + --config <path> hint without leaking path
            other_cfg = root / "other_secret_dir" / "other.toml"
            other_cfg.parent.mkdir(mode=0o700)
            other_cfg.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            online_diff_src = {**online_base, "config_path": str(other_cfg)}
            buf_src_m = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.diagnose.probe_daemon_status", return_value=online_diff_src),
                redirect_stdout(buf_src_m),
            ):
                cli_mod.main(["--config", str(cfg_file), "diagnose"])
            md_src = buf_src_m.getvalue()
            self.assertIn("- Config Drift: `config source differs from running daemon` — run `agent-voice-input restart --config <path>`", md_src)
            self.assertNotIn("other_secret_dir", md_src)
            self.assertNotIn(str(cfg_file), md_src)

            # 3. Online + matching signature -> config_drift=False
            online_clean = {**online_base, "config_sig": new_sig}
            with mock.patch("agent_voice_input.diagnose.probe_daemon_status", return_value=online_clean):
                p_clean = collect_live_diagnostics(Config(config_path=str(cfg_file)), env, runtime_dir=rt)
            self.assertIs(p_clean["daemon"]["config_drift"], False)
            self.assertEqual(p_clean["daemon"]["config_drift_reason"], "")
            self.assertNotIn("Config Drift", format_live_diagnostics_markdown(p_clean))

            # 4. Online legacy daemon missing config_sig -> config_drift=False
            online_legacy = {k: v for k, v in online_base.items() if k not in ("config_sig", "config_path")}
            with mock.patch("agent_voice_input.diagnose.probe_daemon_status", return_value=online_legacy):
                p_leg = collect_live_diagnostics(Config(config_path=str(cfg_file)), env, runtime_dir=rt)
            self.assertIs(p_leg["daemon"]["config_drift"], False)
            self.assertEqual(p_leg["daemon"]["config_drift_reason"], "")

            # 5. Offline / unresponsive with stale status.json -> config_drift=False (never guesses from snapshot)
            (rt / "status.json").write_text(
                json.dumps({"pid": 9999, "config_sig": "stale-sig", "config_path": "/stale"}),
                encoding="utf-8",
            )
            for off_resp in ({"ok": False, "state": "stopped"}, {"ok": False, "state": "unresponsive", "pid": 9999}):
                with mock.patch("agent_voice_input.diagnose.probe_daemon_status", return_value=off_resp):
                    p_off = collect_live_diagnostics(Config(config_path=str(cfg_file)), env, runtime_dir=rt)
                self.assertIs(p_off["daemon"]["config_drift"], False)
                self.assertEqual(p_off["daemon"]["config_drift_reason"], "")

            # 6. Backward compatibility: hand-crafted legacy payload without config_drift keys renders cleanly
            legacy_md = format_live_diagnostics_markdown(
                {
                    "version": "0.36.4",
                    "diag_elapsed_ms": 1,
                    "requested_last": 10,
                    "daemon": {
                        "online": True,
                        "state": "idle",
                        "pid": 1,
                        "pending_count": 0,
                        "shim_ok": True,
                        "asr_provider": "dashscope",
                        "asr_model": "m",
                        "refiner_provider": "off",
                        "refiner_model": "",
                        "refiner_effort": "",
                    },
                    "pipeline": {},
                    "summary": {"total": 0, "ok_count": 0, "failed_or_skipped": 0, "fallback_count": 0},
                    "session_match": {"matched": False},
                    "storage": {"diag_kb": 0.0, "failed_audio_count": 0, "newest_failed_at": ""},
                    "recent_results": [],
                    "daemon_log_tail": "",
                }
            )
            self.assertIn("ONLINE", legacy_md)
            self.assertNotIn("Config Drift", legacy_md)

            # 6b. Hand-crafted dirty config_drift_reason containing a private path is replaced by safe fallback
            dirty_payload_base = {
                "version": "0.36.4",
                "diag_elapsed_ms": 1,
                "requested_last": 10,
                "daemon": {
                    "online": True,
                    "state": "idle",
                    "pid": 1,
                    "pending_count": 0,
                    "shim_ok": True,
                    "config_drift": True,
                    "config_drift_reason": "config source differs: /Users/alice/private/custom.toml",
                    "asr_provider": "dashscope",
                    "asr_model": "m",
                    "refiner_provider": "off",
                    "refiner_model": "",
                    "refiner_effort": "",
                },
                "pipeline": {},
                "summary": {"total": 0, "ok_count": 0, "failed_or_skipped": 0, "fallback_count": 0},
                "session_match": {"matched": False},
                "storage": {"diag_kb": 0.0, "failed_audio_count": 0, "newest_failed_at": ""},
                "recent_results": [],
                "daemon_log_tail": "",
            }
            dirty_md = format_live_diagnostics_markdown(dirty_payload_base)
            self.assertIn(
                "- Config Drift: `config.toml/.env changed since daemon start` — run `agent-voice-input restart`",
                dirty_md,
            )
            self.assertNotIn("/Users/alice/private", dirty_md)
            self.assertNotIn("custom.toml", dirty_md)

            dirty_payload_explicit = {
                **dirty_payload_base,
                "daemon": {**dirty_payload_base["daemon"], "config_explicit": True},
            }
            dirty_md_explicit = format_live_diagnostics_markdown(dirty_payload_explicit)
            self.assertIn(
                "- Config Drift: `config.toml/.env changed since daemon start` — run `agent-voice-input restart --config <path>`",
                dirty_md_explicit,
            )
            self.assertNotIn("/Users/alice/private", dirty_md_explicit)

            # 7. Broken config still exits with ConfigError (code 2), unchanged from existing diagnose behavior
            bad_cfg = root / "broken.toml"
            bad_cfg.write_text("not valid toml = = =", encoding="utf-8")
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), redirect_stderr(err_buf):
                rc_bad = cli_mod.main(["--config", str(bad_cfg), "diagnose"])
            self.assertEqual(rc_bad, 2)
            self.assertIn("config error:", err_buf.getvalue())

    def test_diagnose_hours_window_validation_filtering_ipc_cap_truncation_and_compat_script(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        import datetime
        import importlib.util
        import io
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.control_ipc import append_diag_record
        from agent_voice_input.diagnose import (
            DIAG_HOURS_ONLINE_IPC_LIMIT,
            DIAG_HOURS_SCAN_LIMIT,
            collect_live_diagnostics,
            format_live_diagnostics_markdown,
            parse_diag_hours,
        )

        # 1. Validation: reject <= 0, NaN, inf, -inf, overflow, bool, non-numeric
        for bad in (0, -0.5, float("nan"), float("inf"), float("-inf"), 1e308, 100000.0, True, "abc"):
            with self.subTest(bad_hours=bad):
                with self.assertRaises(ValueError):
                    parse_diag_hours(bad)
        for bad_cli in ("0", "-1", "nan", "inf", "-inf", "1e309", "notanumber"):
            with self.subTest(bad_cli_hours=bad_cli):
                err_buf = io.StringIO()
                with redirect_stderr(err_buf), self.assertRaises(SystemExit) as cm:
                    cli_mod.main(["diagnose", "--hours", bad_cli])
                self.assertNotEqual(cm.exception.code, 0)
                self.assertIn("--hours", err_buf.getvalue())

        with tempfile.TemporaryDirectory(prefix="avi-diag-hours-") as td:
            root = Path(td)
            home = root / "home"
            home.mkdir(mode=0o700)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            cfg_file = root / "cfg.toml"
            cfg_file.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_HOME": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
            }
            now = time.time()
            iso_in_z = datetime.datetime.fromtimestamp(now - 1800.0, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            iso_in_local = datetime.datetime.fromtimestamp(now - 900.0).strftime("%Y-%m-%dT%H:%M:%S")

            # Deliberately non-monotonic order + invalid/missing/future timestamps
            rows = [
                {"id": "r-recent-1", "seq_id": 1, "ts": now - 600.0, "ok": True, "mode": "general", "total_ms": 200},
                {"id": "r-old-mid", "seq_id": 2, "ts": now - 7200.0, "ok": True, "mode": "general", "total_ms": 210},
                {"id": "r-recent-z", "seq_id": 3, "ts": iso_in_z, "ok": True, "mode": "general", "total_ms": 220},
                {"id": "r-bad-ts", "seq_id": 4, "ts": "not-a-timestamp", "ok": True, "mode": "general", "total_ms": 230},
                {"id": "r-no-ts", "seq_id": 5, "ok": True, "mode": "general", "total_ms": 240},
                {"id": "r-future", "seq_id": 6, "ts": now + 600.0, "ok": True, "mode": "general", "total_ms": 250},
                {"id": "r-recent-local", "seq_id": 7, "ts": iso_in_local, "ok": True, "mode": "general", "total_ms": 260},
                {"id": "r-recent-last", "seq_id": 8, "ts": now - 120.0, "ok": True, "mode": "general", "total_ms": 270},
            ]
            for r in rows:
                append_diag_record(rt, r)

            # 2. Default (no --hours, no --last) preserves requested_last=10 and omits requested_hours
            p_def = collect_live_diagnostics(Config(), env, runtime_dir=rt)
            self.assertEqual(p_def["requested_last"], 10)
            self.assertNotIn("requested_hours", p_def)
            self.assertEqual(len(p_def["recent_results"]), 8)

            # 3. --hours 1 (no --last) -> default cap 100, non-monotonic preserved, old/invalid/future excluded
            p_1h = collect_live_diagnostics(Config(), env, runtime_dir=rt, hours=1.0)
            self.assertEqual(p_1h["requested_last"], 100)
            self.assertEqual(p_1h["requested_hours"], 1.0)
            self.assertEqual(p_1h["window_scan_limit"], DIAG_HOURS_SCAN_LIMIT)
            self.assertIs(p_1h["window_scan_truncated"], False)
            self.assertEqual([r["seq_id"] for r in p_1h["recent_results"]], [1, 3, 7, 8])
            self.assertEqual(p_1h["summary"]["total"], 4)

            # 4. --hours 1 --last 2 -> filter by time first, then take last 2
            p_1h_l2 = collect_live_diagnostics(Config(), env, runtime_dir=rt, hours=1.0, last=2)
            self.assertEqual(p_1h_l2["requested_last"], 2)
            self.assertEqual([r["seq_id"] for r in p_1h_l2["recent_results"]], [7, 8])

            # 5. Empty window -> specific window empty message (not legacy "recorded yet")
            p_empty = collect_live_diagnostics(Config(), env, runtime_dir=rt, hours=0.01)
            self.assertEqual(p_empty["recent_results"], [])
            self.assertEqual(p_empty["summary"]["total"], 0)
            md_empty = format_live_diagnostics_markdown(p_empty)
            self.assertIn("No utterance diagnostics recorded in the last `0.01h`", md_empty)
            self.assertNotIn("telemetry", md_empty.lower())

            # 6. Online --hours keeps IPC history capped at 20 while merging local 500 + live memory records
            seen_ipc_histories: list[int | None] = []
            live_mem_only = {
                "id": "r-mem-only",
                "seq_id": 9,
                "ts": now - 30.0,
                "ok": True,
                "mode": "general",
                "total_ms": 280,
            }
            live_dup = dict(rows[-1])

            def _fake_probe_online(_rt, *, timeout_sec=1.5, history=None):
                del timeout_sec
                seen_ipc_histories.append(history)
                return {
                    "ok": True,
                    "pid": 8888,
                    "state": "idle",
                    "version": "0.36.4",
                    "pending_count": 0,
                    "shim_ok": True,
                    "recent_results": [live_dup, live_mem_only],
                }

            with mock.patch("agent_voice_input.diagnose.probe_daemon_status", side_effect=_fake_probe_online):
                p_online = collect_live_diagnostics(Config(), env, runtime_dir=rt, hours=1.0)
            self.assertEqual(seen_ipc_histories, [DIAG_HOURS_ONLINE_IPC_LIMIT])
            self.assertLessEqual(seen_ipc_histories[0], 20)  # type: ignore[arg-type]
            self.assertEqual([r["seq_id"] for r in p_online["recent_results"]], [1, 3, 7, 8, 9])

            # 7. parse_diag_ts platform OverflowError/OSError on extreme timestamp is skipped safely
            with mock.patch(
                "agent_voice_input.diagnose.parse_diag_ts",
                side_effect=lambda v: (_ for _ in ()).throw(OverflowError("extreme")) if v == "extreme" else now - 60.0,
            ):
                from agent_voice_input.diagnose import _filter_records_by_hours

                kept = _filter_records_by_hours(
                    [{"seq_id": 1, "ts": "extreme"}, {"seq_id": 2, "ts": "ok"}],
                    hours=1.0,
                    now_ts=now,
                )
            self.assertEqual([r["seq_id"] for r in kept], [2])

            # 8. 500-record scan limit sets window_scan_truncated=True in JSON & Markdown note
            rt_big = root / "rt_big"
            rt_big.mkdir(mode=0o700)
            lines_505 = [
                json.dumps(
                    {
                        "id": f"big-{i}",
                        "seq_id": i,
                        "ts": now - 600.0 + (i * 0.5),
                        "ok": True,
                        "mode": "general",
                        "total_ms": 150,
                    }
                )
                for i in range(1, 506)
            ]
            (rt_big / DIAG_FILENAME).write_text("\n".join(lines_505) + "\n", encoding="utf-8")
            p_trunc = collect_live_diagnostics(Config(), env, runtime_dir=rt_big, hours=2.0)
            self.assertIs(p_trunc["window_scan_truncated"], True)
            self.assertEqual(len(p_trunc["recent_results"]), 100)
            self.assertEqual(p_trunc["recent_results"][0]["seq_id"], 406)
            self.assertEqual(p_trunc["recent_results"][-1]["seq_id"], 505)
            md_trunc = format_live_diagnostics_markdown(p_trunc)
            self.assertIn("bounded limit of `500`", md_trunc)
            self.assertIn("window=`2h`", md_trunc)
            self.assertNotIn("telemetry", md_trunc.lower())
            self.assertNotIn("遥测", md_trunc)

            # 9. CLI `diagnose --hours 1 --last 2 --json` + compat wrapper diagnose_live.py
            buf_cli = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(buf_cli):
                rc_cli = cli_mod.main(["--config", str(cfg_file), "diagnose", "--hours", "1", "--last", "2", "--json"])
            self.assertEqual(rc_cli, 0)
            cli_data = json.loads(buf_cli.getvalue())
            self.assertEqual(cli_data["requested_hours"], 1.0)
            self.assertEqual([r["seq_id"] for r in cli_data["recent_results"]], [7, 8])

            diag_script = Path(__file__).resolve().parents[1] / ".agents" / "skills" / "voice-eval" / "scripts" / "diagnose_live.py"
            if diag_script.is_file():
                spec = importlib.util.spec_from_file_location("avi_diagnose_live_hours_test", diag_script)
                assert spec is not None and spec.loader is not None
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                buf_script = io.StringIO()
                with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(buf_script):
                    rc_scr = mod.main(["--config", str(cfg_file), "--runtime-dir", str(rt), "--hours", "1", "--last", "2", "--json"])
                self.assertEqual(rc_scr, 0)
                scr_data = json.loads(buf_script.getvalue())
                self.assertEqual(scr_data["requested_hours"], 1.0)
                self.assertEqual([r["seq_id"] for r in scr_data["recent_results"]], [7, 8])

    def test_diagnose_restart_cmd_unified_for_code_drift_and_daemon_warning(self) -> None:
        from contextlib import redirect_stdout
        import io
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.config import compute_config_signature, resolve_config_source_path

        with tempfile.TemporaryDirectory(prefix="avi-diag-restart-cmd-") as td:
            root = Path(td)
            home = root / "home"
            home.mkdir(mode=0o700)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            cfg_file = root / "custom.toml"
            cfg_file.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            default_cfg = home / "config.toml"
            default_cfg.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_HOME": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
            }
            orig_custom_sig = compute_config_signature(str(cfg_file), env)
            orig_custom_path = resolve_config_source_path(str(cfg_file), env)
            orig_def_sig = compute_config_signature(None, env)
            orig_def_path = resolve_config_source_path(None, env)

            # Mutate both configs so config_drift triggers alongside code_drift
            cfg_file.write_text('[refiner]\nprovider = "off"\n[audio]\ntail_drain_sec = 0.25\n', encoding="utf-8")
            default_cfg.write_text('[refiner]\nprovider = "off"\n[audio]\ntail_drain_sec = 0.25\n', encoding="utf-8")

            # 1. Explicit --config + code drift + config drift -> both lines use `restart --config <path>`
            online_both_drift = {
                "ok": True,
                "pid": 7777,
                "state": "idle",
                "version": "0.0.1",
                "pending_count": 0,
                "shim_ok": True,
                "config_sig": orig_custom_sig,
                "config_path": orig_custom_path,
                "recent_results": [],
            }
            buf_both = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.diagnose.probe_daemon_status", return_value=online_both_drift),
                redirect_stdout(buf_both),
            ):
                rc_both = cli_mod.main(["--config", str(cfg_file), "diagnose"])
            self.assertEqual(rc_both, 0)
            md_both = buf_both.getvalue()
            code_drift_lines = [ln for ln in md_both.splitlines() if ln.startswith("- Version/Code Drift: ")]
            self.assertEqual(len(code_drift_lines), 1)
            self.assertTrue(
                code_drift_lines[0].endswith(" — run `agent-voice-input restart --config <path>`"),
                code_drift_lines[0],
            )
            self.assertIn(
                "- Config Drift: `config.toml/.env changed since daemon start` — run `agent-voice-input restart --config <path>`",
                md_both,
            )
            self.assertNotIn("`agent-voice-input restart`", md_both)
            self.assertNotIn(str(cfg_file), md_both)

            # 2. Explicit --config + unresponsive daemon -> Daemon Warning uses `restart --config <path>`
            unresponsive_status = {
                "ok": False,
                "pid": 7777,
                "state": "unresponsive",
                "error": "control socket timed out",
            }
            buf_unresp = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("agent_voice_input.diagnose.probe_daemon_status", return_value=unresponsive_status),
                redirect_stdout(buf_unresp),
            ):
                rc_unresp = cli_mod.main(["--config", str(cfg_file), "diagnose"])
            self.assertEqual(rc_unresp, 0)
            md_unresp = buf_unresp.getvalue()
            self.assertIn("- Daemon: `UNRESPONSIVE`", md_unresp)
            self.assertIn(
                "- Daemon Warning: `control socket timed out` (try `agent-voice-input restart --config <path>`)",
                md_unresp,
            )
            self.assertNotIn("`agent-voice-input restart`", md_unresp)
            self.assertNotIn(str(cfg_file), md_unresp)

            # 3. Default config preserves plain `agent-voice-input restart` for code drift, config drift, and daemon warning
            online_def_both = {
                **online_both_drift,
                "config_sig": orig_def_sig,
                "config_path": orig_def_path,
            }
            buf_def_both = io.StringIO()
            buf_def_unresp = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True):
                with (
                    mock.patch("agent_voice_input.diagnose.probe_daemon_status", return_value=online_def_both),
                    redirect_stdout(buf_def_both),
                ):
                    rc_def_both = cli_mod.main(["diagnose"])
                with (
                    mock.patch("agent_voice_input.diagnose.probe_daemon_status", return_value=unresponsive_status),
                    redirect_stdout(buf_def_unresp),
                ):
                    rc_def_unresp = cli_mod.main(["diagnose"])
            self.assertEqual(rc_def_both, 0)
            self.assertEqual(rc_def_unresp, 0)
            md_def_both = buf_def_both.getvalue()
            def_code_drift_lines = [ln for ln in md_def_both.splitlines() if ln.startswith("- Version/Code Drift: ")]
            self.assertEqual(len(def_code_drift_lines), 1)
            self.assertTrue(
                def_code_drift_lines[0].endswith(" — run `agent-voice-input restart`"),
                def_code_drift_lines[0],
            )
            self.assertIn(
                "- Config Drift: `config.toml/.env changed since daemon start` — run `agent-voice-input restart`",
                md_def_both,
            )
            self.assertNotIn("--config <path>", md_def_both)
            md_def_unresp = buf_def_unresp.getvalue()
            self.assertIn(
                "- Daemon Warning: `control socket timed out` (try `agent-voice-input restart`)",
                md_def_unresp,
            )
            self.assertNotIn("--config <path>", md_def_unresp)


class TestDiagnoseSparseFastAndSessionInitReport(unittest.TestCase):
    def test_allowlist_flags_summary_markdown_14_cols_and_status_history_unchanged(self) -> None:
        from agent_voice_input.cli import _format_last_result_brief
        from agent_voice_input.diagnose import (
            diagnose_record_flags,
            format_live_diagnostics_markdown,
            summarize_diag_records,
        )

        # 1. Allowlist + sanitize + backward compat
        self.assertIn("refiner_fast", _DIAG_BOOL_FIELDS)
        self.assertIn("refiner_session_init_ms", _DIAG_NUMERIC_FIELDS)
        clean = _sanitize_diag_record(
            {
                "seq_id": 1,
                "ok": True,
                "refiner_fast": True,
                "refiner_session_init_ms": 380,
                "refine_ms": 2400,
                "refine_init_ms": 0,
            },
            lambda s: s,
        )
        self.assertIs(clean["refiner_fast"], True)
        self.assertEqual(clean["refiner_session_init_ms"], 380)

        clean_bad = _sanitize_diag_record(
            {"refiner_fast": "true", "refiner_session_init_ms": True},
            lambda s: s,
        )
        self.assertNotIn("refiner_fast", clean_bad)
        self.assertNotIn("refiner_session_init_ms", clean_bad)

        # Legacy records without either field sanitize cleanly
        legacy = _sanitize_diag_record({"seq_id": 2, "ok": True, "refine_ms": 500}, lambda s: s)
        self.assertNotIn("refiner_fast", legacy)
        self.assertNotIn("refiner_session_init_ms", legacy)

        # 2. Zero new diag_flags (no FAST, no COLD_SESS; COLD_INIT stays strictly refine_init_ms >= 250)
        flags_no_cold = diagnose_record_flags(
            {
                "ok": True,
                "pasted": True,
                "mode": "general",
                "refine_init_ms": 0,
                "refiner_session_init_ms": 950,
                "refiner_fast": True,
                "refine_ms": 1500,
                "asr_ms": 500,
            },
            is_first_for_session=True,
        )
        self.assertEqual(flags_no_cold, [])
        flags_cold = diagnose_record_flags(
            {
                "ok": True,
                "pasted": True,
                "mode": "general",
                "refine_init_ms": 260,
                "refine_ms": 1500,
                "asr_ms": 500,
            },
            is_first_for_session=True,
        )
        self.assertIn("COLD_INIT", flags_cold)

        # 3. summarize_diag_records counts only ok_recs with refiner_fast is True
        recs_with_fast = [
            {
                "seq_id": 1,
                "ts": "2026-12-31T10:00:00+08:00",
                "ok": True,
                "pasted": True,
                "session_tag": "codex:aaa",
                "raw_audio_sec": 3.0,
                "voiced_audio_sec": 2.5,
                "sync_ms": 10,
                "asr_ms": 600,
                "refine_init_ms": 0,
                "refine_ms": 2400,
                "refiner_session_init_ms": 380,
                "refiner_fast": True,
                "deliver_ms": 40,
                "total_ms": 3050,
                "diag_flags": [],
            },
            {
                "seq_id": 2,
                "ts": "2026-12-31T10:01:00+08:00",
                "ok": True,
                "pasted": True,
                "session_tag": "codex:aaa",
                "raw_audio_sec": 3.0,
                "voiced_audio_sec": 2.5,
                "sync_ms": 10,
                "asr_ms": 600,
                "refine_init_ms": 0,
                "refine_ms": 2400,
                "refiner_lock_wait_ms": 120,
                "refiner_session_init_ms": 380,
                "refiner_fast": True,
                "deliver_ms": 40,
                "total_ms": 3050,
                "diag_flags": [],
            },
            {
                "seq_id": 3,
                "ts": "2026-12-31T10:02:00+08:00",
                "ok": True,
                "pasted": True,
                "session_tag": "codex:aaa",
                "raw_audio_sec": 3.0,
                "voiced_audio_sec": 2.5,
                "sync_ms": 10,
                "asr_ms": 900,
                "refine_init_ms": 0,
                "refine_ms": 0,
                "refiner_fallback": "single_hop_passthrough",
                "refiner_lock_wait_ms": 90,
                "refiner_session_init_ms": 310,
                "deliver_ms": 40,
                "total_ms": 950,
                "diag_flags": [],
            },
            {
                "seq_id": 4,
                "ts": "2026-12-31T10:03:00+08:00",
                "ok": False,
                "skipped_reason": "empty_asr",
                "session_tag": "codex:aaa",
                "refiner_fast": True,
                "diag_flags": ["SKIP(empty_asr)"],
            },
        ]
        stats_fast = summarize_diag_records(recs_with_fast)
        self.assertEqual(stats_fast["ok_count"], 3)
        self.assertEqual(stats_fast["refiner_fast_count"], 2)

        payload_base = {
            "version": "0.36.4",
            "diag_elapsed_ms": 12,
            "daemon": {
                "online": True,
                "state": "idle",
                "pid": 123,
                "pending_count": 0,
                "shim_ok": True,
                "version": "0.36.4",
                "build_id": "abcdef012345",
                "asr_provider": "openrouter",
                "asr_model": "stt",
                "refiner_provider": "codex-cli",
                "refiner_model": "gpt-6.1-terra",
                "refiner_effort": "low",
            },
            "pipeline": {"summary": "Stage 1 -> Stage 2"},
            "session_match": {"matched": False},
            "storage": {"diag_kb": 1.0, "failed_audio_count": 0},
            "requested_last": 10,
            "summary": stats_fast,
            "recent_results": recs_with_fast,
        }
        md_fast = format_live_diagnostics_markdown(payload_base)
        # Strictly 14 columns preserved
        header_line = next(ln for ln in md_fast.splitlines() if ln.startswith("| Seq |"))
        self.assertEqual(len([c for c in header_line.split("|")[1:-1]]), 14)
        # Recent Stats appends `, fast=\`2/3\`` only when > 0
        self.assertIn(", fast=`2/3`):", md_fast)
        # Wait Breakdown does NOT include session_init
        wait_lines = [ln for ln in md_fast.splitlines() if ln.startswith("- Wait Breakdown:")]
        self.assertEqual(len(wait_lines), 1)
        self.assertNotIn("sess", wait_lines[0].lower())
        # Refine cell formatting: sess only, lock+sess, and single-hop refine_ms==0 omits (incl. ...)
        self.assertIn("| 2400 (incl. sess 380) |", md_fast)
        self.assertIn("| 2400 (incl. lock 120, sess 380) |", md_fast)
        self.assertIn("| 900 | 0 | 0 | 40 |", md_fast)
        self.assertNotIn("| 0 (incl. sess", md_fast)
        self.assertNotIn("| 0 (incl. lock", md_fast)

        # When refiner_fast_count == 0, Recent Stats omits fast= completely
        recs_no_fast = [{k: v for k, v in r.items() if k != "refiner_fast"} for r in recs_with_fast[:1]]
        stats_no_fast = summarize_diag_records(recs_no_fast)
        self.assertEqual(stats_no_fast["refiner_fast_count"], 0)
        md_no_fast = format_live_diagnostics_markdown(
            {**payload_base, "summary": stats_no_fast, "recent_results": recs_no_fast}
        )
        self.assertNotIn("fast=", md_no_fast)

        # 4. status --history brief formatter unchanged by new diag fields
        brief_plain = _format_last_result_brief(
            {
                "seq_id": 1,
                "ok": True,
                "pasted": True,
                "total_ms": 1500,
                "asr_ms": 500,
                "refine_ms": 900,
                "refiner_provider": "codex-cli",
                "refiner_model": "gpt-6.1-terra",
            }
        )
        brief_with_new = _format_last_result_brief(
            {
                "seq_id": 1,
                "ok": True,
                "pasted": True,
                "total_ms": 1500,
                "asr_ms": 500,
                "refine_ms": 900,
                "refiner_provider": "codex-cli",
                "refiner_model": "gpt-6.1-terra",
                "refiner_fast": True,
                "refiner_session_init_ms": 380,
            }
        )
        self.assertEqual(brief_plain, brief_with_new)

    def test_sanitize_diag_record_preserves_sparse_deferred_armed_bool(self) -> None:
        from agent_voice_input.diagnose import _DIAG_BOOL_FIELDS, _sanitize_diag_record

        self.assertIn("deferred_armed", _DIAG_BOOL_FIELDS)
        clean_armed = _sanitize_diag_record(
            {"seq_id": 1, "ok": True, "pasted": False, "clipboard": True, "deferred_armed": True},
            lambda s: s,
        )
        self.assertIs(clean_armed.get("deferred_armed"), True)
        clean_unarmed = _sanitize_diag_record(
            {"seq_id": 2, "ok": True, "pasted": False, "clipboard": True},
            lambda s: s,
        )
        self.assertNotIn("deferred_armed", clean_unarmed)
        clean_bad_type = _sanitize_diag_record(
            {"seq_id": 3, "ok": True, "deferred_armed": "yes"},
            lambda s: s,
        )
        self.assertNotIn("deferred_armed", clean_bad_type)

    def test_diagnose_inline_hotword_reason_guidance_covers_all_codes_and_preserves_json_and_history(
        self,
    ) -> None:
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.config import Config
        from agent_voice_input.control_ipc import append_diag_record
        from agent_voice_input.diagnose import (
            _INLINE_HOTWORD_REASON_GUIDANCE,
            SessionTracker,
            collect_live_diagnostics,
            format_live_diagnostics_markdown,
        )
        from agent_voice_input.inline_hotwords import INLINE_HOTWORD_REASON_CODES

        # 1. Exhaustive 1:1 coverage of every whitelisted reason code (Chinese guidance + CLI commands, zero telemetry wording)
        self.assertEqual(set(_INLINE_HOTWORD_REASON_GUIDANCE.keys()), set(INLINE_HOTWORD_REASON_CODES))
        for code, msg in _INLINE_HOTWORD_REASON_GUIDANCE.items():
            self.assertIsInstance(msg, str)
            self.assertTrue(msg.strip(), code)
            self.assertNotIn("\n", msg, code)
            self.assertNotIn("telemetry", msg.lower(), code)
            self.assertNotIn("遥测", msg, code)
            self.assertTrue(
                any("\u4e00" <= ch <= "\u9fff" for ch in msg),
                f"reason {code!r} must include Chinese guidance: {msg!r}",
            )
        for cli_code in (
            "duplicate",
            "ungrounded",
            "not_found",
            "protected",
            "suppressed",
            "suppress_unreadable",
            "conflict",
            "short_ascii_alias",
            "self_alias",
            "entry_limit",
            "max_aliases",
            "lock_busy",
            "write_error",
            "invalid_term",
            "invalid_alias",
        ):
            self.assertIn("agent-voice-input hotwords", _INLINE_HOTWORD_REASON_GUIDANCE[cli_code], cli_code)

        # 1b. Specific CLI accuracy & non-overclaiming assertions (P1-6 + P2-3)
        # invalid_term / invalid_alias: distinguish read-only check from write commands (never treat `add` as syntax check)
        inv_term_msg = _INLINE_HOTWORD_REASON_GUIDANCE["invalid_term"]
        self.assertIn("agent-voice-input hotwords check", inv_term_msg)
        self.assertIn("只读", inv_term_msg)
        self.assertIn("写入修改", inv_term_msg)
        self.assertNotIn("verify syntax", inv_term_msg.lower())

        inv_alias_msg = _INLINE_HOTWORD_REASON_GUIDANCE["invalid_alias"]
        self.assertIn("agent-voice-input hotwords check <term>", inv_alias_msg)
        self.assertIn("只读", inv_alias_msg)
        self.assertIn("写入修改", inv_alias_msg)
        self.assertNotIn("verify syntax", inv_alias_msg.lower())

        # suppressed: direct users to `hotwords check <term>` (not `hotwords list`, which only lists personal.txt)
        sup_msg = _INLINE_HOTWORD_REASON_GUIDANCE["suppressed"]
        self.assertIn("agent-voice-input hotwords check <term>", sup_msg)
        self.assertNotIn("hotwords list", sup_msg)

        # protected: clearly distinguish `--pin` (unpin only), manual `# keep` edit, and explicit whole-term removal
        prot_msg = _INLINE_HOTWORD_REASON_GUIDANCE["protected"]
        self.assertIn("agent-voice-input hotwords remove <term> --pin", prot_msg)
        self.assertIn("保留词条", prot_msg)
        self.assertIn("# keep", prot_msg)
        self.assertIn("agent-voice-input hotwords path", prot_msg)
        self.assertIn("`agent-voice-input hotwords remove <term>`", prot_msg)

        # protocol_literal_in_draft / invalid_op / secret_blocked: scoped accurately to rejected op / this write
        proto_msg = _INLINE_HOTWORD_REASON_GUIDANCE["protocol_literal_in_draft"]
        self.assertIn("本次内联热词写入", proto_msg)
        self.assertNotIn("verbatim", proto_msg.lower())
        self.assertNotIn("逐字保留", proto_msg)

        inv_op_msg = _INLINE_HOTWORD_REASON_GUIDANCE["invalid_op"]
        self.assertIn("该被拒操作", inv_op_msg)

        sec_msg = _INLINE_HOTWORD_REASON_GUIDANCE["secret_blocked"]
        self.assertIn("本次", sec_msg)
        self.assertNotIn("never stored", sec_msg.lower())
        self.assertNotIn("永不", sec_msg)

        # 2. End-to-end collect_live_diagnostics + Markdown rendering emits per-code guidance without plaintext leaks
        with tempfile.TemporaryDirectory(prefix="avi-diag-hw-guide-") as td:
            home = Path(td)
            app_dir = home / ".agent-voice-input"
            rt = home / "rt"
            app_dir.mkdir(mode=0o700)
            rt.mkdir(mode=0o700)
            env = {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "LOCALAPPDATA": str(home),
                "APPDATA": str(home),
                "AGENT_VOICE_INPUT_HOME": str(app_dir),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AGENT_VOICE_INPUT_CONFIG": "",
            }
            append_diag_record(
                rt,
                {
                    "ts": 1700010000.0,
                    "seq_id": 1,
                    "ok": True,
                    "mode": "general",
                    "delivery_status": "inline_command",
                    "asr_ms": 200,
                    "refine_ms": 300,
                    "total_ms": 520,
                    "inline_hotwords_kind": "pure_command",
                    "inline_hotwords_ops": 2,
                    "inline_hotwords_changed": False,
                    "inline_hotword_reasons": ["duplicate", "ungrounded", "SecretPlaintextHotword"],
                },
            )
            append_diag_record(
                rt,
                {
                    "ts": 1700010010.0,
                    "seq_id": 2,
                    "ok": True,
                    "mode": "general",
                    "delivery_status": "inline_command",
                    "asr_ms": 210,
                    "refine_ms": 310,
                    "total_ms": 540,
                    "inline_hotwords_kind": "pure_command",
                    "inline_hotwords_ops": 3,
                    "inline_hotwords_changed": False,
                    "inline_hotword_reasons": [
                        "duplicate",
                        "not_found",
                        "protected",
                        "suppressed",
                        "conflict",
                        "short_ascii_alias",
                        "folded_remove_add",
                    ],
                },
            )
            with mock.patch.object(SessionTracker, "sync_session", return_value=None) as sync_mock:
                payload = collect_live_diagnostics(Config(), env, runtime_dir=rt, last=10)
            sync_mock.assert_called_once()
            self.assertEqual(payload["session_match"], {"matched": False})
            # JSON contract unchanged: reason counts remain plain enum->int map with zero explanation fields added
            self.assertEqual(
                payload["summary"]["inline_hotword_reason_counts"],
                {
                    "duplicate": 2,
                    "ungrounded": 1,
                    "not_found": 1,
                    "protected": 1,
                    "suppressed": 1,
                    "conflict": 1,
                    "short_ascii_alias": 1,
                    "folded_remove_add": 1,
                },
            )
            self.assertNotIn("inline_hotword_reason_guidance", payload["summary"])
            self.assertNotIn("SecretPlaintextHotword", json.dumps(payload, ensure_ascii=False))

            md = format_live_diagnostics_markdown(payload)
            self.assertIn(
                "- Inline Hotwords: `2` utterance(s), parsed_ops=`5`, changed=`0`, "
                "reasons=(`duplicate=2`, `conflict=1`, `folded_remove_add=1`, `not_found=1`, "
                "`protected=1`, `short_ascii_alias=1`, `suppressed=1`, `ungrounded=1`)",
                md,
            )
            # Explanations appear in deterministic count-desc, code-asc order
            dup_idx = md.index("  - `duplicate`: ")
            conf_idx = md.index("  - `conflict`: ")
            ungr_idx = md.index("  - `ungrounded`: ")
            self.assertLess(dup_idx, conf_idx)
            self.assertLess(conf_idx, ungr_idx)
            self.assertIn(f"  - `suppressed`: {_INLINE_HOTWORD_REASON_GUIDANCE['suppressed']}", md)
            self.assertIn(f"  - `protected`: {_INLINE_HOTWORD_REASON_GUIDANCE['protected']}", md)
            self.assertNotIn("SecretPlaintextHotword", md)

            # status --history stays compact single line with raw enum codes only
            brief = cli_mod._format_last_result_brief(payload["recent_results"][0])
            self.assertNotIn("\n", brief)
            self.assertEqual(
                brief,
                "#1 ok inline_command 520ms hw_reasons=duplicate,ungrounded",
            )

        # Zero reason codes -> no explanation sub-bullets emitted
        clean_md = format_live_diagnostics_markdown(
            {
                "version": "0.36.4",
                "diag_elapsed_ms": 1,
                "requested_last": 1,
                "daemon": {
                    "online": False,
                    "state": "stopped",
                    "pid": None,
                    "pending_count": 0,
                    "shim_ok": None,
                    "asr_provider": "openrouter",
                    "asr_model": "stt",
                    "refiner_provider": "agy",
                    "refiner_model": "gemini-4-hydrogen",
                    "refiner_effort": "low",
                },
                "pipeline": {},
                "summary": {
                    "total": 1,
                    "ok_count": 1,
                    "failed_or_skipped": 0,
                    "fallback_count": 0,
                    "inline_hotwords_records": 1,
                    "inline_hotwords_ops_total": 1,
                    "inline_hotwords_changed_count": 1,
                    "inline_hotword_reason_counts": {},
                },
                "session_match": {"matched": False},
                "storage": {"diag_kb": 0.1, "failed_audio_count": 0, "newest_failed_at": ""},
                "recent_results": [{"seq_id": 1, "session_tag": "none", "diag_flags": []}],
                "daemon_log_tail": "",
            }
        )
        self.assertIn("- Inline Hotwords: `1` utterance(s), parsed_ops=`1`, changed=`1`", clean_md)
        self.assertNotIn("  - `", clean_md)

    def test_diagnose_inline_hotword_guidance_commands_parse_with_real_cli_parser(self) -> None:
        import contextlib
        import io
        import re
        import shlex
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.diagnose import _INLINE_HOTWORD_REASON_GUIDANCE

        parser = cli_mod._build_parser()
        cmd_re = re.compile(r"`([^`]+)`")
        total_cmds = 0

        for code, msg in _INLINE_HOTWORD_REASON_GUIDANCE.items():
            cmds = cmd_re.findall(msg)
            outside = cmd_re.sub("", msg)
            self.assertNotIn(
                "agent-voice-input",
                outside,
                f"{code}: command mention outside backticks: {outside!r}",
            )
            self.assertNotIn(
                "hotwords",
                outside,
                f"{code}: bare hotwords command outside backticks: {outside!r}",
            )
            for raw_cmd in cmds:
                total_cmds += 1
                self.assertTrue(
                    raw_cmd.startswith("agent-voice-input hotwords "),
                    f"{code}: command must start with 'agent-voice-input hotwords ': {raw_cmd!r}",
                )
                filled = raw_cmd.replace("<term>", "DemoTerm").replace("<alias>", "DemoAlias")
                self.assertNotIn("<", filled, f"{code}: unknown placeholder in {filled!r}")
                self.assertNotIn(">", filled, f"{code}: unknown placeholder in {filled!r}")
                tokens = shlex.split(filled)
                self.assertEqual(tokens[0], "agent-voice-input", f"{code}: {raw_cmd!r}")
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    try:
                        parsed = parser.parse_args(tokens[1:])
                    except SystemExit as exc:
                        self.fail(
                            f"{code}: command {raw_cmd!r} failed _build_parser().parse_args "
                            f"(exit={exc.code}, stderr={err_buf.getvalue()!r})"
                        )
                self.assertEqual(parsed.subcmd, "hotwords", f"{code}: {raw_cmd!r}")
                self.assertIn(
                    parsed.hotwords_action,
                    ("path", "list", "add", "remove", "check"),
                    f"{code}: {raw_cmd!r}",
                )
                if parsed.hotwords_action in ("add", "remove"):
                    self.assertTrue(parsed.terms, f"{code}: {raw_cmd!r} missing required terms")
                    self.assertTrue(
                        all(t == "DemoTerm" for t in parsed.terms),
                        f"{code}: {raw_cmd!r} positional terms must use <term>",
                    )
                    if parsed.alias:
                        self.assertEqual(
                            len(parsed.terms),
                            1,
                            f"{code}: {raw_cmd!r} with --alias must specify exactly 1 canonical <term>",
                        )
                        self.assertEqual(
                            parsed.alias,
                            ["DemoAlias"] * len(parsed.alias),
                            f"{code}: {raw_cmd!r} --alias value must be <alias>",
                        )

        self.assertGreaterEqual(total_cmds, 40)

    def test_cli_diagnose_non_utf8_stdout_cp1252_and_ascii_exit_zero(self) -> None:
        import contextlib
        import io
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.config import Config
        from agent_voice_input.control_ipc import append_diag_record
        from agent_voice_input.diagnose import SessionTracker, run_diagnose_command

        with tempfile.TemporaryDirectory(prefix="avi-diag-nonutf8-") as td:
            home = Path(td)
            app_dir = home / ".agent-voice-input"
            rt = home / "rt"
            app_dir.mkdir(mode=0o700)
            rt.mkdir(mode=0o700)
            cfg_file = app_dir / "config.toml"
            cfg_file.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            # Long daemon.log line forces U+2026 ellipsis in daemon_log_tail (exercises non-ASCII in --json too)
            (rt / "daemon.log").write_text(
                f"2027-01-02 10:00:00 INFO 中文日志诊断行 {'x' * 260}\n",
                encoding="utf-8",
            )
            append_diag_record(
                rt,
                {
                    "ts": 1700020000.0,
                    "seq_id": 1,
                    "ok": True,
                    "mode": "general",
                    "delivery_status": "inline_command",
                    "raw_audio_sec": 3.0,
                    "voiced_audio_sec": 2.4,
                    "silence_trimmed_sec": 0.4,
                    "asr_ms": 200,
                    "refine_ms": 300,
                    "total_ms": 520,
                    "inline_hotwords_kind": "pure_command",
                    "inline_hotwords_ops": 3,
                    "inline_hotwords_changed": False,
                    "inline_hotword_reasons": ["duplicate", "protected", "ungrounded"],
                },
            )
            base_env = {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "LOCALAPPDATA": str(home),
                "APPDATA": str(home),
                "AGENT_VOICE_INPUT_HOME": str(app_dir),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AGENT_VOICE_INPUT_CONFIG": "",
            }

            for enc in ("cp1252", "ascii", "utf-8"):
                with self.subTest(encoding=enc):
                    env_enc = {**base_env, "PYTHONIOENCODING": enc}

                    # 1) Markdown output via full CLI entrypoint (`cli.main(["diagnose"])`)
                    raw_out = io.BytesIO()
                    raw_err = io.BytesIO()
                    wrap_out = io.TextIOWrapper(raw_out, encoding=enc, errors="strict")
                    wrap_err = io.TextIOWrapper(raw_err, encoding=enc, errors="strict")
                    try:
                        with (
                            mock.patch.dict(os.environ, env_enc, clear=True),
                            mock.patch.object(SessionTracker, "sync_session", return_value=None),
                            contextlib.redirect_stdout(wrap_out),
                            contextlib.redirect_stderr(wrap_err),
                        ):
                            rc_md = cli_mod.main(["--config", str(cfg_file), "diagnose"])
                        wrap_out.flush()
                        wrap_err.flush()
                    finally:
                        wrap_out.detach()
                        wrap_err.detach()

                    self.assertEqual(rc_md, 0, raw_err.getvalue())
                    self.assertEqual(raw_err.getvalue(), b"")
                    md_bytes = raw_out.getvalue()
                    self.assertGreater(len(md_bytes), 0)
                    md_text = md_bytes.decode("utf-8")
                    self.assertIn("# `agent-voice-input` Live Diagnostics", md_text)
                    self.assertIn("- Daemon: `STOPPED`", md_text)
                    self.assertIn("- Inline Hotwords:", md_text)
                    self.assertIn("## Recent Utterances", md_text)
                    self.assertIn("  - `duplicate`: ", md_text)
                    self.assertIn("  - `protected`: ", md_text)
                    self.assertIn("  - `ungrounded`: ", md_text)
                    self.assertIn("词条或别名已存在于 personal.txt", md_text)
                    self.assertIn("无法通过语音删除", md_text)

                    # 2) JSON output via full CLI entrypoint (`cli.main(["diagnose", "--json"])`)
                    raw_j_out = io.BytesIO()
                    raw_j_err = io.BytesIO()
                    wrap_j_out = io.TextIOWrapper(raw_j_out, encoding=enc, errors="strict")
                    wrap_j_err = io.TextIOWrapper(raw_j_err, encoding=enc, errors="strict")
                    try:
                        with (
                            mock.patch.dict(os.environ, env_enc, clear=True),
                            mock.patch.object(SessionTracker, "sync_session", return_value=None),
                            contextlib.redirect_stdout(wrap_j_out),
                            contextlib.redirect_stderr(wrap_j_err),
                        ):
                            rc_json = cli_mod.main(["--config", str(cfg_file), "diagnose", "--json"])
                        wrap_j_out.flush()
                        wrap_j_err.flush()
                    finally:
                        wrap_j_out.detach()
                        wrap_j_err.detach()

                    self.assertEqual(rc_json, 0, raw_j_err.getvalue())
                    self.assertEqual(raw_j_err.getvalue(), b"")
                    json_bytes = raw_j_out.getvalue()
                    self.assertGreater(len(json_bytes), 0)
                    if enc != "utf-8":
                        self.assertTrue(json_bytes.isascii(), json_bytes[:200])
                    parsed = json.loads(json_bytes.decode(enc))
                    self.assertEqual(
                        parsed["summary"]["inline_hotword_reason_counts"],
                        {"duplicate": 1, "protected": 1, "ungrounded": 1},
                    )
                    self.assertNotIn("inline_hotword_reason_guidance", parsed["summary"])
                    self.assertIn("中文日志诊断行", parsed["daemon_log_tail"])

            # 3) Direct run_diagnose_command fallback when stdout has NO .buffer and rejects non-ASCII
            class _StrictAsciiTextOnlyStream:
                encoding = "ascii"

                def __init__(self) -> None:
                    self.chunks: list[str] = []

                def write(self, s: str) -> int:
                    s.encode("ascii", errors="strict")
                    self.chunks.append(s)
                    return len(s)

                def flush(self) -> None:
                    pass

            text_only = _StrictAsciiTextOnlyStream()
            with (
                mock.patch.object(SessionTracker, "sync_session", return_value=None),
                contextlib.redirect_stdout(text_only),  # type: ignore[type-var]
            ):
                rc_direct = run_diagnose_command(
                    Config(config_path=str(cfg_file)),
                    base_env,
                    runtime_dir=str(rt),
                    as_json=False,
                )
            self.assertEqual(rc_direct, 0)
            fallback_out = "".join(text_only.chunks)
            self.assertTrue(fallback_out.isascii())
            self.assertIn("# `agent-voice-input` Live Diagnostics", fallback_out)
            self.assertIn("- Inline Hotwords:", fallback_out)
            self.assertIn("  - `duplicate`: ", fallback_out)
            self.assertIn("`agent-voice-input hotwords check <term>`", fallback_out)

    def test_single_hop_status_and_doctor_note_inline_hotwords_disabled(self) -> None:
        from agent_voice_input import cli as cli_mod
        from agent_voice_input import cli_common, cli_doctor
        from agent_voice_input.config import (
            AsrConfig,
            Config,
            RefinerConfig,
            explain_pipeline_selection,
            resolve_credentials,
        )

        # 1. status human formatting (_format_status_human / _format_pipeline_rows) for codex-cli & agy single-hop
        for prov, mod in (("codex-cli", "gpt-6.3-astra"), ("agy", "gemini-helium")):
            pipe = {
                "asr": {
                    "provider": prov,
                    "model": mod,
                    "effort": "low",
                    "single_hop": True,
                    "ready": True,
                },
                "refiner": {
                    "configured_provider": "auto",
                    "provider": prov,
                    "bypassed": True,
                    "ready": False,
                },
            }
            rows = cli_common._format_pipeline_rows(pipe, include_effort=True)
            ref_rows = [r for r in rows if r.startswith("Refiner")]
            self.assertEqual(len(ref_rows), 1)
            self.assertIn("bypassed (single-hop ASR; inline voice hotwords disabled)", ref_rows[0])

            status_lines = cli_mod._format_status_human(
                {"ok": True, "pid": 42, "state": "idle", "pipeline": pipe}
            )
            self.assertTrue(
                any(
                    ln.startswith("Refiner")
                    and "bypassed (single-hop ASR; inline voice hotwords disabled)" in ln
                    for ln in status_lines
                ),
                status_lines,
            )

        # 2. doctor refiner check for codex-cli, agy, and cloud single-hop passthrough
        with tempfile.TemporaryDirectory(prefix="avi-doc-sh-ihw-") as td:
            rt = Path(td)
            for prov, expected_sub in (
                ("codex-cli", "[refiner]   bypassed (single-hop codex-cli audio passthrough; inline voice hotwords disabled)"),
                ("agy", "[refiner]   bypassed (single-hop agy audio passthrough; inline voice hotwords disabled)"),
                ("gemini", "[refiner]   bypassed (single-hop ASR passthrough; inline voice hotwords disabled; set refiner.force_on_single_hop=true to run"),
            ):
                env = {"GEMINI_API_KEY": "sk-gem-test-1234"} if prov == "gemini" else {}
                cfg = Config(asr=AsrConfig(provider=prov), refiner=RefinerConfig(provider="auto"))
                creds = resolve_credentials(cfg, env)
                pipe = {
                    "asr": {"provider": prov, "model": "m", "single_hop": True, "ready": True, "reason": "ok"},
                    "refiner": {
                        "configured_provider": "auto",
                        "provider": "off",
                        "model": "",
                        "bypassed": True,
                        "ready": False,
                        "reason": "bypassed (single-hop ASR passthrough)",
                    },
                    "summary": f"ASR {prov}/m (ok) -> Refiner bypassed (single-hop ASR)",
                }
                st = cli_doctor._DoctorState(
                    cfg=cfg,
                    creds=creds,
                    env=env,
                    rt_dir=rt,
                    as_json=True,
                    all_secrets=tuple(creds.all_secret_values()),
                    eff_asr=prov,
                    asr_is_single_hop=True,
                    pipeline=pipe,
                )
                cli_doctor._doctor_check_refiner(st)
                joined = "\n".join(st.lines_out)
                self.assertIn(expected_sub, joined, prov)
                # Structured JSON pipeline summary contract remains unchanged
                self.assertIn("Refiner bypassed (single-hop ASR)", st.pipeline["summary"])

        # Cloud explain_pipeline_selection summary contract unchanged
        env_gem = {"GEMINI_API_KEY": "sk-gem-test-1234"}
        cfg_gem = Config(asr=AsrConfig(provider="gemini"), refiner=RefinerConfig(provider="auto"))
        sel = explain_pipeline_selection(cfg_gem, resolve_credentials(cfg_gem, env_gem), env_gem)
        self.assertIn("Refiner bypassed (single-hop ASR)", sel["summary"])


if __name__ == "__main__":
    unittest.main()
