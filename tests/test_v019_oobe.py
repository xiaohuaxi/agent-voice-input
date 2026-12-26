"""Offline unit tests for v0.19 OOBE polish bundle (ROI #1 - ROI #7)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from agent_voice_input import cli as cli_mod  # noqa: E402
from agent_voice_input import cli_run as cli_run_mod  # noqa: E402
from agent_voice_input import cli_setup as cli_setup_mod  # noqa: E402
from agent_voice_input import cli_common as cli_common_mod  # noqa: E402
from agent_voice_input import cli_doctor as cli_doctor_mod  # noqa: E402
from agent_voice_input import cli_ping as cli_ping_mod  # noqa: E402
from agent_voice_input.asr_base import AsrError, BaseAsrProvider  # noqa: E402
from agent_voice_input.llm_common import AsrResult  # noqa: E402
from agent_voice_input.audio_proc import AudioError  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    AsrConfig,
    Config,
    RefinerConfig,
    UiConfig,
    compute_config_signature,
    resolve_config_source_path,
)
from agent_voice_input.control_ipc import (  # noqa: E402
    build_daemon_status_response,
    describe_daemon_drift,
)
from agent_voice_input.daemon import VoiceInputDaemon  # noqa: E402
from agent_voice_input.daemon_pipeline import (  # noqa: E402
    PipelineResult,
    classify_capture_error,
)
from agent_voice_input.http_transport import HttpRequest, HttpResponse  # noqa: E402
from agent_voice_input.hud import (  # noqa: E402
    MainHudState,
    _classify_upstream_error,
    derive_main_hud,
    format_asr_error_hud_text,
    format_refiner_fallback_hud_text,
    plan_main_hud_transition,
)
from agent_voice_input.platform_common import (  # noqa: E402
    ForegroundWindow,
    NoMicrophoneError,
    PasteOutcome,
)
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402


def _make_speech_wav(duration_sec: float = 0.6, sample_rate: int = 16000) -> bytes:
    import array
    import math
    import wave

    n = int(duration_sec * sample_rate)
    samples = array.array(
        "h",
        (int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)) for i in range(n)),
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


class _FakePlatform:
    def __init__(self, *, wav: bytes | None = None, capture_exc: Exception | None = None, lang: str = "zh-CN") -> None:
        self._wav = wav if wav is not None else _make_speech_wav()
        self._capture_exc = capture_exc
        self.ui_language = lang
        self.hud_calls: list[tuple[str, str, int]] = []
        self.beeps: list[str] = []

    def get_foreground_window(self, **_kw) -> ForegroundWindow:
        return ForegroundWindow(101, "Ghostty", "codex", "com.mitchellh.ghostty")

    def start_recording(self, _rt_dir: Path, **_kw) -> None:
        if self._capture_exc is not None:
            raise self._capture_exc

    def stop_recording(self, **_kw) -> tuple[bytes, str]:
        return self._wav, "fake_mic"

    def paste_text(self, _text: str, _origin: ForegroundWindow, **_kw) -> PasteOutcome:
        return PasteOutcome(True, True, "ok", "Ghostty", False)

    def hud(self, state: str, text: str = "", duration_ms: int = 0, **_kw) -> None:
        self.hud_calls.append((state, text, duration_ms))

    def beep(self, kind: str) -> None:
        self.beeps.append(kind)

    def close(self, *, deadline: float | None = None) -> None:
        return None


class _FailingAsrProvider(BaseAsrProvider):
    provider_name = "dashscope"

    def __init__(self, msg: str) -> None:
        self._msg = msg

    def transcribe(self, wav_bytes: bytes, context=None, **_kw) -> AsrResult:
        del wav_bytes, context, _kw
        raise AsrError(self._msg)


class _StaticAsrProvider(BaseAsrProvider):
    provider_name = "dashscope"

    def __init__(self) -> None:
        pass

    def transcribe(self, wav_bytes: bytes, context=None, **_kw) -> AsrResult:
        del wav_bytes, context, _kw
        return AsrResult(text="hello world", provider="dashscope", model="qwen3-asr-flash", latency_ms=12)


class Roi1ConfigSigAndReadinessTests(unittest.TestCase):
    def test_compute_config_signature_metadata_only_symlinks_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            home.mkdir()
            app_dir = home / ".agent-voice-input"
            app_dir.mkdir()
            env = {"HOME": str(home)}

            # Missing files produce a stable 16-char hex signature without reading files
            sig_empty_1 = compute_config_signature(None, env)
            sig_empty_2 = compute_config_signature(None, env)
            self.assertEqual(len(sig_empty_1), 16)
            self.assertEqual(sig_empty_1, sig_empty_2)
            self.assertEqual(
                resolve_config_source_path(None, env),
                str((app_dir / "config.toml").resolve()),
            )

            # Creating .env changes signature; never reads file content
            env_file = app_dir / ".env"
            env_file.write_text('DASHSCOPE_API_KEY="sk-secret-1"\n', encoding="utf-8")
            with mock.patch("builtins.open", side_effect=AssertionError("must never read file content")):
                sig_with_env = compute_config_signature(None, env)
            self.assertNotEqual(sig_with_env, sig_empty_1)

            # Modifying .env size/mtime changes signature
            env_file.write_text('DASHSCOPE_API_KEY="sk-secret-longer-value"\n', encoding="utf-8")
            sig_env_changed = compute_config_signature(None, env)
            self.assertNotEqual(sig_env_changed, sig_with_env)

            # Symlink target change is detected because os.stat follows symlinks
            real_a = root / "cfg_a.toml"
            real_b = root / "cfg_b.toml"
            real_a.write_text('[hotkey]\nkey = "RCommand"\n', encoding="utf-8")
            real_b.write_text('[hotkey]\nkey = "RControl"\n# extra\n', encoding="utf-8")
            link_toml = app_dir / "config.toml"
            if os.name != "nt":
                link_toml.symlink_to(real_a)
                sig_link_a = compute_config_signature(None, env)
                link_toml.unlink()
                link_toml.symlink_to(real_b)
                sig_link_b = compute_config_signature(None, env)
                self.assertNotEqual(sig_link_a, sig_link_b)
            else:
                # Windows without SeCreateSymbolicLinkPrivilege raises WinError 1314;
                # run real symlink check if permitted, otherwise exercise regular config.toml updates.
                try:
                    link_toml.symlink_to(real_a)
                except OSError:
                    link_toml.write_text(real_a.read_text(encoding="utf-8"), encoding="utf-8")
                    sig_link_a = compute_config_signature(None, env)
                    link_toml.write_text(real_b.read_text(encoding="utf-8"), encoding="utf-8")
                    sig_link_b = compute_config_signature(None, env)
                else:
                    sig_link_a = compute_config_signature(None, env)
                    link_toml.unlink()
                    link_toml.symlink_to(real_b)
                    sig_link_b = compute_config_signature(None, env)
                self.assertNotEqual(sig_link_a, sig_link_b)

            # Explicit config_path & AGENT_VOICE_INPUT_CONFIG
            custom_cfg = root / "custom.toml"
            custom_cfg.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
            sig_explicit = compute_config_signature(custom_cfg, env)
            sig_env_cfg = compute_config_signature(None, {**env, "AGENT_VOICE_INPUT_CONFIG": str(custom_cfg)})
            self.assertEqual(sig_explicit, sig_env_cfg)
            self.assertEqual(resolve_config_source_path(custom_cfg, env), str(custom_cfg.resolve()))

            # Non-FileNotFoundError stat error returns ""
            with mock.patch("agent_voice_input.config.os.stat", side_effect=PermissionError("denied")):
                self.assertEqual(compute_config_signature(None, env), "")

            # Path.resolve OSError returns ""
            with mock.patch.object(Path, "resolve", side_effect=OSError("loop")):
                self.assertEqual(compute_config_signature(None, env), "")
                self.assertEqual(resolve_config_source_path(None, env), "")

            # Unresolvable home (empty env) returns ""
            self.assertEqual(compute_config_signature(None, {}), "")
            self.assertEqual(resolve_config_source_path(None, {}), "")

    def test_describe_daemon_drift_preserves_code_drift_and_adds_config_drift(self) -> None:
        base_status = {
            "ok": True,
            "version": cli_mod.__version__,
            "build_id": "abc123456789",
            "config_sig": "1111222233334444",
            "config_path": "/tmp/a/config.toml",
        }
        # Same config_sig -> no drift
        same = describe_daemon_drift(
            base_status,
            current_build_id="abc123456789",
            current_config_sig="1111222233334444",
            current_config_path="/tmp/a/config.toml",
        )
        self.assertFalse(same["drifted"])
        self.assertFalse(same["config_drift"])
        self.assertEqual(same["config_drift_reason"], "")

        # Config changed on same path -> drifted stays False (protects existing consumers!), config_drift is True
        cfg_only = describe_daemon_drift(
            base_status,
            current_build_id="abc123456789",
            current_config_sig="9999888877776666",
            current_config_path="/tmp/a/config.toml",
        )
        self.assertFalse(cfg_only["drifted"])
        self.assertEqual(cfg_only["reason"], "")
        self.assertTrue(cfg_only["config_drift"])
        self.assertEqual(cfg_only["config_drift_reason"], "config.toml/.env changed since daemon start")

        # Different config source path -> honest different-source message
        diff_src = describe_daemon_drift(
            base_status,
            current_build_id="abc123456789",
            current_config_sig="9999888877776666",
            current_config_path="/tmp/b/config.toml",
        )
        self.assertTrue(diff_src["config_drift"])
        self.assertEqual(diff_src["config_drift_reason"], "config source differs from running daemon")

        # Legacy daemon missing config_sig -> config_drift=False
        legacy = describe_daemon_drift(
            {"ok": True, "version": cli_mod.__version__, "build_id": "abc123456789"},
            current_build_id="abc123456789",
            current_config_sig="9999888877776666",
        )
        self.assertFalse(legacy["config_drift"])

    def test_doctor_and_idempotent_start_report_config_drift_and_asr_ready_mismatch(self) -> None:
        parser = cli_mod._build_parser()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            (home / ".agent-voice-input").mkdir(parents=True)
            rt.mkdir()
            env_file = home / ".agent-voice-input" / ".env"
            env_file.write_text('DASHSCOPE_API_KEY="sk-real-key-123456"\n', encoding="utf-8")
            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-real-key-123456",
            }
            cfg = Config(refiner=RefinerConfig(provider="off"))

            # Case 1: Daemon started with older config_sig -> doctor does NOT report Ready, prompts restart
            stale_status = {
                "ok": True,
                "pid": 4321,
                "state": "idle",
                "version": cli_mod.__version__,
                "config_sig": "0000000000000000",
                "config_path": resolve_config_source_path(None, env),
                "pipeline": {"asr": {"provider": "dashscope", "model": "qwen3-asr-flash", "ready": True}},
            }
            out_doc = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", return_value=("ok", "")),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=stale_status),
                mock.patch("sys.stdout", out_doc),
            ):
                rc_doc = cli_doctor_mod._cmd_doctor(cfg, env)
            self.assertEqual(rc_doc, 0)
            txt_doc = out_doc.getvalue()
            self.assertNotIn("Next: Ready", txt_doc)
            self.assertIn("config.toml/.env changed since daemon start", txt_doc)
            self.assertIn("Next: run 'agent-voice-input restart' to apply changes", txt_doc)

            # JSON report exposes daemon.config_drift
            out_json = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", return_value=("ok", "")),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=stale_status),
                mock.patch("sys.stdout", out_json),
            ):
                self.assertEqual(cli_doctor_mod._cmd_doctor(cfg, env, as_json=True), 0)
            rep = json.loads(out_json.getvalue())
            self.assertTrue(rep["daemon"]["config_drift"])
            self.assertFalse(rep["daemon"]["code_drift"])

            # Idempotent start surfaces Notice + restart, returns 0
            out_start = io.StringIO()
            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=stale_status),
                mock.patch("sys.stdout", out_start),
            ):
                rc_st = cli_run_mod._cmd_start(parser.parse_args(["start"]), env, cfg=cfg)
            self.assertEqual(rc_st, 0)
            self.assertIn("Notice    config.toml/.env changed since daemon start", out_start.getvalue())
            self.assertIn("local macOS GUI terminal", out_start.getvalue())

            # Case 2: Pure shell export fallback (same config_sig, but running daemon pipeline.asr.ready is False)
            cur_sig = compute_config_signature(None, env)
            unready_daemon = {
                "ok": True,
                "pid": 4321,
                "state": "idle",
                "version": cli_mod.__version__,
                "config_sig": cur_sig,
                "config_path": resolve_config_source_path(None, env),
                "pipeline": {"asr": {"provider": "dashscope", "model": "qwen3-asr-flash", "ready": False}},
            }
            out_doc2 = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", return_value=("ok", "")),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=unready_daemon),
                mock.patch("sys.stdout", out_doc2),
            ):
                self.assertEqual(cli_doctor_mod._cmd_doctor(cfg, env), 0)
            self.assertNotIn("Next: Ready", out_doc2.getvalue())
            self.assertIn("running daemon has no Stage 1 ASR key loaded", out_doc2.getvalue())

            out_start2 = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=unready_daemon),
                mock.patch("sys.stdout", out_start2),
            ):
                self.assertEqual(
                    cli_run_mod._cmd_start(parser.parse_args(["start"]), {**env, "DISPLAY": ":0"}, cfg=cfg),
                    0,
                )
            self.assertIn("Notice    running daemon has no Stage 1 ASR key loaded", out_start2.getvalue())

    def test_placeholder_state_blocks_init_ready_and_skips_start_preflight_ping(self) -> None:
        parser = cli_mod._build_parser()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            (home / ".agent-voice-input").mkdir(parents=True)
            rt.mkdir()
            env_file = home / ".agent-voice-input" / ".env"
            env_file.write_text('DASHSCOPE_API_KEY="sk-..."\n', encoding="utf-8")

            # 1. init detects placeholder and does NOT report ready out of the box
            env_init = {"HOME": str(home), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}
            out_init = io.StringIO()
            with (
                mock.patch.dict(os.environ, env_init, clear=True),
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.stdout", out_init),
            ):
                rc = cli_mod.main(["init"])
            self.assertEqual(rc, 0)
            txt = out_init.getvalue()
            self.assertNotIn("ready out of the box", txt)
            self.assertIn("template placeholder", txt)
            self.assertIn("OPENROUTER_API_KEY", txt)

            # 2. start treats placeholder as unready and skips cold-start HTTP ping
            class _LiveProc:
                pid = 77777
                returncode = None

                def poll(self) -> None:
                    return None

            ping_calls: list[HttpRequest] = []
            ctrl_calls = [0]

            def _ctrl(_rt: Path, _req: dict[str, object], timeout_sec: float = 1.0) -> dict[str, object]:
                ctrl_calls[0] += 1
                if ctrl_calls[0] == 1:
                    raise ConnectionRefusedError("stopped")
                return {"ok": True, "pid": 77777, "state": "idle", "shim_ok": True}

            loaded_env = {**env_init, "DASHSCOPE_API_KEY": "sk-...", "DISPLAY": ":0"}
            out_st = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", return_value=("ok", "")),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=_ctrl),
                mock.patch.object(cli_run_mod.subprocess, "Popen", return_value=_LiveProc()),
                mock.patch("sys.stdout", out_st),
            ):
                rc_st = cli_run_mod._cmd_start(
                    parser.parse_args(["start"]),
                    loaded_env,
                    cfg=Config(),
                    ping_transport=lambda req: (ping_calls.append(req) or HttpResponse(200, {}, b"{}")),
                )
            self.assertEqual(rc_st, 0)
            self.assertEqual(ping_calls, [])
            self.assertIn("template placeholder", out_st.getvalue())

    def test_init_missing_host_deps_doubao_single_key_and_openrouter_templates(self) -> None:
        # Templates include OPENROUTER_API_KEY and microsoft/mai-transcribe-2.5
        self.assertIn("OPENROUTER_API_KEY", cli_setup_mod._INIT_ENV_TEMPLATE)
        self.assertIn("microsoft/mai-transcribe-2.5", cli_setup_mod._INIT_ENV_TEMPLATE)
        ex_env = (_REPO_ROOT / "config.example.env").read_text(encoding="utf-8")
        self.assertIn("OPENROUTER_API_KEY, OPENAI_API_KEY, or GEMINI_API_KEY", ex_env)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            env_doubao = {
                "HOME": str(home),
                "DOUBAO_SPEECH_API_KEY": "db-real-token-123456",
            }
            # Missing ffmpeg -> must NOT say ready out of the box
            out_noff = io.StringIO()
            with (
                mock.patch.dict(os.environ, env_doubao, clear=True),
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", side_effect=AudioError("ffmpeg binary not found")),
                mock.patch("sys.stdout", out_noff),
            ):
                self.assertEqual(cli_mod.main(["init"]), 0)
            self.assertNotIn("ready out of the box", out_noff.getvalue())
            self.assertIn("host dependency missing", out_noff.getvalue())

            # With ffmpeg present + Doubao single key -> explains raw transcript delivery + Stage 2 options
            out_db = io.StringIO()
            with (
                mock.patch.dict(os.environ, env_doubao, clear=True),
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.stdout", out_db),
            ):
                self.assertEqual(cli_mod.main(["init"]), 0)
            txt_db = out_db.getvalue()
            self.assertIn("raw transcripts right away", txt_db)
            self.assertIn("agent-voice-input auth login", txt_db)
            self.assertIn('refiner.provider = "agy"', txt_db)

    def test_daemon_status_response_carries_config_sig_and_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            resp = build_daemon_status_response(
                runtime_dir=rt,
                req={},
                build_id="deadbeef1234",
                state="idle",
                seq_id=0,
                pending_count=0,
                active_pipeline={"asr": {"provider": "dashscope", "ready": True}},
                resolved_refiner_provider="off",
                shim_ok=True,
                shim_error="",
                last_result={},
                remote_hosts=None,
                mem_recent_results=[],
                config_sig="0123456789abcdef",
                config_path="/tmp/demo/config.toml",
            )
            self.assertEqual(resp["config_sig"], "0123456789abcdef")
            self.assertEqual(resp["config_path"], "/tmp/demo/config.toml")

            # daemon subcommand samples config_sig BEFORE load_config
            events: list[str] = []
            captured_kw: dict[str, object] = {}

            class _SpyDaemon:
                def __init__(self, _cfg: object, *, env: dict[str, str], **kw: object) -> None:
                    del env
                    captured_kw.update(kw)

                def serve_forever(self) -> None:
                    return None

            home_d = Path(td) / "home_d"
            home_d.mkdir()
            env_d = {"HOME": str(home_d)}
            orig_sig_fn = sys.modules["agent_voice_input.config"].compute_config_signature

            def _spy_sig(*a, **kw) -> str:
                events.append("sig")
                return orig_sig_fn(*a, **kw)

            def _spy_load(*a, **kw):
                events.append("load")
                return Config(), dict(env_d)

            with (
                mock.patch.dict(os.environ, env_d, clear=True),
                mock.patch("agent_voice_input.config.compute_config_signature", side_effect=_spy_sig),
                mock.patch("agent_voice_input.config.load_config", side_effect=_spy_load),
                mock.patch("agent_voice_input.daemon.VoiceInputDaemon", _SpyDaemon),
            ):
                self.assertEqual(cli_mod.main(["daemon"]), 0)
            self.assertEqual(events[:2], ["sig", "load"])
            self.assertEqual(len(str(captured_kw.get("config_sig") or "")), 16)

    def test_init_non_utf8_dotenv_points_to_dotenv_not_config_toml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            app_dir = home / ".agent-voice-input"
            app_dir.mkdir(parents=True)
            env_file = app_dir / ".env"
            env_file.write_bytes(b"\xff\xfeBAD_ENCODING=1\n")
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(home), "PATH": ""}, clear=True),
                mock.patch("sys.stdout", out_buf),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = cli_mod.main(["init"])
            self.assertEqual(rc, 1)
            err_txt = err_buf.getvalue()
            self.assertIn(str(env_file), err_txt)
            self.assertIn("UTF-8", err_txt)
            self.assertNotIn("config.toml", err_txt)

    def test_explicit_config_flag_preserved_in_doctor_and_idempotent_start_commands(self) -> None:
        import shlex

        parser = cli_mod._build_parser()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            cfg_dir = root / "my cfg dir"
            home.mkdir()
            rt.mkdir()
            cfg_dir.mkdir()
            custom_cfg = cfg_dir / "custom.toml"
            custom_cfg.write_text('[asr]\nprovider = "dashscope"\n[refiner]\nprovider = "deepseek"\n', encoding="utf-8")
            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-unit-dummy-000010",
                "DEEPSEEK_API_KEY": "sk-unit-dummy-000011",
            }
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="deepseek"),
                config_path=str(custom_cfg),
            )
            quoted_cfg = f"--config {shlex.quote(str(custom_cfg.resolve()))}"

            # 1. Idempotent start with explicit --config preserves --config in Next restart command
            stale_status = {
                "ok": True,
                "pid": 2222,
                "state": "idle",
                "version": cli_mod.__version__,
                "config_sig": "0000000000000000",
                "config_path": "/tmp/other/config.toml",
            }
            out_st = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=stale_status),
                mock.patch("sys.stdout", out_st),
            ):
                rc_st = cli_run_mod._cmd_start(
                    parser.parse_args(["start", "--config", str(custom_cfg)]),
                    {**env, "DISPLAY": ":0"},
                    cfg=cfg,
                )
            self.assertEqual(rc_st, 0)
            self.assertIn(f"agent-voice-input restart {quoted_cfg}", out_st.getvalue())

            # 2. Doctor with explicit --config preserves --config in restart, start, and --refiner off suggestions
            wsl_ok = {
                "powershell_ok": True,
                "ps_version": "5.1",
                "wasapi_ok": True,
                "pulse_rdp_ok": True,
                "winmm_devs": 1,
                "fg_process": "WindowsTerminal",
                "fg_title": "codex",
            }
            out_doc_drift = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                mock.patch("agent_voice_input.platform_wsl.probe_wsl_host", return_value=wsl_ok),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=stale_status),
                mock.patch("sys.stdout", out_doc_drift),
            ):
                self.assertEqual(
                    cli_doctor_mod._cmd_doctor(cfg, env, config_arg=str(custom_cfg)),
                    0,
                )
            self.assertIn(f"agent-voice-input restart {quoted_cfg}", out_doc_drift.getvalue())

            def _tx_to(req: HttpRequest) -> HttpResponse:
                if "deepseek" in req.url:
                    raise TimeoutError("request timed out")
                return HttpResponse(200, {}, b'{"data":[{"id":"qwen3-asr-flash"}]}')

            out_doc_to = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                mock.patch("agent_voice_input.platform_wsl.probe_wsl_host", return_value=wsl_ok),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_doc_to),
            ):
                self.assertEqual(
                    cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx_to, config_arg=str(custom_cfg)),
                    1,
                )
            self.assertIn(
                f"agent-voice-input once {quoted_cfg} --duration 4 --dry-run --refiner off",
                out_doc_to.getvalue(),
            )

            def _tx_auth(req: HttpRequest) -> HttpResponse:
                if "deepseek" in req.url:
                    return HttpResponse(401, {}, b'{"error":"invalid_api_key"}')
                return HttpResponse(200, {}, b'{"data":[{"id":"qwen3-asr-flash"}]}')

            out_doc_auth = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                mock.patch("agent_voice_input.platform_wsl.probe_wsl_host", return_value=wsl_ok),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_doc_auth),
            ):
                self.assertEqual(
                    cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx_auth, config_arg=str(custom_cfg)),
                    1,
                )
            self.assertIn(f"agent-voice-input start {quoted_cfg}", out_doc_auth.getvalue())


class Roi2HudClassificationAndRetryTests(unittest.TestCase):
    def test_classify_upstream_error_priority_and_duration_false_positive_guard(self) -> None:
        # ffmpeg binary not found beats generic 'not found'
        self.assertEqual(_classify_upstream_error("ffmpeg binary not found in PATH"), "missing_ffmpeg")
        self.assertEqual(_classify_upstream_error("missing dashscope API key (set DASHSCOPE_API_KEY)"), "missing_key")
        self.assertEqual(_classify_upstream_error("configured asr.api_key_env 'MY_KEY' is not set or empty"), "missing_key")

        # Duration / size numbers MUST NOT trigger HTTP 401/403/402/429/404!
        self.assertEqual(_classify_upstream_error("FAIL (403ms: connection timed out)"), "timeout")
        self.assertEqual(_classify_upstream_error("request timed out after 4030ms"), "timeout")
        self.assertEqual(_classify_upstream_error("socket reset by peer in 1429ms"), "timeout")
        self.assertEqual(_classify_upstream_error("network unreachable after 401 s"), "timeout")
        self.assertEqual(_classify_upstream_error("timed out after 404.5ms"), "timeout")
        self.assertEqual(_classify_upstream_error("payload 429kb failed"), "unknown")
        self.assertEqual(_classify_upstream_error("HTTP 200, 403 bytes"), "unknown")
        self.assertEqual(_classify_upstream_error("HTTP 200, 403 byte"), "unknown")
        self.assertEqual(_classify_upstream_error("slow after 403 secs"), "unknown")
        self.assertEqual(_classify_upstream_error("slow after 403 seconds"), "unknown")
        self.assertEqual(_classify_upstream_error("Codex ping exceeded 5.0s deadline"), "timeout")
        self.assertEqual(_classify_upstream_error("deadline exceeded"), "timeout")

        # True HTTP status codes still classify accurately
        self.assertEqual(_classify_upstream_error("HTTP 401 Unauthorized"), "auth")
        self.assertEqual(_classify_upstream_error("dashscope ASR failed (403): forbidden"), "auth")
        self.assertEqual(_classify_upstream_error("HTTP status 402 payment required"), "billing")
        self.assertEqual(_classify_upstream_error("HTTP 402: insufficient credits"), "billing")
        self.assertEqual(_classify_upstream_error("HTTP 429: insufficient_quota"), "billing")
        self.assertEqual(_classify_upstream_error("status=429 too many requests"), "quota")
        self.assertEqual(_classify_upstream_error("HTTP 429 rate limit exceeded"), "quota")
        self.assertEqual(_classify_upstream_error("timed out after 402ms"), "timeout")
        self.assertEqual(_classify_upstream_error("payload 402kb failed"), "unknown")
        self.assertEqual(_classify_upstream_error("HTTP 404 model_not_found"), "model")
        self.assertEqual(
            _classify_upstream_error(
                "unknown agy model 'gemini-3.8-flash' (available: gemini-4-hydrogen, gemini-4-carbon)"
            ),
            "model",
        )
        # Fixed local prefix 'unknown agy model ' beats broad auth/quota substrings in model names
        self.assertEqual(
            _classify_upstream_error(
                "unknown agy model 'balanced' (available: gemini-4-hydrogen, gemini-4-carbon)"
            ),
            "model",
        )
        self.assertEqual(
            _classify_upstream_error(
                "unknown agy model 'expired-preview' (available: gemini-4-hydrogen)"
            ),
            "model",
        )
        # Explicit HTTP 401/403/402/429 status codes still take priority, and broad auth/billing/quota keywords work
        self.assertEqual(_classify_upstream_error("HTTP 401 unknown agy model 'foo'"), "auth")
        self.assertEqual(_classify_upstream_error("HTTP 402 unknown agy model 'foo'"), "billing")
        self.assertEqual(_classify_upstream_error("HTTP 429 unknown agy model 'foo'"), "quota")
        self.assertEqual(_classify_upstream_error("session token expired"), "auth")
        self.assertEqual(_classify_upstream_error("insufficient balance on account"), "billing")
        self.assertEqual(_classify_upstream_error("insufficient credits remaining"), "billing")
        self.assertEqual(_classify_upstream_error("rate_limit_exceeded on endpoint"), "quota")
        self.assertEqual(_classify_upstream_error("unknown model 'gemini-3.8-flash'"), "model")
        self.assertEqual(_classify_upstream_error(""), "unknown")

        # format_refiner_fallback_hud_text distinguishes billing (402) vs quota/rate-limit (429) and keeps duration guard
        self.assertEqual(
            format_refiner_fallback_hud_text("FAIL (403ms: request timed out)", lang="en"),
            "⚠ Raw pasted (refiner timeout)",
        )
        self.assertEqual(
            format_refiner_fallback_hud_text("HTTP 402 Payment Required", lang="zh"),
            "⚠ 已贴原文(精修余额不足)",
        )
        self.assertEqual(
            format_refiner_fallback_hud_text("HTTP 402 Payment Required", copied_only=True, lang="zh"),
            "⚠ 已复制原文(精修余额不足)",
        )
        self.assertEqual(
            format_refiner_fallback_hud_text("HTTP 402 Payment Required", lang="en"),
            "⚠ Raw pasted (refiner balance low)",
        )
        self.assertEqual(
            format_refiner_fallback_hud_text("HTTP 402 Payment Required", copied_only=True, lang="en"),
            "⚠ Raw copied (refiner balance low)",
        )
        self.assertEqual(
            format_refiner_fallback_hud_text("HTTP 429 rate limit exceeded", lang="zh"),
            "⚠ 已贴原文(精修额度/限流)",
        )
        from agent_voice_input.asr_base import AsrError
        from agent_voice_input.asr_providers import OpenRouterASRProvider
        from agent_voice_input.audio_proc import pack_pcm16_mono_wav
        from agent_voice_input.cli_common import _format_safe_refiner_warning
        from agent_voice_input.cli_doctor import _ping_failure_fix_hint
        from agent_voice_input.cli_ping import _run_startup_preflight_ping
        from agent_voice_input.config import Config, resolve_credentials
        from agent_voice_input.http_retry import (
            classify_http_error_category,
            classify_http_failure,
        )
        from agent_voice_input.http_transport import HttpResponse
        from agent_voice_input.hud import extract_http_status_code
        from agent_voice_input.refiner import OpenAICompatibleRefiner

        # P2-2: Non-HTTP business numbers (e.g. Requested: 402) MUST NOT hijack status code classification
        self.assertEqual(
            _classify_upstream_error("HTTP 429 rate limit exceeded, Requested: 402"), "quota"
        )
        self.assertEqual(
            _classify_upstream_error("rate limit exceeded, Requested: 402"), "quota"
        )
        self.assertEqual(_classify_upstream_error("Requested (402) tokens"), "unknown")
        self.assertEqual(extract_http_status_code("HTTP 429 rate limit exceeded, Requested: 402"), 429)
        self.assertEqual(extract_http_status_code("[402]"), 402)
        self.assertEqual(extract_http_status_code("402 Payment Required"), 402)
        self.assertEqual(extract_http_status_code("status=503 service unavailable"), 503)
        self.assertIsNone(extract_http_status_code("Requested: 402 tokens"))

        # P1-4: Production http_retry preprocessing preserves billing distinction for 429 insufficient_quota,
        # 400 insufficient_balance / insufficient_credits, and 402 while keeping 429 rate_limit as quota.
        self.assertEqual(
            classify_http_error_category(429, error_code="insufficient_quota", error_message="quota exceeded"),
            "insufficient_quota",
        )
        self.assertEqual(
            classify_http_error_category(400, error_code="insufficient_balance", error_message="balance low"),
            "insufficient_balance",
        )
        self.assertEqual(
            classify_http_error_category(400, error_code="insufficient_credits", error_message="out of credits"),
            "insufficient_balance",
        )
        self.assertEqual(
            classify_http_error_category(402, non_json=True),
            "insufficient_balance",
        )
        self.assertEqual(
            classify_http_error_category(429, error_code="subscription_sharing_usage_limit_exceeded"),
            "quota_exceeded",
        )
        # R2 P1-5: 429 rate_limit / quota_exceeded mentioning 'add credits' or 'check billing'
        # MUST NOT be hijacked into insufficient_balance, matching raw _classify_upstream_error.
        self.assertEqual(
            classify_http_error_category(
                429,
                error_code="rate_limit_exceeded",
                error_message="Rate limit exceeded. Add credits to increase your daily limit.",
            ),
            "rate_limited",
        )
        self.assertEqual(
            classify_http_error_category(
                429,
                error_code="quota_exceeded",
                error_message="Daily quota exceeded; check billing details for tiers.",
            ),
            "quota_exceeded",
        )
        self.assertEqual(
            classify_http_error_category(
                429,
                error_code="insufficient_balance",
                error_message="Insufficient balance on account",
            ),
            "insufficient_balance",
        )
        self.assertEqual(
            classify_http_error_category(
                429,
                error_message="Your credit balance is too low to access the API.",
            ),
            "insufficient_balance",
        )
        # R2 P1-6: Explicit insufficient_balance / insufficient_credits / insufficient_quota on 429
        # MUST return retry_kind="never" (zero wasted backoff retries), while true 429 rate_limit_exceeded
        # (even mentioning 'add credits' / 'check billing') stays retry_kind="rate_limit".
        for prov_k in ("openrouter", "openai", "dashscope"):
            rk_bal, _, _ = classify_http_failure(
                prov_k,
                429,
                {},
                {"error": {"code": "insufficient_balance", "message": "Insufficient balance"}},
            )
            self.assertEqual(rk_bal, "never", prov_k)
            rk_cred, _, _ = classify_http_failure(
                prov_k,
                429,
                {},
                {"error": {"code": "insufficient_credits", "message": "Out of credits"}},
            )
            self.assertEqual(rk_cred, "never", prov_k)
            rk_low, _, _ = classify_http_failure(
                prov_k,
                429,
                {},
                {"error": {"message": "Your credit balance is too low"}},
            )
            self.assertEqual(rk_low, "never", prov_k)
            rk_rl, _, _ = classify_http_failure(
                prov_k,
                429,
                {},
                {
                    "error": {
                        "code": "rate_limit_exceeded",
                        "message": "Rate limit exceeded. Add credits or check billing.",
                    }
                },
            )
            self.assertEqual(rk_rl, "rate_limit", prov_k)
        rk_db_bal, _, _ = classify_http_failure(
            "doubao", 429, {}, {}, api_code="", api_msg="insufficient_balance"
        )
        self.assertEqual(rk_db_bal, "never")
        rk_gem_bal, _, _ = classify_http_failure(
            "gemini", 429, {}, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "insufficient_credits"}}
        )
        self.assertEqual(rk_gem_bal, "never")

        # End-to-end production OpenRouterASRProvider & OpenAICompatRefiner preprocessing -> HUD & CLI summary
        or_env = {"OPENROUTER_API_KEY": "sk-test-key"}
        cfg_or = Config()
        cfg_or.asr.provider = "openrouter"
        cfg_or.asr.max_retries = 0
        cfg_or.refiner.provider = "openrouter"
        cfg_or.refiner.max_retries = 0
        creds_or = resolve_credentials(cfg_or, or_env)
        wav = pack_pcm16_mono_wav([2500, -2500] * 4000)

        for status_c, body_b, exp_cat, exp_zh_asr, exp_zh_ref in (
            (
                429,
                b'{"error":{"code":"insufficient_quota","message":"You exceeded your current quota"}}',
                "billing",
                "语音余额不足",
                "精修余额不足",
            ),
            (
                400,
                b'{"error":{"code":"insufficient_balance","message":"Insufficient balance"}}',
                "billing",
                "语音余额不足",
                "精修余额不足",
            ),
            (
                402,
                b'{"error":{"code":"quota_exceeded","message":"Payment Required"}}',
                "billing",
                "语音余额不足",
                "精修余额不足",
            ),
            (
                429,
                b'{"error":{"code":"rate_limit_exceeded","message":"Requested: 402"}}',
                "quota",
                "语音额度/限流",
                "精修额度/限流",
            ),
            (
                429,
                b'{"error":{"code":"rate_limit_exceeded","message":"Rate limit exceeded. Add credits to increase daily limit."}}',
                "quota",
                "语音额度/限流",
                "精修额度/限流",
            ),
            (
                429,
                b'{"error":{"code":"quota_exceeded","message":"Daily limit reached; check billing details."}}',
                "quota",
                "语音额度/限流",
                "精修额度/限流",
            ),
            (
                429,
                b'{"error":{"code":"insufficient_balance","message":"Insufficient balance"}}',
                "billing",
                "语音余额不足",
                "精修余额不足",
            ),
        ):
            asr_p = OpenRouterASRProvider(
                cfg_or,
                creds_or,
                env=or_env,
                transport=lambda _r, s=status_c, b=body_b: HttpResponse(s, {"content-type": "application/json"}, b),
            )
            with self.assertRaises(AsrError) as cm_asr:
                asr_p.transcribe(wav)
            err_msg = str(cm_asr.exception)
            self.assertEqual(_classify_upstream_error(err_msg), exp_cat, err_msg)
            self.assertIn(exp_zh_asr, format_asr_error_hud_text(err_msg, lang="zh"), err_msg)

            ref_p = OpenAICompatibleRefiner(
                cfg_or,
                creds_or,
                provider_name="openrouter",
                env=or_env,
                transport=lambda _r, s=status_c, b=body_b: HttpResponse(s, {"content-type": "application/json"}, b),
            )
            ref_res = ref_p.refine("hello world")
            self.assertEqual(ref_res.used_fallback, "asr_draft")
            self.assertEqual(_classify_upstream_error(ref_res.warning), exp_cat, ref_res.warning)
            self.assertIn(exp_zh_ref, format_refiner_fallback_hud_text(ref_res.warning, lang="zh"))
            safe_warn = _format_safe_refiner_warning(ref_res.warning)
            if exp_cat == "billing":
                self.assertIn("insufficient_", safe_warn)

        self.assertEqual(_format_safe_refiner_warning("HTTP 402 (quota_exceeded)"), "HTTP 402 (insufficient_balance)")
        self.assertEqual(_format_safe_refiner_warning("HTTP 429 (insufficient_quota)"), "HTTP 429 (insufficient_quota)")
        self.assertEqual(_format_safe_refiner_warning("insufficient credits on account"), "billing_or_balance")
        self.assertEqual(_format_safe_refiner_warning("rate limit exceeded"), "quota_or_rate_limit")

        # R2 P1-6: With non-zero max_retries, 429 insufficient_balance MUST fail fast in 1 attempt
        # (no rate-limit backoff loop) for both ASR and Refiner.
        cfg_retry = Config()
        cfg_retry.asr.provider = "openrouter"
        cfg_retry.asr.max_retries = 2
        cfg_retry.refiner.provider = "openrouter"
        cfg_retry.refiner.max_retries = 2
        asr_attempts = [0]

        def _tx_429_bal_asr(_r):
            asr_attempts[0] += 1
            return HttpResponse(
                429,
                {"content-type": "application/json"},
                b'{"error":{"code":"insufficient_balance","message":"Insufficient balance"}}',
            )

        asr_retry_p = OpenRouterASRProvider(
            cfg_retry, creds_or, env=or_env, transport=_tx_429_bal_asr
        )
        with self.assertRaises(AsrError) as cm_bal:
            asr_retry_p.transcribe(wav)
        self.assertEqual(asr_attempts[0], 1)
        self.assertEqual(_classify_upstream_error(str(cm_bal.exception)), "billing")

        ref_attempts = [0]

        def _tx_429_bal_ref(_r):
            ref_attempts[0] += 1
            return HttpResponse(
                429,
                {"content-type": "application/json"},
                b'{"error":{"code":"insufficient_balance","message":"Insufficient balance"}}',
            )

        ref_retry_p = OpenAICompatibleRefiner(
            cfg_retry, creds_or, provider_name="openrouter", env=or_env, transport=_tx_429_bal_ref
        )
        ref_bal_res = ref_retry_p.refine("hello world")
        self.assertEqual(ref_attempts[0], 1)
        self.assertEqual(_classify_upstream_error(ref_bal_res.warning), "billing")

        # P2-1 & R2 P1-5: cli_ping startup preflight aligns with billing vs quota
        pipe_or = {
            "asr": {"provider": "openrouter", "model": "openai/gpt-audio-mini", "ready": True},
            "refiner": {"provider": "off", "model": "", "ready": False, "bypassed": True},
        }
        rows_429_add_credits = _run_startup_preflight_ping(
            cfg=cfg_or,
            creds=creds_or,
            env=or_env,
            pipe_info=pipe_or,
            transport=lambda _r: HttpResponse(
                429,
                {"content-type": "application/json"},
                b'{"error":{"code":"rate_limit_exceeded","message":"Add credits to increase daily rate limit"}}',
            ),
            timeout_sec=2.0,
        )
        self.assertTrue(
            any(lbl == "Fix:" and "quota/rate limits" in val for lbl, val in rows_429_add_credits),
            rows_429_add_credits,
        )
        rows_429_quota_billing = _run_startup_preflight_ping(
            cfg=cfg_or,
            creds=creds_or,
            env=or_env,
            pipe_info=pipe_or,
            transport=lambda _r: HttpResponse(
                429,
                {"content-type": "application/json"},
                b'{"error":{"code":"quota_exceeded","message":"Daily limit reached; check billing details"}}',
            ),
            timeout_sec=2.0,
        )
        self.assertTrue(
            any(lbl == "Fix:" and "quota/rate limits" in val for lbl, val in rows_429_quota_billing),
            rows_429_quota_billing,
        )
        rows_402 = _run_startup_preflight_ping(
            cfg=cfg_or,
            creds=creds_or,
            env=or_env,
            pipe_info=pipe_or,
            transport=lambda _r: HttpResponse(402, {}, b"Payment Required"),
            timeout_sec=2.0,
        )
        self.assertTrue(
            any(lbl == "Fix:" and "balance/credits" in val for lbl, val in rows_402),
            rows_402,
        )
        rows_429_req402 = _run_startup_preflight_ping(
            cfg=cfg_or,
            creds=creds_or,
            env=or_env,
            pipe_info=pipe_or,
            transport=lambda _r: HttpResponse(429, {}, b"rate limit exceeded, Requested: 402"),
            timeout_sec=2.0,
        )
        self.assertTrue(
            any(lbl == "Fix:" and "quota/rate limits" in val for lbl, val in rows_429_req402),
            rows_429_req402,
        )
        hint_402 = _ping_failure_fix_hint(
            "HTTP 402 payment required", provider="openrouter", env={}, cfg=Config()
        )
        self.assertIsNotNone(hint_402)
        self.assertIn("balance/credits", hint_402 or "")
        hint_402_codex = _ping_failure_fix_hint(
            "HTTP 402 payment required", provider="codex-cli", env={}, cfg=Config(), stage="asr"
        )
        self.assertIsNotNone(hint_402_codex)
        self.assertIn("ChatGPT subscription", hint_402_codex or "")

        # R3 P1-2: Explicit structured rate_limit_exceeded takes precedence over free-text
        # 'credit balance' / 'check your plan and billing' advisory hints, while true balance
        # exhaustion (including type=rate_limit_error + 'Insufficient credits') stays billing/never.
        rl_credit_msg = (
            "Requests per minute exceeded. Please try again in 20s. "
            "Check your credit balance for higher limits."
        )
        self.assertEqual(
            classify_http_error_category(
                429, error_code="rate_limit_exceeded", error_message=rl_credit_msg
            ),
            "rate_limited",
        )
        self.assertEqual(
            classify_http_error_category(
                429,
                error_code="rate_limit_exceeded",
                error_message="Requests per minute exceeded. Please check your plan and billing to upgrade tier.",
            ),
            "rate_limited",
        )
        self.assertEqual(
            classify_http_error_category(
                429, error_type="rate_limit_error", error_message="Insufficient credits"
            ),
            "insufficient_balance",
        )
        self.assertEqual(
            classify_http_error_category(
                429,
                error_message="You exceeded your current quota, please check your plan and billing details.",
            ),
            "insufficient_quota",
        )
        self.assertEqual(
            _classify_upstream_error(f"HTTP 429 rate_limited: {rl_credit_msg}"),
            "quota",
        )
        self.assertEqual(
            _classify_upstream_error(
                "HTTP 429 rate_limited: RPM exceeded. Please check your plan and billing to upgrade."
            ),
            "quota",
        )
        self.assertEqual(
            _classify_upstream_error("HTTP 429: Your credit balance is too low"),
            "billing",
        )
        for prov_k in ("openrouter", "openai", "dashscope"):
            rk_rl_cb, _, _ = classify_http_failure(
                prov_k,
                429,
                {},
                {"error": {"code": "rate_limit_exceeded", "message": rl_credit_msg}},
            )
            self.assertEqual(rk_rl_cb, "rate_limit", prov_k)
            rk_rl_plan, _, _ = classify_http_failure(
                prov_k,
                429,
                {},
                {
                    "error": {
                        "code": "rate_limit_exceeded",
                        "message": "RPM exceeded. Please check your plan and billing for higher tier.",
                    }
                },
            )
            self.assertEqual(rk_rl_plan, "rate_limit", prov_k)
            rk_type_cred, _, _ = classify_http_failure(
                prov_k,
                429,
                {},
                {"error": {"type": "rate_limit_error", "message": "Insufficient credits"}},
            )
            self.assertEqual(rk_type_cred, "never", prov_k)

        # R3 P1-2 Gemini branch: bare 'billing' upgrade advice on RESOURCE_EXHAUSTED MUST stay
        # rate_limit (matching classify_http_error_category == 'rate_limited'), while 'limit: 0'
        # and explicit insufficient_credits remain 'never'.
        gem_upgrade_msg = (
            "Quota exceeded for quota metric 'Generate Content API requests per minute'. "
            "To increase your quota, enable billing or upgrade your plan."
        )
        self.assertEqual(
            classify_http_error_category(
                429, error_code="RESOURCE_EXHAUSTED", error_message=gem_upgrade_msg
            ),
            "rate_limited",
        )
        rk_gem_rl, _, _ = classify_http_failure(
            "gemini",
            429,
            {},
            {"error": {"status": "RESOURCE_EXHAUSTED", "message": gem_upgrade_msg}},
        )
        self.assertEqual(rk_gem_rl, "rate_limit")
        rk_gem_zero, _, _ = classify_http_failure(
            "gemini",
            429,
            {},
            {"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded, limit: 0"}},
        )
        self.assertEqual(rk_gem_zero, "never")

        # End-to-end OpenRouter ASR with rate_limit_exceeded + 'credit balance' advisory retries
        rl_asr_attempts = [0]

        def _tx_429_rl_cb(_r):
            rl_asr_attempts[0] += 1
            if rl_asr_attempts[0] == 1:
                return HttpResponse(
                    429,
                    {"content-type": "application/json", "retry-after": "0"},
                    json.dumps(
                        {"error": {"code": "rate_limit_exceeded", "message": rl_credit_msg}}
                    ).encode("utf-8"),
                )
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                b'{"text":"recovered text"}',
            )

        cfg_rl_retry = Config()
        cfg_rl_retry.asr.provider = "openrouter"
        cfg_rl_retry.asr.max_retries = 1
        rl_env = {"OPENROUTER_API_KEY": "sk-test-r3-rl-cb-key"}
        asr_rl_p = OpenRouterASRProvider(
            cfg_rl_retry,
            resolve_credentials(cfg_rl_retry, rl_env),
            env=rl_env,
            transport=_tx_429_rl_cb,
            sleep_fn=lambda _s: None,
        )
        rl_res = asr_rl_p.transcribe(wav)
        self.assertEqual(rl_res.text, "recovered text")
        self.assertEqual(rl_res.retries, 1)
        self.assertEqual(rl_asr_attempts[0], 2)

        rows_429_rl_cb = _run_startup_preflight_ping(
            cfg=cfg_or,
            creds=creds_or,
            env=or_env,
            pipe_info=pipe_or,
            transport=lambda _r: HttpResponse(
                429,
                {"content-type": "application/json"},
                json.dumps(
                    {"error": {"code": "rate_limit_exceeded", "message": rl_credit_msg}}
                ).encode("utf-8"),
            ),
            timeout_sec=2.0,
        )
        self.assertTrue(
            any(lbl == "Fix:" and "quota/rate limits" in val for lbl, val in rows_429_rl_cb),
            rows_429_rl_cb,
        )

        # R3 P1-4: Long HTTP 429 JSON where 'message' precedes 'code' past 140 chars MUST still
        # classify full payload before truncating the displayed excerpt.
        long_pad = "x" * 180
        long_bal_body = json.dumps(
            {
                "error": {
                    "message": f"Request rejected after detailed quota evaluation: {long_pad}",
                    "code": "insufficient_balance",
                }
            }
        ).encode("utf-8")
        self.assertGreater(long_bal_body.index(b"insufficient_balance"), 160)
        rows_long_429_bal = _run_startup_preflight_ping(
            cfg=cfg_or,
            creds=creds_or,
            env=or_env,
            pipe_info=pipe_or,
            transport=lambda _r: HttpResponse(
                429, {"content-type": "application/json"}, long_bal_body
            ),
            timeout_sec=2.0,
        )
        self.assertTrue(
            any(lbl == "Fix:" and "balance/credits" in val for lbl, val in rows_long_429_bal),
            rows_long_429_bal,
        )
        self.assertTrue(
            any(lbl == "WARN" and "HTTP 429 insufficient_balance" in val for lbl, val in rows_long_429_bal),
            rows_long_429_bal,
        )

        long_rl_body = json.dumps(
            {
                "error": {
                    "message": f"Temporary burst throttle applied ({long_pad}); check your plan and billing for higher tier",
                    "code": "rate_limit_exceeded",
                }
            }
        ).encode("utf-8")
        rows_long_429_rl = _run_startup_preflight_ping(
            cfg=cfg_or,
            creds=creds_or,
            env=or_env,
            pipe_info=pipe_or,
            transport=lambda _r: HttpResponse(
                429, {"content-type": "application/json"}, long_rl_body
            ),
            timeout_sec=2.0,
        )
        self.assertTrue(
            any(lbl == "Fix:" and "quota/rate limits" in val for lbl, val in rows_long_429_rl),
            rows_long_429_rl,
        )

    def test_r4_p1_1_rate_limit_type_and_gemini_recoverable_429_never_misclassified_as_billing(
        self,
    ) -> None:
        """R4 P1-1 regression:
        Path A: HTTP 429 with only error.type='rate_limit_error' / 'rate_limit_exceeded' plus
        'check your plan and billing' advisory MUST consistently classify as recoverable rate_limit
        across cli_ping, DashScope ASR, DashScope Refiner, OpenAI Responses SSE, and HUD.
        Path B: Gemini HTTP 429 with RESOURCE_EXHAUSTED + limit: 15 + RetryInfo + 'please check
        your plan and billing details' MUST consistently classify as recoverable rate_limit across
        Gemini ASR, Gemini Refiner, cli_ping, and HUD; limit: 0 stays permanent billing exhaustion.
        """
        from agent_voice_input.asr_providers import DashScopeAsrProvider, GeminiAudioProvider
        from agent_voice_input.audio_proc import pack_pcm16_mono_wav
        from agent_voice_input.cli_ping import _run_startup_preflight_ping
        from agent_voice_input.config import Config, resolve_credentials
        from agent_voice_input.http_retry import (
            classify_http_error_category,
            classify_http_failure,
            is_explicit_billing_exhaustion,
            reset_rate_limit_pacers,
        )
        from agent_voice_input.refiner import GeminiRefiner, OpenAICompatibleRefiner
        from agent_voice_input.refiner_responses import (
            OpenAIResponsesRefiner,
            _classify_stream_error_event,
        )

        reset_rate_limit_pacers()
        wav = pack_pcm16_mono_wav([2500, -2500] * 4000)

        # --- Path A: error.type="rate_limit_error" and "rate_limit_exceeded" + billing advisory ---
        for rl_type in ("rate_limit_error", "rate_limit_exceeded"):
            body_obj = {
                "error": {
                    "type": rl_type,
                    "message": (
                        "Requests per minute exceeded. "
                        "Please check your plan and billing for a higher tier. Please retry in 12s."
                    ),
                }
            }
            body_bytes = json.dumps(body_obj).encode("utf-8")

            self.assertFalse(
                is_explicit_billing_exhaustion(
                    body_obj["error"]["message"], error_type=rl_type
                ),
                rl_type,
            )
            self.assertEqual(
                classify_http_error_category(
                    429, error_type=rl_type, error_message=body_obj["error"]["message"]
                ),
                "rate_limited",
                rl_type,
            )
            for prov_k in ("dashscope", "openai", "openrouter"):
                rk, _, _ = classify_http_failure(prov_k, 429, {}, body_obj)
                self.assertEqual(rk, "rate_limit", (prov_k, rl_type))

            # 1) DashScope startup preflight ping -> quota/rate limits (NOT balance/credits)
            ds_env = {"DASHSCOPE_API_KEY": f"sk-r4-p1-1-ds-{rl_type}"}
            cfg_ds = Config()
            cfg_ds.asr.provider = "dashscope"
            cfg_ds.asr.model = "qwen3-asr-flash"
            cfg_ds.asr.max_retries = 1
            cfg_ds.refiner.provider = "dashscope"
            cfg_ds.refiner.model = "qwen-plus"
            cfg_ds.refiner.max_retries = 1
            creds_ds = resolve_credentials(cfg_ds, ds_env)
            pipe_ds = {
                "asr": {"provider": "dashscope", "model": "qwen3-asr-flash", "ready": True},
                "refiner": {"provider": "off", "model": "", "ready": False, "bypassed": True},
            }
            rows_ds = _run_startup_preflight_ping(
                cfg=cfg_ds,
                creds=creds_ds,
                env=ds_env,
                pipe_info=pipe_ds,
                transport=lambda _r, b=body_bytes: HttpResponse(
                    429, {"content-type": "application/json"}, b
                ),
                timeout_sec=2.0,
            )
            self.assertTrue(
                any(lbl == "Fix:" and "quota/rate limits" in val for lbl, val in rows_ds),
                (rl_type, rows_ds),
            )
            self.assertFalse(
                any("balance/credits" in val or "insufficient_balance" in val for _l, val in rows_ds),
                (rl_type, rows_ds),
            )

            # 2) DashScope ASR (compatible-mode) -> retries & recovers on 2nd attempt
            ds_asr_hits = [0]

            def _tx_ds_asr(_req, b=body_bytes, hits=ds_asr_hits):
                hits[0] += 1
                if hits[0] == 1:
                    return HttpResponse(429, {"content-type": "application/json", "retry-after": "0"}, b)
                return HttpResponse(
                    200,
                    {"content-type": "application/json"},
                    b'{"choices":[{"message":{"content":"recovered asr"}}]}',
                )

            reset_rate_limit_pacers()
            cfg_ds_compat = Config()
            cfg_ds_compat.asr.provider = "dashscope"
            cfg_ds_compat.asr.model = "qwen3-omni-flash"
            cfg_ds_compat.asr.max_retries = 1
            ds_asr = DashScopeAsrProvider(
                cfg_ds_compat,
                creds_ds,
                env=ds_env,
                transport=_tx_ds_asr,
                sleep_fn=lambda _s: None,
            )
            asr_res = ds_asr.transcribe(wav)
            self.assertEqual(asr_res.text, "recovered asr")
            self.assertEqual(ds_asr_hits[0], 2)

            # 3) DashScope Refiner -> retries; when exhausted, warning & HUD are quota (NOT billing)
            reset_rate_limit_pacers()
            ds_ref_hits = [0]

            def _tx_ds_ref(_req, b=body_bytes, hits=ds_ref_hits):
                hits[0] += 1
                return HttpResponse(429, {"content-type": "application/json", "retry-after": "0"}, b)

            ds_ref = OpenAICompatibleRefiner(
                cfg_ds,
                creds_ds,
                provider_name="dashscope",
                env=ds_env,
                transport=_tx_ds_ref,
                sleep_fn=lambda _s: None,
            )
            ref_res = ds_ref.refine("原始草稿")
            self.assertEqual(ds_ref_hits[0], 2)
            self.assertEqual(ref_res.used_fallback, "asr_draft")
            self.assertIn("rate_limited", ref_res.warning)
            self.assertEqual(_classify_upstream_error(ref_res.warning), "quota")
            self.assertIn("精修额度/限流", format_refiner_fallback_hud_text(ref_res.warning, lang="zh"))

            # 4) OpenAI Responses SSE -> retry_kind='rate_limit', retries and recovers
            ev_err = _classify_stream_error_event(
                "openai",
                {"type": "response.failed", "response": body_obj},
                "response.failed",
                {},
            )
            self.assertEqual(ev_err.retry_kind, "rate_limit", rl_type)
            self.assertIn("rate_limited", str(ev_err), rl_type)

            reset_rate_limit_pacers()
            sse_fail = (
                "event: response.failed\n"
                + "data: "
                + json.dumps({"type": "response.failed", "response": body_obj})
                + "\n\n"
            ).encode("utf-8")
            sse_ok = (
                "event: response.completed\n"
                + 'data: {"type":"response.completed","response":{"output":[{"type":"message","content":[{"type":"output_text","text":"精修成功"}]}]}}\n\n'
            ).encode("utf-8")
            sse_hits = [0]

            def _tx_sse(_req, fail_b=sse_fail, ok_b=sse_ok, hits=sse_hits):
                hits[0] += 1
                return HttpResponse(
                    200,
                    {"content-type": "text/event-stream", "retry-after": "0"},
                    fail_b if hits[0] == 1 else ok_b,
                )

            cfg_oai = Config(
                refiner=RefinerConfig(
                    provider="openai", api="responses", model="gpt-6-luna", max_retries=1
                )
            )
            oai_env = {"OPENAI_API_KEY": f"sk-r4-p1-1-oai-{rl_type}"}
            oai_ref = OpenAIResponsesRefiner(
                cfg_oai,
                resolve_credentials(cfg_oai, oai_env),
                env=oai_env,
                transport=_tx_sse,
                sleep_fn=lambda _s: None,
            )
            try:
                oai_res = oai_ref.refine("原始草稿")
            finally:
                oai_ref.close()
            self.assertEqual(sse_hits[0], 2, rl_type)
            self.assertEqual(oai_res.text, "精修成功", rl_type)

        # --- Path B: Gemini 429 RESOURCE_EXHAUSTED + limit: 15 + RetryInfo + billing advisory ---
        for gem_msg in (
            (
                "Quota exceeded for quota metric 'Generate Content API requests per minute', "
                "limit: 15. Please retry in 12s. Please check your plan and billing details."
            ),
            (
                "You exceeded your current quota, please check your plan and billing details. "
                "For more information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits.\n"
                "* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, "
                "limit: 15\nPlease retry in 12s."
            ),
        ):
            gem_payload = {
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": gem_msg,
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.RetryInfo",
                            "retryDelay": "12s",
                        }
                    ],
                }
            }
            gem_bytes = json.dumps(gem_payload).encode("utf-8")
            rk_gem, _, _ = classify_http_failure("gemini", 429, {}, gem_payload)
            self.assertEqual(rk_gem, "rate_limit", gem_msg)
            self.assertEqual(
                classify_http_error_category(
                    429, error_code="RESOURCE_EXHAUSTED", error_message=gem_msg
                ),
                "rate_limited",
                gem_msg,
            )

            gem_env = {"GEMINI_API_KEY": "sk-r4-p1-1-gemini-test"}
            cfg_gem = Config()
            cfg_gem.asr.provider = "gemini"
            cfg_gem.asr.max_retries = 1
            cfg_gem.refiner.provider = "gemini"
            cfg_gem.refiner.max_retries = 1
            creds_gem = resolve_credentials(cfg_gem, gem_env)

            # Gemini startup preflight ping -> quota/rate limits (NOT balance/credits)
            pipe_gem = {
                "asr": {"provider": "gemini", "model": cfg_gem.asr.effective_model("gemini"), "ready": True},
                "refiner": {"provider": "off", "model": "", "ready": False, "bypassed": True},
            }
            rows_gem = _run_startup_preflight_ping(
                cfg=cfg_gem,
                creds=creds_gem,
                env=gem_env,
                pipe_info=pipe_gem,
                transport=lambda _r, b=gem_bytes: HttpResponse(
                    429, {"content-type": "application/json"}, b
                ),
                timeout_sec=2.0,
            )
            self.assertTrue(
                any(lbl == "Fix:" and "quota/rate limits" in val for lbl, val in rows_gem),
                rows_gem,
            )
            self.assertFalse(
                any("balance/credits" in val or "insufficient_" in val for _l, val in rows_gem),
                rows_gem,
            )

            # Gemini ASR -> retries & recovers
            reset_rate_limit_pacers()
            gem_asr_hits = [0]

            def _tx_gem_asr(_req, b=gem_bytes, hits=gem_asr_hits):
                hits[0] += 1
                if hits[0] == 1:
                    return HttpResponse(429, {"content-type": "application/json", "retry-after": "0"}, b)
                return HttpResponse(
                    200,
                    {"content-type": "application/json"},
                    b'{"candidates":[{"content":{"parts":[{"text":"gemini ok"}]}}]}',
                )

            gem_asr = GeminiAudioProvider(
                cfg_gem, creds_gem, env=gem_env, transport=_tx_gem_asr, sleep_fn=lambda _s: None
            )
            self.assertEqual(gem_asr.transcribe(wav).text, "gemini ok")
            self.assertEqual(gem_asr_hits[0], 2)

            # Gemini Refiner -> retries & recovers
            reset_rate_limit_pacers()
            gem_ref_hits = [0]

            def _tx_gem_ref(_req, b=gem_bytes, hits=gem_ref_hits):
                hits[0] += 1
                if hits[0] == 1:
                    return HttpResponse(429, {"content-type": "application/json", "retry-after": "0"}, b)
                return HttpResponse(
                    200,
                    {"content-type": "application/json"},
                    b'{"candidates":[{"content":{"parts":[{"text":"gemini refined"}]}}]}',
                )

            gem_ref = GeminiRefiner(
                cfg_gem, creds_gem, env=gem_env, transport=_tx_gem_ref, sleep_fn=lambda _s: None
            )
            self.assertEqual(gem_ref.refine("raw draft").text, "gemini refined")
            self.assertEqual(gem_ref_hits[0], 2)

        # Contrast: Gemini RESOURCE_EXHAUSTED with limit: 0 stays permanent exhaustion (1 attempt, billing)
        gem_zero_payload = {
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "You exceeded your current quota, please check your plan and billing details. Quota metric limit: 0",
            }
        }
        gem_zero_bytes = json.dumps(gem_zero_payload).encode("utf-8")
        self.assertEqual(classify_http_failure("gemini", 429, {}, gem_zero_payload)[0], "never")
        self.assertEqual(
            classify_http_error_category(
                429, error_code="RESOURCE_EXHAUSTED", error_message=gem_zero_payload["error"]["message"]
            ),
            "insufficient_quota",
        )
        gem_env0 = {"GEMINI_API_KEY": "sk-r4-p1-1-gemini-zero"}
        cfg_gem0 = Config()
        cfg_gem0.asr.provider = "gemini"
        cfg_gem0.asr.max_retries = 2
        cfg_gem0.refiner.provider = "gemini"
        cfg_gem0.refiner.max_retries = 2
        creds_gem0 = resolve_credentials(cfg_gem0, gem_env0)

        reset_rate_limit_pacers()
        zero_asr_hits = [0]
        gem_asr0 = GeminiAudioProvider(
            cfg_gem0,
            creds_gem0,
            env=gem_env0,
            transport=lambda _r: (
                zero_asr_hits.__setitem__(0, zero_asr_hits[0] + 1)
                or HttpResponse(429, {"content-type": "application/json"}, gem_zero_bytes)
            ),
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(AsrError) as cm_gem0:
            gem_asr0.transcribe(wav)
        self.assertEqual(zero_asr_hits[0], 1)
        self.assertEqual(_classify_upstream_error(str(cm_gem0.exception)), "billing")

        reset_rate_limit_pacers()
        zero_ref_hits = [0]
        gem_ref0 = GeminiRefiner(
            cfg_gem0,
            creds_gem0,
            env=gem_env0,
            transport=lambda _r: (
                zero_ref_hits.__setitem__(0, zero_ref_hits[0] + 1)
                or HttpResponse(429, {"content-type": "application/json"}, gem_zero_bytes)
            ),
            sleep_fn=lambda _s: None,
        )
        res_gem0 = gem_ref0.refine("raw draft")
        self.assertEqual(zero_ref_hits[0], 1)
        self.assertEqual(_classify_upstream_error(res_gem0.warning), "billing")

        rows_gem0 = _run_startup_preflight_ping(
            cfg=cfg_gem0,
            creds=creds_gem0,
            env=gem_env0,
            pipe_info={
                "asr": {"provider": "gemini", "model": cfg_gem0.asr.effective_model("gemini"), "ready": True},
                "refiner": {"provider": "off", "model": "", "ready": False, "bypassed": True},
            },
            transport=lambda _r: HttpResponse(429, {"content-type": "application/json"}, gem_zero_bytes),
            timeout_sec=2.0,
        )
        self.assertTrue(
            any(lbl == "Fix:" and "balance/credits" in val for lbl, val in rows_gem0),
            rows_gem0,
        )
        reset_rate_limit_pacers()

    def test_r4_p1_2_plaintext_and_string_error_429_billing_fail_fast_and_align_hud(
        self,
    ) -> None:
        """R4 P1-2 regression: HTTP 429 plain-text 'Insufficient balance' and string-valued JSON
        '{"error": "Insufficient balance"}' MUST classify as retry_kind='never' (1 attempt only,
        no rate-limit pacer activation) and consistent 'insufficient_balance' / 'billing' across
        ASR, Refiner, Responses API, cli_ping, and HUD.
        """
        from agent_voice_input.asr_providers import (
            DashScopeAsrProvider,
            GeminiAudioProvider,
            OpenRouterASRProvider,
        )
        from agent_voice_input.audio_proc import pack_pcm16_mono_wav
        from agent_voice_input.cli_ping import _run_startup_preflight_ping
        from agent_voice_input.config import Config, resolve_credentials
        from agent_voice_input.http_retry import (
            classify_http_error_category,
            classify_http_failure,
            classify_http_response_rate_limit,
            reset_rate_limit_pacers,
        )
        from agent_voice_input.refiner import GeminiRefiner, OpenAICompatibleRefiner
        from agent_voice_input.refiner_responses import OpenAIResponsesRefiner

        reset_rate_limit_pacers()
        wav = pack_pcm16_mono_wav([2500, -2500] * 4000)

        # Direct unit checks on http_retry single entry
        self.assertEqual(
            classify_http_failure("openrouter", 429, {}, non_json=True, api_msg="Insufficient balance")[0],
            "never",
        )
        self.assertEqual(
            classify_http_error_category(429, non_json=True, error_message="Insufficient balance"),
            "insufficient_balance",
        )
        self.assertEqual(
            classify_http_response_rate_limit("openrouter", 429, {}, b"Insufficient balance"),
            (False, None, False),
        )
        self.assertEqual(
            classify_http_response_rate_limit(
                "openrouter", 429, {}, b'{"error":"Insufficient balance"}'
            ),
            (False, None, False),
        )
        self.assertTrue(
            classify_http_response_rate_limit("openrouter", 429, {}, b"Too Many Requests")[0]
        )

        or_env = {"OPENROUTER_API_KEY": "sk-r4-p1-2-or"}
        cfg_or = Config()
        cfg_or.asr.provider = "openrouter"
        cfg_or.asr.max_retries = 1
        cfg_or.refiner.provider = "openrouter"
        cfg_or.refiner.max_retries = 1
        creds_or = resolve_credentials(cfg_or, or_env)
        pipe_or = {
            "asr": {"provider": "openrouter", "model": "openai/gpt-audio-mini", "ready": True},
            "refiner": {"provider": "off", "model": "", "ready": False, "bypassed": True},
        }

        for label, ctype, body_b in (
            ("plain_text", "text/plain", b"Insufficient balance"),
            ("json_string_error", "application/json", b'{"error":"Insufficient balance"}'),
            ("json_bare_string", "application/json", b'"Insufficient balance"'),
        ):
            with self.subTest(case=label):
                reset_rate_limit_pacers()
                # 1) OpenRouter ASR: MUST make exactly 1 request (not 6!), summary & HUD = billing
                asr_hits = [0]

                def _tx_asr(_r, ct=ctype, b=body_b, box=asr_hits):
                    box[0] += 1
                    return HttpResponse(429, {"content-type": ct}, b)

                asr_p = OpenRouterASRProvider(
                    cfg_or, creds_or, env=or_env, transport=_tx_asr, sleep_fn=lambda _s: None
                )
                with self.assertRaises(AsrError) as cm_asr:
                    asr_p.transcribe(wav)
                self.assertEqual(asr_hits[0], 1, label)
                self.assertIn("insufficient_balance", str(cm_asr.exception), label)
                self.assertEqual(_classify_upstream_error(str(cm_asr.exception)), "billing", label)
                self.assertIn("语音余额不足", format_asr_error_hud_text(str(cm_asr.exception), lang="zh"))

                # 2) OpenAI-compatible Refiner: MUST make exactly 1 request (not 2!), warning & HUD = billing
                reset_rate_limit_pacers()
                ref_hits = [0]

                def _tx_ref(_r, ct=ctype, b=body_b, box=ref_hits):
                    box[0] += 1
                    return HttpResponse(429, {"content-type": ct}, b)

                ref_p = OpenAICompatibleRefiner(
                    cfg_or,
                    creds_or,
                    provider_name="openrouter",
                    env=or_env,
                    transport=_tx_ref,
                    sleep_fn=lambda _s: None,
                )
                ref_res = ref_p.refine("hello world")
                self.assertEqual(ref_hits[0], 1, label)
                self.assertEqual(ref_res.used_fallback, "asr_draft")
                self.assertIn("insufficient_balance", ref_res.warning, label)
                self.assertEqual(_classify_upstream_error(ref_res.warning), "billing", label)
                self.assertIn("精修余额不足", format_refiner_fallback_hud_text(ref_res.warning, lang="zh"))

                # 3) cli_ping startup preflight: MUST classify as billing (balance/credits)
                rows = _run_startup_preflight_ping(
                    cfg=cfg_or,
                    creds=creds_or,
                    env=or_env,
                    pipe_info=pipe_or,
                    transport=lambda _r, ct=ctype, b=body_b: HttpResponse(
                        429, {"content-type": ct}, b
                    ),
                    timeout_sec=2.0,
                )
                self.assertTrue(
                    any(lbl == "WARN" and "HTTP 429 insufficient_balance" in val for lbl, val in rows),
                    (label, rows),
                )
                self.assertTrue(
                    any(lbl == "Fix:" and "balance/credits" in val for lbl, val in rows),
                    (label, rows),
                )

        # Also verify Gemini ASR/Refiner, DashScope ASR, and Responses API non-200 on plain-text 429
        reset_rate_limit_pacers()
        gem_env = {"GEMINI_API_KEY": "sk-r4-p1-2-gem"}
        cfg_gem = Config()
        cfg_gem.asr.provider = "gemini"
        cfg_gem.asr.max_retries = 1
        cfg_gem.refiner.provider = "gemini"
        cfg_gem.refiner.max_retries = 1
        creds_gem = resolve_credentials(cfg_gem, gem_env)
        g_asr_hits = [0]
        g_asr = GeminiAudioProvider(
            cfg_gem,
            creds_gem,
            env=gem_env,
            transport=lambda _r: (
                g_asr_hits.__setitem__(0, g_asr_hits[0] + 1)
                or HttpResponse(429, {"content-type": "text/plain"}, b"Insufficient balance")
            ),
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(AsrError) as cm_g:
            g_asr.transcribe(wav)
        self.assertEqual(g_asr_hits[0], 1)
        self.assertEqual(_classify_upstream_error(str(cm_g.exception)), "billing")

        g_ref_hits = [0]
        g_ref = GeminiRefiner(
            cfg_gem,
            creds_gem,
            env=gem_env,
            transport=lambda _r: (
                g_ref_hits.__setitem__(0, g_ref_hits[0] + 1)
                or HttpResponse(429, {"content-type": "text/plain"}, b"Insufficient balance")
            ),
            sleep_fn=lambda _s: None,
        )
        g_res = g_ref.refine("hello")
        self.assertEqual(g_ref_hits[0], 1)
        self.assertEqual(_classify_upstream_error(g_res.warning), "billing")

        ds_env = {"DASHSCOPE_API_KEY": "sk-r4-p1-2-ds"}
        cfg_ds = Config()
        cfg_ds.asr.provider = "dashscope"
        cfg_ds.asr.model = "qwen3-asr-flash"
        cfg_ds.asr.max_retries = 1
        ds_hits = [0]
        ds_asr = DashScopeAsrProvider(
            cfg_ds,
            resolve_credentials(cfg_ds, ds_env),
            env=ds_env,
            transport=lambda _r: (
                ds_hits.__setitem__(0, ds_hits[0] + 1)
                or HttpResponse(429, {"content-type": "text/plain"}, b"Insufficient balance")
            ),
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(AsrError) as cm_ds:
            ds_asr.transcribe(wav)
        self.assertEqual(ds_hits[0], 1)
        self.assertEqual(_classify_upstream_error(str(cm_ds.exception)), "billing")

        oai_env = {"OPENAI_API_KEY": "sk-r4-p1-2-oai"}
        cfg_oai = Config(
            refiner=RefinerConfig(
                provider="openai", api="responses", model="gpt-6-luna", max_retries=1
            )
        )
        oai_hits = [0]
        oai_ref = OpenAIResponsesRefiner(
            cfg_oai,
            resolve_credentials(cfg_oai, oai_env),
            env=oai_env,
            transport=lambda _r: (
                oai_hits.__setitem__(0, oai_hits[0] + 1)
                or HttpResponse(429, {"content-type": "text/plain"}, b"Insufficient balance")
            ),
            sleep_fn=lambda _s: None,
        )
        try:
            oai_res = oai_ref.refine("hello")
        finally:
            oai_ref.close()
        self.assertEqual(oai_hits[0], 1)
        self.assertIn("insufficient_balance", oai_res.warning)
        self.assertEqual(_classify_upstream_error(oai_res.warning), "billing")
        reset_rate_limit_pacers()

    def test_r5_p1_regex_boundaries_zero_limit_period_and_multidigit_retry_in(
        self,
    ) -> None:
        """R5 P1-1 & P1-2 regression:
        - 'limit: 0.' (trailing sentence period) MUST stay permanent billing exhaustion (1 request,
          HUD 'billing'), while 'limit: 0.5' and 'limit: 01' remain non-zero limits.
        - Multi-digit / decimal / attached-unit 'Retry in 12 seconds.' & 'Retry in 12s.' with
          'You exceeded your current quota.' MUST classify as recoverable rate_limit (and retry),
          while explicit zero-limit ('limit: 0.') and explicit billing codes retain priority.
        """
        from agent_voice_input.asr_providers import GeminiAudioProvider
        from agent_voice_input.audio_proc import pack_pcm16_mono_wav
        from agent_voice_input.config import Config, resolve_credentials
        from agent_voice_input.http_retry import (
            classify_http_error_category,
            classify_http_failure,
            classify_http_response_rate_limit,
            is_explicit_billing_exhaustion,
            reset_rate_limit_pacers,
        )
        from agent_voice_input.refiner import GeminiRefiner, OpenAICompatibleRefiner

        reset_rate_limit_pacers()
        wav = pack_pcm16_mono_wav([2500, -2500] * 4000)

        # --- P1-1: 'limit: 0.' is permanent billing exhaustion; 'limit: 0.5' & 'limit: 01' are not ---
        zero_dot_payload = {
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "Quota metric limit: 0.",
            }
        }
        zero_dot_bytes = json.dumps(zero_dot_payload).encode("utf-8")
        self.assertTrue(
            is_explicit_billing_exhaustion(
                zero_dot_payload["error"]["message"], error_code="RESOURCE_EXHAUSTED"
            )
        )
        self.assertEqual(classify_http_failure("gemini", 429, {}, zero_dot_payload)[0], "never")
        self.assertEqual(
            classify_http_error_category(
                429,
                error_code="RESOURCE_EXHAUSTED",
                error_message=zero_dot_payload["error"]["message"],
            ),
            "insufficient_quota",
        )
        self.assertEqual(
            classify_http_response_rate_limit("gemini", 429, {}, zero_dot_bytes),
            (False, None, False),
        )

        # Non-zero limits ('limit: 0.5', 'limit: 01') MUST NOT match zero-limit exhaustion
        for non_zero_msg in ("Quota metric limit: 0.5", "Quota metric limit: 01"):
            self.assertFalse(
                is_explicit_billing_exhaustion(non_zero_msg, error_code="RESOURCE_EXHAUSTED"),
                non_zero_msg,
            )
            nz_payload = {
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": non_zero_msg,
                }
            }
            self.assertEqual(
                classify_http_failure("gemini", 429, {}, nz_payload)[0],
                "rate_limit",
                non_zero_msg,
            )
            self.assertEqual(
                classify_http_error_category(
                    429, error_code="RESOURCE_EXHAUSTED", error_message=non_zero_msg
                ),
                "rate_limited",
                non_zero_msg,
            )

        # Real Gemini ASR + Refiner on 'limit: 0.': strictly 1 request, HUD = billing
        gem_env = {"GEMINI_API_KEY": "sk-r5-p1-1-gemini-zero-dot"}
        cfg_gem = Config()
        cfg_gem.asr.provider = "gemini"
        cfg_gem.asr.max_retries = 2
        cfg_gem.refiner.provider = "gemini"
        cfg_gem.refiner.max_retries = 2
        creds_gem = resolve_credentials(cfg_gem, gem_env)

        asr_hits = [0]
        gem_asr = GeminiAudioProvider(
            cfg_gem,
            creds_gem,
            env=gem_env,
            transport=lambda _r: (
                asr_hits.__setitem__(0, asr_hits[0] + 1)
                or HttpResponse(429, {"content-type": "application/json"}, zero_dot_bytes)
            ),
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(AsrError) as cm_dot:
            gem_asr.transcribe(wav)
        self.assertEqual(asr_hits[0], 1)
        self.assertEqual(_classify_upstream_error(str(cm_dot.exception)), "billing")

        ref_hits = [0]
        gem_ref = GeminiRefiner(
            cfg_gem,
            creds_gem,
            env=gem_env,
            transport=lambda _r: (
                ref_hits.__setitem__(0, ref_hits[0] + 1)
                or HttpResponse(429, {"content-type": "application/json"}, zero_dot_bytes)
            ),
            sleep_fn=lambda _s: None,
        )
        ref_dot_res = gem_ref.refine("raw draft")
        self.assertEqual(ref_hits[0], 1)
        self.assertEqual(_classify_upstream_error(ref_dot_res.warning), "billing")

        # --- P1-2: Multi-digit / decimal / attached-unit 'Retry in ...' is recoverable rate_limit ---
        recoverable_msgs = (
            "You exceeded your current quota. Retry in 12 seconds.",
            "You exceeded your current quota. Retry in 12s.",
            "You exceeded your current quota. Retry in 1.5s.",
            "You exceeded your current quota. Retry in 500ms.",
        )
        for msg in recoverable_msgs:
            payload = {"error": {"message": msg}}
            payload_b = json.dumps(payload).encode("utf-8")
            self.assertFalse(is_explicit_billing_exhaustion(msg), msg)
            self.assertEqual(classify_http_failure("openai", 429, {}, payload)[0], "rate_limit", msg)
            self.assertEqual(classify_http_error_category(429, error_message=msg), "rate_limited", msg)
            self.assertTrue(
                classify_http_response_rate_limit("openai", 429, {}, payload_b)[0],
                msg,
            )

        # Real OpenAI-compatible Refiner retries on 'Retry in 12 seconds.' and 'Retry in 12s.'
        or_env = {"OPENROUTER_API_KEY": "sk-r5-p1-2-or"}
        cfg_or = Config()
        cfg_or.refiner.provider = "openrouter"
        cfg_or.refiner.max_retries = 1
        creds_or = resolve_credentials(cfg_or, or_env)
        for retry_msg in (
            "You exceeded your current quota. Retry in 12 seconds.",
            "You exceeded your current quota. Retry in 12s.",
        ):
            reset_rate_limit_pacers()
            err_b = json.dumps({"error": {"message": retry_msg}}).encode("utf-8")
            ok_b = json.dumps({"choices": [{"message": {"content": "recovered text"}}]}).encode("utf-8")
            hits = [0]

            def _transport(_r: Any, _eb: bytes = err_b, _ob: bytes = ok_b, _h: list[int] = hits) -> HttpResponse:
                _h[0] += 1
                if _h[0] == 1:
                    return HttpResponse(429, {"content-type": "application/json"}, _eb)
                return HttpResponse(200, {"content-type": "application/json"}, _ob)

            ref_or = OpenAICompatibleRefiner(
                cfg_or, creds_or, env=or_env, transport=_transport, sleep_fn=lambda _s: None
            )
            res_or = ref_or.refine("raw draft")
            self.assertEqual(hits[0], 2, retry_msg)
            self.assertEqual(res_or.text, "recovered text", retry_msg)

        # Priority invariant: 'limit: 0.' and explicit billing codes still override 'Retry in 12 seconds.'
        zero_with_retry = {
            "error": {
                "code": 429,
                "status": "RESOURCE_EXHAUSTED",
                "message": "Quota metric limit: 0. Retry in 12 seconds.",
            }
        }
        self.assertEqual(classify_http_failure("gemini", 429, {}, zero_with_retry)[0], "never")
        self.assertEqual(
            classify_http_error_category(
                429,
                error_code="RESOURCE_EXHAUSTED",
                error_message=zero_with_retry["error"]["message"],
            ),
            "insufficient_quota",
        )
        explicit_code_with_retry = {
            "error": {
                "code": "insufficient_quota",
                "message": "You exceeded your current quota. Retry in 12 seconds.",
            }
        }
        self.assertEqual(
            classify_http_failure("openai", 429, {}, explicit_code_with_retry)[0], "never"
        )
        self.assertEqual(
            classify_http_error_category(
                429,
                error_code="insufficient_quota",
                error_message=explicit_code_with_retry["error"]["message"],
            ),
            "insufficient_quota",
        )
        reset_rate_limit_pacers()

    def test_format_asr_error_hud_text_all_categories_bilingual_and_redacted(self) -> None:
        secret_url = "https://internal.secret.local/v1?token=sk-leak-99999"
        cases = [
            (f"ffmpeg binary not found ({secret_url})", "缺少 ffmpeg", "ffmpeg not found"),
            (f"codex CLI not found in PATH ({secret_url})", "缺少本地 CLI", "CLI not found"),
            (f"missing openai API key ({secret_url})", "未配语音 Key", "missing ASR key"),
            (f"HTTP 401 unauthorized ({secret_url})", "语音鉴权失败", "ASR auth failed"),
            (f"HTTP 402 payment required ({secret_url})", "语音余额不足", "ASR balance low"),
            (f"HTTP 429 rate limit exceeded ({secret_url})", "语音额度/限流", "ASR quota/rate limit"),
            (f"unknown codex-cli audio model 'gpt-9' ({secret_url})", "语音模型不可用", "ASR model unavailable"),
            (f"codex-cli model 'gpt-6.1-terra' does not support audio input ({secret_url})", "语音模型不可用", "ASR model unavailable"),
            (f"codex-cli model/list returned no audio-capable models ({secret_url})", "语音模型不可用", "ASR model unavailable"),
            (f"codex-cli found multiple audio-capable models without a unique default ({secret_url})", "语音模型不可用", "ASR model unavailable"),
            (f"codex-cli rejected audio input ({secret_url})", "语音模型不可用", "ASR model unavailable"),
            (f"connection timed out after 403ms ({secret_url})", "语音网络超时", "ASR network timeout"),
            (f"HTTP 502 bad gateway ({secret_url})", "识别失败", "Transcription failed"),
        ]
        for raw_err, zh_exp, en_exp in cases:
            zh_unsaved = format_asr_error_hud_text(raw_err, saved_for_retry=False, lang="zh")
            zh_saved = format_asr_error_hud_text(raw_err, saved_for_retry=True, lang="zh")
            en_unsaved = format_asr_error_hud_text(raw_err, saved_for_retry=False, lang="en")
            en_saved = format_asr_error_hud_text(raw_err, saved_for_retry=True, lang="en")
            self.assertEqual(zh_unsaved, f"✕ {zh_exp}")
            self.assertEqual(zh_saved, f"✕ {zh_exp}，已存录音可重试")
            self.assertEqual(en_unsaved, f"✕ {en_exp}")
            self.assertEqual(en_saved, f"✕ {en_exp}, audio saved for retry")
            for rendered in (zh_unsaved, zh_saved, en_unsaved, en_saved):
                self.assertNotIn("secret", rendered)
                self.assertNotIn("sk-leak", rendered)

    def test_plan_main_hud_transition_and_daemon_exits_forward_custom_error_text(self) -> None:
        # 1. plan_main_hud_transition forwards custom text for error/error_retry across all 3 branches
        for hud_st in ("error", "error_retry"):
            for rec_a, next_s in ((True, ""), (False, "recognizing"), (False, "")):
                desired = derive_main_hud(
                    capture_phase=("live" if rec_a else "idle"),
                    capture_silent=False,
                    visible_bg_stage=next_s,
                    visible_bg_count=0,
                )
                calls, _ = plan_main_hud_transition(
                    MainHudState(state="recognizing", bg_count=0),
                    desired,
                    rec_active=rec_a,
                    event_state=hud_st,
                    event_text="✕ 语音鉴权失败，已存录音可重试",
                    event_duration_ms=0,
                    event_silent=False,
                )
                matched = [c for c in calls if c[0] == hud_st]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0][1], "✕ 语音鉴权失败，已存录音可重试")

        # 2. classify_capture_error returns fixed short text for missing ffmpeg, "" otherwise
        _, _, st_ff, _, txt_ff = classify_capture_error(
            AudioError("ffmpeg binary not found (expected in PATH)"),
            lambda e: str(e),
            lang="zh",
        )
        self.assertEqual(st_ff, "capture_failed")
        self.assertEqual(txt_ff, "✕ 缺少 ffmpeg")

        _, _, st_mic, _, txt_mic = classify_capture_error(
            NoMicrophoneError("no mic"),
            lambda e: str(e),
            lang="zh",
        )
        self.assertEqual(st_mic, "no_mic")
        self.assertEqual(txt_mic, "")

        # 3. End-to-end VoiceInputDaemon: capture ffmpeg failure + commit 401 failure emit short HUD copy
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            tracker = SessionTracker(home_dir=Path(td) / "empty", runtime_dir=rt, env={"HOME": td})

            # Capture failure (missing ffmpeg)
            plat_ff = _FakePlatform(capture_exc=AudioError("ffmpeg binary not found in PATH"), lang="zh-CN")
            d_ff = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off"), ui=UiConfig(language="zh")),
                env={"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)},
                runtime_dir=rt,
                platform=plat_ff,
                asr_provider=_StaticAsrProvider(),
                tracker=tracker,
            )
            try:
                res_ff = d_ff.handle_trigger("toggle")
                self.assertFalse(res_ff["ok"])
                err_huds = [c for c in plat_ff.hud_calls if c[0] == "capture_failed"]
                self.assertTrue(err_huds)
                self.assertEqual(err_huds[-1][1], "✕ 缺少 ffmpeg")
            finally:
                d_ff.close()

            # Commit failure (401 auth error, audio stashed -> error_retry with fixed zh copy)
            plat_asr = _FakePlatform(lang="zh-CN")
            tick = [100.0]

            def _next_clock() -> float:
                tick[0] += 1.0
                return tick[0]

            d_asr = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off"), ui=UiConfig(language="zh")),
                env={"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)},
                runtime_dir=rt,
                platform=plat_asr,
                asr_provider=_FailingAsrProvider("dashscope ASR failed (401): invalid api key"),
                tracker=tracker,
                clock_fn=_next_clock,
            )
            try:
                self.assertTrue(d_asr.handle_trigger("toggle")["ok"])
                self.assertTrue(d_asr.handle_trigger("toggle")["ok"])
                # Wait for worker + commit thread to finish
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if any(c[0] in ("error", "error_retry") for c in plat_asr.hud_calls):
                        break
                    time.sleep(0.02)
                err_huds = [c for c in plat_asr.hud_calls if c[0] == "error_retry"]
                self.assertTrue(err_huds, plat_asr.hud_calls)
                self.assertEqual(err_huds[-1][1], "✕ 语音鉴权失败，已存录音可重试")
            finally:
                d_asr.close()

    def test_retry_help_documents_default_clipboard_paste_and_dry_run(self) -> None:
        parser = cli_mod._build_parser()
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            with self.assertRaises(SystemExit) as ctx:
                parser.parse_args(["retry", "--help"])
        self.assertEqual(ctx.exception.code, 0)
        help_txt = buf.getvalue()
        self.assertIn("clipboard", help_txt.lower())
        self.assertIn("--paste", help_txt)
        self.assertIn("--no-paste", help_txt)
        self.assertIn("--dry-run", help_txt)

        # Bilingual README retry lines avoid '|' pipe ambiguity
        for fname in ("README.md", "README.zh-CN.md"):
            lines = (_REPO_ROOT / fname).read_text(encoding="utf-8").splitlines()
            retry_lines = [ln for ln in lines if ln.startswith("agent-voice-input retry")]
            self.assertEqual(len(retry_lines), 1, fname)
            self.assertNotIn(" | ", retry_lines[0], fname)
            self.assertIn("retry --list", retry_lines[0], fname)
            self.assertIn("retry 1 --dry-run", retry_lines[0], fname)


class Roi3OncePreflightAndPromptsTests(unittest.TestCase):
    def test_live_once_rejects_missing_or_placeholder_key_before_create_platform(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            (home / ".agent-voice-input").mkdir(parents=True)
            rt.mkdir()
            base_env = {"HOME": str(home), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}

            # Missing key
            err1 = io.StringIO()
            with (
                mock.patch("agent_voice_input.daemon.create_platform", side_effect=AssertionError("must not open mic")),
                mock.patch("sys.stderr", err1),
            ):
                rc1 = cli_run_mod._run_wav_or_live(
                    wav_file=None,
                    audio_source="live",
                    duration=1.0,
                    dry_run=True,
                    title=None,
                    cfg=Config(refiner=RefinerConfig(provider="off")),
                    env=base_env,
                )
            self.assertEqual(rc1, 1)
            self.assertIn("no Stage 1 ASR API key", err1.getvalue())

            # Placeholder key in .env
            (home / ".agent-voice-input" / ".env").write_text('DASHSCOPE_API_KEY="sk-..."\n', encoding="utf-8")
            err2 = io.StringIO()
            with (
                mock.patch("agent_voice_input.daemon.create_platform", side_effect=AssertionError("must not open mic")),
                mock.patch("sys.stderr", err2),
            ):
                rc2 = cli_run_mod._run_wav_or_live(
                    wav_file=None,
                    audio_source="live",
                    duration=1.0,
                    dry_run=True,
                    title=None,
                    cfg=Config(refiner=RefinerConfig(provider="off")),
                    env={**base_env, "DASHSCOPE_API_KEY": "sk-..."},
                )
            self.assertEqual(rc2, 1)
            self.assertIn("template placeholder", err2.getvalue())

            # Explicit empty --file "" or whitespace is rejected immediately without opening mic
            for empty_wav in ("", "   "):
                err_empty = io.StringIO()
                with (
                    mock.patch("agent_voice_input.daemon.create_platform", side_effect=AssertionError("must not open mic")),
                    mock.patch("sys.stderr", err_empty),
                ):
                    rc_emp = cli_run_mod._run_wav_or_live(
                        wav_file=empty_wav,
                        audio_source="file",
                        duration=1.0,
                        dry_run=True,
                        title=None,
                        cfg=Config(refiner=RefinerConfig(provider="off")),
                        env={**base_env, "DASHSCOPE_API_KEY": "sk-unit-dummy-000012"},
                    )
                self.assertEqual(rc_emp, 1)
                self.assertIn("cannot be empty", err_empty.getvalue())

    def test_live_once_emits_three_stage_stderr_prompts_without_polluting_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            rt.mkdir()
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-unit-dummy-000001",
            }
            fake_plat = _FakePlatform()
            out_buf, err_buf = io.StringIO(), io.StringIO()
            fake_res = PipelineResult(
                seq_id=1,
                ok=True,
                audio_source="fake_mic",
                asr=AsrResult(text="testing one two", provider="dashscope", model="qwen3-asr-flash", latency_ms=10),
                refined=None,
                final_text="testing one two",
                paste=PasteOutcome(False, False, "dry_run", "Ghostty", False),
            )
            with (
                mock.patch("agent_voice_input.daemon.create_platform", return_value=fake_plat),
                mock.patch("agent_voice_input.daemon_pipeline.run_pipeline_once", return_value=fake_res),
                mock.patch("agent_voice_input.daemon_pipeline.build_pipeline_summary", return_value={"ok": True}),
                mock.patch.object(cli_run_mod.time, "sleep", lambda _s: None),
                mock.patch("sys.stdout", out_buf),
                mock.patch("sys.stderr", err_buf),
            ):
                rc = cli_run_mod._run_wav_or_live(
                    wav_file=None,
                    audio_source="live",
                    duration=4.0,
                    dry_run=True,
                    title=None,
                    cfg=Config(refiner=RefinerConfig(provider="off")),
                    env=env,
                )
            self.assertEqual(rc, 0)
            err_txt = err_buf.getvalue()
            i_prep = err_txt.find("Preparing microphone")
            i_rec = err_txt.find("Recording 4.0s — speak now...")
            i_trn = err_txt.find("Transcribing...")
            self.assertTrue(0 <= i_prep < i_rec < i_trn, err_txt)
            self.assertNotIn("Preparing microphone", out_buf.getvalue())
            self.assertNotIn("Transcribing...", out_buf.getvalue())


class Roi4MacosNonGuiGuardTests(unittest.TestCase):
    def test_macos_restart_blocks_before_stop_and_gui_restart_reuses_single_self_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            rt.mkdir()
            fake_shim = Path(td) / "mac_shim"
            fake_shim.write_text("#!/bin/sh\n", encoding="utf-8")
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-mac-test-1234",
            }

            # 1. Non-GUI restart (even when mic_auth == authorized!) blocks BEFORE _cmd_stop
            non_gui_sc = {
                "ax_trusted": True,
                "audio_status": {"mic_auth": "authorized", "has_graphic_session": False},
            }
            err_block = io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.platform", "darwin"),
                mock.patch("agent_voice_input.platform_macos.compile_mac_shim", return_value=(fake_shim, "")),
                mock.patch("agent_voice_input.platform_macos.run_mac_shim_self_check", return_value=(True, non_gui_sc, "")),
                mock.patch.object(cli_run_mod, "_cmd_stop", side_effect=AssertionError("must NOT stop live daemon")),
                mock.patch("sys.stderr", err_block),
            ):
                rc_blk = cli_mod.main(["restart"])
            self.assertEqual(rc_blk, 1)
            self.assertIn("has_graphic_session=false", err_block.getvalue())
            self.assertIn("non-tmux", err_block.getvalue())

            # 2. Normal GUI restart compiles & self-checks ONCE and reuses result in _cmd_start
            class _LiveProc:
                pid = 55555
                returncode = None

                def poll(self) -> None:
                    return None

            gui_sc = {
                "ax_trusted": True,
                "audio_status": {"mic_auth": "authorized", "has_graphic_session": True},
            }
            ctrl_calls = [0]

            def _ctrl(_rt: Path, _req: dict[str, object], timeout_sec: float = 1.0) -> dict[str, object]:
                ctrl_calls[0] += 1
                if ctrl_calls[0] == 1:
                    raise ConnectionRefusedError("stopped")
                return {"ok": True, "pid": 55555, "state": "idle", "shim_ok": True}

            out_ok, err_ok = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.platform", "darwin"),
                mock.patch.object(cli_common_mod, "_is_macbook_laptop", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_macos.compile_mac_shim", return_value=(fake_shim, "")) as m_comp,
                mock.patch("agent_voice_input.platform_macos.run_mac_shim_self_check", return_value=(True, gui_sc, "")) as m_sc,
                mock.patch.object(cli_run_mod, "_cmd_stop", return_value=0) as m_stop,
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=_ctrl),
                mock.patch.object(cli_run_mod.subprocess, "Popen", return_value=_LiveProc()),
                mock.patch.object(cli_ping_mod, "_run_startup_preflight_ping", return_value=[]),
                mock.patch("sys.stdout", out_ok),
                mock.patch("sys.stderr", err_ok),
            ):
                rc_ok = cli_mod.main(["restart"])
            self.assertEqual(rc_ok, 0, out_ok.getvalue() + err_ok.getvalue())
            m_stop.assert_called_once()
            m_comp.assert_called_once()
            m_sc.assert_called_once()

            # 3. Diagnostic escape hatch AGENT_VOICE_INPUT_ALLOW_NON_GUI_START=1 bypasses block
            env_allow = {**env, "AGENT_VOICE_INPUT_ALLOW_NON_GUI_START": "1"}
            ctrl_calls[0] = 0
            with (
                mock.patch.dict(os.environ, env_allow, clear=True),
                mock.patch("sys.platform", "darwin"),
                mock.patch.object(cli_common_mod, "_is_macbook_laptop", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                mock.patch("agent_voice_input.platform_macos.compile_mac_shim", return_value=(fake_shim, "")),
                mock.patch("agent_voice_input.platform_macos.run_mac_shim_self_check", return_value=(True, non_gui_sc, "")),
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=_ctrl),
                mock.patch.object(cli_run_mod.subprocess, "Popen", return_value=_LiveProc()),
                mock.patch.object(cli_ping_mod, "_run_startup_preflight_ping", return_value=[]),
                mock.patch("sys.stdout", io.StringIO()),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                self.assertEqual(cli_mod.main(["start"]), 0)

            # 4. Probe failure or missing has_graphic_session does NOT false-block
            for probe_ret in [(False, {}, "timeout"), (True, {"audio_status": {"mic_auth": "authorized"}}, "")]:
                ctrl_calls[0] = 0
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch("sys.platform", "darwin"),
                    mock.patch.object(cli_common_mod, "_is_macbook_laptop", return_value=False),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/opt/homebrew/bin/ffmpeg"),
                    mock.patch("agent_voice_input.platform_macos.compile_mac_shim", return_value=(fake_shim, "")),
                    mock.patch("agent_voice_input.platform_macos.run_mac_shim_self_check", return_value=probe_ret),
                    mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=_ctrl),
                    mock.patch.object(cli_run_mod.subprocess, "Popen", return_value=_LiveProc()),
                    mock.patch.object(cli_ping_mod, "_run_startup_preflight_ping", return_value=[]),
                    mock.patch("sys.stdout", io.StringIO()),
                    mock.patch("sys.stderr", io.StringIO()),
                ):
                    self.assertEqual(cli_mod.main(["start"]), 0)


class Roi5InstallScriptPathTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX-only: sh execution of install.sh")
    def test_install_sh_dry_run_and_abnormal_path_quoting(self) -> None:
        script = _REPO_ROOT / "install.sh"
        # 1. sh -n syntax check & --dry-run under set -eu
        chk = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)

        with tempfile.TemporaryDirectory() as dry_td:
            dry_env = dict(os.environ)
            dry_env["HOME"] = dry_td
            dry_env.pop("AGENT_VOICE_INPUT_HOME", None)
            dry = subprocess.run(["sh", str(script), "--dry-run"], env=dry_env, capture_output=True, text=True)
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("1. agent-voice-input init", dry.stdout)

        # 2. Fake uv with bin dir containing space and single quote -> Next steps prints safely quoted AVI_BIN
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            weird_bin = root / "my's bin dir"
            weird_bin.mkdir()
            fake_avi = weird_bin / "agent-voice-input"
            fake_avi.write_text("#!/bin/sh\necho 'agent-voice-input 0.19.0-test'\n", encoding="utf-8")
            fake_avi.chmod(0o755)

            uv_dir = root / "uvbin"
            uv_dir.mkdir()
            fake_uv = uv_dir / "uv"
            fake_uv.write_text(
                f"#!/bin/sh\n"
                f"if [ \"$1\" = tool ] && [ \"$2\" = dir ]; then printf '%s\\n' \"{weird_bin}\"; exit 0; fi\n"
                f"exit 0\n",
                encoding="utf-8",
            )
            fake_uv.chmod(0o755)

            # Case A: weird_bin NOT in PATH -> quoted path in Next steps
            env_missing = {
                "HOME": str(root / "h"),
                "PATH": f"{uv_dir}:/usr/bin:/bin",
            }
            res_miss = subprocess.run(["sh", str(script)], env=env_missing, capture_output=True, text=True)
            self.assertEqual(res_miss.returncode, 0, res_miss.stderr)
            expected_q = "'" + str(fake_avi).replace("'", "'\\''") + "'"
            self.assertIn(f"1. {expected_q} init", res_miss.stdout)
            self.assertIn(f"{expected_q} doctor --ping", res_miss.stdout)

            # Case B: older binary shadows weird_bin in PATH -> quoted AVI_BIN in Next steps
            old_dir = root / "oldbin"
            old_dir.mkdir()
            old_avi = old_dir / "agent-voice-input"
            old_avi.write_text("#!/bin/sh\necho 'agent-voice-input 0.1.0'\n", encoding="utf-8")
            old_avi.chmod(0o755)
            env_shadow = {
                "HOME": str(root / "h"),
                "PATH": f"{old_dir}:{uv_dir}:/usr/bin:/bin",
            }
            res_sh = subprocess.run(["sh", str(script)], env=env_shadow, capture_output=True, text=True)
            self.assertEqual(res_sh.returncode, 0, res_sh.stderr)
            self.assertIn("PATH note: current PATH resolves", res_sh.stdout)
            self.assertIn(f"1. {expected_q} init", res_sh.stdout)

            # Case C: weird_bin IS first in PATH -> bare command 'agent-voice-input'
            env_ok = {
                "HOME": str(root / "h"),
                "PATH": f"{weird_bin}:{uv_dir}:/usr/bin:/bin",
            }
            res_ok = subprocess.run(["sh", str(script)], env=env_ok, capture_output=True, text=True)
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            self.assertIn("1. agent-voice-input init", res_ok.stdout)


class Roi6RefinerOnlyBypassAndRoi7IdeTerminalTests(unittest.TestCase):
    def test_doctor_refiner_only_failure_splits_auth_vs_timeout_and_respects_other_failures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            rt.mkdir()
            env = {
                "HOME": str(home),
                "PATH": "",
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DASHSCOPE_API_KEY": "sk-unit-dummy-000002",
                "DEEPSEEK_API_KEY": "sk-unit-dummy-000003",
            }
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="deepseek"),
            )

            wsl_ok = {
                "powershell_ok": True,
                "ps_version": "5.1",
                "wasapi_ok": True,
                "pulse_rdp_ok": True,
                "winmm_devs": 1,
                "fg_process": "WindowsTerminal",
                "fg_title": "codex",
            }

            # 1. Desktop (WSL2): ASR ping OK, Refiner ping 401 -> RC=1 + auto-fallback start hint
            def _tx_auth(req: HttpRequest) -> HttpResponse:
                if "deepseek" in req.url:
                    return HttpResponse(401, {}, b'{"error":"invalid_api_key"}')
                return HttpResponse(200, {}, b'{"data":[{"id":"qwen3-asr-flash"}]}')

            out_auth = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                mock.patch("agent_voice_input.platform_wsl.probe_wsl_host", return_value=wsl_ok),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_auth),
            ):
                rc_auth = cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx_auth)
            self.assertEqual(rc_auth, 1)
            self.assertIn("run 'agent-voice-input start' now", out_auth.getvalue())
            self.assertIn("raw transcript", out_auth.getvalue())

            # 2. Desktop (WSL2): ASR ping OK, Refiner ping timeout (and 'exceeded ... deadline') -> RC=1 + --refiner off hint
            def _tx_to(req: HttpRequest) -> HttpResponse:
                if "deepseek" in req.url:
                    raise TimeoutError("Codex ping exceeded 5.0s deadline")
                return HttpResponse(200, {}, b'{"data":[{"id":"qwen3-asr-flash"}]}')

            out_to = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                mock.patch("agent_voice_input.platform_wsl.probe_wsl_host", return_value=wsl_ok),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_to),
            ):
                rc_to = cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx_to)
            self.assertEqual(rc_to, 1)
            self.assertIn("once --duration 4 --dry-run --refiner off", out_to.getvalue())

            # 2b. Native Linux: refiner-only fail recommends once --file <wav>, NEVER start or live --duration
            out_linux = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", return_value=("ok", "")),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_linux),
            ):
                rc_linux = cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx_auth)
            self.assertEqual(rc_linux, 1)
            next_linux = [ln for ln in out_linux.getvalue().splitlines() if ln.startswith("Next:")][-1]
            self.assertIn("once --file <wav> --dry-run --refiner off", next_linux)
            self.assertNotIn("agent-voice-input start", next_linux)
            self.assertNotIn("--duration 4", next_linux)

            # 2c. Unresponsive daemon + refiner-only fail keeps diagnose/restart guidance, never bare start
            out_unresp = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                mock.patch("agent_voice_input.platform_wsl.probe_wsl_host", return_value=wsl_ok),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status",
                    return_value={"ok": False, "state": "unresponsive", "pid": 9999, "error": "timed out"},
                ),
                mock.patch("sys.stdout", out_unresp),
            ):
                rc_unresp = cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx_auth)
            self.assertEqual(rc_unresp, 1)
            self.assertIn("daemon is unresponsive", out_unresp.getvalue())
            self.assertIn("agent-voice-input restart", out_unresp.getvalue())
            self.assertNotIn("run 'agent-voice-input start' now", out_unresp.getvalue())

            # 3. Host failure (ffmpeg missing) + refiner failure -> MUST NOT emit refiner-only bypass
            out_host = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                mock.patch("agent_voice_input.platform_wsl.probe_wsl_host", return_value=wsl_ok),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", side_effect=AudioError("ffmpeg binary not found")),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value={"ok": False, "state": "stopped"}),
                mock.patch("sys.stdout", out_host),
            ):
                rc_host = cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx_auth)
            self.assertEqual(rc_host, 1)
            self.assertIn("Next: fix the FAIL item(s) above (see Fix:)", out_host.getvalue())
            self.assertNotIn("raw transcript", out_host.getvalue())

            # 4. Refiner fail + running daemon config_drift -> prioritizes restart hint
            stale_daemon = {
                "ok": True,
                "pid": 1234,
                "state": "idle",
                "version": cli_mod.__version__,
                "config_sig": "0000000000000000",
                "config_path": resolve_config_source_path(None, env),
            }
            out_drift = io.StringIO()
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=True),
                mock.patch("agent_voice_input.platform_wsl.probe_wsl_host", return_value=wsl_ok),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("agent_voice_input.control_ipc.probe_daemon_status", return_value=stale_daemon),
                mock.patch("sys.stdout", out_drift),
            ):
                rc_drift = cli_doctor_mod._cmd_doctor(cfg, env, ping=True, transport=_tx_auth)
            self.assertEqual(rc_drift, 1)
            self.assertIn("Next: run 'agent-voice-input restart' to apply config changes", out_drift.getvalue())

    def test_desktop_ide_integrated_terminals_suppress_integrate_tip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            (home / ".claude").mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)

            for ide_env in (
                {"TERM_PROGRAM": "vscode"},
                {"TERM_PROGRAM": "Cursor"},
                {"TERM_PROGRAM": "windsurf"},
                {"TERMINAL_EMULATOR": "JetBrains-JediTerm"},
                {"ZED_TERM": "1"},
            ):
                with self.subTest(ide_env=ide_env):
                    lines = cli_common_mod._format_integrate_tip_lines(
                        {"HOME": str(home), "PATH": "", "WSL_DISTRO_NAME": "Ubuntu", **ide_env},
                        home_dir=home,
                        platform_name="linux",
                        which_fn=lambda _b: None,
                    )
                    self.assertEqual(lines, [])

            # Regular non-tmux WSL2 terminal still emits conditional Tip
            lines_wsl = cli_common_mod._format_integrate_tip_lines(
                {"HOME": str(home), "PATH": "", "WSL_DISTRO_NAME": "Ubuntu"},
                home_dir=home,
                platform_name="linux",
                which_fn=lambda _b: None,
            )
            self.assertEqual(len(lines_wsl), 2)
            self.assertIn("Only needed if running multiple non-tmux windows", lines_wsl[1])


if __name__ == "__main__":
    unittest.main()
