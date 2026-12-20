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
        for k in ("rec_start_ms", "startup_first_byte_ms", "startup_deadzone_ms"):
            self.assertIn(k, _DIAG_NUMERIC_FIELDS)
        self.assertIn("startup_nonzero_timeout", _DIAG_BOOL_FIELDS)

        raw = {
            "seq_id": 5,
            "ok": True,
            "rec_start_ms": 612,
            "startup_first_byte_ms": 180,
            "startup_deadzone_ms": 420,
            "startup_nonzero_timeout": True,
            "unknown_secret_field": "must_be_dropped",
        }
        clean = _sanitize_diag_record(raw, lambda s: s)
        self.assertEqual(clean["rec_start_ms"], 612)
        self.assertEqual(clean["startup_first_byte_ms"], 180)
        self.assertEqual(clean["startup_deadzone_ms"], 420)
        self.assertIs(clean["startup_nonzero_timeout"], True)
        self.assertNotIn("unknown_secret_field", clean)

        # Reject invalid types (bool for numeric, non-bool for bool)
        bad = {
            "rec_start_ms": True,
            "startup_first_byte_ms": "180",
            "startup_deadzone_ms": False,
            "startup_nonzero_timeout": 1,
        }
        clean_bad = _sanitize_diag_record(bad, lambda s: s)
        self.assertNotIn("rec_start_ms", clean_bad)
        self.assertNotIn("startup_first_byte_ms", clean_bad)
        self.assertNotIn("startup_deadzone_ms", clean_bad)
        self.assertNotIn("startup_nonzero_timeout", clean_bad)

    def test_build_pipeline_summary_sparse_startup_fields(self) -> None:
        res = PipelineResult(seq_id=1, ok=True, audio_source="avfoundation", final_text="hi")
        s_normal = build_pipeline_summary(
            1,
            res,
            rec_start_ms=480,
            startup_first_byte_ms=120,
            startup_deadzone_ms=0,
            startup_nonzero_timeout=False,
        )
        self.assertEqual(s_normal["rec_start_ms"], 480)
        self.assertEqual(s_normal["startup_first_byte_ms"], 120)
        self.assertEqual(s_normal["startup_deadzone_ms"], 0)
        self.assertNotIn("startup_nonzero_timeout", s_normal)

        s_timeout = build_pipeline_summary(
            2,
            res,
            rec_start_ms=1350,
            startup_first_byte_ms=140,
            startup_deadzone_ms=None,
            startup_nonzero_timeout=True,
        )
        self.assertEqual(s_timeout["rec_start_ms"], 1350)
        self.assertEqual(s_timeout["startup_first_byte_ms"], 140)
        self.assertNotIn("startup_deadzone_ms", s_timeout)
        self.assertIs(s_timeout["startup_nonzero_timeout"], True)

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
                version="0.27.4",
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


if __name__ == "__main__":
    unittest.main()
