"""Unit tests for v0.19.1 OOBE polish (A1–A9 + B1)."""
from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import wave

from agent_voice_input import __version__, cli as cli_mod
from agent_voice_input import cli_run as cli_run_mod
from agent_voice_input import cli_setup as cli_setup_mod
from agent_voice_input import cli_common as cli_common_mod
from agent_voice_input import cli_doctor as cli_doctor_mod
from agent_voice_input import cli_ping as cli_ping_mod
from agent_voice_input import config as cfg_mod
from agent_voice_input import control_ipc as ipc_mod
from agent_voice_input import daemon as daemon_mod
from agent_voice_input import daemon_pipeline as dp_mod
from agent_voice_input import hud as hud_mod
from agent_voice_input.asr_base import BaseAsrProvider
from agent_voice_input.llm_common import AsrResult
from agent_voice_input.audio_proc import list_failed_audios
from agent_voice_input.config import (
    AsrConfig,
    Config,
    HotkeyConfig,
    RefinerConfig,
    UiConfig,
    compute_config_signature,
    find_invalid_credential_reason,
    is_template_placeholder_value,
    parse_env_text,
)
from agent_voice_input.daemon import VoiceInputDaemon
from agent_voice_input.http_transport import HttpRequest, HttpResponse
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome
from agent_voice_input.session_ctx import SessionTracker

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_wav_bytes(duration_sec: float, *, amplitude: int = 8000, rate: int = 16000) -> bytes:
    n = max(1, int(round(duration_sec * rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        # Alternating high/low non-zero tone for voiced audio, or zeros for silence
        if amplitude > 0:
            frames = bytearray()
            for i in range(n):
                val = amplitude if (i // 16) % 2 == 0 else -amplitude
                frames.extend(struct.pack("<h", val))
            wf.writeframes(bytes(frames))
        else:
            wf.writeframes(b"\x00\x00" * n)
    return buf.getvalue()


class _RecordingFakePlatform:
    def __init__(self, wav_bytes: bytes | None = None, *, lang: str = "zh") -> None:
        self.wav_bytes = wav_bytes if wav_bytes is not None else _make_wav_bytes(1.0)
        self.start_count = 0
        self.cancel_count = 0
        self.hud_calls: list[dict[str, object]] = []
        self.beeps: list[str] = []
        self._lang = lang

    def get_ui_language(self) -> str:
        return self._lang

    def get_foreground_window(self) -> ForegroundWindow:
        return ForegroundWindow(hwnd=1, process="Ghostty", title="codex")

    def start_recording(self, runtime_dir: Path, **kwargs: object) -> None:
        _ = runtime_dir, kwargs
        self.start_count += 1

    def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
        return self.wav_bytes, "fake"

    def cancel_recording(self) -> None:
        self.cancel_count += 1

    def deliver_text(self, text: str, origin: ForegroundWindow, **kwargs: object) -> PasteOutcome:
        _ = text, origin, kwargs
        return PasteOutcome(pasted=True, clipboard=False, reason="ok")

    def hud(self, state: str, **kwargs: object) -> None:
        self.hud_calls.append({"state": state, **kwargs})

    def beep(self, kind: str) -> None:
        self.beeps.append(kind)

    def close(self, *, deadline: float | None = None) -> None:
        pass


class _StaticAsr(BaseAsrProvider):
    provider_name = "dashscope"

    def __init__(self, text: str = "ok", exc: Exception | None = None) -> None:
        self._text = text
        self._exc = exc

    def transcribe(self, audio_bytes: bytes, **kwargs: object) -> AsrResult:
        _ = audio_bytes, kwargs
        if self._exc is not None:
            raise self._exc
        return AsrResult(text=self._text, provider="dashscope", model="qwen3-asr-flash", latency_ms=10)


class TestA1IdleHoldCancelHint(unittest.TestCase):
    def test_idle_hold_cancel_emits_bilingual_rate_limited_hint_and_respects_yield_and_ptt(self) -> None:
        self.assertIn('trigger_mode="ptt"', hud_mod.format_tap_mode_hint_hud_text("zh"))
        self.assertIn('trigger_mode="ptt"', hud_mod.format_tap_mode_hint_hud_text("en"))
        self.assertIn("短按", hud_mod.format_tap_mode_hint_hud_text("zh"))
        self.assertIn("Tap to start/stop", hud_mod.format_tap_mode_hint_hud_text("en"))

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            tracker = SessionTracker(home_dir=Path(td) / "empty", runtime_dir=rt, env={"HOME": td})
            now = [100.0]
            plat = _RecordingFakePlatform(lang="zh")
            cfg = Config(
                hotkey=HotkeyConfig(
                    debounce_ms=0,
                    trigger_mode="tap_toggle",
                    yield_remote_desktop=True,
                    ignore_apps=("ignored.exe",),
                ),
                refiner=RefinerConfig(provider="off"),
                ui=UiConfig(language="zh"),
            )
            d = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_StaticAsr(),
                tracker=tracker,
                clock_fn=lambda: now[0],
            )
            try:
                # Yielded remote desktop & ignored app must NOT emit hint or consume quota
                d._on_platform_event({"event": "hold_cancel", "process": "mstsc.exe", "title": "RDP"})
                d._on_platform_event({"event": "hold_cancel", "process": "ignored.exe", "title": "App"})
                self.assertEqual(plat.hud_calls, [])
                self.assertEqual(plat.start_count, 0)

                # First normal idle hold_cancel -> emits zh hint toast
                d._on_platform_event({"event": "hold_cancel", "process": "Ghostty", "title": "term"})
                self.assertEqual(len(plat.hud_calls), 1)
                self.assertEqual(plat.hud_calls[0]["state"], "empty")
                self.assertEqual(plat.hud_calls[0]["text"], hud_mod.format_tap_mode_hint_hud_text("zh"))
                self.assertEqual(plat.beeps, [])

                # Within 60s cooldown -> suppressed
                now[0] += 30.0
                d._on_platform_event({"event": "hold_cancel", "process": "Ghostty", "title": "term"})
                self.assertEqual(len(plat.hud_calls), 1)

                # After 60s cooldown -> 2nd and 3rd emit; 4th is capped
                now[0] += 35.0
                d._on_platform_event({"event": "hold_cancel", "process": "Ghostty", "title": "term"})
                now[0] += 65.0
                d._on_platform_event({"event": "hold_cancel", "process": "Ghostty", "title": "term"})
                now[0] += 65.0
                d._on_platform_event({"event": "hold_cancel", "process": "Ghostty", "title": "term"})
                self.assertEqual(len(plat.hud_calls), 3)

                # Active recording hold_cancel still cancels normally
                self.assertTrue(d.handle_trigger("toggle", from_hotkey=True)["ok"])
                d._on_platform_event({"event": "hold_cancel", "process": "Ghostty", "title": "term"})
                self.assertEqual(d.state, "idle")
                self.assertEqual(plat.cancel_count, 1)
                self.assertEqual(plat.hud_calls[-1]["state"], "cancelled")
            finally:
                d.close()

            # PTT mode must NEVER show idle tap_toggle hint
            plat_ptt = _RecordingFakePlatform(lang="en")
            cfg_ptt = Config(
                hotkey=HotkeyConfig(debounce_ms=0, trigger_mode="ptt"),
                refiner=RefinerConfig(provider="off"),
                ui=UiConfig(language="en"),
            )
            d_ptt = VoiceInputDaemon(
                cfg_ptt,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat_ptt,
                asr_provider=_StaticAsr(),
                tracker=tracker,
                clock_fn=lambda: 500.0,
            )
            try:
                d_ptt._on_platform_event({"event": "hold_cancel", "process": "Ghostty", "title": "term"})
                self.assertEqual(plat_ptt.hud_calls, [])
            finally:
                d_ptt.close()


class TestA2DoctorShimAndStatusDrift(unittest.TestCase):
    def test_doctor_flags_degraded_shim_and_macos_missing_input_monitoring(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            cfg_file = Path(td) / "custom.toml"
            home.mkdir()
            rt.mkdir()
            cfg_file.write_text('[hotkey]\nkey = "F13"\n', encoding="utf-8")
            secret = "sk-unit-secret-shim-99999"
            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": secret,
            }
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="off"),
                hotkey=HotkeyConfig(key="F13"),
                config_path=str(cfg_file),
            )
            mac_ok = {
                "avfoundation_ok": True,
                "configured_audio_device": "default",
                "audio_devices": ["Built-in Mic"],
                "pbcopy_ok": True,
                "tmux_active": False,
                "swiftc_ok": True,
                "swiftc_bin": "/usr/bin/swiftc",
                "mac_shim_ok": True,
                "mac_shim_bin": "/tmp/mac_shim",
                "caller_mic_auth": "authorized",
                "caller_has_graphic_session": True,
                "caller_is_remote_session": False,
                "permissions_hint": "ok",
                "ax_trusted": True,
                "listen_event_access": True,
                "fg_process": "Ghostty",
                "fg_title": "codex",
            }
            cur_sig = compute_config_signature(cfg.config_path, env)
            cur_path = cfg_mod.resolve_config_source_path(cfg.config_path, env)

            # Case 1: shim_ok=False with secret inside shim_error -> FAIL, redacted, no Ready, keeps --config
            dst_degraded = {
                "ok": True,
                "pid": 1234,
                "state": "idle",
                "version": cli_mod.__version__,
                "build_id": ipc_mod.compute_package_build_id(),
                "config_sig": cur_sig,
                "config_path": cur_path,
                "shim_ok": False,
                "shim_error": f"bridge failed with {secret}",
                "pipeline": {"asr": {"ready": True}},
            }
            out_txt = io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.platform_macos.probe_macos_host", return_value=mac_ok),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=dst_degraded),
                mock.patch("sys.stdout", out_txt),
            ):
                rc = cli_doctor_mod._cmd_doctor(cfg, env, config_arg=str(cfg_file))
            self.assertEqual(rc, 1)
            txt = out_txt.getvalue()
            self.assertNotIn(secret, txt)
            self.assertIn("FAIL native hotkey/HUD bridge unavailable", txt)
            self.assertNotIn("Ready — daemon is running", txt)
            self.assertIn("restart --config", txt)

            out_json = io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.platform_macos.probe_macos_host", return_value=mac_ok),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=dst_degraded),
                mock.patch("sys.stdout", out_json),
            ):
                cli_doctor_mod._cmd_doctor(cfg, env, as_json=True, config_arg=str(cfg_file))
            rep = json.loads(out_json.getvalue())
            self.assertFalse(rep["ok"])
            self.assertIs(rep["daemon"]["shim_ok"], False)
            self.assertNotIn(secret, rep["daemon"]["shim_error"])

            # Case 2: macOS non-modifier hotkey + missing Input Monitoring & AX -> no Ready
            mac_no_im = {**mac_ok, "listen_event_access": False, "ax_trusted": False}
            dst_ok = {**dst_degraded, "shim_ok": True, "shim_error": ""}
            out_im = io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.platform_macos.probe_macos_host", return_value=mac_no_im),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=dst_ok),
                mock.patch("sys.stdout", out_im),
            ):
                rc_im = cli_doctor_mod._cmd_doctor(cfg, env, config_arg=str(cfg_file))
            self.assertEqual(rc_im, 0)
            im_txt = out_im.getvalue()
            self.assertNotIn("Ready — daemon is running", im_txt)
            self.assertIn("Input Monitoring", im_txt)
            self.assertIn("restart --config", im_txt)

    def test_status_reports_config_drift_in_json_and_human_preserving_config_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "home"
            rt = Path(td) / "rt"
            app_home.mkdir()
            rt.mkdir()
            cfg_file = Path(td) / "alt.toml"
            cfg_file.write_text('[hotkey]\nkey = "RControl"\n', encoding="utf-8")
            env_file = app_home / ".env"
            env_file.write_text('DASHSCOPE_API_KEY="sk-unit-status-0001"\n', encoding="utf-8")

            base_env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
            }
            old_sig = compute_config_signature(str(cfg_file), base_env)
            cfg_path_canon = cfg_mod.resolve_config_source_path(str(cfg_file), base_env)

            # Modify .env so signature drifts
            env_file.write_text('DASHSCOPE_API_KEY="sk-unit-status-0002-longer"\n', encoding="utf-8")

            fake_resp = {
                "ok": True,
                "pid": 4321,
                "state": "idle",
                "version": cli_mod.__version__,
                "build_id": ipc_mod.compute_package_build_id(),
                "config_sig": old_sig,
                "config_path": cfg_path_canon,
                "shim_ok": True,
            }

            with (
                mock.patch.dict(os.environ, base_env, clear=True),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=dict(fake_resp)),
            ):
                out_json = io.StringIO()
                with mock.patch("sys.stdout", out_json):
                    rc_j = cli_mod.main(["status", "--config", str(cfg_file), "--json"])
                self.assertEqual(rc_j, 0)
                obj = json.loads(out_json.getvalue())
                self.assertTrue(obj["config_drift"])
                self.assertIn("changed since daemon start", obj["config_drift_reason"])

                out_human = io.StringIO()
                with mock.patch("sys.stdout", out_human):
                    rc_h = cli_mod.main(["status", "--config", str(cfg_file)])
                self.assertEqual(rc_h, 0)
                htxt = out_human.getvalue()
                self.assertIn("Notice", htxt)
                self.assertIn("changed since daemon start", htxt)
                self.assertIn("restart --config", htxt)

            # Matching signature -> config_drift=False
            new_sig = compute_config_signature(str(cfg_file), base_env)
            fake_clean = {**fake_resp, "config_sig": new_sig}
            with (
                mock.patch.dict(os.environ, base_env, clear=True),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=dict(fake_clean)),
            ):
                out_ok = io.StringIO()
                with mock.patch("sys.stdout", out_ok):
                    cli_mod.main(["status", "--config", str(cfg_file), "--json"])
                obj_ok = json.loads(out_ok.getvalue())
                self.assertFalse(obj_ok["config_drift"])
                self.assertEqual(obj_ok["config_drift_reason"], "")


class TestA3PathAGuardrails(unittest.TestCase):
    def test_detect_sandbox_env_and_nonblocking_start_warnings(self) -> None:
        self.assertIsNone(cli_run_mod._detect_sandbox_env({}))
        self.assertIsNone(cli_run_mod._detect_sandbox_env({"CODEX_SANDBOX": "danger-full-access"}))
        self.assertIsNone(cli_run_mod._detect_sandbox_env({"CLAUDE_CODE_SANDBOX": "0"}))
        self.assertEqual(cli_run_mod._detect_sandbox_env({"CODEX_SANDBOX": "seatbelt"}), "CODEX_SANDBOX")
        self.assertEqual(
            cli_run_mod._detect_sandbox_env({"CODEX_SANDBOX_NETWORK_DISABLED": "1"}),
            "CODEX_SANDBOX_NETWORK_DISABLED",
        )
        self.assertEqual(
            cli_run_mod._detect_sandbox_env({"CLAUDE_CODE_SANDBOX": "1"}),
            "CLAUDE_CODE_SANDBOX",
        )

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "TERM_PROGRAM": "cursor",
                "CODEX_SANDBOX": "seatbelt",
                "DASHSCOPE_API_KEY": "sk-unit-sandbox-001",
            }
            cfg = Config(asr=AsrConfig(provider="dashscope"), refiner=RefinerConfig(provider="off"))
            args = argparse.Namespace(config=None)
            fake_proc = mock.MagicMock()
            fake_proc.poll.return_value = None
            fake_proc.pid = 7777
            fake_pf = cli_run_mod._MacosGuiPreflight(
                checked=True,
                shim_bin="/tmp/mac_shim",
                compile_err="",
                sc_ok=True,
                sc_json={"audio_status": {"has_graphic_session": True, "mic_auth": "authorized"}, "ax_trusted": True},
                sc_err="",
                blocked_non_gui=False,
                block_error="",
            )
            err_buf = io.StringIO()
            out_buf = io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch("subprocess.Popen", return_value=fake_proc),
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    return_value={"ok": True, "pid": 7777, "state": "idle", "shim_ok": True},
                ),
                mock.patch.object(cli_ping_mod, "_run_startup_preflight_ping", return_value=[]),
                mock.patch("sys.stderr", err_buf),
                mock.patch("sys.stdout", out_buf),
            ):
                rc = cli_run_mod._cmd_start(args, env, cfg=cfg, macos_preflight=fake_pf)
            self.assertEqual(rc, 0)
            err_txt = err_buf.getvalue()
            self.assertIn("desktop IDE integrated terminal", err_txt)
            self.assertIn("coding-agent sandbox detected (CODEX_SANDBOX)", err_txt)

        setup_md = (_REPO_ROOT / "docs" / "agent-setup.md").read_text(encoding="utf-8")
        self.assertIn("paste raw API keys into the chat box", setup_md)
        self.assertIn("desktop IDE integrated terminal", setup_md)
        self.assertIn("buffers `stderr` until exit", setup_md)
        self.assertIn("report three signals separately", setup_md)


class TestA4HotkeyPreflightAndAuthDrift(unittest.TestCase):
    def test_missing_or_placeholder_key_intercepts_before_recording_and_detects_drift(self) -> None:
        self.assertIn("restart", hud_mod.format_config_drift_hud_text(saved_for_retry=False, lang="zh"))
        self.assertIn("可重试", hud_mod.format_config_drift_hud_text(saved_for_retry=True, lang="zh"))
        self.assertIn("restart", hud_mod.format_config_drift_hud_text(saved_for_retry=False, lang="en"))
        self.assertIn("audio saved", hud_mod.format_config_drift_hud_text(saved_for_retry=True, lang="en"))
        self.assertIn(".env", hud_mod.format_missing_asr_key_hud_text("zh"))
        self.assertIn("Missing ASR API key", hud_mod.format_missing_asr_key_hud_text("en"))

        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "home"
            rt = Path(td) / "rt"
            app_home.mkdir()
            rt.mkdir()
            env_file = app_home / ".env"
            env_file.write_text("# empty\n", encoding="utf-8")
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
            }
            tracker = SessionTracker(home_dir=Path(td) / "empty", runtime_dir=rt, env=env)
            plat = _RecordingFakePlatform(lang="zh")
            cfg = Config(
                hotkey=HotkeyConfig(debounce_ms=0),
                refiner=RefinerConfig(provider="off"),
                ui=UiConfig(language="zh"),
            )
            d = VoiceInputDaemon(cfg, env=env, runtime_dir=rt, platform=plat, tracker=tracker)
            try:
                # 1) No Stage 1 key + unchanged .env -> immediate missing_asr_key HUD, 0 mic starts
                r1 = d.handle_trigger("toggle", from_hotkey=True)
                self.assertFalse(r1["ok"])
                self.assertEqual(r1["ignored"], "missing_asr_key")
                self.assertEqual(plat.start_count, 0)
                self.assertEqual(plat.hud_calls[-1]["text"], hud_mod.format_missing_asr_key_hud_text("zh"))

                # 2) User updates .env without restarting -> immediate config_drift HUD
                env_file.write_text('DASHSCOPE_API_KEY="sk-real-new-key-12345"\n', encoding="utf-8")
                r2 = d.handle_trigger("toggle", from_hotkey=True)
                self.assertFalse(r2["ok"])
                self.assertEqual(r2["ignored"], "config_drift")
                self.assertEqual(plat.start_count, 0)
                self.assertEqual(
                    plat.hud_calls[-1]["text"],
                    hud_mod.format_config_drift_hud_text(saved_for_retry=False, lang="zh"),
                )
            finally:
                d.close()

            # 3) Placeholder key in env is also treated as not ready
            env_ph = {**env, "DASHSCOPE_API_KEY": "sk-..."}
            plat_ph = _RecordingFakePlatform(lang="en")
            d_ph = VoiceInputDaemon(
                Config(hotkey=HotkeyConfig(debounce_ms=0), refiner=RefinerConfig(provider="off"), ui=UiConfig(language="en")),
                env=env_ph,
                runtime_dir=rt,
                platform=plat_ph,
                tracker=tracker,
            )
            try:
                r_ph = d_ph.handle_trigger("toggle", from_hotkey=True)
                self.assertFalse(r_ph["ok"])
                self.assertEqual(r_ph["ignored"], "missing_asr_key")
                self.assertEqual(plat_ph.hud_calls[-1]["text"], hud_mod.format_missing_asr_key_hud_text("en"))
            finally:
                d_ph.close()

    def test_working_daemon_does_not_block_recording_and_shows_drift_only_on_auth_or_quota_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "home"
            rt = Path(td) / "rt"
            app_home.mkdir()
            rt.mkdir()
            env_file = app_home / ".env"
            env_file.write_text('DASHSCOPE_API_KEY="sk-old-working-key-1"\n', encoding="utf-8")
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-old-working-key-1",
            }
            tracker = SessionTracker(home_dir=Path(td) / "empty", runtime_dir=rt, env=env)
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                hotkey=HotkeyConfig(debounce_ms=0),
                refiner=RefinerConfig(provider="off"),
                ui=UiConfig(language="zh"),
            )

            # Auth error + drifted .env -> recording is NOT blocked; commit HUD says config updated
            plat_auth = _RecordingFakePlatform(lang="zh")
            d_auth = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat_auth,
                asr_provider=_StaticAsr(exc=RuntimeError("dashscope HTTP 401 unauthorized")),
                tracker=tracker,
            )
            try:
                env_file.write_text('DASHSCOPE_API_KEY="sk-rotated-key-2222222"\n', encoding="utf-8")
                self.assertTrue(d_auth.handle_trigger("toggle", from_hotkey=True)["ok"])
                self.assertEqual(plat_auth.start_count, 1)
                self.assertTrue(d_auth.handle_trigger("toggle", from_hotkey=True)["ok"])
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if any(c["state"] == "error_retry" for c in plat_auth.hud_calls):
                        break
                    time.sleep(0.02)
                err_calls = [c for c in plat_auth.hud_calls if c["state"] == "error_retry"]
                self.assertTrue(err_calls)
                self.assertEqual(
                    err_calls[-1]["text"],
                    hud_mod.format_config_drift_hud_text(saved_for_retry=True, lang="zh"),
                )
            finally:
                d_auth.close()

            # Timeout error + drifted .env -> keeps timeout HUD (does not blame config drift)
            plat_to = _RecordingFakePlatform(lang="en")
            d_to = VoiceInputDaemon(
                Config(
                    asr=AsrConfig(provider="dashscope"),
                    hotkey=HotkeyConfig(debounce_ms=0),
                    refiner=RefinerConfig(provider="off"),
                    ui=UiConfig(language="en"),
                ),
                env=env,
                runtime_dir=rt,
                platform=plat_to,
                asr_provider=_StaticAsr(exc=RuntimeError("connection timed out")),
                tracker=tracker,
            )
            try:
                env_file.write_text('DASHSCOPE_API_KEY="sk-rotated-key-3333333333"\n', encoding="utf-8")
                self.assertTrue(d_to.handle_trigger("toggle", from_hotkey=True)["ok"])
                self.assertTrue(d_to.handle_trigger("toggle", from_hotkey=True)["ok"])
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if any(c["state"] == "error_retry" for c in plat_to.hud_calls):
                        break
                    time.sleep(0.02)
                err_calls = [c for c in plat_to.hud_calls if c["state"] == "error_retry"]
                self.assertTrue(err_calls)
                self.assertIn("timeout", str(err_calls[-1]["text"]).lower())
            finally:
                d_to.close()


class TestA5TooShortDistinction(unittest.TestCase):
    def test_too_short_emits_distinct_hud_and_once_message_without_stashing(self) -> None:
        self.assertIn("录音太短，请说完再结束", hud_mod.format_too_short_hud_text("zh"))
        self.assertIn("Too short — speak a bit longer", hud_mod.format_too_short_hud_text("en"))
        self.assertEqual(
            dp_mod.classify_skipped_commit_hud("too_short", recorder_lost=False, saved_audio=""),
            ("too_short", "empty", 0, "error"),
        )

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            tracker = SessionTracker(home_dir=Path(td) / "empty", runtime_dir=rt, env={"HOME": td})
            short_wav = _make_wav_bytes(0.12, amplitude=9000)
            plat = _RecordingFakePlatform(wav_bytes=short_wav, lang="zh")
            cfg = Config(
                hotkey=HotkeyConfig(debounce_ms=0),
                refiner=RefinerConfig(provider="off"),
                ui=UiConfig(language="zh"),
            )
            d = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_StaticAsr(),
                tracker=tracker,
            )
            try:
                self.assertTrue(d.handle_trigger("toggle", from_hotkey=True)["ok"])
                self.assertTrue(d.handle_trigger("toggle", from_hotkey=True)["ok"])
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if any(c["state"] == "empty" for c in plat.hud_calls):
                        break
                    time.sleep(0.02)
                empty_calls = [c for c in plat.hud_calls if c["state"] == "empty"]
                self.assertTrue(empty_calls)
                self.assertEqual(empty_calls[-1]["text"], hud_mod.format_too_short_hud_text("zh"))
                self.assertEqual(list_failed_audios(rt), [])
            finally:
                d.close()

            # `once --file <short_wav>` reports distinct too_short guidance
            wav_path = Path(td) / "short.wav"
            wav_path.write_bytes(short_wav)
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc = cli_run_mod._run_wav_or_live(
                    wav_file=wav_path,
                    audio_source="file",
                    duration=1.0,
                    dry_run=True,
                    title="codex",
                    cfg=Config(asr=AsrConfig(provider="dashscope"), refiner=RefinerConfig(provider="off")),
                    env={"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt), "DASHSCOPE_API_KEY": "sk-unit-short-1"},
                )
            self.assertEqual(rc, 1)
            self.assertIn("too_short", err_buf.getvalue())
            self.assertIn("recording too short", err_buf.getvalue())


class TestA6ZeroKeyCurlyQuotesAndInvalidCreds(unittest.TestCase):
    def test_parse_env_strips_paired_curly_quotes_only_and_invalid_cred_helper(self) -> None:
        parsed = parse_env_text(
            "\n".join(
                [
                    "A=\u201csk-paired-double\u201d",
                    "B=\u2018sk-paired-single\u2019 # trailing comment",
                    "C=\u201csk-unpaired-left",
                    "D=sk-unpaired-right\u201d",
                ]
            )
        )
        self.assertEqual(parsed["A"], "sk-paired-double")
        self.assertEqual(parsed["B"], "sk-paired-single")
        self.assertEqual(parsed["C"], "\u201csk-unpaired-left")
        self.assertEqual(parsed["D"], "sk-unpaired-right\u201d")

        self.assertIsNone(find_invalid_credential_reason(""))
        self.assertIsNone(find_invalid_credential_reason("sk-clean-ascii_123"))
        self.assertIn("non-ASCII", find_invalid_credential_reason("\u201csk-bad") or "")
        self.assertIn("non-ASCII", find_invalid_credential_reason("sk-bad\u200b") or "")
        self.assertIn("whitespace", find_invalid_credential_reason("sk-bad key") or "")
        self.assertTrue(is_template_placeholder_value("sk-..."))
        self.assertTrue(is_template_placeholder_value("<your-openrouter-api-key>"))
        self.assertFalse(is_template_placeholder_value("sk-real-value"))

    def test_env_templates_promote_openrouter_and_init_next_guides_new_users(self) -> None:
        ex_env = (_REPO_ROOT / "config.example.env").read_text(encoding="utf-8")
        self.assertLess(
            ex_env.index("OPENROUTER_API_KEY"),
            ex_env.index("Other Supported Stage 1 Providers"),
        )
        self.assertLess(
            cli_setup_mod._INIT_ENV_TEMPLATE.index("OPENROUTER_API_KEY"),
            cli_setup_mod._INIT_ENV_TEMPLATE.index("Other Supported Stage 1 Providers"),
        )

        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "avi"
            out_buf = io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_macos.check_macos_clt_ready", return_value=(True, "")),
                mock.patch("sys.stdout", out_buf),
            ):
                rc = cli_setup_mod._cmd_init(
                    env={"HOME": td, "AGENT_VOICE_INPUT_HOME": str(app_home), "PATH": ""},
                    home_dir=td,
                )
            self.assertEqual(rc, 0)
            txt = out_buf.getvalue()
            self.assertIn("remove leading #", txt)
            self.assertIn("nano ", txt)
            self.assertIn("TextEdit smart quotes", txt)
            self.assertIn("https://bailian.console.aliyun.com/", txt)
            self.assertIn("https://openrouter.ai/keys", txt)

    def test_invalid_non_ascii_or_whitespace_key_redacted_across_init_doctor_start_once(self) -> None:
        bad_secret = "\u201csk-secret-do-not-leak-999"
        with tempfile.TemporaryDirectory() as td:
            app_home = Path(td) / "avi"
            rt = Path(td) / "rt"
            app_home.mkdir()
            rt.mkdir()
            (app_home / ".env").write_text(f"DASHSCOPE_API_KEY={bad_secret}\n", encoding="utf-8")
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "PATH": "",
                "DASHSCOPE_API_KEY": bad_secret,
            }
            cfg = Config(asr=AsrConfig(provider="dashscope"), refiner=RefinerConfig(provider="off"))

            # 1) init
            out_init = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.stdout", out_init),
            ):
                cli_setup_mod._cmd_init(env=env, home_dir=td)
            self.assertIn("DASHSCOPE_API_KEY", out_init.getvalue())
            self.assertIn("non-ASCII", out_init.getvalue())
            self.assertNotIn(bad_secret, out_init.getvalue())

            # 2) doctor
            out_doc = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_doc),
            ):
                rc_doc = cli_doctor_mod._cmd_doctor(cfg, env)
            self.assertEqual(rc_doc, 1)
            self.assertIn("FAIL (INVALID KEY)", out_doc.getvalue())
            self.assertIn("non-ASCII", out_doc.getvalue())
            self.assertNotIn(bad_secret, out_doc.getvalue())

            # 3) once
            err_once = io.StringIO()
            with mock.patch("sys.stderr", err_once):
                rc_once = cli_run_mod._run_wav_or_live(
                    wav_file=None,
                    audio_source="live",
                    duration=1.0,
                    dry_run=True,
                    title=None,
                    cfg=cfg,
                    env=env,
                )
            self.assertEqual(rc_once, 1)
            self.assertIn("DASHSCOPE_API_KEY", err_once.getvalue())
            self.assertIn("non-ASCII", err_once.getvalue())
            self.assertNotIn(bad_secret, err_once.getvalue())

            # 4) start (warns clearly without leaking value)
            args = argparse.Namespace(config=None)
            fake_proc = mock.MagicMock()
            fake_proc.poll.return_value = None
            fake_proc.pid = 8888
            out_start = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", return_value=("ok", "")),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("subprocess.Popen", return_value=fake_proc),
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    return_value={"ok": True, "pid": 8888, "state": "idle", "shim_ok": True},
                ),
                mock.patch.object(cli_ping_mod, "_run_startup_preflight_ping", return_value=[]),
                mock.patch("sys.stdout", out_start),
            ):
                rc_st = cli_run_mod._cmd_start(args, {**env, "DISPLAY": ":0"}, cfg=cfg)
            self.assertEqual(rc_st, 0)
            self.assertIn("DASHSCOPE_API_KEY", out_start.getvalue())
            self.assertIn("non-ASCII", out_start.getvalue())
            self.assertNotIn(bad_secret, out_start.getvalue())


class TestA7InstallShAndA8PingAndDocs(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX-only: sh execution of install.sh")
    def test_install_sh_upgrade_path_persistence_and_failure_hints(self) -> None:
        script = _REPO_ROOT / "install.sh"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            uv_dir = root / "uvbin"
            uv_dir.mkdir()
            tool_bin = root / "toolbin"
            tool_bin.mkdir()
            fake_avi = tool_bin / "agent-voice-input"
            fake_avi.write_text("#!/bin/sh\necho 'agent-voice-input 0.19.1-test'\n", encoding="utf-8")
            fake_avi.chmod(0o755)

            fake_uv = uv_dir / "uv"
            fake_uv.write_text(
                f"#!/bin/sh\n"
                f'if [ "$1" = tool ] && [ "$2" = dir ]; then printf \'%s\\n\' "{tool_bin}"; exit 0; fi\n'
                f"exit 0\n",
                encoding="utf-8",
            )
            fake_uv.chmod(0o755)

            # 1) Fresh install with tool_bin absent from PATH -> persistent PATH + update-shell hint
            res_fresh = subprocess.run(
                ["sh", str(script)],
                env={"HOME": str(home), "PATH": f"{uv_dir}:/usr/bin:/bin"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_fresh.returncode, 0, res_fresh.stderr)
            self.assertIn("tool update-shell", res_fresh.stdout)
            self.assertIn("1. '", res_fresh.stdout)

            # 2) Existing config.toml -> Next steps switches to restart (or doctor on native linux)
            avi_home = root / "custom_home"
            avi_home.mkdir()
            (avi_home / "config.toml").write_text("[hotkey]\n", encoding="utf-8")
            res_upg = subprocess.run(
                ["sh", str(script)],
                env={
                    "HOME": str(home),
                    "AGENT_VOICE_INPUT_HOME": str(avi_home),
                    "PATH": f"{tool_bin}:{uv_dir}:/usr/bin:/bin",
                },
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_upg.returncode, 0, res_upg.stderr)
            self.assertIn("existing config detected", res_upg.stdout)
            if sys.platform == "darwin":
                self.assertIn("agent-voice-input restart", res_upg.stdout)

            # 3) uv tool install failure -> actionable proxy / mirror env hint on stderr
            fail_uv = uv_dir / "uv"
            fail_uv.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fail_uv.chmod(0o755)
            res_fail = subprocess.run(
                ["sh", str(script)],
                env={"HOME": str(home), "PATH": f"{uv_dir}:/usr/bin:/bin"},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertIn("HTTPS_PROXY", res_fail.stderr)
            self.assertIn("UV_DEFAULT_INDEX", res_fail.stderr)

        # Static contract check for Homebrew link in install.sh
        script_txt = script.read_text(encoding="utf-8")
        self.assertIn("https://brew.sh", script_txt)

    def test_doctor_ping_emits_timeout_and_quota_fix_hints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            rt.mkdir()
            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "OPENROUTER_API_KEY": "sk-or-unit-ping-001",
            }
            cfg = Config(asr=AsrConfig(provider="openrouter"), refiner=RefinerConfig(provider="off"))

            def _tx_timeout(req: HttpRequest) -> HttpResponse:
                _ = req
                raise TimeoutError("timed out connecting to openrouter.ai")

            out_to = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_to),
            ):
                rc_to = cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx_timeout)
            self.assertEqual(rc_to, 1)
            self.assertIn("HTTPS_PROXY", out_to.getvalue())

            def _tx_quota(req: HttpRequest) -> HttpResponse:
                _ = req
                return HttpResponse(429, {}, b'{"error":"insufficient quota"}')

            out_q = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_q),
            ):
                rc_q = cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx_quota)
            self.assertEqual(rc_q, 1)
            self.assertIn("quota/billing", out_q.getvalue())

    def test_docs_include_key_urls_cn_network_foldout_full_uninstall_and_safer_autostart(self) -> None:
        for fname in ("README.md", "README.zh-CN.md", "docs/providers.md", "docs/providers.zh-CN.md"):
            txt = (_REPO_ROOT / fname).read_text(encoding="utf-8")
            self.assertIn("https://bailian.console.aliyun.com/", txt, fname)
            self.assertIn("https://openrouter.ai/keys", txt, fname)

        for fname in ("README.zh-CN.md", "docs/guide.zh-CN.md"):
            txt = (_REPO_ROOT / fname).read_text(encoding="utf-8")
            self.assertIn("UV_DEFAULT_INDEX", txt, fname)
            self.assertIn("UV_PYTHON_INSTALL_MIRROR", txt, fname)

        for fname in ("docs/guide.md", "docs/guide.zh-CN.md", "docs/agent-setup.md"):
            txt = (_REPO_ROOT / fname).read_text(encoding="utf-8")
            self.assertIn("LOCALAPPDATA", txt, fname)

        self.assertIn(
            "docs/guide.md#auto-start-upgrade-uninstall--file-locations",
            (_REPO_ROOT / "README.md").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "docs/guide.zh-CN.md#随终端自启升级卸载与文件位置",
            (_REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8"),
        )

        for fname in ("README.md", "README.zh-CN.md", "docs/guide.md", "docs/guide.zh-CN.md", "docs/agent-setup.md"):
            txt = (_REPO_ROOT / fname).read_text(encoding="utf-8")
            self.assertIn("TMUX", txt, fname)
            self.assertIn("zed|Zed|trae|Trae|antigravity|Antigravity|kiro|Kiro", txt, fname)
            self.assertIn("agent-voice-input start >/dev/null 2>&1 &", txt, fname)


class TestColdReviewFixes(unittest.TestCase):
    def test_p1_1_loopback_openai_compatible_asr_not_blocked_by_hotkey_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            cfg = Config(
                asr=AsrConfig(
                    provider="openai-compatible",
                    base_url="http://127.0.0.1:8000/v1",
                ),
                hotkey=HotkeyConfig(debounce_ms=0),
                refiner=RefinerConfig(provider="off"),
                ui=UiConfig(language="en"),
            )
            # No key and pure-ASCII placeholder are both allowed for loopback ASR
            for oai_val in (None, "sk-..."):
                env = {"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}
                if oai_val is not None:
                    env["OPENAI_API_KEY"] = oai_val
                tracker = SessionTracker(home_dir=Path(td) / "empty", runtime_dir=rt, env=env)
                plat = _RecordingFakePlatform(lang="en")
                d = VoiceInputDaemon(cfg, env=env, runtime_dir=rt, platform=plat, tracker=tracker)
                try:
                    self.assertTrue(d._asr_key_ready)
                    self.assertTrue(d.active_pipeline["asr"]["ready"])
                    res = d.handle_trigger("toggle", from_hotkey=True)
                    self.assertTrue(res["ok"])
                    self.assertEqual(plat.start_count, 1)
                    d.handle_cancel()
                finally:
                    d.close()

            # Explicitly corrupted non-ASCII OPENAI_API_KEY blocks loopback to align with CLI
            env_bad = {
                "HOME": td,
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "OPENAI_API_KEY": "\u201csk-corrupted-loopback-key",
            }
            tracker_bad = SessionTracker(home_dir=Path(td) / "empty", runtime_dir=rt, env=env_bad)
            plat_bad = _RecordingFakePlatform(lang="en")
            d_bad = VoiceInputDaemon(cfg, env=env_bad, runtime_dir=rt, platform=plat_bad, tracker=tracker_bad)
            try:
                self.assertFalse(d_bad._asr_key_ready)
                self.assertFalse(d_bad.active_pipeline["asr"]["ready"])
                res_bad = d_bad.handle_trigger("toggle", from_hotkey=True)
                self.assertFalse(res_bad["ok"])
                self.assertEqual(res_bad["ignored"], "missing_asr_key")
                self.assertEqual(plat_bad.start_count, 0)
            finally:
                d_bad.close()

    def test_p1_2_corrupted_asr_key_marks_daemon_and_active_pipeline_unready(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "\u201csk-corrupted-key",
            }
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                hotkey=HotkeyConfig(debounce_ms=0),
                refiner=RefinerConfig(provider="off"),
                ui=UiConfig(language="en"),
            )
            tracker = SessionTracker(home_dir=Path(td) / "empty", runtime_dir=rt, env=env)
            plat = _RecordingFakePlatform(lang="en")
            d = VoiceInputDaemon(cfg, env=env, runtime_dir=rt, platform=plat, tracker=tracker)
            try:
                self.assertFalse(d._asr_key_ready)
                self.assertFalse(d.active_pipeline["asr"]["ready"])
                res = d.handle_trigger("toggle", from_hotkey=True)
                self.assertFalse(res["ok"])
                self.assertEqual(res["ignored"], "missing_asr_key")
                self.assertEqual(plat.start_count, 0)
            finally:
                d.close()

    def test_p2_3_symlink_loop_safe_and_stage1_only_drift_hud(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            a = Path(td) / "a"
            b = Path(td) / "b"
            if os.name != "nt":
                a.symlink_to(b)
                b.symlink_to(a)
                # Circular symlink must never raise OSError/RuntimeError on any Python version
                self.assertEqual(compute_config_signature(a, {"HOME": td}), "")
            else:
                try:
                    a.symlink_to(b)
                    b.symlink_to(a)
                except OSError:
                    pass
                else:
                    self.assertEqual(compute_config_signature(a, {"HOME": td}), "")
            with mock.patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop")):
                self.assertEqual(cfg_mod._normalize_sig_path(a), "")

            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            app_home = Path(td) / "home"
            app_home.mkdir()
            env_file = app_home / ".env"
            env_file.write_text('DASHSCOPE_API_KEY="sk-unit-p23-1"\n', encoding="utf-8")
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_HOME": str(app_home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-unit-p23-1",
            }
            tracker = SessionTracker(home_dir=Path(td) / "empty", runtime_dir=rt, env=env)

            from agent_voice_input.refiner_core import BaseRefiner

            class _Crashing401Refiner(BaseRefiner):
                provider_name = "deepseek"

                def refine(self, asr_input: object, **kwargs: object) -> object:
                    _ = asr_input, kwargs
                    raise RuntimeError("refiner HTTP 401 unauthorized")

            plat = _RecordingFakePlatform(lang="en")
            d = VoiceInputDaemon(
                Config(
                    asr=AsrConfig(provider="dashscope"),
                    hotkey=HotkeyConfig(debounce_ms=0),
                    refiner=RefinerConfig(provider="deepseek"),
                    ui=UiConfig(language="en"),
                ),
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=_StaticAsr(text="hello world"),
                refiner=_Crashing401Refiner(),
                tracker=tracker,
            )
            try:
                # _has_config_drifted swallows unexpected exceptions safely
                with mock.patch("agent_voice_input.daemon.compute_config_signature", side_effect=RuntimeError("boom")):
                    self.assertFalse(d._has_config_drifted())

                # Stage 1 succeeds (slot.st.asr_res is not None), Stage 2 raises 401 while .env drifted
                # -> MUST NOT emit Stage 1 config-drift copy
                env_file.write_text('DASHSCOPE_API_KEY="sk-unit-p23-222222"\n', encoding="utf-8")
                self.assertTrue(d.handle_trigger("toggle", from_hotkey=True)["ok"])
                self.assertTrue(d.handle_trigger("toggle", from_hotkey=True)["ok"])
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if any(c["state"] in ("error", "error_retry") for c in plat.hud_calls):
                        break
                    time.sleep(0.02)
                err_calls = [c for c in plat.hud_calls if c["state"] in ("error", "error_retry")]
                self.assertTrue(err_calls)
                self.assertNotIn("Config updated", str(err_calls[-1].get("text", "")))
            finally:
                d.close()

    def test_p2_4_idle_hold_cancel_respects_hotkey_scope_without_affecting_active_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            tracker = SessionTracker(home_dir=Path(td) / "empty", runtime_dir=rt, env={"HOME": td})
            plat = _RecordingFakePlatform(lang="en")
            cfg = Config(
                hotkey=HotkeyConfig(debounce_ms=0, trigger_mode="tap_toggle", scope="terminals"),
                refiner=RefinerConfig(provider="off"),
                ui=UiConfig(language="en"),
            )
            d = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_StaticAsr(),
                tracker=tracker,
                clock_fn=lambda: 100.0,
            )
            try:
                # Idle hold_cancel in non-terminal browser under scope="terminals" -> suppressed
                d._on_platform_event({"event": "hold_cancel", "process": "Google Chrome", "title": "Docs"})
                self.assertEqual(plat.hud_calls, [])
                self.assertEqual(d._idle_hold_hint_count, 0)

                # Idle hold_cancel in terminal -> emits hint
                d._on_platform_event({"event": "hold_cancel", "process": "WindowsTerminal", "title": "bash"})
                self.assertEqual(len(plat.hud_calls), 1)
                self.assertEqual(d._idle_hold_hint_count, 1)

                # Active recording started in terminal, focus moves to Chrome -> hold_cancel still cancels
                self.assertTrue(
                    d.handle_trigger(
                        "toggle",
                        ForegroundWindow(hwnd=1, process="WindowsTerminal", title="bash"),
                        from_hotkey=True,
                    )["ok"]
                )
                d._on_platform_event({"event": "hold_cancel", "process": "Google Chrome", "title": "Docs"})
                self.assertEqual(d.state, "idle")
                self.assertEqual(plat.cancel_count, 1)
            finally:
                d.close()

    def test_p2_5_desktop_ide_term_programs_parity(self) -> None:
        for ide in ("vscode", "Cursor", "Windsurf", "Zed", "Trae", "Antigravity", "Kiro"):
            self.assertTrue(
                cli_common_mod._is_desktop_ide_integrated_terminal({"TERM_PROGRAM": ide}),
                ide,
            )

    @unittest.skipIf(os.name == "nt", "POSIX-only: sh execution of install.sh")
    def test_p2_6_install_sh_respects_custom_agent_voice_input_home_on_fresh_install(self) -> None:
        script = _REPO_ROOT / "install.sh"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            custom_home = root / "my_avi_home"
            custom_home.mkdir()
            res_custom = subprocess.run(
                ["sh", str(script), "--dry-run"],
                env={"HOME": str(root), "AGENT_VOICE_INPUT_HOME": str(custom_home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_custom.returncode, 0, res_custom.stderr)
            self.assertIn(f"Edit {custom_home}/.env:", res_custom.stdout)

            res_default = subprocess.run(
                ["sh", str(script), "--dry-run"],
                env={"HOME": str(root), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res_default.returncode, 0, res_default.stderr)
            self.assertIn("Edit ~/.agent-voice-input/.env:", res_default.stdout)

    def test_p2_7_doctor_invalid_key_mentions_shell_env_and_filters_alternatives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            rt.mkdir()
            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "\u201csk-bad-primary",
                "DEEPSEEK_API_KEY": "\u201csk-bad-alt",
                "OPENAI_API_KEY": "sk-good-openai-12345",
            }
            cfg = Config(
                asr=AsrConfig(provider="auto"),
                refiner=RefinerConfig(provider="auto"),
            )
            out_json = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_json),
            ):
                rc = cli_doctor_mod._cmd_doctor(cfg, env, as_json=True)
            self.assertEqual(rc, 1)
            rep = json.loads(out_json.getvalue())
            self.assertNotIn("deepseek", rep["pipeline"]["asr"]["alternatives"])
            self.assertIn("openai", rep["pipeline"]["asr"]["alternatives"])
            self.assertTrue(any("or your shell environment" in fx for fx in rep["fixes"]))

    def test_r2_alternative_invalid_check_ignores_active_custom_api_key_env(self) -> None:
        env = {
            "MY_BAD_ASR_KEY": "\u201csk-corrupted-custom-asr",
            "MY_BAD_REF_KEY": "\u201csk-corrupted-custom-ref",
            "OPENAI_API_KEY": "sk-good-openai-12345",
            "DEEPSEEK_API_KEY": "sk-good-deepseek-12345",
        }
        cfg = Config(
            asr=AsrConfig(
                provider="openai-compatible",
                base_url="https://api.example.com/v1",
                api_key_env="MY_BAD_ASR_KEY",
            ),
            refiner=RefinerConfig(
                provider="openai-compatible",
                base_url="https://api.example.com/v1",
                api_key_env="MY_BAD_REF_KEY",
            ),
        )
        creds = cfg_mod.resolve_credentials(cfg, env)
        # Active stages DO report their custom api_key_env corruption
        asr_inv = cli_common_mod._stage_invalid_credential("asr", "openai-compatible", cfg, creds, env)
        ref_inv = cli_common_mod._stage_invalid_credential("refiner", "openai-compatible", cfg, creds, env)
        self.assertIsNotNone(asr_inv)
        self.assertEqual(asr_inv[0], "MY_BAD_ASR_KEY")
        self.assertIsNotNone(ref_inv)
        self.assertEqual(ref_inv[0], "MY_BAD_REF_KEY")
        # Healthy alternatives must NOT be marked invalid because of active custom api_key_env
        self.assertFalse(cli_doctor_mod._is_alternative_provider_invalid("asr", "openai", cfg, creds, env))
        self.assertFalse(cli_doctor_mod._is_alternative_provider_invalid("refiner", "deepseek", cfg, creds, env))

    def test_p2_8_openai_and_chatgpt_empty_body_429_triggers_quota_fix_not_unauthorized(self) -> None:
        from agent_voice_input.openai_oauth import REQUIRED_SCOPE, STORE_FILENAME, STORE_VERSION

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            rt.mkdir()
            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-unit-good-asr-1",
                "OPENAI_API_KEY": "sk-unit-good-openai-1",
            }
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="openai"),
            )

            def _tx(req: HttpRequest) -> HttpResponse:
                if "openai" in req.url:
                    return HttpResponse(429, {}, b"")
                return HttpResponse(200, {}, b'{"data":[{"id":"qwen3-asr-flash"}]}')

            out_buf = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_buf),
            ):
                rc = cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx)
            self.assertEqual(rc, 1)
            txt = out_buf.getvalue()
            self.assertNotIn("429, ", txt.split("unauthorized")[0] if "unauthorized" in txt else "")
            self.assertIn("unexpected HTTP status", txt)
            self.assertIn("quota/billing error for 'openai'", txt)

            # ChatGPT OAuth empty-body 429 -> ChatGPT subscription quota hint (not unauthorized)
            from tests._win_test_helpers import harden_private_path

            auth_dir = home / ".agent-voice-input" / "auth"
            auth_dir.mkdir(parents=True, mode=0o700)
            harden_private_path(auth_dir, is_dir=True)
            store_path = auth_dir / STORE_FILENAME
            store_path.write_text(
                json.dumps(
                    {
                        "version": STORE_VERSION,
                        "active_profile": "default",
                        "profiles": {
                            "default": {
                                "client_id": "oaiapp_429_test_1234",
                                "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                                "status": "connected",
                                "access_token": "oauth-429-tok",
                                "refresh_token": "rt-429-tok",
                                "token_type": "Bearer",
                                "scope": f"openid profile offline_access {REQUIRED_SCOPE}",
                                "expires_at": int(time.time()) + 3600,
                                "earliest_refresh_at": int(time.time()) + 1800,
                                "obtained_at": int(time.time()),
                                "refreshed_at": int(time.time()),
                                "account_sub": "sub-429",
                                "account_email": "alice@example.com",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            harden_private_path(store_path, is_dir=False)
            cfg_cg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="chatgpt"),
            )
            out_cg = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_cg),
            ):
                rc_cg = cli_doctor_mod._cmd_doctor(cfg_cg, env, ping=True, transport=_tx)
            self.assertEqual(rc_cg, 1)
            txt_cg = out_cg.getvalue()
            self.assertIn("ChatGPT subscription quota/limit reached", txt_cg)
            self.assertIn("https://chatgpt.com/settings/usage", txt_cg)


def _write_connected_chatgpt_oauth(app_home: Path, *, status: str = "connected") -> Path:
    from agent_voice_input.openai_oauth import REQUIRED_SCOPE, STORE_FILENAME, STORE_VERSION
    from tests._win_test_helpers import harden_private_path

    auth_dir = app_home / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    harden_private_path(auth_dir, is_dir=True)
    store_path = auth_dir / STORE_FILENAME
    store_path.write_text(
        json.dumps(
            {
                "version": STORE_VERSION,
                "active_profile": "default",
                "profiles": {
                    "default": {
                        "client_id": "oaiapp_agy_tip_1234",
                        "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                        "status": status,
                        "access_token": "oauth-tip-tok" if status == "connected" else "",
                        "refresh_token": "rt-tip-tok" if status == "connected" else "",
                        "token_type": "Bearer",
                        "scope": f"openid profile offline_access {REQUIRED_SCOPE}" if status == "connected" else "",
                        "expires_at": int(time.time()) + 3600 if status == "connected" else 0,
                        "earliest_refresh_at": int(time.time()) + 1800 if status == "connected" else 0,
                        "obtained_at": int(time.time()),
                        "refreshed_at": int(time.time()),
                        "account_sub": "sub-agy-tip",
                        "account_email": "alice@example.com",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    harden_private_path(store_path, is_dir=False)
    return auth_dir


def _make_fake_exec(directory: Path, name: str) -> Path:
    from tests._win_test_helpers import write_fake_exe_stub

    return write_fake_exe_stub(directory, name)


class AgyOptInTipCliTests(unittest.TestCase):
    """Offline tests for the zero-subprocess local-agy opt-in tip under refiner.provider = 'auto'."""

    def test_format_agy_opt_in_tip_matrix_and_zero_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            bin_dir = root / "bin"
            home.mkdir()
            _make_fake_exec(bin_dir, "agy")
            cfg_path = home / ".agent-voice-input" / "config.toml"

            def _base_env(**extra: str) -> dict[str, str]:
                env = {"HOME": str(home), "PATH": str(bin_dir)}
                env.update(extra)
                return env

            with (
                mock.patch("subprocess.run", side_effect=AssertionError("subprocess.run must not be called")),
                mock.patch("subprocess.Popen", side_effect=AssertionError("subprocess.Popen must not be called")),
            ):
                # Defensive None / malformed pipe inputs
                self.assertIsNone(cli_common_mod._format_agy_opt_in_tip(None, cfg=None, env=_base_env()))
                self.assertIsNone(cli_common_mod._format_agy_opt_in_tip({}, cfg=Config(), env=_base_env()))
                self.assertIsNone(cli_common_mod._format_agy_opt_in_tip({"refiner": "bad"}, cfg=Config(), env=_base_env()))

                # 1. auto -> off + agy present -> tip mentions keychain & config.toml path
                cfg_auto = Config(config_path=str(cfg_path))
                env_off = _base_env(DOUBAO_SPEECH_API_KEY="db-unit-key-12345")
                pipe_off = cfg_mod.explain_pipeline_selection(cfg_auto, cfg_mod.resolve_credentials(cfg_auto, env_off), env_off)
                tip_off = cli_common_mod._format_agy_opt_in_tip(pipe_off, cfg=cfg_auto, env=env_off)
                self.assertIsNotNone(tip_off)
                assert tip_off is not None
                self.assertIn("local 'agy' CLI detected", tip_off)
                self.assertIn("keychain", tip_off)
                self.assertIn('provider = "agy"', tip_off)
                self.assertIn(str(cfg_path), tip_off)
                self.assertNotIn("\n", tip_off)

                # 2. auto -> deepseek + agy present -> tip mentions current provider
                env_ds = _base_env(DEEPSEEK_API_KEY="sk-ds-unit-12345")
                pipe_ds = cfg_mod.explain_pipeline_selection(cfg_auto, cfg_mod.resolve_credentials(cfg_auto, env_ds), env_ds)
                tip_ds = cli_common_mod._format_agy_opt_in_tip(pipe_ds, cfg=cfg_auto, env=env_ds)
                self.assertIsNotNone(tip_ds)
                assert tip_ds is not None
                self.assertIn("local 'agy' CLI detected", tip_ds)
                self.assertIn("currently using deepseek", tip_ds)
                self.assertIn('provider = "agy"', tip_ds)
                self.assertIn(str(cfg_path), tip_ds)

                # 3. auto -> chatgpt (connected OAuth) + agy present -> None
                app_cgpt = root / "app_chatgpt"
                _write_connected_chatgpt_oauth(app_cgpt, status="connected")
                env_cgpt = _base_env(AGENT_VOICE_INPUT_HOME=str(app_cgpt), DOUBAO_SPEECH_API_KEY="db-unit-key-12345")
                pipe_cgpt = cfg_mod.explain_pipeline_selection(cfg_auto, cfg_mod.resolve_credentials(cfg_auto, env_cgpt), env_cgpt)
                self.assertEqual(pipe_cgpt["refiner"]["provider"], "chatgpt")
                self.assertTrue(pipe_cgpt["refiner"]["ready"])
                self.assertIsNone(cli_common_mod._format_agy_opt_in_tip(pipe_cgpt, cfg=cfg_auto, env=env_cgpt))

                # 4. auto -> chatgpt (reauth_required / unready) + agy present -> tip emitted
                app_reauth = root / "app_chatgpt_reauth"
                _write_connected_chatgpt_oauth(app_reauth, status="reauth_required")
                env_reauth = _base_env(AGENT_VOICE_INPUT_HOME=str(app_reauth), DOUBAO_SPEECH_API_KEY="db-unit-key-12345")
                pipe_reauth = cfg_mod.explain_pipeline_selection(cfg_auto, cfg_mod.resolve_credentials(cfg_auto, env_reauth), env_reauth)
                self.assertEqual(pipe_reauth["refiner"]["provider"], "chatgpt")
                self.assertFalse(pipe_reauth["refiner"]["ready"])
                tip_reauth = cli_common_mod._format_agy_opt_in_tip(pipe_reauth, cfg=cfg_auto, env=env_reauth)
                self.assertIsNotNone(tip_reauth)
                assert tip_reauth is not None
                self.assertIn("currently using chatgpt", tip_reauth)

                # 5. auto -> openai (API key) + agy present -> tip emitted
                env_ak = _base_env(OPENAI_API_KEY="sk-openai-unit-123", DOUBAO_SPEECH_API_KEY="db-unit-key-12345")
                pipe_ak = cfg_mod.explain_pipeline_selection(cfg_auto, cfg_mod.resolve_credentials(cfg_auto, env_ak), env_ak)
                self.assertEqual(pipe_ak["refiner"]["provider"], "openai")
                tip_ak = cli_common_mod._format_agy_opt_in_tip(pipe_ak, cfg=cfg_auto, env=env_ak)
                self.assertIsNotNone(tip_ak)
                assert tip_ak is not None
                self.assertIn("currently using openai", tip_ak)

                # 6. auto + single-hop passthrough (bypassed=True) + agy present -> None
                env_sh = _base_env(GEMINI_API_KEY="gm-unit-key-12345")
                pipe_sh = cfg_mod.explain_pipeline_selection(cfg_auto, cfg_mod.resolve_credentials(cfg_auto, env_sh), env_sh)
                self.assertTrue(pipe_sh["refiner"]["bypassed"])
                self.assertIsNone(cli_common_mod._format_agy_opt_in_tip(pipe_sh, cfg=cfg_auto, env=env_sh))

                # 7. Explicit refiner.provider (off / deepseek / agy) + agy present -> None
                for explicit_prov in ("off", "deepseek", "agy"):
                    cfg_exp = Config(refiner=RefinerConfig(provider=explicit_prov), config_path=str(cfg_path))
                    pipe_exp = cfg_mod.explain_pipeline_selection(cfg_exp, cfg_mod.resolve_credentials(cfg_exp, env_ds), env_ds)
                    self.assertIsNone(cli_common_mod._format_agy_opt_in_tip(pipe_exp, cfg=cfg_exp, env=env_ds))

                # 8. auto -> off + no agy binary -> None
                env_no_agy = {"HOME": str(home), "PATH": "", "DOUBAO_SPEECH_API_KEY": "db-unit-key-12345"}
                pipe_no_agy = cfg_mod.explain_pipeline_selection(cfg_auto, cfg_mod.resolve_credentials(cfg_auto, env_no_agy), env_no_agy)
                self.assertIsNone(cli_common_mod._format_agy_opt_in_tip(pipe_no_agy, cfg=cfg_auto, env=env_no_agy))

    def test_start_and_restart_agy_opt_in_tip(self) -> None:
        parser = cli_mod._build_parser()

        class _LiveProc:
            pid = 42424
            returncode = None

            def poll(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            bin_dir = root / "bin"
            home.mkdir()
            rt.mkdir()
            _make_fake_exec(bin_dir, "agy")
            cfg_path = home / ".agent-voice-input" / "config.toml"

            def _run_start(
                cfg: Config,
                env: dict[str, str],
                *,
                warming_up: bool = False,
                restarted_from_pid: int | None = None,
            ) -> str:
                calls = [0]

                def _ctrl(_rt: Path, _req: dict[str, object], timeout_sec: float = 1.0) -> dict[str, object]:
                    del _rt, _req, timeout_sec
                    calls[0] += 1
                    if warming_up or calls[0] == 1:
                        raise ConnectionRefusedError("not ready")
                    return {"ok": True, "pid": 42424, "state": "idle", "shim_ok": True}

                out = io.StringIO()
                with (
                    mock.patch("sys.platform", "linux"),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                    mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                    mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", return_value=("ok", "")),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=_ctrl),
                    mock.patch.object(cli_run_mod.subprocess, "Popen", return_value=_LiveProc()),
                    mock.patch.object(cli_run_mod, "MACOS_START_WAIT_SEC", 0.0 if warming_up else 2.0),
                    mock.patch.object(cli_ping_mod, "_run_startup_preflight_ping", return_value=[]),
                    mock.patch.object(cli_common_mod, "_format_integrate_tip_lines", return_value=[]),
                    mock.patch("sys.stdout", out),
                ):
                    rc = cli_run_mod._cmd_start(
                        parser.parse_args(["start"]),
                        env,
                        cfg=cfg,
                        restarted_from_pid=restarted_from_pid,
                    )
                self.assertEqual(rc, 0)
                return out.getvalue()

            base = {"HOME": str(home), "PATH": str(bin_dir), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt), "DISPLAY": ":0"}
            cfg_auto = Config(config_path=str(cfg_path))

            # 1. auto -> off + agy (ready start, restart, and warming-up fallback): exactly 1 Tip each
            env_off = {**base, "DOUBAO_SPEECH_API_KEY": "db-unit-key-12345"}
            txt_start = _run_start(cfg_auto, env_off)
            self.assertEqual(txt_start.count("local 'agy' CLI detected"), 1)
            self.assertIn("Tip       local 'agy' CLI detected", txt_start)
            self.assertIn('provider = "agy"', txt_start)

            txt_restart = _run_start(cfg_auto, env_off, restarted_from_pid=11111)
            self.assertIn(f"restarted (v{__version__}, pid=11111 -> 42424)", txt_restart)
            self.assertEqual(txt_restart.count("local 'agy' CLI detected"), 1)

            txt_warm = _run_start(cfg_auto, env_off, warming_up=True)
            self.assertIn(f"starting (v{__version__}, pid=42424, socket warming up)", txt_warm)
            self.assertEqual(txt_warm.count("local 'agy' CLI detected"), 1)
            self.assertIn("Tip       local 'agy' CLI detected", txt_warm)

            txt_warm_restart = _run_start(cfg_auto, env_off, warming_up=True, restarted_from_pid=11111)
            self.assertIn(f"restarting (v{__version__}, pid=11111 -> 42424, socket warming up)", txt_warm_restart)

            # 2. auto -> deepseek + agy -> mentions currently using deepseek
            env_ds = {**base, "DEEPSEEK_API_KEY": "sk-ds-unit-12345"}
            txt_ds = _run_start(cfg_auto, env_ds)
            self.assertEqual(txt_ds.count("local 'agy' CLI detected"), 1)
            self.assertIn("currently using deepseek", txt_ds)

            # 3. auto -> chatgpt (connected OAuth) + agy -> suppressed
            app_cgpt = root / "app_chatgpt_start"
            _write_connected_chatgpt_oauth(app_cgpt, status="connected")
            env_cgpt = {**base, "AGENT_VOICE_INPUT_HOME": str(app_cgpt), "DOUBAO_SPEECH_API_KEY": "db-unit-key-12345"}
            self.assertNotIn("local 'agy' CLI detected", _run_start(cfg_auto, env_cgpt))

            # 4. auto + single-hop bypassed + agy -> suppressed
            env_sh = {**base, "GEMINI_API_KEY": "gm-unit-key-12345"}
            self.assertNotIn("local 'agy' CLI detected", _run_start(cfg_auto, env_sh))

            # 5. explicit off / deepseek / agy + agy -> suppressed
            for prov in ("off", "deepseek", "agy"):
                cfg_exp = Config(refiner=RefinerConfig(provider=prov), config_path=str(cfg_path))
                self.assertNotIn("local 'agy' CLI detected", _run_start(cfg_exp, env_ds))

            # 6. auto -> off + no agy -> suppressed
            env_no_agy = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DOUBAO_SPEECH_API_KEY": "db-unit-key-12345",
                "DISPLAY": ":0",
            }
            self.assertNotIn("local 'agy' CLI detected", _run_start(cfg_auto, env_no_agy))

            # 7. Repeat `start` when daemon is already running: emits Tip from the displayed running pipeline
            def _run_already_running(
                cfg: Config,
                env: dict[str, str],
                *,
                running_pipe: dict[str, object] | None,
            ) -> str:
                status_payload: dict[str, object] = {
                    "ok": True,
                    "pid": 42424,
                    "state": "idle",
                    "shim_ok": True,
                }
                if running_pipe is not None:
                    status_payload["pipeline"] = running_pipe
                out = io.StringIO()
                with (
                    mock.patch("sys.platform", "linux"),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                    mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=status_payload),
                    mock.patch("sys.stdout", out),
                ):
                    rc = cli_run_mod._cmd_start(parser.parse_args(["start"]), env, cfg=cfg)
                self.assertEqual(rc, 0)
                return out.getvalue()

            pipe_off_run = cfg_mod.explain_pipeline_selection(
                cfg_auto, cfg_mod.resolve_credentials(cfg_auto, env_off), env_off
            )
            txt_already_off = _run_already_running(cfg_auto, env_off, running_pipe=pipe_off_run)
            self.assertIn(f"already running (v{__version__}, pid=42424, idle)", txt_already_off)
            self.assertEqual(txt_already_off.count("local 'agy' CLI detected"), 1)
            self.assertIn("Tip       local 'agy' CLI detected", txt_already_off)

            pipe_ds_run = cfg_mod.explain_pipeline_selection(
                cfg_auto, cfg_mod.resolve_credentials(cfg_auto, env_ds), env_ds
            )
            txt_already_ds = _run_already_running(cfg_auto, env_ds, running_pipe=pipe_ds_run)
            self.assertEqual(txt_already_ds.count("local 'agy' CLI detected"), 1)
            self.assertIn("currently using deepseek", txt_already_ds)

            pipe_cgpt_run = cfg_mod.explain_pipeline_selection(
                cfg_auto, cfg_mod.resolve_credentials(cfg_auto, env_cgpt), env_cgpt
            )
            self.assertNotIn(
                "local 'agy' CLI detected",
                _run_already_running(cfg_auto, env_cgpt, running_pipe=pipe_cgpt_run),
            )
            # Mismatched shell env: daemon reports chatgpt ready=True while calling shell has no OAuth login
            self.assertNotIn(
                "local 'agy' CLI detected",
                _run_already_running(cfg_auto, env_off, running_pipe=pipe_cgpt_run),
            )
            # Reverse mismatch: daemon reports chatgpt ready=False while calling shell has OAuth login
            pipe_unready_run = {
                **pipe_cgpt_run,
                "refiner": {**pipe_cgpt_run["refiner"], "ready": False},
            }
            txt_already_unready = _run_already_running(cfg_auto, env_cgpt, running_pipe=pipe_unready_run)
            self.assertEqual(txt_already_unready.count("local 'agy' CLI detected"), 1)
            self.assertIn("currently using chatgpt", txt_already_unready)

            # Fallback to local pipe_info when running daemon status omits `pipeline`
            txt_already_fallback = _run_already_running(cfg_auto, env_off, running_pipe=None)
            self.assertEqual(txt_already_fallback.count("local 'agy' CLI detected"), 1)

    def test_doctor_agy_opt_in_tip_text_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            bin_dir = root / "bin"
            home.mkdir()
            rt.mkdir()
            _make_fake_exec(bin_dir, "agy")
            cfg_path = home / ".agent-voice-input" / "config.toml"

            def _run_doctor(cfg: Config, env: dict[str, str], *, as_json: bool = False) -> tuple[int, str]:
                out = io.StringIO()
                with (
                    mock.patch("sys.platform", "linux"),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                    mock.patch("sys.stdout", out),
                ):
                    rc = cli_doctor_mod._cmd_doctor(cfg, env, as_json=as_json)
                return rc, out.getvalue()

            base = {"HOME": str(home), "PATH": str(bin_dir), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}
            cfg_auto = Config(config_path=str(cfg_path))

            # 1. auto -> off + agy: exit 0, NOTE emitted, --json valid & preserves schema
            env_off = {**base, "DOUBAO_SPEECH_API_KEY": "db-unit-key-12345"}
            rc_txt, txt_off = _run_doctor(cfg_auto, env_off)
            self.assertEqual(rc_txt, 0)
            self.assertEqual(txt_off.count("[refiner]   NOTE local 'agy' CLI detected"), 1)
            self.assertIn('provider = "agy"', txt_off)
            self.assertNotIn("FAIL", txt_off)

            rc_js, raw_js = _run_doctor(cfg_auto, env_off, as_json=True)
            self.assertEqual(rc_js, 0)
            rep = json.loads(raw_js)
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["fixes"], [])
            self.assertEqual(rep["refiner"]["configured_provider"], "auto")
            self.assertEqual(rep["refiner"]["resolved_provider"], "off")
            note_lines = [ln for ln in rep["lines"] if "[refiner]   NOTE local 'agy' CLI detected" in ln]
            self.assertEqual(len(note_lines), 1)

            # 2. auto -> deepseek + agy: exit 0, mentions deepseek
            env_ds = {**base, "DEEPSEEK_API_KEY": "sk-ds-unit-12345"}
            rc_ds, txt_ds = _run_doctor(cfg_auto, env_ds)
            self.assertEqual(rc_ds, 0)
            self.assertEqual(txt_ds.count("[refiner]   NOTE local 'agy' CLI detected"), 1)
            self.assertIn("currently using deepseek", txt_ds)

            # 3. auto -> chatgpt (connected OAuth) + agy -> suppressed
            app_cgpt_doc = root / "app_chatgpt_doc"
            _write_connected_chatgpt_oauth(app_cgpt_doc, status="connected")
            env_cgpt = {**base, "AGENT_VOICE_INPUT_HOME": str(app_cgpt_doc), "DOUBAO_SPEECH_API_KEY": "db-unit-key-12345"}
            rc_cg, txt_cg = _run_doctor(cfg_auto, env_cgpt)
            self.assertEqual(rc_cg, 0)
            self.assertNotIn("local 'agy' CLI detected", txt_cg)

            # 4. auto + single-hop bypassed + agy -> suppressed
            env_sh = {**base, "GEMINI_API_KEY": "gm-unit-key-12345"}
            rc_sh, txt_sh = _run_doctor(cfg_auto, env_sh)
            self.assertEqual(rc_sh, 0)
            self.assertNotIn("local 'agy' CLI detected", txt_sh)

            # 5. explicit off / deepseek / agy + agy -> suppressed
            for prov in ("off", "deepseek", "agy"):
                cfg_exp = Config(refiner=RefinerConfig(provider=prov), config_path=str(cfg_path))
                rc_exp, txt_exp = _run_doctor(cfg_exp, env_ds)
                self.assertEqual(rc_exp, 0)
                self.assertNotIn("local 'agy' CLI detected", txt_exp)

            # 6. auto -> off + no agy -> suppressed
            env_no_agy = {"HOME": str(home), "PATH": "", "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt), "DOUBAO_SPEECH_API_KEY": "db-unit-key-12345"}
            rc_na, txt_na = _run_doctor(cfg_auto, env_no_agy)
            self.assertEqual(rc_na, 0)
            self.assertNotIn("local 'agy' CLI detected", txt_na)

    def test_init_agy_opt_in_tip_ready_and_unready(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bin_dir = root / "bin"
            _make_fake_exec(bin_dir, "agy")

            def _run_init(
                name: str,
                *,
                with_agy: bool = True,
                extra_env: dict[str, str] | None = None,
                extra_args: list[str] | None = None,
            ) -> str:
                home = root / f"home_{name}"
                rt = root / f"rt_{name}"
                home.mkdir(parents=True, exist_ok=True)
                rt.mkdir(parents=True, exist_ok=True)
                env: dict[str, str] = {
                    "HOME": str(home),
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                }
                if with_agy:
                    env["PATH"] = str(bin_dir)
                if extra_env:
                    env.update(extra_env)
                out = io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("sys.platform", "linux"),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    mock.patch("agent_voice_input._os_compat._discover_windows_store_codex_candidates", return_value=[]),
                    mock.patch.object(cli_common_mod, "_format_integrate_tip_lines", return_value=[]),
                    mock.patch("sys.stdout", out),
                ):
                    rc = cli_mod.main(["init", *(extra_args or [])])
                self.assertEqual(rc, 0)
                return out.getvalue()

            # 1. not asr_ready (first-time init, no keys) + agy -> emits Tip
            txt_unready = _run_init("unready_agy")
            self.assertEqual(txt_unready.count("local 'agy' CLI detected"), 1)
            self.assertIn("Tip       local 'agy' CLI detected", txt_unready)
            self.assertIn('provider = "agy"', txt_unready)

            # 2. not asr_ready + chatgpt OAuth login + agy -> Refiner line shown, agy Tip suppressed
            app_cgpt_init = root / "app_chatgpt_init"
            _write_connected_chatgpt_oauth(app_cgpt_init, status="connected")
            txt_unready_cg = _run_init("unready_chatgpt", extra_env={"AGENT_VOICE_INPUT_HOME": str(app_cgpt_init)})
            self.assertIn("Refiner   auto -> chatgpt", txt_unready_cg)
            self.assertNotIn("local 'agy' CLI detected", txt_unready_cg)

            # 3. asr_ready + auto -> off + agy -> Tip emitted, Note does not repeat agy parenthetical
            txt_ready_off = _run_init("ready_off", extra_env={"DOUBAO_SPEECH_API_KEY": "db-unit-key-12345"})
            self.assertEqual(txt_ready_off.count("local 'agy' CLI detected"), 1)
            self.assertIn("Tip       local 'agy' CLI detected", txt_ready_off)
            self.assertNotIn("for Antigravity CLI", txt_ready_off)

            # 4. asr_ready + auto -> deepseek + agy -> Tip mentions currently using deepseek
            txt_ready_ds = _run_init("ready_ds", extra_env={"DEEPSEEK_API_KEY": "sk-ds-unit-12345"})
            self.assertEqual(txt_ready_ds.count("local 'agy' CLI detected"), 1)
            self.assertIn("currently using deepseek", txt_ready_ds)

            # 5. asr_ready + auto -> chatgpt (OAuth) + agy -> suppressed
            txt_ready_cg = _run_init(
                "ready_chatgpt",
                extra_env={"AGENT_VOICE_INPUT_HOME": str(app_cgpt_init), "DOUBAO_SPEECH_API_KEY": "db-unit-key-12345"},
            )
            self.assertNotIn("local 'agy' CLI detected", txt_ready_cg)

            # 6. asr_ready + single-hop bypassed + agy -> suppressed
            txt_ready_sh = _run_init("ready_sh", extra_env={"GEMINI_API_KEY": "gm-unit-key-12345"})
            self.assertNotIn("local 'agy' CLI detected", txt_ready_sh)

            # 7. explicit --refiner off / deepseek / agy + agy -> suppressed
            for prov in ("off", "deepseek", "agy"):
                txt_exp = _run_init(
                    f"ready_exp_{prov}",
                    extra_env={"DEEPSEEK_API_KEY": "sk-ds-unit-12345"},
                    extra_args=["--refiner", prov],
                )
                self.assertNotIn("local 'agy' CLI detected", txt_exp)

            # 8. auto -> off + no agy -> suppressed (original Note parenthetical preserved)
            txt_no_agy = _run_init(
                "ready_no_agy",
                with_agy=False,
                extra_env={"DOUBAO_SPEECH_API_KEY": "db-unit-key-12345"},
            )
            self.assertNotIn("local 'agy' CLI detected", txt_no_agy)
            self.assertIn("for Antigravity CLI", txt_no_agy)


if __name__ == "__main__":
    unittest.main()
