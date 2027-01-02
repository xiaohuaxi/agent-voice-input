"""Unit tests for Stage 2 refiners, host shim invariants, packaging, and VoiceInputDaemon."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import socket as _socket_mod
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _REPO_ROOT / "src"
for _p in (str(_SRC_ROOT), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _is_ci() -> bool:
    return (
        os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"}
        or os.environ.get("AGENT_VOICE_INPUT_CI_NO_SKIP", "").strip().lower() in {"1", "true", "yes"}
    )

from agent_voice_input import __version__  # noqa: E402
from agent_voice_input.asr_base import AsrError, BaseAsrProvider  # noqa: E402
from agent_voice_input.http_retry import reset_rate_limit_pacers  # noqa: E402
from agent_voice_input.http_transport import (  # noqa: E402
    HttpRequest,
    HttpResponse,
)
from agent_voice_input.llm_common import AsrContext, AsrResult  # noqa: E402
from agent_voice_input.audio_proc import pack_pcm16_mono_wav  # noqa: E402
from agent_voice_input.config import ArchiveConfig, Config, ConfigError, HotkeyConfig, RefinerConfig, load_config, load_env_files, parse_toml, resolve_credentials  # noqa: E402
from agent_voice_input.config_toml import _parse_simple_toml  # noqa: E402
from agent_voice_input.daemon import (  # noqa: E402
    MAX_ASR_CHUNK_CONCURRENCY,
    VoiceInputDaemon,
    _transcribe_wav_chunks,
    run_pipeline_once,
    send_control_command,
)
from agent_voice_input.ffmpeg_recorder import FfmpegWavRecorder  # noqa: E402
from agent_voice_input.platform_wsl import (  # noqa: E402
    ForegroundWindow,
    MicrophoneUnavailableError,
    NoMicrophoneError,
    PasteOutcome,
    SHIM_SCRIPT,
    WIN_SHIM_DIR,
    WslPlatform,
    is_windows_terminal_process,
    list_win_shim_sources,
    read_win_shim_source,
)
from agent_voice_input.refiner import GeminiRefiner, OpenAICompatibleRefiner, create_refiner  # noqa: E402
from agent_voice_input.refiner_core import RefinerResult, effective_refiner_timeout_sec  # noqa: E402
from agent_voice_input.refiner_responses import OpenAIResponsesRefiner  # noqa: E402
from agent_voice_input.session_ctx import SessionTracker  # noqa: E402
from agent_voice_input.session_registry import write_session_registry_entry  # noqa: E402
from tests._win_test_helpers import (  # noqa: E402
    assert_private_dir_mode,
    assert_private_file_mode,
    harden_private_path,
    isolated_git_env as _isolated_git_env,
    isolated_git_os_environ as _isolated_git_os_environ,
    win_base_subproc_env as _win_base_subproc_env,
    win_live_registry_pid_context,
    write_fake_exe_stub,
)

import base64
import http.server


def _short_tempdir(prefix: str) -> tempfile.TemporaryDirectory[str]:
    """Use short ``/tmp`` on POSIX (AF_UNIX sun_path 104B limit) and default ``%TEMP%`` on Windows."""
    if os.name != "nt":
        return tempfile.TemporaryDirectory(prefix=prefix, dir="/tmp")
    return tempfile.TemporaryDirectory(prefix=prefix)


def _win_isolated_os_env(env: dict[str, str]) -> dict[str, str]:
    """Wrap an isolated ``os.environ`` override for ``clear=True`` patches (POSIX unchanged; Windows keeps OS vars)."""
    if os.name != "nt":
        return dict(env)
    out = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "TEMP", "TMP")
        if k in os.environ
    }
    out["PYTHONUTF8"] = "1"
    out["PYTHONIOENCODING"] = "utf-8"
    out.update(env)
    if "HOME" in env and "USERPROFILE" not in env:
        out["USERPROFILE"] = env["HOME"]
    return out


def _write_test_registry_entry(runtime_dir: str | Path, **kwargs: object) -> Path:
    """Write a session registry entry, supplying ``agent_pid=os.getpid()`` on native Windows when omitted."""
    if os.name == "nt" and not kwargs.get("agent_pid") and not kwargs.get("pid"):
        kwargs = {**kwargs, "agent_pid": os.getpid()}
    return write_session_registry_entry(runtime_dir, **kwargs)  # type: ignore[arg-type]


def _open_raw_control_socket(
    runtime_dir: Path, timeout_sec: float = 3.0
) -> tuple[_socket_mod.socket, dict[str, str]]:
    """Open a raw daemon control socket (POSIX ``AF_UNIX`` ``control.sock``; Windows loopback TCP ``control.json``)."""
    if os.name != "nt":
        s = _socket_mod.socket(_socket_mod.AF_UNIX, _socket_mod.SOCK_STREAM)
        try:
            s.settimeout(timeout_sec)
            s.connect(str(runtime_dir / "control.sock"))
        except BaseException:
            s.close()
            raise
        return s, {}
    ep = json.loads((runtime_dir / "control.json").read_text(encoding="utf-8"))
    port = int(ep["port"])
    token = str(ep["token"])
    s = _socket_mod.socket(_socket_mod.AF_INET, _socket_mod.SOCK_STREAM)
    try:
        s.setsockopt(_socket_mod.IPPROTO_TCP, _socket_mod.TCP_NODELAY, 1)
        s.settimeout(timeout_sec)
        s.connect(("127.0.0.1", port))
    except BaseException:
        s.close()
        raise
    return s, {"auth_token": token}


def _wait_for_control_socket(runtime_dir: Path, timeout_sec: float = 3.0) -> dict[str, object]:
    """Wait until the daemon control endpoint finishes setup and answers status."""
    deadline = time.monotonic() + timeout_sec
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = send_control_command(runtime_dir, {"cmd": "status"}, timeout_sec=2.0)
            if resp.get("ok"):
                return resp
        except Exception as exc:
            last_err = exc
        time.sleep(0.02)
    ep_name = "control.json" if os.name == "nt" else "control.sock"
    raise AssertionError(
        f"daemon control endpoint at {runtime_dir / ep_name} did not become ready within {timeout_sec}s: {last_err!r}"
    )


def _make_fake_jwt(
    *,
    exp: int | None = 4102444800,
    account_id: str = "acct-unit-test-0001",
    is_fedramp: bool = False,
) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').decode("ascii").rstrip("=")
    payload: dict[str, object] = {"iss": "https://auth.openai.com"}
    if exp is not None:
        payload["exp"] = exp
    if account_id or is_fedramp:
        auth_ns: dict[str, object] = {}
        if account_id:
            auth_ns["chatgpt_account_id"] = account_id
        if is_fedramp:
            auth_ns["chatgpt_account_is_fedramp"] = True
        payload["https://api.openai.com/auth"] = auth_ns
    body = (
        base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )
    return f"{hdr}.{body}.fakesig"


def _write_chatgpt_oauth_store(
    home_dir: Path,
    *,
    access_token: str = "oauth-unit-access-token-0001",
    refresh_token: str = "rt_unit_refresh_token_0001",
    account_sub: str = "sub-unit-test-0001",
    email: str = "alice.unit@example.com",
    status: str = "connected",
    expires_at: int | None = None,
    earliest_refresh_at: int | None = None,
    scope: str | None = None,
) -> Path:
    from agent_voice_input.openai_oauth import REQUIRED_SCOPE, STORE_FILENAME, STORE_VERSION

    auth_dir = home_dir / ".agent-voice-input" / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    harden_private_path(auth_dir, mode=0o700, is_dir=True)
    now = int(time.time())
    exp = (now + 3600) if expires_at is None else expires_at
    er = (now + 1800) if earliest_refresh_at is None else earliest_refresh_at
    eff_scope = f"openid profile email offline_access {REQUIRED_SCOPE}" if scope is None else scope
    store_file = auth_dir / STORE_FILENAME
    store_file.write_text(
        json.dumps(
            {
                "version": STORE_VERSION,
                "active_profile": "default",
                "profiles": {
                    "default": {
                        "client_id": "oaiapp_unit_12345678",
                        "ext_agent_host_id": "11111111-2222-3333-4444-555555555555",
                        "status": status,
                        "access_token": access_token if status == "connected" else "",
                        "refresh_token": refresh_token if status == "connected" else "",
                        "token_type": "Bearer",
                        "scope": eff_scope if status == "connected" else "",
                        "expires_at": exp if status == "connected" else 0,
                        "earliest_refresh_at": er if status == "connected" else 0,
                        "obtained_at": now,
                        "refreshed_at": now,
                        "account_sub": account_sub,
                        "account_email": email,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    harden_private_path(store_file, mode=0o600, is_dir=False)
    return store_file


def _sse_completed_frames(
    deltas: list[str],
    *,
    usage: dict[str, object] | None = None,
    output_only: str = "",
) -> list[str]:
    frames = [
        f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': d}, ensure_ascii=False)}\n\n"
        for d in deltas
    ]
    resp_obj: dict[str, object] = {"id": "resp_mock_1"}
    if usage is not None:
        resp_obj["usage"] = usage
    if output_only:
        resp_obj["output"] = [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": output_only}],
            }
        ]
    frames.append(
        f"data: {json.dumps({'type': 'response.completed', 'response': resp_obj}, ensure_ascii=False)}\n\n"
    )
    return frames


class _LocalResponsesServer:
    """Offline localhost HTTP/1.1 Keep-Alive SSE server (deliberately omits Content-Type on 200)."""

    def __init__(self, responder=None, *, accept_delay_sec: float = 0.0) -> None:
        outer = self
        self.responder = responder
        self.accept_delay_sec = accept_delay_sec
        self.requests: list[dict[str, object]] = []
        self.accepted_conns = 0
        self._lock = threading.Lock()
        self._client_socks: set[object] = set()

        class _Server(http.server.ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

            def get_request(self):
                sock, addr = super().get_request()
                if outer.accept_delay_sec > 0:
                    time.sleep(outer.accept_delay_sec)
                with outer._lock:
                    outer.accepted_conns += 1
                    outer._client_socks.add(sock)
                return sock, addr

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                clen = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(clen) if clen > 0 else b""
                try:
                    parsed_body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                except ValueError:
                    parsed_body = {}
                with outer._lock:
                    seq_no = len(outer.requests) + 1
                    rec = {
                        "seq": seq_no,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "raw_headers": dict(self.headers.items()),
                        "body": parsed_body,
                        "client_port": self.client_address[1],
                    }
                    outer.requests.append(rec)
                if outer.responder is not None:
                    outer.responder(self, rec)
                    return
                inp = parsed_body.get("input") or []
                last_txt = inp[-1]["content"][0]["text"] if inp else ""
                draft = (
                    last_txt.split("<asr_draft_to_clean>\n", 1)[1].split("\n</asr_draft_to_clean>", 1)[0]
                    if "<asr_draft_to_clean>\n" in last_txt
                    else last_txt
                )
                outer.send_sse_200(self, _sse_completed_frames([f"CLEAN#{seq_no}:", draft]))

        self._httpd = _Server(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self._thread.start()

    @staticmethod
    def send_sse_200(
        handler: http.server.BaseHTTPRequestHandler,
        frames: list[str],
        *,
        set_cookies: list[str] = (),
        close_after: bool = False,
    ) -> None:
        handler.send_response(200)
        # Intentionally NO Content-Type header to match real Codex backend HTTP 200 behavior!
        for sc in set_cookies:
            handler.send_header("Set-Cookie", sc)
        handler.send_header("Transfer-Encoding", "chunked")
        handler.send_header("Connection", "close" if close_after else "keep-alive")
        handler.end_headers()
        for fr in frames:
            b = fr.encode("utf-8")
            handler.wfile.write(f"{len(b):x}\r\n".encode("ascii") + b + b"\r\n")
            handler.wfile.flush()
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()
        if close_after:
            handler.close_connection = True

    @staticmethod
    def send_json(
        handler: http.server.BaseHTTPRequestHandler,
        status: int,
        payload: object,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        raw = (
            payload.encode("utf-8")
            if isinstance(payload, str)
            else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        if headers:
            for k, v in headers.items():
                handler.send_header(k, v)
        handler.end_headers()
        handler.wfile.write(raw)
        handler.wfile.flush()

    def close(self) -> None:
        self._httpd.shutdown()
        with self._lock:
            socks = list(self._client_socks)
            self._client_socks.clear()
        for s in socks:
            try:
                s.shutdown(2)
            except Exception:
                pass
            try:
                s.close()
            except Exception:
                pass
        self._httpd.server_close()
        self._thread.join(timeout=3.0)


def _voiced_wav() -> bytes:
    return pack_pcm16_mono_wav([3000, -3000] * 4000)


def _zero_wav(seconds: float = 1.0) -> bytes:
    return pack_pcm16_mono_wav([0] * int(16000 * seconds))


class _FakeAsr(BaseAsrProvider):
    provider_name = "dashscope"

    def __init__(self, text: str = "把 refiner 点 py 改一下", gate_evt: threading.Event | None = None) -> None:
        self.text = text
        self.gate_evt = gate_evt
        self.calls = 0

    def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
        self.calls += 1
        if self.gate_evt is not None:
            self.gate_evt.wait(timeout=3.0)
        return AsrResult(text=self.text, provider="dashscope", model="qwen3-asr-flash", latency_ms=12)


class _FakePlatform:
    def __init__(self, wav_bytes: bytes = b"", source: str = "pulse", paste_outcome: PasteOutcome | None = None) -> None:
        self.wav_bytes = wav_bytes or _voiced_wav()
        self.source = source
        self.paste_outcome = paste_outcome or PasteOutcome(True, True, "ok", "WindowsTerminal")
        self.fg = ForegroundWindow(hwnd=101, process="WindowsTerminal", title="codex [#abcd1234]")
        self.beeps: list[str] = []
        self.huds: list[str] = []
        self.hud_events: list[dict[str, object]] = []
        self.deliveries: list[tuple[str, int, int]] = []
        self.canceled = 0
        self.switched = 0
        self.listener = None

    def start_event_listener(self, cb, *, stop_evt: object = None):
        self.listener = cb

    def get_foreground_window(self) -> ForegroundWindow:
        return self.fg

    def beep(self, kind: str) -> None:
        self.beeps.append(kind)

    def hud(self, state: str, text: str = "", duration_ms: int = 0, **kw: object) -> None:
        self.huds.append(state)
        self.hud_events.append({"state": state, "duration_ms": duration_ms, **kw})

    def start_recording(self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: Any = None) -> None:
        return None

    def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
        return self.wav_bytes, self.source

    def cancel_recording(self) -> None:
        self.canceled += 1

    def switch_to_fallback_audio(self) -> bool:
        self.switched += 1
        return True

    def deliver_text(
        self,
        text: str,
        seq_id: int,
        target_hwnd: int = 0,
        *,
        origin_window: ForegroundWindow | None = None,
        fallback_clipboard_text: str | None = None,
        suppress_beep: object = False,
        is_cancelled: object = None,
        before_clipboard_write: object = None,
        before_commit: object = None,
        same_window_verifier: object = None,
    ) -> PasteOutcome:
        del origin_window, fallback_clipboard_text, suppress_beep
        if callable(is_cancelled) and is_cancelled():
            return PasteOutcome(False, False, "cancelled", "")
        if callable(before_clipboard_write):
            before_clipboard_write()
        if callable(before_commit) and not before_commit():
            return PasteOutcome(False, False, "cancelled", "")
        self.deliveries.append((text, seq_id, target_hwnd))
        return self.paste_outcome

    def close(self, *, deadline: float | None = None) -> None:
        return None


class ExamplesAndShimInvariantsTests(unittest.TestCase):
    def test_example_configs_parse_cleanly_without_secrets_or_typos(self) -> None:
        toml_path = _REPO_ROOT / "config.example.toml"
        env_path = _REPO_ROOT / "config.example.env"
        toml_raw = toml_path.read_text(encoding="utf-8")
        parsed = parse_toml(toml_raw)
        parsed_simple = _parse_simple_toml(toml_raw)
        self.assertEqual(parsed, parsed_simple)
        self.assertEqual(parsed["hotkey"]["key"], "RControl")
        self.assertEqual(parsed["hotkey"]["scope"], "all")
        self.assertIs(parsed["hotkey"]["yield_remote_desktop"], True)
        self.assertEqual(parsed["hotkey"]["ignore_apps"], [])
        self.assertEqual(parsed["ui"]["language"], "auto")
        self.assertEqual(parsed["ui"]["position"], "bottom")
        self.assertEqual(parsed["audio"]["macos_device"], "default")
        self.assertEqual(parsed["asr"]["provider"], "auto")
        self.assertEqual(parsed["asr"]["model"], "")
        self.assertEqual(parsed["asr"]["api"], "auto")
        self.assertEqual(parsed["asr"]["effort"], "")
        self.assertEqual(parsed["refiner"]["provider"], "auto")
        self.assertEqual(parsed["refiner"]["model"], "")
        self.assertEqual(parsed["refiner"]["api"], "auto")
        self.assertEqual(parsed["refiner"]["effort"], "")
        self.assertNotIn("session_max_turns", parsed["refiner"])
        self.assertIn("# session_max_turns = 0", toml_raw)
        self.assertIn("# timeout_ms = 800", toml_raw)
        self.assertNotIn("max_turns_per_thread", toml_raw)
        self.assertNotIn("max_turns_per_thread", (_REPO_ROOT / "README.md").read_text(encoding="utf-8"))
        self.assertNotIn("max_turns_per_thread", (_REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8"))
        cfg, _ = load_config(config_path=toml_path, env={"HOME": "/tmp/nonexistent-home"})
        self.assertEqual(cfg.hotkey.scope, "all")
        self.assertIs(cfg.hotkey.yield_remote_desktop, True)
        self.assertEqual(cfg.hotkey.ignore_apps, ())
        self.assertFalse(hasattr(cfg.hotkey, "only_in_terminals"))
        self.assertEqual(cfg.ui.language, "auto")
        self.assertEqual(cfg.ui.position, "bottom")
        self.assertEqual(cfg.audio.macos_device, "default")
        self.assertEqual(cfg.refiner.provider, "auto")
        self.assertEqual(cfg.refiner.model, "")
        self.assertEqual(cfg.refiner.api, "auto")
        self.assertEqual(cfg.refiner.effective_api("codex"), "responses")
        self.assertEqual(cfg.refiner.effective_api("deepseek"), "chat-completions")
        self.assertIs(cfg.audio.beep, False)

        env_raw = env_path.read_text(encoding="utf-8")
        self.assertNotIn("API_ID", env_raw)
        # All example placeholder API keys stay commented out (matches `init` template) to prevent 401 hijacking
        loaded = load_env_files({}, env_paths=[env_path])
        self.assertEqual(loaded, {})
        for expected_key in (
            "DASHSCOPE_API_KEY",
            "DEEPSEEK_API_KEY",
            "DOUBAO_SPEECH_API_KEY",
            "ARK_API_KEY",
            "OPENROUTER_API_KEY",
            "GEMINI_API_KEY",
            "OPENAI_API_KEY",
            "GROQ_API_KEY",
            "SILICONFLOW_API_KEY",
        ):
            self.assertIn(f"# {expected_key}=", env_raw)
        # Legacy dual-header Doubao credentials stay commented out in config.example.env
        self.assertIn("# DOUBAO_ASR_APP_ID=", env_raw)
        self.assertIn("# DOUBAO_ASR_API_KEY=", env_raw)

    def test_pyproject_and_package_data_integrity(self) -> None:
        pyproject_path = _REPO_ROOT / "pyproject.toml"
        try:
            import tomllib  # type: ignore[import-not-found]
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        except ImportError:
            data = parse_toml(pyproject_path.read_text(encoding="utf-8"))

        proj = data["project"]
        self.assertEqual(proj["name"], "agent-voice-input")
        self.assertEqual(proj["version"], "0.36.1")
        self.assertEqual(proj["requires-python"], ">=3.10")
        self.assertEqual(proj["license"], "Apache-2.0")
        self.assertEqual(
            proj["scripts"]["agent-voice-input"],
            "agent_voice_input._entry:main",
        )
        pkg_data = data["tool"]["setuptools"]["package-data"]["agent_voice_input"]
        self.assertIn("win_shim.ps1", pkg_data)
        self.assertIn("win_shim/*.cs", pkg_data)
        self.assertIn("mac_shim/*.swift", pkg_data)
        manifest_raw = (_REPO_ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        self.assertIn("win_shim.ps1", manifest_raw)
        self.assertIn("recursive-include src/agent_voice_input/win_shim *.cs", manifest_raw)
        self.assertIn("recursive-include src/agent_voice_input/mac_shim *.swift", manifest_raw)
        self.assertIn("prune .agents", manifest_raw)
        self.assertIn("prune .claude", manifest_raw)
        self.assertTrue(SHIM_SCRIPT.is_file())
        self.assertTrue(WIN_SHIM_DIR.is_dir())
        self.assertEqual(
            SHIM_SCRIPT.resolve(),
            (_REPO_ROOT / "src" / "agent_voice_input" / "win_shim.ps1").resolve(),
        )
        self.assertGreaterEqual(len(list_win_shim_sources()), 7)
        self.assertTrue((_REPO_ROOT / "LICENSE").is_file())
        self.assertTrue((_REPO_ROOT / "bin" / "agent-voice-input").is_file())

    def test_responses_effort_mapping_and_no_fast_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _write_chatgpt_oauth_store(tmp)
            env_oai = {"HOME": str(tmp), "OPENAI_API_KEY": "sk-unit-dummy-000001"}

            # 1. ChatGPT OAuth (official /v1/responses) default effort: default gpt-6.1-terra -> "low", explicit gpt-6-luna -> "none", other models -> "low", zero Fast/spoofed headers
            cg_reqs: list[HttpRequest] = []

            def _cg_tx(req: HttpRequest) -> HttpResponse:
                cg_reqs.append(req)
                sse = "".join(_sse_completed_frames(["OAuth精修"])).encode("utf-8")
                return HttpResponse(200, {"content-type": "text/event-stream"}, sse)

            for cg_model, exp_model, exp_eff in (
                ("", "gpt-6.1-terra", "low"),
                ("gpt-6.1-terra", "gpt-6.1-terra", "low"),
                ("gpt-6-luna", "gpt-6-luna", "none"),
                ("gpt-5.4-mini", "gpt-5.4-mini", "low"),
            ):
                cfg_cg = Config(refiner=RefinerConfig(provider="chatgpt", model=cg_model))
                ref_cg = OpenAIResponsesRefiner(cfg_cg, provider_name="chatgpt", env={"HOME": str(tmp)}, transport=_cg_tx)
                try:
                    out_cg = ref_cg.refine("测试默认档位")
                    self.assertEqual(out_cg.text, "OAuth精修")
                finally:
                    ref_cg.close()
                req_cg = cg_reqs[-1]
                self.assertEqual(req_cg.url, "https://api.openai.com/v1/responses")
                body_cg = json.loads(req_cg.body.decode("utf-8"))
                self.assertEqual(body_cg.get("model"), exp_model)
                self.assertEqual(body_cg.get("reasoning"), {"effort": exp_eff})
                self.assertNotIn("service_tier", json.dumps(body_cg).lower())
                hdr_low = {k.lower() for k in req_cg.headers}
                self.assertNotIn("originator", hdr_low)
                self.assertNotIn("chatgpt-account-id", hdr_low)
                self.assertNotIn("x-codex-routing-hint", hdr_low)

            # 2. Verify stateless /responses reasoning effort mapping across recommended("") / concrete / default & strict no-Fast
            srv = _LocalResponsesServer()
            try:
                for eff, expected_wire_eff in (
                    ("", "low"),
                    ("none", "none"),
                    ("minimal", "minimal"),
                    ("low", "low"),
                    ("medium", "medium"),
                    ("high", "high"),
                    ("xhigh", "xhigh"),
                    ("max", "xhigh"),
                    ("default", None),
                ):
                    cfg_eff = Config(
                        refiner=RefinerConfig(
                            provider="openai",
                            api="responses",
                            model="gpt-6-luna",
                            base_url=srv.base_url,
                            effort=eff,
                            timeout_sec=3.0,
                        )
                    )
                    r_eff = OpenAIResponsesRefiner(cfg_eff, env=env_oai)
                    try:
                        out = r_eff.refine("测试档位")
                        self.assertTrue(out.text.endswith(":测试档位"))
                    finally:
                        r_eff.close()
                    sent_body = srv.requests[-1]["body"]
                    assert isinstance(sent_body, dict)
                    raw_json = json.dumps(sent_body).lower()
                    self.assertNotIn("service_tier", raw_json)
                    self.assertNotIn("previous_response_id", sent_body)
                    self.assertIs(sent_body["store"], False)
                    self.assertIs(sent_body["stream"], True)
                    self.assertEqual(sent_body["tools"], [])
                    self.assertEqual(sent_body["tool_choice"], "none")
                    self.assertIs(sent_body["parallel_tool_calls"], False)
                    if expected_wire_eff is None:
                        self.assertNotIn("reasoning", sent_body)
                    else:
                        self.assertEqual(sent_body["reasoning"], {"effort": expected_wire_eff})
                # Reasoning model clamping on /responses: o3/gpt-5-codex-mini clamp none/minimal -> low, gpt-5-mini none -> minimal, gpt-4o-mini omits reasoning
                for c_mod, c_eff, exp_rsn in (
                    ("o3", "none", {"effort": "low"}),
                    ("gpt-5-codex-mini", "minimal", {"effort": "low"}),
                    ("gpt-5-mini", "none", {"effort": "minimal"}),
                    ("gpt-4o-mini", "none", None),
                ):
                    cfg_c = Config(
                        refiner=RefinerConfig(
                            provider="openai",
                            api="responses",
                            model=c_mod,
                            base_url=srv.base_url,
                            effort=c_eff,
                            timeout_sec=3.0,
                        )
                    )
                    r_c = OpenAIResponsesRefiner(cfg_c, env=env_oai)
                    try:
                        r_c.refine("边界模型")
                    finally:
                        r_c.close()
                    self.assertEqual(srv.requests[-1]["body"].get("reasoning"), exp_rsn, (c_mod, c_eff))
            finally:
                srv.close()

    def test_win_shim_static_safety_invariants(self) -> None:
        import re

        shim = read_win_shim_source()
        self.assertIn("LLKHF_INJECTED", shim)
        self.assertIn("_chordTainted", shim)
        self.assertIn("ptt_cancel", shim)
        self.assertIn("CallNextHookEx", shim)
        self.assertIn("SendPasteChord", shim)
        self.assertIn("KEYEVENTF_EXTENDEDKEY", shim)
        self.assertIn("focus_changed", shim)
        self.assertIn("SoundPlayer", shim)
        self.assertIn("ShowWithoutActivation", shim)
        self.assertIn("0x08000000", shim)  # WS_EX_NOACTIVATE
        self.assertIn("IsQuitTimer", shim)  # WinForms Timer WM_TIMER must never exit bridgeLoop
        self.assertIn("[int]$Beep = 0", shim)
        self.assertIn("IAudioClient", shim)
        self.assertIn("IAudioCaptureClient", shim)
        self.assertIn("0x88000000u", shim)
        self.assertIn("wasapi_zero_packets", shim)
        # Two-stage HUD copy & colors + backward-compatible 'processing' alias
        self.assertIn('st == "recognizing" || st == "processing"', shim)
        self.assertIn(r"\u25D0 \u8BED\u97F3\u8BC6\u522B\u2026", shim)
        self.assertIn("Color.FromArgb(56, 189, 248)", shim)
        self.assertIn('st == "refining"', shim)
        self.assertIn(r"\u25C8 \u6574\u7406\u7CBE\u4FEE\u2026", shim)
        self.assertIn("Color.FromArgb(208, 156, 255)", shim)
        self.assertIn("Color.FromArgb(251, 191, 36)", shim)
        self.assertIn("Color.FromArgb(64, 18, 26)", shim)
        self.assertIn("Color.FromArgb(72, 38, 12)", shim)
        self.assertIn("Color.FromArgb(242, 255, 255, 255)", shim)
        self.assertNotIn("save vrec", shim)
        self.assertNotIn("[Console]::Beep", shim)
        self.assertNotIn("QueueUserWorkItem", shim)
        self.assertNotIn("GetText", shim)  # never saves/restores old clipboard
        self.assertIn("IsAnyPasteBlockingKeyDown", shim)
        self.assertIn("hotkey_held", shim)
        self.assertIn("force_clipboard_only", shim)
        self.assertIn("Set-ClipboardText", shim)
        self.assertIn("Send-PasteFallbackReply", shim)
        self.assertIn("$sendReason = [VoiceWinShim]::ClassifySendInputResult($sentCount, $expectedCount)", shim)
        self.assertIn('if ($clipOk) { $reason } else { [string]$clipRes.reason }', shim)
        self.assertIn("send_input_sent = [int]$sentCount; send_input_expected = [int]$expectedCount; send_input_err = [int]$sendErr", shim)
        self.assertNotIn("$fbOk", shim)
        self.assertNotIn("$fbTxt", shim)
        send_defs = re.findall(r"public static bool SendPasteChord\([^)]*\)\s*\{[^}]*\}", shim, re.S)
        self.assertGreaterEqual(len(send_defs), 2)
        for sd in send_defs:
            self.assertNotIn("Thread.Sleep", sd)
        ps1_only = SHIM_SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("Start-Sleep", ps1_only.split('elseif ($op -eq "paste")', 1)[1])

    def test_win_shim_send_input_partial_and_failed_logging(self) -> None:
        from unittest import mock
        from agent_voice_input import platform_win_shim

        custom_secret = "tok-custom-env-secret-9876543210"
        cfg = Config()
        cfg.asr.api_key_env = "CUSTOM_WIN_TEST_KEY"
        plat = WslPlatform(cfg, env={"CUSTOM_WIN_TEST_KEY": custom_secret})
        origin = ForegroundWindow(hwnd=101, process="WindowsTerminal", title="bash")
        secret_speech = "super secret dictated body sk-proj-0123456789abcdef0123456789abcdef"

        for reply, exp_clip, exp_reason in (
            (
                {
                    "ok": True,
                    "pasted": False,
                    "clipboard": True,
                    "reason": "send_input_partial",
                    "send_input_sent": 2,
                    "send_input_expected": 4,
                    "send_input_err": 5,
                    "fg_process": f"WindowsTerminal-{custom_secret}",
                },
                True,
                "send_input_partial",
            ),
            (
                {
                    "ok": True,
                    "pasted": False,
                    "clipboard": True,
                    "reason": "send_input_failed",
                    "send_input_sent": 0,
                    "send_input_expected": 4,
                    "send_input_err": 5,
                    "fg_process": "WindowsTerminal",
                },
                True,
                "send_input_failed",
            ),
            (
                {
                    "ok": True,
                    "pasted": False,
                    "clipboard": False,
                    "reason": "clipboard_changed",
                    "send_input_sent": 1,
                    "send_input_expected": 4,
                    "send_input_err": 5,
                    "fg_process": "WindowsTerminal",
                },
                False,
                "clipboard_changed",
            ),
        ):
            with self.subTest(reply_reason=reply["reason"]):
                def _fake_rpc(req: dict[str, object], **_kw: object) -> dict[str, object]:
                    if req.get("cmd") == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    return dict(reply)

                with mock.patch.object(plat, "_ensure_shim", return_value=True), mock.patch.object(
                    plat, "_flush_shim_events", return_value=True
                ), mock.patch.object(
                    plat, "_dispatch_paste_rpc", side_effect=_fake_rpc
                ), self.assertLogs(platform_win_shim.logger, level="WARNING") as cm:
                    out = plat.deliver_text(
                        secret_speech,
                        1,
                        origin_window=origin,
                    )
                self.assertFalse(out.pasted)
                self.assertEqual(out.clipboard, exp_clip)
                self.assertEqual(out.reason, exp_reason)
                self.assertFalse(out.used_clipboard_paste)
                joined = "\n".join(cm.output)
                self.assertIn("win_shim SendInput incomplete:", joined)
                self.assertIn(f"reason={exp_reason}", joined)
                self.assertIn(f"sent={reply['send_input_sent']}/{reply['send_input_expected']}", joined)
                self.assertIn("win32_err=5", joined)
                self.assertNotIn("super secret dictated body", joined)
                self.assertNotIn("sk-proj-", joined)
                self.assertNotIn(custom_secret, joined)


class RefinerProtocolAndFallbackTests(unittest.TestCase):
    def test_responses_luna_incremental_delta_rotation_and_generation_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td, win_live_registry_pid_context():
            tmp = Path(td)
            _write_chatgpt_oauth_store(tmp, account_sub="sub-stateless-01")
            env_oai = {"HOME": str(tmp), "OPENAI_API_KEY": "sk-oai-stateless-01"}
            sid = "abcd1234-0000-0000-0000-000000000001"
            sdir = tmp / ".codex" / "sessions" / "2026" / "11" / "13"
            sdir.mkdir(parents=True)
            rollout = sdir / f"rollout-2026-{sid}.jsonl"
            meta_ln = json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(tmp)}}) + "\n"
            rollout.write_text(
                meta_ln
                + json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "请检查 refiner.py"}]}}})
                + "\n",
                encoding="utf-8",
            )
            _write_test_registry_entry(tmp, cli="codex", session_id=sid, jsonl_path=str(rollout), cwd=str(tmp))
            tracker = SessionTracker(home_dir=tmp, env={}, runtime_dir=tmp, proc_root=tmp / "empty_proc")
            snap = tracker.sync_session(window_title="codex [#abcd1234]")
            self.assertIsNotNone(snap)
            assert snap is not None

            srv = _LocalResponsesServer()
            cfg = Config(
                refiner=RefinerConfig(
                    provider="openai",
                    api="responses",
                    model="gpt-6-luna",
                    base_url=srv.base_url,
                    effort="low",
                    timeout_sec=5.0,
                )
            )
            ref = OpenAIResponsesRefiner(cfg, env=env_oai)
            try:
                r1 = ref.refine("把 refiner 点 py 修一下", session_key=snap.session_key, tracker=tracker)
                self.assertEqual(r1.text, "CLEAN#1:把 refiner 点 py 修一下")
                self.assertEqual(r1.used_fallback, "")

                r2 = ref.refine("再跑单测", session_key=snap.session_key, tracker=tracker)
                self.assertEqual(r2.text, "CLEAN#2:再跑单测")

                with rollout.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "content": [{"type": "text", "text": "已更新 daemon.py"}]}}}) + "\n")
                tracker.sync_session(window_title="codex [#abcd1234]")
                r3 = ref.refine("继续提交", session_key=snap.session_key, tracker=tracker)
                self.assertEqual(r3.text, "CLEAN#3:继续提交")

                rollout.write_text(
                    meta_ln
                    + json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "全新上下文"}]}}})
                    + "\n",
                    encoding="utf-8",
                )
                tracker.sync_session(window_title="codex [#abcd1234]")
                r4 = ref.refine("第四句", session_key=snap.session_key, tracker=tracker)
                self.assertEqual(r4.text, "CLEAN#4:第四句")
            finally:
                ref.close()
                srv.close()

            self.assertEqual(len(srv.requests), 4)
            # Keep-Alive socket reused across all 4 sequential requests!
            ports = [r["client_port"] for r in srv.requests]
            self.assertEqual(len(set(ports)), 1)

            b0 = srv.requests[0]["body"]
            b1 = srv.requests[1]["body"]
            b2 = srv.requests[2]["body"]
            b3 = srv.requests[3]["body"]
            assert isinstance(b0, dict) and isinstance(b1, dict) and isinstance(b2, dict) and isinstance(b3, dict)
            # Custom loopback URL never leaks prompt_cache_key or session-id
            for b in (b0, b1, b2, b3):
                self.assertNotIn("prompt_cache_key", b)

            # Developer context chunk + final user draft layout with zero prior draft residue!
            self.assertEqual([it["role"] for it in b0["input"]], ["developer", "user"])
            self.assertIn("<session_reference_log", b0["input"][0]["content"][0]["text"])
            self.assertIn("refiner.py", b0["input"][0]["content"][0]["text"])
            self.assertNotIn("把 refiner 点 py 修一下", json.dumps(b1["input"], ensure_ascii=False))
            self.assertEqual(b0["input"][0]["content"][0]["text"], b1["input"][0]["content"][0]["text"])
            self.assertIn("daemon.py", b2["input"][0]["content"][0]["text"])
            self.assertIn("全新上下文", b3["input"][0]["content"][0]["text"])
            self.assertNotIn("daemon.py", b3["input"][0]["content"][0]["text"])

            # Official ChatGPT OAuth sends deterministic prompt_cache_key + session-id (and NO spoofed codex headers)
            oauth_reqs: list[HttpRequest] = []

            def _oauth_tx(req: HttpRequest) -> HttpResponse:
                oauth_reqs.append(req)
                return HttpResponse(200, {"content-type": "text/event-stream"}, "".join(_sse_completed_frames(["ok"])).encode("utf-8"))

            ref_cg = OpenAIResponsesRefiner(
                Config(refiner=RefinerConfig(provider="chatgpt")),
                provider_name="chatgpt",
                env={"HOME": str(tmp)},
                transport=_oauth_tx,
            )
            try:
                ref_cg.refine("第一句", session_key=snap.session_key, tracker=tracker)
                ref_cg.refine("第二句", session_key=snap.session_key, tracker=tracker)
            finally:
                ref_cg.close()
            self.assertEqual(len(oauth_reqs), 2)
            ob0 = json.loads(oauth_reqs[0].body.decode("utf-8"))
            ob1 = json.loads(oauth_reqs[1].body.decode("utf-8"))
            self.assertEqual(ob0["prompt_cache_key"], ob1["prompt_cache_key"])
            self.assertEqual(oauth_reqs[0].headers.get("session-id"), ob0["prompt_cache_key"])
            hdr_low = {k.lower() for k in oauth_reqs[0].headers}
            for removed_hdr in ("thread-id", "chatgpt-account-id", "originator", "x-codex-routing-hint"):
                self.assertNotIn(removed_hdr, hdr_low)

    def test_responses_fallbacks_to_asr_draft_and_redacts_detail_and_sse_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            secret_acct = "acct-" + ("9" * 16)
            secret_tok = "sk-oai-secret-" + ("7" * 20)
            env = {"HOME": str(tmp), "DASHSCOPE_API_KEY": "MOCK_SECRET_9999", "OPENAI_API_KEY": secret_tok}

            mode_box = ["fastapi_detail"]

            def err_responder(handler, _rec) -> None:
                m = mode_box[0]
                if m == "fastapi_detail":
                    _LocalResponsesServer.send_json(
                        handler,
                        400,
                        {"detail": f"Store must be false for {secret_acct} key=MOCK_SECRET_9999 tok={secret_tok}"},
                    )
                else:
                    _LocalResponsesServer.send_sse_200(
                        handler,
                        [
                            "data: "
                            + json.dumps(
                                {
                                    "type": "response.failed",
                                    "response": {
                                        "error": {
                                            "code": "invalid_prompt",
                                            "message": f"blocked {secret_acct} MOCK_SECRET_9999",
                                        }
                                    },
                                }
                            )
                            + "\n\n"
                        ],
                    )

            srv = _LocalResponsesServer(responder=err_responder)
            cfg = Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv.base_url, timeout_sec=3.0))
            ref = OpenAIResponsesRefiner(cfg, env=env)
            try:
                res1 = ref.refine("绝不丢失的用户原话")
                self.assertEqual(res1.text, "绝不丢失的用户原话")
                self.assertEqual(res1.provider, "openai")
                self.assertEqual(res1.used_fallback, "asr_draft")
                self.assertIn("HTTP 400 (bad_request)", res1.warning)
                for forbidden in ("MOCK_SECRET_9999", secret_acct, secret_tok):
                    self.assertNotIn(forbidden, res1.warning)

                mode_box[0] = "sse_failed"
                res2 = ref.refine("流内错误回退原话")
                self.assertEqual(res2.text, "流内错误回退原话")
                self.assertEqual(res2.used_fallback, "asr_draft")
                for forbidden in ("MOCK_SECRET_9999", secret_acct, secret_tok):
                    self.assertNotIn(forbidden, res2.warning)

                # Single-hop ASR result bypasses Stage 2 automatically
                single = AsrResult(
                    text="Gemini单跳已精修",
                    provider="gemini",
                    model="gemini-2.5-flash",
                    latency_ms=50,
                    is_single_hop_refined=True,
                )
                res3 = ref.refine(single)
                self.assertEqual(res3.text, "Gemini单跳已精修")
                self.assertEqual(res3.used_fallback, "single_hop_passthrough")
            finally:
                ref.close()
                srv.close()

    def test_built_in_and_openai_compatible_refiners_effort_and_error_redaction(self) -> None:
        seen: list[HttpRequest] = []
        fake_val = "dummy-volc-" + ("0" * 12)
        gem_fake = "dummy-gem-" + ("9" * 12)
        env = {
            "HUOSHAN_API_KEY": fake_val,
            "OPENROUTER_API_KEY": "sk-or-v1-" + ("1" * 16),
            "DASHSCOPE_API_KEY": "dummy-dash-" + ("2" * 12),
            "GROQ_API_KEY": "gsk_" + ("3" * 16),
            "SILICONFLOW_API_KEY": "sk-sf-" + ("4" * 14),
            "OPENAI_API_KEY": "sk-oai-" + ("5" * 14),
            "GEMINI_API_KEY": gem_fake,
        }

        def ok_transport(req: HttpRequest) -> HttpResponse:
            seen.append(req)
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "整理后的云端输出"}}]}).encode("utf-8"),
            )

        # 1. Volcengine Ark built-in provider resolves default URL, default model & HUOSHAN_API_KEY/ARK_API_KEY
        cfg_volc = Config(refiner=RefinerConfig(provider="volcengine"))
        creds = resolve_credentials(cfg_volc, env)
        ref = create_refiner(cfg_volc, creds, env=env, transport=ok_transport)
        self.assertIsInstance(ref, OpenAICompatibleRefiner)
        out = ref.refine("火山初稿", fallback_context="user: hi")
        self.assertEqual(out.text, "整理后的火山输出" if False else "整理后的云端输出")
        self.assertEqual(out.provider, "volcengine")
        self.assertEqual(out.model, "doubao-seed-2-0-mini-260428")
        self.assertEqual(seen[0].url, "https://ark.cn-beijing.volces.com/api/v3/chat/completions")
        self.assertEqual(seen[0].headers.get("Authorization"), f"Bearer {fake_val}")
        volc_payload = json.loads(seen[0].body.decode("utf-8"))
        self.assertEqual(volc_payload.get("thinking"), {"type": "disabled"})

        def err_transport(_req: HttpRequest) -> HttpResponse:
            return HttpResponse(500, {}, f"upstream leaked {fake_val}".encode("utf-8"))

        ref_err = OpenAICompatibleRefiner(cfg_volc, creds, env=env, transport=err_transport)
        fb = ref_err.refine("保留原稿")
        self.assertEqual(fb.text, "保留原稿")
        self.assertEqual(fb.used_fallback, "asr_draft")
        self.assertNotIn(fake_val, fb.warning)

        # 2. OpenRouter, DashScope, Volcengine, DeepSeek, Groq, SiliconFlow, OpenAI, and keyless loopback openai-compatible
        matrix = [
            ("openrouter", "", "", "", "https://openrouter.ai/api/v1/chat/completions", "google/gemini-3.8-flash", {"reasoning": {"effort": "low"}}),
            ("openrouter", "", "", "none", "https://openrouter.ai/api/v1/chat/completions", "google/gemini-3.8-flash", {"reasoning": {"effort": "minimal"}}),
            ("openrouter", "", "", "low", "https://openrouter.ai/api/v1/chat/completions", "google/gemini-3.8-flash", {"reasoning": {"effort": "low"}}),
            ("openrouter", "", "", "default", "https://openrouter.ai/api/v1/chat/completions", "google/gemini-3.8-flash", {}),
            ("openrouter", "google/gemini-2.5-flash-lite", "", "low", "https://openrouter.ai/api/v1/chat/completions", "google/gemini-2.5-flash-lite", {"reasoning": {"effort": "low"}}),
            ("openrouter", "google/gemini-2.5-flash-lite", "", "", "https://openrouter.ai/api/v1/chat/completions", "google/gemini-2.5-flash-lite", {"reasoning": {"effort": "low"}}),
            ("openrouter", "google/gemini-2.5-flash-lite", "", "none", "https://openrouter.ai/api/v1/chat/completions", "google/gemini-2.5-flash-lite", {"reasoning": {"effort": "none"}}),
            ("openrouter", "google/gemini-2.5-flash-lite", "", "default", "https://openrouter.ai/api/v1/chat/completions", "google/gemini-2.5-flash-lite", {}),
            ("openrouter", "minimax/minimax-m3.1-flash", "", "", "https://openrouter.ai/api/v1/chat/completions", "minimax/minimax-m3.1-flash", {"reasoning": {"effort": "low"}}),
            ("openrouter", "minimax/minimax-m3.1-flash", "", "none", "https://openrouter.ai/api/v1/chat/completions", "minimax/minimax-m3.1-flash", {"reasoning": {"effort": "minimal"}}),
            ("openrouter", "anthropic/claude-haiku-5.5", "", "none", "https://openrouter.ai/api/v1/chat/completions", "anthropic/claude-haiku-5.5", {"reasoning": {"effort": "none"}}),
            ("dashscope", "", "", "", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions", "qwen3.8-flash", {"enable_thinking": False}),
            ("dashscope", "", "", "low", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions", "qwen3.8-flash", {"enable_thinking": True}),
            ("groq", "", "", "low", "https://api.groq.com/openai/v1/chat/completions", "llama-3.3-70b-versatile", {}),
            ("siliconflow", "", "", "low", "https://api.siliconflow.cn/v1/chat/completions", "Qwen/Qwen2.5-7B-Instruct", {}),
            # Explicit api="chat-completions" on openai: reasoning models send reasoning_effort & omit temperature;
            # non-reasoning override gpt-4o-mini omits reasoning_effort so it never 400s
            ("openai", "", "", "low", "https://api.openai.com/v1/chat/completions", "gpt-6.1-terra", {"reasoning_effort": "low"}),
            ("openai", "gpt-4o-mini", "", "low", "https://api.openai.com/v1/chat/completions", "gpt-4o-mini", {}),
            ("openai", "gpt-4o-mini", "", "none", "https://api.openai.com/v1/chat/completions", "gpt-4o-mini", {}),
            ("openai", "o4-mini", "", "medium", "https://api.openai.com/v1/chat/completions", "o4-mini", {"reasoning_effort": "medium"}),
            ("openai", "o4-mini", "", "none", "https://api.openai.com/v1/chat/completions", "o4-mini", {"reasoning_effort": "low"}),
            ("openai", "gpt-5-mini", "", "default", "https://api.openai.com/v1/chat/completions", "gpt-5-mini", {}),
            ("openai", "gpt-5-mini", "", "none", "https://api.openai.com/v1/chat/completions", "gpt-5-mini", {"reasoning_effort": "minimal"}),
            ("openai", "gpt-6-luna", "", "none", "https://api.openai.com/v1/chat/completions", "gpt-6-luna", {"reasoning_effort": "none"}),
            # Custom third-party base_url on openai stays conservatively on chat-completions under api="auto"
            ("openai", "gpt-6-luna", "https://relay.example.com/v1", "low", "https://relay.example.com/v1/chat/completions", "gpt-6-luna", {"reasoning_effort": "low"}),
            ("openrouter", "openai/o3-mini", "", "low", "https://openrouter.ai/api/v1/chat/completions", "openai/o3-mini", {"reasoning": {"effort": "low"}}),
            ("openrouter", "openai/o3-mini", "", "none", "https://openrouter.ai/api/v1/chat/completions", "openai/o3-mini", {"reasoning": {"effort": "low"}}),
            ("openai-compatible", "deepseek-flash", "https://api.deepseek.com/v1", "", "https://api.deepseek.com/v1/chat/completions", "deepseek-flash", {"thinking": {"type": "disabled"}}),
            ("openai-compatible", "local-qwen", "http://127.0.0.1:8000/v1", "", "http://127.0.0.1:8000/v1/chat/completions", "local-qwen", {}),
        ]
        no_temp_models = {"o4-mini", "gpt-5-mini", "gpt-6-luna", "gpt-6.1-terra", "openai/o3-mini"}
        for prov, m_override, b_url, eff, exp_url, exp_model, exp_extra in matrix:
            with self.subTest(prov=prov, model=m_override, base_url=b_url, effort=eff):
                seen.clear()
                sub_env = {} if (prov == "openai-compatible" and "127.0.0.1" in b_url) else env
                api_override = "chat-completions" if (prov == "openai" and not b_url) else "auto"
                c = Config(
                    refiner=RefinerConfig(
                        provider=prov, model=m_override, api=api_override, base_url=b_url, effort=eff
                    )
                )
                r_inst = create_refiner(c, resolve_credentials(c, sub_env), env=sub_env, transport=ok_transport)
                res_m = r_inst.refine("测试初稿")
                self.assertEqual(res_m.provider, prov)
                self.assertEqual(res_m.model, exp_model)
                self.assertEqual(seen[0].url, exp_url)
                p_json = json.loads(seen[0].body.decode("utf-8"))
                self.assertEqual(p_json["model"], exp_model)
                for k, v in exp_extra.items():
                    self.assertEqual(p_json.get(k), v)
                if exp_model in no_temp_models:
                    self.assertNotIn("temperature", p_json)
                else:
                    self.assertEqual(p_json.get("temperature"), 0.1)
                if "reasoning" not in exp_extra:
                    self.assertNotIn("reasoning", p_json)
                if "reasoning_effort" not in exp_extra:
                    self.assertNotIn("reasoning_effort", p_json)
                if "thinking" not in exp_extra:
                    self.assertNotIn("thinking", p_json)
                if "enable_thinking" not in exp_extra:
                    self.assertNotIn("enable_thinking", p_json)

        # 2b. Default official [refiner] provider="openai" (api="auto", empty or api.openai.com base_url)
        #     routes to stateless OpenAIResponsesRefiner (/v1/responses, store=false, no service_tier)
        oai_resp_seen: list[HttpRequest] = []

        def oai_resp_tx(req: HttpRequest) -> HttpResponse:
            oai_resp_seen.append(req)
            ev = {
                "type": "response.completed",
                "response": {
                    "usage": {"input_tokens": 200, "input_tokens_details": {"cached_tokens": 128}, "output_tokens": 8},
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "官方 Responses OK"}]}],
                },
            }
            return HttpResponse(200, {"content-type": "text/event-stream"}, f"data: {json.dumps(ev)}\n\n".encode("utf-8"))

        cfg_oai_default = Config(refiner=RefinerConfig(provider="openai"))
        r_oai_default = create_refiner(cfg_oai_default, resolve_credentials(cfg_oai_default, env), env=env, transport=oai_resp_tx)
        self.assertIsInstance(r_oai_default, OpenAIResponsesRefiner)
        self.assertEqual(r_oai_default.provider_name, "openai")
        try:
            res_oai_def = r_oai_default.refine("测试初稿", session_key="s-oai-def", fallback_context="ctx_0")
            self.assertEqual((res_oai_def.provider, res_oai_def.model, res_oai_def.text), ("openai", "gpt-6.1-terra", "官方 Responses OK"))
            self.assertEqual((res_oai_def.input_tokens, res_oai_def.cached_input_tokens), (200, 128))
            self.assertEqual(oai_resp_seen[0].url, "https://api.openai.com/v1/responses")
            oai_p = json.loads(oai_resp_seen[0].body.decode("utf-8"))
            self.assertEqual(oai_p["store"], False)
            self.assertEqual(oai_p["stream"], True)
            self.assertEqual(oai_p["reasoning"], {"effort": "low"})
            self.assertNotIn("service_tier", oai_p)
            self.assertTrue(oai_p.get("prompt_cache_key"))
        finally:
            r_oai_default.close()

        # 3. Native Gemini Stage 2 refiner (:generateContent + thinkingConfig + thought filtering + fallback redaction)
        gem_seen: list[HttpRequest] = []

        def gem_ok_tx(req: HttpRequest) -> HttpResponse:
            gem_seen.append(req)
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {"thought": True, "text": "internal thought"},
                                        {"text": "Gemini 精修定稿"},
                                    ]
                                }
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
            )

        cfg_gem = Config(refiner=RefinerConfig(provider="gemini", effort="low"))
        gem_ref = create_refiner(cfg_gem, resolve_credentials(cfg_gem, env), env=env, transport=gem_ok_tx)
        self.assertIsInstance(gem_ref, GeminiRefiner)
        gem_out = gem_ref.refine("Gemini 初稿", fallback_context="上下文")
        self.assertEqual(gem_out.text, "Gemini 精修定稿")
        self.assertEqual(gem_out.provider, "gemini")
        self.assertEqual(gem_out.model, "gemini-3.7-flash")
        self.assertIn("models/gemini-3.7-flash:generateContent", gem_seen[0].url)
        gem_body = json.loads(gem_seen[0].body.decode("utf-8"))
        self.assertEqual(gem_body["generationConfig"]["thinkingConfig"], {"thinkingLevel": "low"})

        # Legacy Gemini 2.5 keeps thinkingBudget
        gem_seen.clear()
        cfg_gem25 = Config(refiner=RefinerConfig(provider="gemini", model="gemini-2.5-flash-lite", effort="low"))
        gem_ref25 = create_refiner(cfg_gem25, resolve_credentials(cfg_gem25, env), env=env, transport=gem_ok_tx)
        gem_ref25.refine("Gemini 2.5 初稿")
        self.assertEqual(
            json.loads(gem_seen[0].body.decode("utf-8"))["generationConfig"]["thinkingConfig"],
            {"thinkingBudget": 1024},
        )

        gem_err_ref = GeminiRefiner(
            cfg_gem,
            resolve_credentials(cfg_gem, env),
            env=env,
            transport=lambda _r: HttpResponse(500, {}, f"bad key {gem_fake}".encode("utf-8")),
        )
        gem_fb = gem_err_ref.refine("Gemini 保底原稿")
        self.assertEqual(gem_fb.text, "Gemini 保底原稿")
        self.assertEqual(gem_fb.used_fallback, "asr_draft")
        self.assertNotIn(gem_fake, gem_fb.warning)

        # Legacy / invalid refiner provider raises ConfigError; cross-stage alias 'doubao' normalizes to 'volcengine'
        with self.assertRaises(ConfigError):
            create_refiner(Config(refiner=RefinerConfig(provider="codex-luna")))
        with self.assertRaises(ConfigError):
            create_refiner(Config(refiner=RefinerConfig(provider="unknown-refiner")))
        ref_db_alias = create_refiner(Config(refiner=RefinerConfig(provider="doubao")), env=env)
        self.assertIsInstance(ref_db_alias, OpenAICompatibleRefiner)
        self.assertEqual(ref_db_alias.provider_name, "volcengine")

    def test_http_refiners_redact_secret_spanning_180_char_truncation_boundary(self) -> None:
        volc_secret = "volcprefix-" + ("0" * 16)
        gem_secret = "geminiprefix-" + ("9" * 16)
        env = {
            "HUOSHAN_API_KEY": volc_secret,
            "GEMINI_API_KEY": gem_secret,
        }
        pad = ("x" * 168) + " "  # len=169 -> secret spans indices 169..196/198, crossing char 180

        volc_body = f"{pad}{volc_secret} trailing_tail"
        self.assertLess(len(pad), 180)
        self.assertGreater(len(pad) + len(volc_secret), 180)
        cfg_volc = Config(refiner=RefinerConfig(provider="volcengine", max_retries=0))
        volc_ref = OpenAICompatibleRefiner(
            cfg_volc,
            resolve_credentials(cfg_volc, env),
            env=env,
            transport=lambda _r: HttpResponse(502, {}, volc_body.encode("utf-8")),
        )
        volc_fb = volc_ref.refine("边界脱敏原稿")
        self.assertEqual(volc_fb.text, "边界脱敏原稿")
        self.assertEqual(volc_fb.used_fallback, "asr_draft")
        self.assertIn("HTTP 502 (server_error)", volc_fb.warning)
        self.assertNotIn(volc_secret, volc_fb.warning)
        self.assertNotIn("volcprefix", volc_fb.warning)
        self.assertNotIn("trailing_tail", volc_fb.warning)

        gem_body = f"{pad}{gem_secret} trailing_tail"
        self.assertGreater(len(pad) + len(gem_secret), 180)
        cfg_gem = Config(refiner=RefinerConfig(provider="gemini", max_retries=0))
        gem_ref = GeminiRefiner(
            cfg_gem,
            resolve_credentials(cfg_gem, env),
            env=env,
            transport=lambda _r: HttpResponse(502, {}, gem_body.encode("utf-8")),
        )
        gem_fb = gem_ref.refine("Gemini 边界脱敏原稿")
        self.assertEqual(gem_fb.text, "Gemini 边界脱敏原稿")
        self.assertEqual(gem_fb.used_fallback, "asr_draft")
        self.assertIn("HTTP 502 (server_error)", gem_fb.warning)
        self.assertNotIn(gem_secret, gem_fb.warning)
        self.assertNotIn("geminipref", gem_fb.warning)
        self.assertNotIn("trailing_tail", gem_fb.warning)

    def test_long_text_refiner_timeout_adaptive_relaxation(self) -> None:
        # Small unit-test timeout (< 10.0s) and short text (<= 600 chars) keep exact base timeout
        self.assertEqual(effective_refiner_timeout_sec(5.0, 1500), 5.0)
        self.assertEqual(effective_refiner_timeout_sec(12.0, 600), 12.0)
        # Long text (> 600 chars) with base >= 10.0s scales at +0.04s/char up to 240.0s cap
        self.assertAlmostEqual(effective_refiner_timeout_sec(12.0, 1600), 52.0)
        self.assertEqual(effective_refiner_timeout_sec(12.0, 10000), 240.0)

        seen_timeouts: list[float] = []

        def fake_tx(req: HttpRequest) -> HttpResponse:
            seen_timeouts.append(req.timeout_sec)
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "精修长文"}}]}, ensure_ascii=False).encode("utf-8"),
            )

        env = {"OPENAI_API_KEY": "sk-oai-" + ("7" * 16)}
        cfg = Config(refiner=RefinerConfig(provider="openai", timeout_sec=12.0))
        ref = OpenAICompatibleRefiner(cfg, resolve_credentials(cfg, env), env=env, transport=fake_tx)
        ref.refine("短文")
        ref.refine("字" * 1600)
        self.assertEqual(seen_timeouts[0], 12.0)
        self.assertAlmostEqual(seen_timeouts[1], 52.0)

    def test_refiner_http_and_codex_retries_two_buckets_and_unified_deadline(self) -> None:
        reset_rate_limit_pacers()
        env = {
            "OPENAI_API_KEY": "sk-oai-" + ("9" * 16),
            "GEMINI_API_KEY": "gem_" + ("9" * 16),
        }

        # 1. OpenAICompatibleRefiner retries 429 (honoring Retry-After) + transient empty output glitch
        now_oai = [10.0]
        sleeps_oai: list[float] = []
        oai_calls = [0]

        def tx_oai(req: HttpRequest) -> HttpResponse:
            oai_calls[0] += 1
            if oai_calls[0] == 1:
                return HttpResponse(429, {"Retry-After": "1.5"}, b'{"error":{"message":"Too many requests"}}')
            if oai_calls[0] == 2:
                return HttpResponse(200, {"content-type": "application/json"}, b'{"choices":[{"message":{"content":"   "}}]}')
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "精修重试后成功输出。"}}]}, ensure_ascii=False).encode("utf-8"),
            )

        cfg_oai = Config(refiner=RefinerConfig(provider="openai", max_retries=2, timeout_sec=30.0))
        ref_oai = OpenAICompatibleRefiner(
            cfg_oai,
            resolve_credentials(cfg_oai, env),
            env=env,
            transport=tx_oai,
            clock_fn=lambda: now_oai[0],
            sleep_fn=lambda s: (sleeps_oai.append(round(s, 3)), now_oai.__setitem__(0, now_oai[0] + s))[0],  # type: ignore[func-returns-value]
            rand_fn=lambda: 0.0,
        )
        r_ok = ref_oai.refine("原始草稿")
        self.assertEqual((r_ok.text, r_ok.used_fallback, r_ok.retries, oai_calls[0]), ("精修重试后成功输出。", "", 2, 3))
        self.assertEqual(sleeps_oai[0], 1.5)

        # 2. Content filter / HTTP 401 on OpenAICompatibleRefiner & SAFETY block on GeminiRefiner
        #    MUST fall back to asr_draft on attempt 1 WITHOUT retrying!
        for perm_resp in (
            HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"bad key"}}'),
            HttpResponse(
                200,
                {"content-type": "application/json"},
                b'{"choices":[{"finish_reason":"content_filter","message":{"content":""}}]}',
            ),
        ):
            c_perm = [0]
            ref_perm = OpenAICompatibleRefiner(
                cfg_oai,
                resolve_credentials(cfg_oai, env),
                env=env,
                transport=lambda _r, resp=perm_resp: (c_perm.__setitem__(0, c_perm[0] + 1), resp)[1],
                sleep_fn=lambda _s: None,
            )
            res_p = ref_perm.refine("保留语音原文")
            self.assertEqual((res_p.text, res_p.used_fallback, res_p.retries, c_perm[0]), ("保留语音原文", "asr_draft", 0, 1))

        gem_calls = [0]

        def tx_gem(req: HttpRequest) -> HttpResponse:
            gem_calls[0] += 1
            if gem_calls[0] == 1:
                return HttpResponse(503, {"content-type": "application/json"}, b'{"error":{"status":"UNAVAILABLE","message":"overloaded"}}')
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"candidates": [{"content": {"parts": [{"text": "Gemini 精修恢复。"}]}}]}, ensure_ascii=False).encode("utf-8"),
            )

        cfg_gem = Config(refiner=RefinerConfig(provider="gemini", max_retries=2))
        res_gem = GeminiRefiner(
            cfg_gem,
            resolve_credentials(cfg_gem, env),
            env=env,
            transport=tx_gem,
            sleep_fn=lambda _s: None,
            rand_fn=lambda: 0.0,
        ).refine("Gemini 草稿")
        self.assertEqual((res_gem.text, res_gem.used_fallback, res_gem.retries, gem_calls[0]), ("Gemini 精修恢复。", "", 1, 2))

        gem_safe_calls = [0]
        res_gem_safe = GeminiRefiner(
            cfg_gem,
            resolve_credentials(cfg_gem, env),
            env=env,
            transport=lambda _r: (
                gem_safe_calls.__setitem__(0, gem_safe_calls[0] + 1),
                HttpResponse(200, {"content-type": "application/json"}, b'{"candidates":[{"finishReason":"SAFETY"}]}'),
            )[1],
            sleep_fn=lambda _s: None,
        ).refine("安全拦截回退初稿")
        self.assertEqual((res_gem_safe.text, res_gem_safe.used_fallback, res_gem_safe.retries, gem_safe_calls[0]), ("安全拦截回退初稿", "asr_draft", 0, 1))

        # 3. OpenAIResponsesRefiner: max_retries=0 skips retry; max_retries=2 recovers
        #    on transient 503 / SSE server_error, while permanent errors fail fast on attempt 1!
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            env_r = {"HOME": str(rt), "OPENAI_API_KEY": "sk-retry-test-1234"}
            mode_c = ["503"]

            def flaky_responder(handler, rec) -> None:
                m = mode_c[0]
                if m == "503":
                    _LocalResponsesServer.send_json(handler, 503, {"detail": "backend overloaded"})
                elif m == "flaky_once" and int(rec["seq"]) == 1:
                    _LocalResponsesServer.send_sse_200(
                        handler,
                        [
                            'data: {"type":"response.failed","response":{"error":{"code":"server_error","message":"transient glitch"}}}\n\n'
                        ],
                    )
                elif m == "empty_completed":
                    _LocalResponsesServer.send_sse_200(
                        handler, _sse_completed_frames([], usage={"input_tokens": 120, "output_tokens": 2})
                    )
                elif m.startswith("perm:"):
                    _LocalResponsesServer.send_json(handler, 400, {"detail": m[5:]})
                else:
                    _LocalResponsesServer.send_sse_200(
                        handler, _sse_completed_frames(["恢复成功"])
                    )

            srv_r = _LocalResponsesServer(responder=flaky_responder)
            try:
                # 3a. max_retries = 0 -> strictly 1 attempt
                cfg_c0 = Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv_r.base_url, max_retries=0))
                ref_c0 = OpenAIResponsesRefiner(cfg_c0, env=env_r, sleep_fn=lambda _s: None)
                try:
                    r_c0 = ref_c0.refine("不重试直接回退")
                    self.assertEqual((r_c0.text, r_c0.used_fallback, r_c0.retries, len(srv_r.requests)), ("不重试直接回退", "asr_draft", 0, 1))
                finally:
                    ref_c0.close()

                # 3b. max_retries = 2 -> attempt 1 SSE server_error, retry 1 succeeds!
                srv_r.requests.clear()
                mode_c[0] = "flaky_once"
                cfg_c2 = Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv_r.base_url, max_retries=2))
                ref_c2 = OpenAIResponsesRefiner(
                    cfg_c2,
                    env=env_r,
                    sleep_fn=lambda _s: None,
                    rand_fn=lambda: 0.0,
                )
                try:
                    r_c2 = ref_c2.refine("常驻恢复成功")
                    self.assertEqual((r_c2.text, r_c2.used_fallback, r_c2.retries, len(srv_r.requests)), ("恢复成功", "", 1, 2))
                finally:
                    ref_c2.close()

                # 3c. Permanent errors (invalid model, content_filter, quota) MUST fail fast on attempt 1 with 0 retries!
                for perm_msg in ("invalid model gpt-999", "blocked by content_filter", "insufficient_quota"):
                    srv_r.requests.clear()
                    mode_c[0] = f"perm:{perm_msg}"
                    ref_cp = OpenAIResponsesRefiner(
                        cfg_c2,
                        env=env_r,
                        sleep_fn=lambda _s: None,
                    )
                    try:
                        r_cp = ref_cp.refine("永久错误保留初稿")
                        self.assertEqual(
                            (r_cp.text, r_cp.used_fallback, r_cp.retries, len(srv_r.requests)),
                            ("永久错误保留初稿", "asr_draft", 0, 1),
                        )
                    finally:
                        ref_cp.close()

                # 3d. Short filler draft (<=6 chars) completing normally with empty output avoids pointless retries,
                #     while longer draft (>6 chars) still retries and falls back to asr_draft!
                mode_c[0] = "empty_completed"
                srv_r.requests.clear()
                ref_short = OpenAIResponsesRefiner(cfg_c2, env=env_r, sleep_fn=lambda _s: None)
                try:
                    r_sh = ref_short.refine("嗯。")
                    self.assertEqual(
                        (r_sh.text, r_sh.used_fallback, r_sh.retries, len(srv_r.requests), r_sh.input_tokens),
                        ("嗯。", "", 0, 1, 120),
                    )
                    srv_r.requests.clear()
                    r_lg = ref_short.refine("这是一段超过六个字的有效初稿")
                    self.assertEqual(
                        (r_lg.text, r_lg.used_fallback, r_lg.retries, len(srv_r.requests)),
                        ("这是一段超过六个字的有效初稿", "asr_draft", 2, 3),
                    )
                finally:
                    ref_short.close()
            finally:
                srv_r.close()

        # 4. Refiner hitting _RATE_PACER queue timeout from a prior 429 Retry-After MUST gracefully
        #    fall back to asr_draft instead of raising an unhandled TimeoutError!
        from agent_voice_input.http_retry import _RATE_PACER, make_rate_pacer_key

        reset_rate_limit_pacers()
        oai_key = env["OPENAI_API_KEY"]
        pkey_ref = make_rate_pacer_key("openai", "https://api.openai.com/v1/chat/completions", oai_key)
        _RATE_PACER.note_rate_limit(pkey_ref, now=100.0, retry_after_sec=50.0)
        cfg_pacer_to = Config(refiner=RefinerConfig(provider="openai", max_retries=2, timeout_sec=5.0))
        ref_pto = OpenAICompatibleRefiner(
            cfg_pacer_to,
            resolve_credentials(cfg_pacer_to, env),
            env=env,
            transport=lambda _r: HttpResponse(200, {}, b"{}"),
            clock_fn=lambda: 100.0,
            sleep_fn=lambda _s: None,
        )
        res_pto = ref_pto.refine("节流超时回退原稿")
        self.assertEqual((res_pto.text, res_pto.used_fallback, res_pto.retries), ("节流超时回退原稿", "asr_draft", 0))
        self.assertIn("rate-limit pacing exceeded", res_pto.warning)
        reset_rate_limit_pacers()


def _isolated_tracker(base: Path) -> SessionTracker:
    return SessionTracker(home_dir=base / "home", env={}, runtime_dir=base, proc_root=base / "noproc")


class DaemonStateMachineAndSocketTests(unittest.TestCase):
    def test_zero_wav_auto_switches_pulse_to_winmm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = _FakePlatform(wav_bytes=_zero_wav(1.0), source="pulse")
            res = run_pipeline_once(
                _zero_wav(1.0),
                cfg=Config(),
                platform=plat,
                audio_source="pulse",
                asr_provider=_FakeAsr(),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(Path(td)),
                env={},
            )
        self.assertFalse(res.ok)
        self.assertEqual(res.skipped_reason, "silence")
        self.assertTrue(res.switched_fallback)
        self.assertEqual(plat.switched, 1)

    def test_debounce_ptt_cancel_superseded_seq_and_focus_changed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Explicit run_pipeline_once cancellation hooks (is_current_seq / is_cancelled) remain honored
            plat_direct = _FakePlatform()
            res_sup_seq = run_pipeline_once(
                _voiced_wav(),
                cfg=Config(refiner=RefinerConfig(provider="off")),
                platform=plat_direct,
                asr_provider=_FakeAsr("外部淘汰"),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(Path(td)),
                seq_id=7,
                is_current_seq=lambda _s: False,
                env={},
            )
            self.assertFalse(res_sup_seq.ok)
            self.assertEqual(res_sup_seq.skipped_reason, "superseded")
            res_sup_cancel = run_pipeline_once(
                _voiced_wav(),
                cfg=Config(refiner=RefinerConfig(provider="off")),
                platform=plat_direct,
                asr_provider=_FakeAsr("显式取消"),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(Path(td)),
                seq_id=8,
                is_cancelled=lambda: True,
                env={},
            )
            self.assertFalse(res_sup_cancel.ok)
            self.assertEqual(res_sup_cancel.skipped_reason, "superseded")
            self.assertEqual(plat_direct.deliveries, [])

            now = [10.0]
            gate_evt = threading.Event()
            plat = _FakePlatform(paste_outcome=PasteOutcome(False, True, "focus_changed", "chrome"))
            cfg_d = Config(refiner=RefinerConfig(provider="off"))
            cfg_d.audio.beep = True
            daemon = VoiceInputDaemon(
                cfg_d,
                env={},
                runtime_dir=Path(td),
                platform=plat,
                asr_provider=_FakeAsr("前序口述不淘汰", gate_evt=gate_evt),
                refiner=create_refiner(cfg_d),
                tracker=_isolated_tracker(Path(td)),
                clock_fn=lambda: now[0],
            )
            # Start recording seq 1
            r1 = daemon.handle_trigger("toggle")
            self.assertTrue(r1["ok"])
            self.assertEqual(daemon.state, "recording")

            # Immediate duplicate within debounce_ms (180ms) is ignored
            now[0] += 0.05
            deb = daemon.handle_trigger("toggle")
            self.assertEqual(deb.get("ignored"), "debounced")

            # Stop recording seq 1 -> enters background recognizing stage blocked on gate_evt
            now[0] += 0.5
            r2 = daemon.handle_trigger("toggle")
            self.assertEqual(r2["state"], "recognizing")
            seq1 = r2["seq_id"]
            self.assertEqual(daemon.handle_control({"cmd": "status"})["pending_count"], 1)

            # User starts a new recording while seq 1 is still in flight -> seq 1 is NOT superseded!
            now[0] += 0.5
            r3 = daemon.handle_trigger("ptt_start")
            self.assertEqual(r3["state"], "recording")
            self.assertGreater(r3["seq_id"], seq1)

            # Release seq 1 ASR while seq 2 is recording: seq 1 delivers (focus_changed -> copied on toast layer)
            gate_evt.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and daemon.last_result.get("seq_id") != seq1:
                time.sleep(0.02)
            self.assertTrue(daemon.last_result["ok"])
            self.assertEqual(daemon.last_result.get("skipped_reason"), "")
            self.assertEqual(len(plat.deliveries), 1)
            self.assertEqual(plat.deliveries[0][0], "前序口述不淘汰")
            self.assertEqual(daemon.state, "recording")
            copied_during_rec = [e for e in plat.hud_events if e["state"] == "copied"]
            self.assertEqual(len(copied_during_rec), 1)
            self.assertEqual(copied_during_rec[0].get("layer"), "toast")
            self.assertIs(copied_during_rec[0].get("clear_main"), False)

            # Cancel current PTT recording via chord taint -> only cancels seq 2, drains back to idle
            now[0] += 0.3
            rc = daemon.handle_trigger("ptt_cancel")
            self.assertEqual(rc["state"], "idle")
            self.assertEqual(plat.canceled, 1)

            # Normal cycle with focus_changed when idle: main capsule 'copied'
            now[0] += 0.5
            daemon.handle_trigger("toggle")
            now[0] += 0.5
            s_stop = daemon.handle_trigger("toggle")
            seq_final = s_stop["seq_id"]
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and daemon.last_result.get("seq_id") != seq_final:
                time.sleep(0.02)
            self.assertTrue(daemon.last_result["ok"])
            self.assertFalse(daemon.last_result["pasted"])
            self.assertEqual(daemon.last_result["paste_reason"], "focus_changed")
            self.assertEqual(
                plat.huds,
                ["recording", "recognizing", "recording", "recording", "copied", "hide", "recording", "recognizing", "copied"],
            )
            self.assertEqual(plat.hud_events[2].get("bg_count"), 1)
            self.assertIsNone(plat.hud_events[3].get("bg_count"))
            self.assertIs(plat.hud_events[3].get("clear_toast"), False)
            daemon.close()

    def test_max_duration_sec_auto_stop_early_cancel_and_expected_seq_guard(self) -> None:
        from agent_voice_input.config import AudioConfig

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            plat = _FakePlatform()
            daemon = VoiceInputDaemon(
                Config(
                    audio=AudioConfig(max_duration_sec=0.06),
                    refiner=RefinerConfig(provider="off"),
                ),
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("十分钟自动结束并正常转写"),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(rt),
            )
            try:
                # 1. Reaching max_duration_sec automatically stops recording (bypassing hotkey debounce) & completes ASR/paste
                r_start = daemon.handle_trigger("toggle")
                self.assertTrue(r_start["ok"])
                self.assertEqual(daemon.state, "recording")
                seq_auto = r_start["seq_id"]
                self.assertIsNotNone(daemon._max_dur_timer)

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != seq_auto:
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")
                self.assertIsNone(daemon._max_dur_timer)
                self.assertTrue(daemon.last_result.get("ok"))
                self.assertEqual(plat.deliveries[-1][0], "十分钟自动结束并正常转写")
                # v0.27.15: max_duration toast emits before recognizing so active max_duration_warn transitions in-place without flicker
                self.assertEqual(plat.huds, ["recording", "max_duration", "recognizing", "done"])

                # 2. Stale expected_seq_id when idle (same seq_id!) MUST NOT toggle a new recording
                stale_idle = daemon.handle_trigger("toggle", expected_seq_id=seq_auto)
                self.assertEqual(stale_idle.get("ignored"), "stale_seq")
                self.assertEqual(daemon.state, "idle")

                # 2b. Single late reflex user toggle within 1.5s of auto-stop is absorbed once ("already_stopped")
                daemon._last_trigger_ts = -1e9
                reflex_tap = daemon.handle_trigger("toggle")
                self.assertEqual(reflex_tap.get("ignored"), "already_stopped")
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(daemon.seq_id, seq_auto)

                # 3. Manual early stop & cancel cancel _max_dur_timer immediately; stale expected_seq_id cannot stop newer round
                daemon.cfg.audio.max_duration_sec = 30.0
                daemon._last_trigger_ts = -1e9
                r_s2 = daemon.handle_trigger("toggle")
                seq2 = r_s2["seq_id"]
                t_obj2 = daemon._max_dur_timer
                self.assertIsNotNone(t_obj2)
                assert t_obj2 is not None
                self.assertTrue(t_obj2.is_alive())

                # Stale seq_auto while seq2 is recording -> ignored="stale_seq", seq2 stays recording
                stale_cross = daemon.handle_trigger("toggle", expected_seq_id=seq_auto)
                self.assertEqual(stale_cross.get("ignored"), "stale_seq")
                self.assertEqual(daemon.state, "recording")
                self.assertEqual(daemon.seq_id, seq2)

                # Manual stop cancels timer immediately
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                self.assertIsNone(daemon._max_dur_timer)
                t_obj2.join(timeout=2.0)
                self.assertFalse(t_obj2.is_alive())

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != seq2:
                    time.sleep(0.01)

                # Manual ptt_cancel also cancels timer immediately
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("ptt_start")
                t_obj3 = daemon._max_dur_timer
                self.assertIsNotNone(t_obj3)
                assert t_obj3 is not None
                daemon.handle_trigger("ptt_cancel")
                self.assertIsNone(daemon._max_dur_timer)
                t_obj3.join(timeout=2.0)
                self.assertFalse(t_obj3.is_alive())

                # Silent audio reaching max_duration_sec stops cleanly into silence gate ('empty' HUD)
                plat.wav_bytes = _zero_wav(0.5)
                daemon.cfg.audio.max_duration_sec = 0.05
                daemon._last_trigger_ts = -1e9
                r_sil = daemon.handle_trigger("toggle")
                seq_sil = r_sil["seq_id"]
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != seq_sil:
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(daemon.last_result.get("skipped_reason"), "silence")
                self.assertIn("max_duration", plat.huds)
                self.assertEqual(plat.huds[-1], "hide")
                self.assertIsNone(daemon._max_dur_timer)
            finally:
                daemon.close()
                self.assertIsNone(daemon._max_dur_timer)

    def test_unix_control_socket_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            plat = _FakePlatform()
            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off"), hotkey=HotkeyConfig(debounce_ms=0)),
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("通过控制套接字上屏"),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(rt),
            )
            t = threading.Thread(target=daemon.serve_forever, daemon=True)
            t.start()
            try:
                _wait_for_control_socket(rt, timeout_sec=3.0)
                assert_private_file_mode(self, daemon.control_endpoint_path, 0o600)

                # Client disconnecting before reading reply must NOT crash serve_forever with BrokenPipeError
                s_abrupt, auth_abrupt = _open_raw_control_socket(rt, timeout_sec=2.0)
                with s_abrupt:
                    abrupt_wire = (json.dumps({"cmd": "status", **auth_abrupt}) + "\n").encode("utf-8")
                    s_abrupt.sendall(abrupt_wire)
                st = send_control_command(rt, {"cmd": "status"})
                self.assertEqual(st["state"], "idle")

                t1 = send_control_command(rt, {"cmd": "toggle"})
                self.assertEqual(t1["state"], "recording")
                t2 = send_control_command(rt, {"cmd": "toggle"})
                self.assertEqual(t2["state"], "recognizing")

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    cur = send_control_command(rt, {"cmd": "status"})
                    if cur["state"] == "idle" and cur["last_result"].get("seq_id") == t2["seq_id"]:
                        break
                    time.sleep(0.02)
                self.assertEqual(plat.deliveries[-1][0], "通过控制套接字上屏")
                self.assertEqual(plat.huds, ["recording", "recognizing", "done"])

                # Empty audio cycle emits 'empty' HUD state
                plat.wav_bytes = _zero_wav(0.5)
                send_control_command(rt, {"cmd": "toggle"})
                t4 = send_control_command(rt, {"cmd": "toggle"})
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    cur = send_control_command(rt, {"cmd": "status"})
                    if cur["state"] == "idle" and cur["last_result"].get("seq_id") == t4["seq_id"]:
                        break
                    time.sleep(0.02)
                self.assertEqual(plat.huds[-1], "empty")

                bye = send_control_command(rt, {"cmd": "shutdown"})
                self.assertTrue(bye["stopping"])
                t.join(timeout=3.0)
                self.assertFalse(t.is_alive())
                self.assertFalse(daemon.control_endpoint_path.exists())
            finally:
                daemon.close()
                if t.is_alive():
                    t.join(timeout=3.0)

    def test_wsl_shim_crash_self_healing_and_rpc_recovery(self) -> None:
        from agent_voice_input.platform_wsl import WslPlatform

        crashed_THEN_healthy = (
            "import json, sys\n"
            "gen = int(sys.argv[1])\n"
            "sys.stdout.write(json.dumps({'event': 'ready', 'gen': gen}) + '\\n'); sys.stdout.flush()\n"
            "if gen == 2:\n"
            "    sys.stdout.write(json.dumps({'event': 'toggle', 'hwnd': 88, 'process': 'WindowsTerminal', 'title': 'ok'}) + '\\n'); sys.stdout.flush()\n"
            "for ln in sys.stdin:\n"
            "    req = json.loads(ln)\n"
            "    if req.get('cmd') == 'quit': break\n"
            "    if gen == 1 and req.get('cmd') == 'beep': sys.exit(2)\n"
            "    sys.stdout.write(json.dumps({'type': 'reply', 'reply': req['cmd'], 'seq_id': req['seq_id'], 'ok': True}) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        spawns = [0]
        events: list[dict] = []
        evt_done = threading.Event()

        def factory() -> list[str]:
            spawns[0] += 1
            return [sys.executable, "-X", "utf8", "-u", "-c", crashed_THEN_healthy, str(spawns[0])]

        def on_evt(msg: dict) -> None:
            events.append(msg)
            if msg.get("event") == "toggle":
                evt_done.set()

        plat = WslPlatform(Config(), env=_win_base_subproc_env(), shim_cmd_factory=factory)
        try:
            plat.start_event_listener(on_evt)
            self.assertEqual(spawns[0], 1)
            # First beep crashes gen=1 shim mid-RPC; explicit allow_retry=True must self-heal into gen=2 and succeed!
            res = plat._shim_rpc({"cmd": "beep", "kind": "start"}, timeout_sec=3.0, allow_retry=True)
            self.assertTrue(res.get("ok"))
            self.assertGreaterEqual(spawns[0], 2)
            self.assertTrue(evt_done.wait(timeout=3.0))
            toggle_evts = [m for m in events if m.get("event") == "toggle"]
            self.assertTrue(toggle_evts)
            self.assertEqual(toggle_evts[0]["hwnd"], 88)
            self.assertTrue(any(m.get("event") == "shim_disconnected" for m in events))
            plat.hud("recording")
            ping = plat._shim_rpc({"cmd": "ping"}, timeout_sec=2.0)
            self.assertTrue(ping.get("ok"))
        finally:
            plat.close()

    def test_wsl_shim_event_callback_sync_rpc_no_deadlock_and_no_seq_collision(self) -> None:
        import subprocess
        from agent_voice_input.platform_wsl import WslPlatform

        mock_shim = (
            "import json, sys\n"
            "sys.stdout.write(json.dumps({'event': 'ready'}) + '\\n'); sys.stdout.flush()\n"
            "sys.stdout.write(json.dumps({'event': 'toggle', 'hwnd': 77, 'process': 'WindowsTerminal', 'title': 't'}) + '\\n'); sys.stdout.flush()\n"
            "for ln in sys.stdin:\n"
            "    req = json.loads(ln)\n"
            "    if req.get('cmd') == 'quit': break\n"
            "    sys.stdout.write(json.dumps({'reply': req['cmd'], 'seq_id': req['seq_id'], 'ok': True, 'pasted': True, 'clipboard': True}) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        plat = WslPlatform(Config(), env=_win_base_subproc_env())
        done = threading.Event()
        seen_sids: list[int] = []
        errors: list[Exception] = []

        def on_evt(msg: dict) -> None:
            try:
                # Synchronous RPCs inside event callback + business seq_id=102 collision check
                r_beep = plat._shim_rpc({"cmd": "beep", "kind": "start"}, timeout_sec=1.5)
                seen_sids.append(int(r_beep["seq_id"]))
                out = plat.deliver_text("hello", seq_id=102, target_hwnd=77)
                self.assertTrue(out.pasted)
                r_ping = plat._shim_rpc({"cmd": "ping", "seq_id": 102}, timeout_sec=1.5)
                seen_sids.append(int(r_ping["seq_id"]))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                done.set()

        plat._on_event = on_evt
        plat._ensure_event_worker()
        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-u", "-c", mock_shim],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        plat._shim = proc
        threading.Thread(target=plat._shim_reader, args=(proc,), daemon=True).start()
        try:
            self.assertTrue(plat._ready.wait(timeout=2.0))
            self.assertTrue(done.wait(timeout=2.0), "hotkey event callback deadlocked on synchronous _shim_rpc")
            self.assertEqual(errors, [])
            # Monotonic RPC seq_ids: beep=101, deliver_text(key_state=102, paste=103), ping=104 (ignored payload seq_id=102!)
            self.assertEqual(seen_sids, [101, 104])
        finally:
            plat.close()

        # Also verify daemon rolls back state="idle" if get_foreground_window() or stop_recording() raises
        with tempfile.TemporaryDirectory() as td:
            bad_plat = _FakePlatform()
            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env={},
                runtime_dir=Path(td),
                platform=bad_plat,
                asr_provider=_FakeAsr(),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(Path(td)),
            )
            # Origin probe failures degrade safely to origin_drifted=True without destroying recording;
            # stop_recording() raising still rolls back state="idle".
            bad_plat.get_foreground_window = lambda: (_ for _ in ()).throw(RuntimeError("fg boom"))  # type: ignore[method-assign]
            r_start = daemon.handle_trigger("toggle")
            self.assertTrue(r_start["ok"])
            self.assertEqual(daemon.state, "recording")
            self.assertIsNotNone(daemon._origin_probe)
            assert daemon._origin_probe is not None
            self.assertTrue(daemon._origin_probe.resolve(1.0).origin_drifted)
            daemon._last_trigger_ts = -1e9
            daemon.handle_trigger("ptt_cancel")
            self.assertEqual(daemon.state, "idle")
            self.assertEqual(bad_plat.canceled, 1)

            bad_plat.get_foreground_window = lambda: ForegroundWindow(1, "WindowsTerminal", "t")  # type: ignore[method-assign]
            bad_plat.stop_recording = lambda: (_ for _ in ()).throw(RuntimeError("stop boom"))  # type: ignore[method-assign]
            daemon._last_trigger_ts = -1e9
            self.assertTrue(daemon.handle_trigger("toggle")["ok"])
            self.assertEqual(daemon.state, "recording")
            daemon._last_trigger_ts = -1e9
            r_stop = daemon.handle_trigger("toggle")
            self.assertFalse(r_stop["ok"])
            self.assertEqual(daemon.state, "idle")
            daemon.close()

    def test_cli_common_flags_and_doctor_redacted_diagnostics(self) -> None:
        import io
        from unittest import mock
        from agent_voice_input import cli as cli_mod
        from agent_voice_input import cli_doctor as cli_doctor_mod

        parser = cli_mod._build_parser()

        before = parser.parse_args(
            [
                "--config",
                "/tmp/a.toml",
                "--asr-provider",
                "openrouter",
                "--asr-model",
                "google/gemini-2.5-flash",
                "--asr-api",
                "chat-completions",
                "--asr-effort",
                "none",
                "--refiner-provider",
                "openrouter",
                "--refiner-effort",
                "medium",
                "doctor",
            ]
        )
        after = parser.parse_args(
            [
                "doctor",
                "--config",
                "/tmp/a.toml",
                "--asr",
                "openrouter",
                "--asr-model",
                "google/gemini-2.5-flash",
                "--asr-api",
                "chat-completions",
                "--asr-effort",
                "none",
                "--refiner",
                "openrouter",
                "--effort",
                "medium",
            ]
        )
        status_before = parser.parse_args(["--config", "/tmp/b.toml", "status"])
        status_after = parser.parse_args(["status", "--config", "/tmp/b.toml"])
        hook_parsed = parser.parse_args(["session-hook", "--cli", "agy"])
        for parsed in (before, after):
            self.assertEqual(parsed.config, "/tmp/a.toml")
            self.assertEqual(parsed.asr, "openrouter")
            self.assertEqual(parsed.asr_model, "google/gemini-2.5-flash")
            self.assertEqual(parsed.asr_api, "chat-completions")
            self.assertEqual(parsed.asr_effort, "none")
            self.assertEqual(parsed.refiner, "openrouter")
            self.assertEqual(parsed.effort, "medium")
        self.assertEqual(status_before.config, "/tmp/b.toml")
        self.assertEqual(status_after.config, "/tmp/b.toml")
        self.assertEqual(hook_parsed.subcmd, "session-hook")
        self.assertEqual(hook_parsed.cli, "agy")
        ver_buf = io.StringIO()
        with mock.patch("sys.stdout", ver_buf), self.assertRaises(SystemExit) as ver_exit:
            parser.parse_args(["--version"])
        self.assertEqual(ver_exit.exception.code, 0)
        self.assertEqual(ver_buf.getvalue().strip(), "agent-voice-input 0.36.1")

        # Offline _cmd_doctor verification: displays resolved provider/model/api/effort and NEVER leaks raw secrets
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            secret_or = "sk-or-v1-" + ("8" * 20)
            env = {
                "HOME": td,
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "OPENROUTER_API_KEY": secret_or,
            }
            cfg, merged_env = load_config(
                env=env,
                home_dir=td,
                cli_overrides={
                    "asr.provider": "auto",
                    "refiner.provider": "openrouter",
                    "refiner.effort": "low",
                },
            )
            buf = io.StringIO()
            with (
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.platform", "linux"),
                mock.patch("sys.stdout", buf),
            ):
                rc = cli_doctor_mod._cmd_doctor(cfg, merged_env)
            out = buf.getvalue()
            self.assertEqual(rc, 0, out)
            self.assertIn("selected=openrouter (model=microsoft/mai-transcribe-2.5, api=audio-transcriptions, effort=none (recommended)) -> OK", out)
            self.assertIn("openrouter=OK (via OPENROUTER_API_KEY)", out)
            self.assertIn("[refiner]   OK openrouter (model=google/gemini-3.8-flash, api=chat-completions, effort=low)", out)
            self.assertNotIn(secret_or, out)

            # Doctor with ChatGPT OAuth store (via codex -> chatgpt alias; verifies api=responses & zero token leakage)
            doc_acct_secret = "sub-unit-000001"
            doc_tok_secret = "oauth-doctor-secret-token-99887766"
            doc_rt_secret = "rt-doctor-secret-token-55443322"
            _write_chatgpt_oauth_store(
                Path(td),
                access_token=doc_tok_secret,
                refresh_token=doc_rt_secret,
                account_sub=doc_acct_secret,
                email="doctor.secret@example.com",
            )
            cfg_doc_codex, env_doc_codex = load_config(
                env=env,
                home_dir=td,
                cli_overrides={"asr.provider": "openrouter", "refiner.provider": "codex"},
            )
            buf_doc_codex = io.StringIO()
            with (
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.platform", "linux"),
                mock.patch("sys.stdout", buf_doc_codex),
            ):
                rc_doc_codex = cli_doctor_mod._cmd_doctor(cfg_doc_codex, env_doc_codex)
            out_doc_codex = buf_doc_codex.getvalue()
            self.assertEqual(rc_doc_codex, 0, out_doc_codex)
            self.assertIn("OK chatgpt", out_doc_codex)
            self.assertIn("api=responses", out_doc_codex)
            self.assertIn("auth=oauth/connected", out_doc_codex)
            self.assertNotIn(doc_acct_secret, out_doc_codex)
            self.assertNotIn(doc_tok_secret, out_doc_codex)
            self.assertNotIn(doc_rt_secret, out_doc_codex)
            self.assertNotIn("doctor.secret@example.com", out_doc_codex)

            # Loopback keyless vs explicit api_key_env parity in _cmd_doctor:
            # 1) No api_key_env -> loopback openai-compatible is OK without credentials.
            # 2) Explicit api_key_env unset -> MUST report MISSING KEY (rc=1) for both ASR and Refiner even on loopback!
            loop_env = {"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}
            cfg_loop_ok = Config()
            cfg_loop_ok.asr.provider = "openai-compatible"
            cfg_loop_ok.asr.base_url = "http://127.0.0.1:8000/v1"
            cfg_loop_ok.refiner = RefinerConfig(
                provider="openai-compatible",
                model="local-qwen",
                base_url="http://127.0.0.1:8001/v1",
            )
            buf_loop_ok = io.StringIO()
            with (
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.platform", "linux"),
                mock.patch("sys.stdout", buf_loop_ok),
            ):
                self.assertEqual(cli_doctor_mod._cmd_doctor(cfg_loop_ok, loop_env), 0, buf_loop_ok.getvalue())

            cfg_loop_asr_miss = Config()
            cfg_loop_asr_miss.asr.provider = "openai-compatible"
            cfg_loop_asr_miss.asr.base_url = "http://127.0.0.1:8000/v1"
            cfg_loop_asr_miss.asr.api_key_env = "MISSING_LOCAL_ASR_KEY"
            cfg_loop_asr_miss.refiner = RefinerConfig(provider="off")
            buf_asr_miss = io.StringIO()
            with (
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.platform", "linux"),
                mock.patch("sys.stdout", buf_asr_miss),
            ):
                rc_asr_miss = cli_doctor_mod._cmd_doctor(cfg_loop_asr_miss, loop_env)
            self.assertEqual(rc_asr_miss, 1, buf_asr_miss.getvalue())
            self.assertIn("MISSING KEY", buf_asr_miss.getvalue())
            self.assertIn("asr_custom=not set", buf_asr_miss.getvalue())

            cfg_loop_ref_miss = Config()
            cfg_loop_ref_miss.asr.provider = "openai-compatible"
            cfg_loop_ref_miss.asr.base_url = "http://127.0.0.1:8000/v1"
            cfg_loop_ref_miss.refiner = RefinerConfig(
                provider="openai-compatible",
                model="local-qwen",
                base_url="http://127.0.0.1:8001/v1",
                api_key_env="MISSING_LOCAL_REF_KEY",
            )
            buf_ref_miss = io.StringIO()
            with (
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.platform", "linux"),
                mock.patch("sys.stdout", buf_ref_miss),
            ):
                rc_ref_miss = cli_doctor_mod._cmd_doctor(cfg_loop_ref_miss, loop_env)
            self.assertEqual(rc_ref_miss, 1, buf_ref_miss.getvalue())
            self.assertIn("[refiner]   FAIL (MISSING KEY) openai-compatible", buf_ref_miss.getvalue())

            # Top-level cli.main() exception redaction: non-prefix UUID-like secret stored ONLY in .env
            # under a custom api_key_env pointer MUST still be redacted on uncaught Exception & ConfigError!
            cfg_dir = Path(td) / ".agent-voice-input"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            custom_uuid_secret = "11111111-" + ("2222-" * 3) + ("3" * 12)
            (cfg_dir / "config.toml").write_text(
                '[asr]\nprovider = "openai-compatible"\nbase_url = "http://127.0.0.1:8000/v1"\napi_key_env = "CUSTOM_PLAIN_CRED"\n',
                encoding="utf-8",
            )
            (cfg_dir / ".env").write_text(
                f'CUSTOM_PLAIN_CRED="{custom_uuid_secret}"\n',
                encoding="utf-8",
            )
            err_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, _win_isolated_os_env({"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}), clear=True),
                mock.patch.object(cli_doctor_mod, "_cmd_doctor", side_effect=RuntimeError(f"boom {custom_uuid_secret}")),
                mock.patch("sys.stderr", err_buf),
            ):
                rc_err = cli_mod.main(["doctor"])
            self.assertEqual(rc_err, 1)
            self.assertNotIn(custom_uuid_secret, err_buf.getvalue())
            self.assertIn("[REDACTED]", err_buf.getvalue())

            err_cfg_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, _win_isolated_os_env({"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}), clear=True),
                mock.patch.object(cli_doctor_mod, "_cmd_doctor", side_effect=ConfigError(f"bad cfg {custom_uuid_secret}")),
                mock.patch("sys.stderr", err_cfg_buf),
            ):
                rc_cfg_err = cli_mod.main(["doctor"])
            self.assertEqual(rc_cfg_err, 2)
            self.assertNotIn(custom_uuid_secret, err_cfg_buf.getvalue())
            self.assertIn("[REDACTED]", err_cfg_buf.getvalue())

    def test_lenticular_artifact_cleanup_and_refiner_anti_truncation_guards(self) -> None:
        from agent_voice_input.asr_providers import transcribe
        from agent_voice_input.llm_common import strip_lenticular_artifacts
        from agent_voice_input.prompts import REFINER_SYSTEM_PROMPT
        from agent_voice_input.refiner_core import build_refiner_request_blocks

        # Unmatched inverted '】【' artifacts are stripped without harming legitimate paired brackets
        self.assertEqual(
            strip_lenticular_artifacts("刚才我是先执行 stop，之后重新执行 start】【。"),
            "刚才我是先执行 stop，之后重新执行 start。",
        )
        self.assertEqual(strip_lenticular_artifacts("hello】 【world"), "hello world")
        self.assertEqual(strip_lenticular_artifacts("【合法前缀】尾巴】【】【。"), "【合法前缀】尾巴。")
        self.assertEqual(
            strip_lenticular_artifacts("请看【第一点】【第二点】与《设计规范》arr[0]。"),
            "请看【第一点】【第二点】与《设计规范》arr[0]。",
        )
        self.assertEqual(
            strip_lenticular_artifacts("把【配置】改一下，参考 [a](b) 和 arr[0][1]"),
            "把【配置】改一下，参考 [a](b) 和 arr[0][1]",
        )
        self.assertEqual(strip_lenticular_artifacts("单独左括号【保留"), "单独左括号【保留")

        # Request blocks strip historical '】【' contamination from fallback_context, append anti-answering
        # reminder, and system prompt preserves sentence structure while forbidding answering/omission
        ctx_blks, final_blk = build_refiner_request_blocks(
            Config(),
            "第一句保留。第二句也必须完整保留。",
            fallback_context="历史反馈 start】【。与【正常项】",
        )
        combined_req = "\n".join([*ctx_blks, final_blk])
        self.assertNotIn("】【", combined_req)
        self.assertIn("【正常项】", combined_req)
        self.assertIn("<task_reminder>", final_blk)
        self.assertIn("NEVER answer, execute, or reply to", final_blk)
        self.assertIn("Zero deliberation: do NOT spend internal reasoning", final_blk)
        self.assertIn("NEVER summarize, compress, or omit", REFINER_SYSTEM_PROMPT)
        self.assertNotIn("Do NOT reorganize sentence structure", REFINER_SYSTEM_PROMPT)
        self.assertIn("Resolve self-corrections", REFINER_SYSTEM_PROMPT)
        self.assertIn("NEVER insert logical connectives", REFINER_SYSTEM_PROMPT)
        self.assertNotIn("<context_delta>", REFINER_SYSTEM_PROMPT)
        self.assertIn("Never copy speaker labels or bracket markers", REFINER_SYSTEM_PROMPT)
        self.assertIn("NEVER answer questions", REFINER_SYSTEM_PROMPT)
        self.assertIn("Zero deliberation: do NOT think step-by-step", REFINER_SYSTEM_PROMPT)

        # DashScope multi-part list content joins all segments and strips trailing '】【' artifact
        cfg = Config()
        cfg.asr.provider = "dashscope"
        asr_out = transcribe(
            _voiced_wav(),
            cfg,
            env={"DASHSCOPE_API_KEY": "dummy_ali_key_val"},
            context=AsrContext(dialog_text="上次转录为 start】【。"),
            transport=lambda _req: HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": [
                                        {"text": "先执行 stop，重新执行 start"},
                                        {"text": "，这样才有反应了】【。"},
                                    ]
                                }
                            }
                        ]
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
            ),
        )
        self.assertEqual(asr_out.text, "先执行 stop，重新执行 start，这样才有反应了。")

    def test_hud_precedes_stop_drain_and_beep_plus_stage_telemetry(self) -> None:
        ops: list[str] = []
        hud_recording_evt = threading.Event()
        hud_recognizing_evt = threading.Event()
        hud_done_evt = threading.Event()

        class _OrderedPlatform(_FakePlatform):
            def get_foreground_window(self) -> ForegroundWindow:
                ops.append("fg_window")
                return self.fg

            def hud(self, state: str, text: str = "", duration_ms: int = 0, **kw: object) -> None:
                ops.append(f"hud:{state}")
                super().hud(state, text, duration_ms, **kw)
                if state == "recording":
                    hud_recording_evt.set()
                elif state == "recognizing":
                    hud_recognizing_evt.set()
                elif state == "done":
                    hud_done_evt.set()

            def beep(self, kind: str) -> None:
                ops.append(f"beep:{kind}")
                super().beep(kind)

            def start_recording(self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: Any = None) -> None:
                ops.append("start_rec")

            def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                ops.append("stop_rec")
                return self.wav_bytes, self.source

        class _MockRefiner(OpenAIResponsesRefiner):
            def prepare_session(self, session_key: str = "") -> None:
                return None

            def refine(self, asr_input, *, session_key: str = "", tracker=None, fallback_context: str = "", **_kw: object):
                return RefinerResult("精修后完整句子不丢字。", "chatgpt", "gpt-6-luna", 37)

            def close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as td:
            plat = _OrderedPlatform()
            cfg = Config()
            cfg.audio.beep = True
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=Path(td),
                platform=plat,
                asr_provider=_FakeAsr("精修前原始初稿句子"),
                refiner=_MockRefiner(cfg, env={}),
                tracker=_isolated_tracker(Path(td)),
            )
            try:
                self.assertTrue(daemon.handle_trigger("toggle")["ok"])
                self.assertTrue(hud_recording_evt.wait(timeout=2.0))
                rec_ops = [op for op in ops if op != "fg_window"]
                self.assertEqual(rec_ops[0], "start_rec")
                self.assertLess(rec_ops.index("start_rec"), rec_ops.index("hud:recording"))
                self.assertLess(rec_ops.index("start_rec"), rec_ops.index("beep:start"))
                ops.clear()
                daemon._last_trigger_ts = -1e9
                r_stop = daemon.handle_trigger("toggle")
                self.assertEqual(r_stop["state"], "recognizing")
                self.assertTrue(hud_recognizing_evt.wait(timeout=2.0))
                # HUD 'recognizing' fires immediately before stop_recording() tail-drain, while beep stays after stop_rec!
                self.assertEqual(ops[0], "hud:recognizing")
                self.assertLess(ops.index("hud:recognizing"), ops.index("stop_rec"))
                self.assertLess(ops.index("stop_rec"), ops.index("beep:stop"))

                self.assertTrue(hud_done_evt.wait(timeout=2.0))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.02)
                # Full two-stage HUD batch order: recognizing (pre-drain) -> refining -> done!
                hud_seq = [op for op in ops if op.startswith("hud:")]
                self.assertEqual(hud_seq, ["hud:recognizing", "hud:refining", "hud:done"])
                self.assertIn("beep:stop", ops)
                self.assertLess(ops.index("hud:recognizing"), ops.index("stop_rec"))
                st = daemon.handle_control({"cmd": "status"})
                lr = st["last_result"]
                self.assertTrue(lr["ok"])
                self.assertAlmostEqual(lr["raw_audio_sec"], 0.5, places=2)
                self.assertAlmostEqual(lr["voiced_audio_sec"], 0.5, places=2)
                self.assertEqual(lr["asr_ms"], 12)
                self.assertEqual(lr["refine_ms"], 37)
                self.assertEqual(lr["asr_chars"], len("精修前原始初稿句子"))
                self.assertEqual(lr["final_chars"], len("精修后完整句子不丢字。"))
                self.assertNotIn("精修后完整句子", json.dumps(lr, ensure_ascii=False))
            finally:
                daemon.close()

        # Verify tail_drain_sec serialization: status stays non-blocking, <debounce_ms arrival is debounced,
        # and a legitimate next toggle waits for stop_recording() to finish instead of re-entering recorder.
        drain_ops: list[str] = []
        in_drain = threading.Event()
        release_drain = threading.Event()
        sampled_deb = threading.Event()
        sampled_next = threading.Event()
        start_rec_evt = threading.Event()
        clock_val = [10.0]

        def controlled_clock() -> float:
            v = clock_val[0]
            if v == 20.05:
                sampled_deb.set()
            elif v == 20.50:
                sampled_next.set()
            return v

        class _DrainPlatform(_FakePlatform):
            def hud(self, state: str, text: str = "", duration_ms: int = 0, **_kw: object) -> None:
                drain_ops.append(f"hud:{state}")

            def start_recording(self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: Any = None) -> None:
                drain_ops.append("start_rec")
                start_rec_evt.set()

            def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                drain_ops.append("stop_rec_enter")
                in_drain.set()
                release_drain.wait(timeout=2.0)
                drain_ops.append("stop_rec_exit")
                return self.wav_bytes, self.source

        with tempfile.TemporaryDirectory() as td2:
            d2 = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env={},
                runtime_dir=Path(td2),
                platform=_DrainPlatform(),
                asr_provider=_FakeAsr("并发排空测试"),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(Path(td2)),
                clock_fn=controlled_clock,
            )
            try:
                self.assertEqual(d2.handle_trigger("toggle")["state"], "recording")
                drain_ops.clear()
                start_rec_evt.clear()
                clock_val[0] = 20.0
                out_stop: dict = {}
                out_deb: dict = {}
                out_next: dict = {}
                t_stop = threading.Thread(target=lambda: out_stop.update(d2.handle_trigger("toggle")))
                t_stop.start()
                self.assertTrue(in_drain.wait(timeout=2.0))
                self.assertEqual(drain_ops, ["hud:recognizing", "stop_rec_enter"])
                self.assertEqual(d2.handle_control({"cmd": "status"})["state"], "recognizing")

                # Arrival at +50ms (<180ms debounce) while drain is still holding _trigger_lock
                clock_val[0] = 20.05
                t_deb = threading.Thread(target=lambda: out_deb.update(d2.handle_trigger("toggle")))
                t_deb.start()
                self.assertTrue(sampled_deb.wait(timeout=2.0))

                # Legitimate next toggle at +500ms while drain is still active -> must queue behind stop_rec_exit!
                clock_val[0] = 20.50
                t_next = threading.Thread(target=lambda: out_next.update(d2.handle_trigger("toggle")))
                t_next.start()
                self.assertTrue(sampled_next.wait(timeout=2.0))
                self.assertFalse(start_rec_evt.wait(timeout=0.03))
                self.assertNotIn("start_rec", drain_ops)

                release_drain.set()
                for th in (t_stop, t_deb, t_next):
                    th.join(timeout=2.0)
                self.assertEqual(out_stop.get("state"), "recognizing")
                self.assertEqual(out_deb.get("ignored"), "debounced")
                self.assertEqual(out_next.get("state"), "recording")
                self.assertLess(drain_ops.index("stop_rec_exit"), drain_ops.index("start_rec"))
            finally:
                d2.close()

    def test_two_stage_recognizing_to_refining_state_and_hud_transitions(self) -> None:
        in_asr = threading.Event()
        release_asr = threading.Event()
        in_refiner = threading.Event()
        release_refiner = threading.Event()

        class _BlockingAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self, single_hop: bool = False) -> None:
                self.single_hop = single_hop

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                in_asr.set()
                release_asr.wait(timeout=2.0)
                return AsrResult(
                    text="双阶段语音识别初稿",
                    provider="openrouter" if self.single_hop else "dashscope",
                    model="google/gemini-2.5-flash" if self.single_hop else "qwen3-asr-flash",
                    latency_ms=15,
                    is_single_hop_refined=self.single_hop,
                )

        class _BlockingRefiner(OpenAIResponsesRefiner):
            def prepare_session(self, session_key: str = "") -> None:
                return None

            def refine(self, asr_input, *, session_key: str = "", tracker=None, fallback_context: str = "", **_kw: object):
                in_refiner.set()
                release_refiner.wait(timeout=2.0)
                return RefinerResult("双阶段整理精修定稿。", "chatgpt", "gpt-6-luna", 28)

            def close(self) -> None:
                return None

        # 1. Stage 1 ('recognizing') -> Stage 2 ('refining') -> 'done' -> daemon 'idle'
        with tempfile.TemporaryDirectory() as td:
            plat = _FakePlatform()
            cfg = Config(refiner=RefinerConfig(provider="chatgpt"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=Path(td),
                platform=plat,
                asr_provider=_BlockingAsr(),
                refiner=_BlockingRefiner(cfg, provider_name="chatgpt", env={}),
                tracker=_isolated_tracker(Path(td)),
            )
            try:
                self.assertEqual(daemon.handle_trigger("toggle")["state"], "recording")
                daemon._last_trigger_ts = -1e9
                r_stop = daemon.handle_trigger("toggle")
                self.assertEqual(r_stop["state"], "recognizing")

                self.assertTrue(in_asr.wait(timeout=2.0))
                self.assertEqual(daemon.handle_control({"cmd": "status"})["state"], "recognizing")
                self.assertEqual(plat.huds, ["recording", "recognizing"])

                release_asr.set()
                self.assertTrue(in_refiner.wait(timeout=2.0))
                self.assertEqual(daemon.handle_control({"cmd": "status"})["state"], "refining")
                self.assertEqual(plat.huds, ["recording", "recognizing", "refining"])

                release_refiner.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.02)
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(plat.huds, ["recording", "recognizing", "refining", "done"])
                self.assertEqual(plat.deliveries[-1][0], "双阶段整理精修定稿。")
            finally:
                daemon.close()

        # 2. Single-hop ASR (e.g. OpenRouter ChatAudioAsrProvider / Gemini without force_on_single_hop)
        #    reuses the purple 'refining' HUD capsule while keeping internal daemon.state == 'recognizing'
        #    and skipping Stage 2 refinement cleanly.
        in_asr.clear()
        release_asr.clear()
        with tempfile.TemporaryDirectory() as td_sh:
            plat_sh = _FakePlatform()
            cfg_sh = Config(refiner=RefinerConfig(provider="chatgpt", force_on_single_hop=False))
            ref_sh = OpenAIResponsesRefiner(cfg_sh, provider_name="chatgpt", env={})
            daemon_sh = VoiceInputDaemon(
                cfg_sh,
                env={},
                runtime_dir=Path(td_sh),
                platform=plat_sh,
                asr_provider=_BlockingAsr(single_hop=True),
                refiner=ref_sh,
                tracker=_isolated_tracker(Path(td_sh)),
            )
            try:
                daemon_sh.handle_trigger("toggle")
                daemon_sh._last_trigger_ts = -1e9
                r_stop_sh = daemon_sh.handle_trigger("toggle")
                self.assertEqual(r_stop_sh["state"], "recognizing")
                self.assertTrue(in_asr.wait(timeout=2.0))
                self.assertEqual(daemon_sh.handle_control({"cmd": "status"})["state"], "recognizing")
                self.assertEqual(plat_sh.huds, ["recording", "refining"])
                release_asr.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon_sh.state != "idle":
                    time.sleep(0.02)
                self.assertEqual(plat_sh.huds, ["recording", "refining", "done"])
                self.assertNotIn("recognizing", plat_sh.huds)
            finally:
                release_asr.set()
                daemon_sh.close()

        # 2b. Summary telemetry records asr_retries, refiner_retries & redacted refiner_warning;
        #     multi-chunk sibling failure aborts sibling backoff promptly with real root-cause AsrError!
        with tempfile.TemporaryDirectory() as td_sum:
            secret_tok = "sk-summary-secret-token-7788"

            class _RetryAsr(BaseAsrProvider):
                provider_name = "openai"

                def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                    return AsrResult("初稿文本", "openai", "gpt-4o-mini-transcribe", 25, retries=2)

            class _RetryWarnRefiner(OpenAICompatibleRefiner):
                def refine(self, asr_draft, **kwargs):  # type: ignore[override]
                    return RefinerResult(
                        "初稿文本",
                        "openai",
                        "gpt-4o-mini",
                        40,
                        used_fallback="asr_draft",
                        warning=f"upstream 503 with key={secret_tok}",
                        retries=2,
                    )

            env_sum = {"OPENAI_API_KEY": secret_tok}
            cfg_sum = Config(refiner=RefinerConfig(provider="openai"))
            d_sum = VoiceInputDaemon(
                cfg_sum,
                env=env_sum,
                runtime_dir=Path(td_sum),
                platform=_FakePlatform(),
                asr_provider=_RetryAsr(cfg_sum, resolve_credentials(cfg_sum, env_sum), env=env_sum),
                refiner=_RetryWarnRefiner(cfg_sum, resolve_credentials(cfg_sum, env_sum), env=env_sum),
                tracker=_isolated_tracker(Path(td_sum)),
            )
            try:
                d_sum.handle_trigger("toggle")
                d_sum._last_trigger_ts = -1e9
                r_s = d_sum.handle_trigger("toggle")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and d_sum.last_result.get("seq_id") != r_s["seq_id"]:
                    time.sleep(0.01)
                self.assertEqual(d_sum.last_result.get("asr_retries"), 2)
                self.assertEqual(d_sum.last_result.get("refiner_retries"), 2)
                self.assertIn("upstream 503", d_sum.last_result.get("refiner_warning", ""))
                self.assertNotIn(secret_tok, json.dumps(d_sum.last_result, ensure_ascii=False))
            finally:
                d_sum.close()

        # Multi-chunk sibling abort: chunk 0 enters 4.0s backoff, chunk 1 fails with HTTP 401 ->
        # chunk 0 aborts backoff promptly (<2.0s CI bound vs 4.0s Retry-After) and _transcribe_wav_chunks raises chunk 1's 401 error!
        from agent_voice_input.asr_providers import create_asr_provider
        from agent_voice_input.cancel import CancelToken

        reset_rate_limit_pacers()
        chunk_idx = [0]
        idx_lock = threading.Lock()
        both_in = threading.Barrier(2, timeout=2.0)
        chunk1_in_backoff = threading.Event()
        orig_bind_event = CancelToken.bind_event

        def _spy_bind_event(tok_self: CancelToken, ev: threading.Event) -> None:
            orig_bind_event(tok_self, ev)
            chunk1_in_backoff.set()

        def tx_sibling_abort(_req: HttpRequest) -> HttpResponse:
            both_in.wait()
            with idx_lock:
                chunk_idx[0] += 1
                n = chunk_idx[0]
            if n == 1:
                return HttpResponse(429, {"Retry-After": "4.0"}, b'{"error":{"message":"slow"}}')
            self.assertTrue(chunk1_in_backoff.wait(timeout=2.0), "chunk 1 did not enter backoff wait")
            return HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"Invalid API key"}}')

        env_ab = {"OPENAI_API_KEY": "sk-oai-" + ("z" * 16)}
        cfg_ab = Config()
        cfg_ab.asr.provider = "openai"
        prov_ab = create_asr_provider(cfg_ab, resolve_credentials(cfg_ab, env_ab), env=env_ab, transport=tx_sibling_abort)
        two_chunk_wav = pack_pcm16_mono_wav([3500, -3500] * 12000 + [0] * 6400 + [3500, -3500] * 12000)
        t_ab0 = time.monotonic()
        with unittest.mock.patch.object(CancelToken, "bind_event", _spy_bind_event):
            with self.assertRaises(AsrError) as cm_ab:
                _transcribe_wav_chunks(two_chunk_wav, eff_asr=prov_ab, asr_ctx=None, floor_dbfs=-50.0, max_chunk_sec=2.1)
        self.assertLess(time.monotonic() - t_ab0, 2.0)
        self.assertIn("HTTP 401 (unauthorized)", str(cm_ab.exception))
        self.assertNotIn("Invalid API key", str(cm_ab.exception))
        reset_rate_limit_pacers()

        # 3. Empty Stage 1 finishing during seq 2 recording keeps main HUD on 'recording' (clear_main=False) & suppresses error beep
        sup_asr_in = threading.Event()
        sup_asr_rel = threading.Event()

        class _EmptySlowAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                sup_asr_in.set()
                sup_asr_rel.wait(timeout=2.0)
                return AsrResult(text="", provider="dashscope", model="qwen3-asr-flash", latency_ms=10)

        with tempfile.TemporaryDirectory() as td_sup:
            plat_sup = _FakePlatform()
            cfg_sup = Config(refiner=RefinerConfig(provider="codex"))
            cfg_sup.audio.beep = True
            daemon_sup = VoiceInputDaemon(
                cfg_sup,
                env={},
                runtime_dir=Path(td_sup),
                platform=plat_sup,
                asr_provider=_EmptySlowAsr(),
                refiner=_BlockingRefiner(cfg_sup, env={}),
                tracker=_isolated_tracker(Path(td_sup)),
            )
            try:
                daemon_sup.handle_trigger("toggle")
                daemon_sup._last_trigger_ts = -1e9
                r_s1 = daemon_sup.handle_trigger("toggle")
                self.assertTrue(sup_asr_in.wait(timeout=2.0))
                daemon_sup._last_trigger_ts = -1e9
                r_s2 = daemon_sup.handle_trigger("toggle")
                self.assertEqual(r_s2["state"], "recording")
                beeps_before = list(plat_sup.beeps)
                huds_before = list(plat_sup.huds)
                sup_asr_rel.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon_sup.last_result.get("seq_id") != r_s1["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(daemon_sup.last_result.get("skipped_reason"), "empty_asr")
                self.assertEqual(daemon_sup.state, "recording")
                self.assertEqual(plat_sup.huds, [*huds_before, "recording", "asr_empty_retry"])
                self.assertIs(plat_sup.hud_events[-2].get("clear_toast"), False)
                self.assertIs(plat_sup.hud_events[-1].get("clear_main"), False)
                self.assertEqual(plat_sup.beeps, beeps_before)
                daemon_sup._last_trigger_ts = -1e9
                daemon_sup.handle_trigger("ptt_cancel")
            finally:
                daemon_sup.close()

    def test_no_paste_silent_hud_selftest_wav_and_audio_error_observability(self) -> None:
        from agent_voice_input.platform_wsl import WslPlatform

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            plat = _FakePlatform()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={"DASHSCOPE_API_KEY": "SECRET_VAL_7788"},
                runtime_dir=tmp,
                platform=plat,
                asr_provider=_FakeAsr("免打扰实测第一句。第二句完整保留。"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(tmp),
            )
            try:
                # 1. no_paste + silent_hud control cycle: full ASR/refiner, zero paste, zero HUD/beep
                r1 = daemon.handle_control({"cmd": "rec_start", "no_paste": True, "silent_hud": True})
                self.assertTrue(r1["ok"])
                daemon._last_trigger_ts = -1e9
                r2 = daemon.handle_control({"cmd": "rec_stop"})
                self.assertEqual(r2["state"], "recognizing")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.02)
                self.assertEqual(plat.deliveries, [])
                self.assertEqual(plat.huds, [])
                self.assertEqual(plat.beeps, [])
                st1 = daemon.handle_control({"cmd": "status"})["last_result"]
                self.assertTrue(st1["ok"])
                self.assertTrue(st1["dry_run"])
                self.assertEqual(st1["paste_reason"], "dry_run")
                self.assertNotIn("免打扰实测第一句", json.dumps(st1, ensure_ascii=False))

                # 2. selftest_wav returns full text in response while keeping status last_result private
                wav_file = tmp / "sample.wav"
                wav_file.write_bytes(_voiced_wav())
                st_wav = daemon.handle_control({"cmd": "selftest_wav", "wav_path": str(wav_file), "title": "codex [#abcd1234]"})
                self.assertTrue(st_wav["ok"])
                self.assertEqual(st_wav["final_text"], "免打扰实测第一句。第二句完整保留。")
                self.assertEqual(plat.deliveries, [])
                st2 = daemon.handle_control({"cmd": "status"})["last_result"]
                self.assertNotIn("免打扰实测第一句", json.dumps(st2, ensure_ascii=False))

                # 3. Empty audio attaches redacted platform.last_audio_error into last_result
                plat.wav_bytes = b""
                plat.source = "winmm"
                plat.last_audio_error = "ffmpeg_empty(rc=1, stderr=token=SECRET_VAL_7788)"  # type: ignore[attr-defined]
                daemon._last_trigger_ts = -1e9
                daemon.handle_control({"cmd": "rec_start", "no_paste": True, "silent_hud": True})
                daemon._last_trigger_ts = -1e9
                daemon.handle_control({"cmd": "rec_stop"})
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.02)
                st3 = daemon.handle_control({"cmd": "status"})["last_result"]
                self.assertFalse(st3["ok"])
                self.assertEqual(st3["skipped_reason"], "empty_audio")
                self.assertIn("[REDACTED]", st3["audio_error"])
                self.assertNotIn("SECRET_VAL_7788", st3["audio_error"])
            finally:
                daemon.close()

        # 4. WslPlatform auto fallback unlatches when secondary also fails instead of locking forever
        wplat = WslPlatform(Config(), env={"AGENT_VOICE_INPUT_PULSE_SOURCE": "custom_src"})
        self.assertFalse(wplat._use_winmm)
        self.assertTrue(wplat.switch_to_fallback_audio())
        self.assertTrue(wplat._use_winmm)
        self.assertFalse(wplat.switch_to_fallback_audio())
        self.assertFalse(wplat._use_winmm)

    def test_end_to_end_pipeline_openrouter_single_hop_vs_dashscope_two_stage(self) -> None:
        from agent_voice_input.asr_providers import create_asr_provider

        asr_calls: list[str] = []
        ref_calls: list[str] = []
        env = {
            "OPENROUTER_API_KEY": "sk-or-v1-" + ("7" * 16),
            "DASHSCOPE_API_KEY": "dummy-dash-" + ("6" * 12),
        }

        def or_chat_tx(req: HttpRequest) -> HttpResponse:
            asr_calls.append(req.url)
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "OpenRouter 单跳直出文本"}}]}, ensure_ascii=False).encode("utf-8"),
            )

        def dash_asr_tx(req: HttpRequest) -> HttpResponse:
            asr_calls.append(req.url)
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "百炼一阶段初稿"}}]}, ensure_ascii=False).encode("utf-8"),
            )

        def or_refiner_tx(req: HttpRequest) -> HttpResponse:
            ref_calls.append(req.url)
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "二阶段精修后文本"}}]}, ensure_ascii=False).encode("utf-8"),
            )

        with tempfile.TemporaryDirectory() as td:
            tracker = SessionTracker(home_dir=Path(td), env={}, runtime_dir=Path(td), proc_root=Path(td) / "no_proc")

            # Case A: OpenRouter multimodal single-hop skips Stage 2 HTTP call by default
            cfg_sh = Config()
            cfg_sh.asr.provider = "openrouter"
            cfg_sh.asr.model = "google/gemini-2.5-flash"
            cfg_sh.refiner.provider = "openrouter"
            creds_sh = resolve_credentials(cfg_sh, env)
            res_sh = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg_sh,
                creds=creds_sh,
                tracker=tracker,
                asr_provider=create_asr_provider(cfg_sh, creds_sh, env=env, transport=or_chat_tx),
                refiner=create_refiner(cfg_sh, creds_sh, env=env, transport=or_refiner_tx),
                dry_run=True,
                env=env,
            )
            self.assertTrue(res_sh.ok)
            self.assertEqual(res_sh.final_text, "OpenRouter 单跳直出文本")
            self.assertEqual(len(asr_calls), 1)
            self.assertEqual(len(ref_calls), 0)
            assert res_sh.refined is not None
            self.assertEqual(res_sh.refined.used_fallback, "single_hop_passthrough")

            # Case B: DashScope qwen3-asr-flash (even though it hits compatible-mode/v1/chat/completions)
            # has is_single_hop_refined=False, so Stage 2 refiner MUST run!
            asr_calls.clear()
            ref_calls.clear()
            cfg_ds = Config()
            cfg_ds.asr.provider = "dashscope"
            cfg_ds.asr.model = "qwen3-asr-flash"
            cfg_ds.refiner.provider = "openrouter"
            creds_ds = resolve_credentials(cfg_ds, env)
            res_ds = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg_ds,
                creds=creds_ds,
                tracker=tracker,
                asr_provider=create_asr_provider(cfg_ds, creds_ds, env=env, transport=dash_asr_tx),
                refiner=create_refiner(cfg_ds, creds_ds, env=env, transport=or_refiner_tx),
                dry_run=True,
                env=env,
            )
            self.assertTrue(res_ds.ok)
            self.assertEqual(res_ds.final_text, "二阶段精修后文本")
            self.assertEqual(len(asr_calls), 1)
            self.assertEqual(len(ref_calls), 1)

    def test_only_in_terminals_config_windows_whitelist_and_daemon_gate_invariants(self) -> None:
        # 1. Config & env overrides for [hotkey] scope & legacy only_in_terminals rejection
        self.assertEqual(Config().hotkey.scope, "all")
        self.assertFalse(hasattr(Config().hotkey, "only_in_terminals"))
        self.assertIs(Config().hotkey.yield_remote_desktop, True)
        with tempfile.TemporaryDirectory() as td_cfg:
            home = Path(td_cfg)
            cfg_dir = home / ".agent-voice-input"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.toml").write_text('[hotkey]\nscope = "all"\n', encoding="utf-8")
            c_all, _ = load_config(env={"HOME": str(home)}, home_dir=home)
            self.assertEqual(c_all.hotkey.scope, "all")

            # Ordinary *_ONLY_IN_TERMINALS env vars do not override config.toml; cli_overrides do
            c_env_ignored, _ = load_config(
                env={"HOME": str(home), "AGENT_VOICE_INPUT_ONLY_IN_TERMINALS": "true"},
                home_dir=home,
            )
            self.assertEqual(c_env_ignored.hotkey.scope, "all")

            c_cli_term, _ = load_config(
                env={"HOME": str(home)},
                home_dir=home,
                cli_overrides={"hotkey.scope": "terminals"},
            )
            self.assertEqual(c_cli_term.hotkey.scope, "terminals")

            (cfg_dir / "config.toml").write_text("[hotkey]\nonly_in_terminals = false\n", encoding="utf-8")
            with self.assertRaises(ConfigError) as cm_oit:
                load_config(env={"HOME": str(home)}, home_dir=home)
            self.assertIn("hotkey.scope", str(cm_oit.exception))

        # 2. Windows terminal whitelist single source of truth
        wplat = WslPlatform(Config(), env={"AGENT_VOICE_INPUT_PULSE_SOURCE": "custom_src"})
        for ok_proc in (
            "WindowsTerminal",
            "WindowsTerminal.exe",
            "OpenConsole.exe",
            "mintty",
            "wezterm",
            "wezterm-gui.exe",
            "alacritty",
            "ghostty.exe",
            "conhost",
            "putty",
            "tabby",
            "hyper",
            "kitty",
            "rio.exe",
        ):
            self.assertTrue(is_windows_terminal_process(ok_proc), msg=ok_proc)
            self.assertTrue(wplat.is_allowed_terminal(ForegroundWindow(1, ok_proc, "t")), msg=ok_proc)

        for bad_proc in ("mstsc.exe", "mstsc", "chrome.exe", "msedge.exe", "Code.exe", "explorer", ""):
            self.assertFalse(is_windows_terminal_process(bad_proc), msg=bad_proc)
            self.assertFalse(wplat.is_allowed_terminal(ForegroundWindow(1, bad_proc, "t")), msg=bad_proc)

        # 3. Daemon gate: non-terminal start blocked cleanly; active recording NEVER stuck on window switch!
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            now = [100.0]
            start_calls = [0]

            class _CountingFakePlatform(_FakePlatform):
                def start_recording(self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: Any = None) -> None:
                    start_calls[0] += 1

            plat = _CountingFakePlatform(paste_outcome=PasteOutcome(False, True, "focus_changed", "mstsc"))
            cfg = Config(hotkey=HotkeyConfig(scope="terminals"), refiner=RefinerConfig(provider="off"))
            cfg.audio.beep = True
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("切窗停止不卡死"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
                clock_fn=lambda: now[0],
            )
            try:
                non_terms = [
                    (ForegroundWindow(10, "mstsc.exe", "Remote Desktop"), "remote_client"),
                    (ForegroundWindow(11, "chrome.exe", "Google"), "non_terminal"),
                    (ForegroundWindow(0, "", ""), "non_terminal"),
                    (ForegroundWindow(0, "Windows App", "Win11", bundle_id="com.microsoft.rdc.macos"), "remote_client"),
                    (ForegroundWindow(0, "Safari", "Apple", bundle_id="com.apple.Safari"), "non_terminal"),
                ]
                for w_bad, exp_ignored in non_terms:
                    for act in ("toggle", "ptt_start"):
                        resp = daemon.handle_trigger(act, w_bad, from_hotkey=True)
                        self.assertEqual(
                            resp,
                            {"ok": False, "ignored": exp_ignored, "state": "idle", "seq_id": 0},
                        )
                # None window with from_hotkey=True also blocked
                self.assertEqual(
                    daemon.handle_trigger("toggle", None, from_hotkey=True),
                    {"ok": False, "ignored": "non_terminal", "state": "idle", "seq_id": 0},
                )
                self.assertEqual(start_calls[0], 0)
                self.assertEqual(plat.huds, [])
                self.assertEqual(plat.beeps, [])
                self.assertEqual(daemon._last_trigger_ts, -1e9)

                # Immediately (+10ms < 180ms debounce_ms!) pressing hotkey in WindowsTerminal.exe MUST start recording
                # because blocked non_terminal triggers never polluted _last_trigger_ts!
                now[0] += 0.01
                wt_win = ForegroundWindow(200, "WindowsTerminal.exe", "codex [#abcd1234]")
                r_start = daemon.handle_trigger("toggle", wt_win, from_hotkey=True)
                self.assertTrue(r_start["ok"])
                self.assertEqual(r_start["state"], "recording")
                self.assertEqual(r_start["seq_id"], 1)
                self.assertEqual(start_calls[0], 1)
                self.assertEqual(plat.huds, ["recording"])
                self.assertEqual(plat.beeps, ["start"])

                # Mid-recording user switches focus to Windows App / mstsc.exe and presses hotkey to stop (toggle):
                # MUST NOT be blocked by only_in_terminals!
                now[0] += 0.5
                rdp_win = ForegroundWindow(0, "Windows App", "Win11", bundle_id="com.microsoft.rdc.macos")
                r_stop = daemon.handle_trigger("toggle", rdp_win, from_hotkey=True)
                self.assertTrue(r_stop["ok"])
                self.assertEqual(r_stop["state"], "recognizing")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.02)
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(plat.huds[-1], "copied")

                # PTT start in Ghostty -> switch to Windows App -> ptt_stop works cleanly
                now[0] += 0.5
                ghostty_win = ForegroundWindow(0, "Ghostty", "zsh", bundle_id="com.mitchellh.ghostty")
                self.assertEqual(
                    daemon.handle_trigger("ptt_start", ghostty_win, from_hotkey=True)["state"],
                    "recording",
                )
                now[0] += 0.5
                r_ptt_stop = daemon.handle_trigger("ptt_stop", rdp_win, from_hotkey=True)
                self.assertTrue(r_ptt_stop["ok"])
                self.assertEqual(r_ptt_stop["state"], "recognizing")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.02)

                # PTT start in Chinese macOS 终端 -> switch to Windows App -> ptt_cancel works cleanly
                now[0] += 0.5
                zh_term = ForegroundWindow(0, "终端", "zsh", bundle_id="com.apple.Terminal")
                self.assertEqual(
                    daemon.handle_trigger("ptt_start", zh_term, from_hotkey=True)["state"],
                    "recording",
                )
                now[0] += 0.3
                r_cancel = daemon.handle_trigger("ptt_cancel", rdp_win, from_hotkey=True)
                self.assertTrue(r_cancel["ok"])
                self.assertEqual(r_cancel["state"], "idle")
                self.assertEqual(plat.canceled, 1)

                # Explicit CLI control toggle (from_hotkey=False, window=None) is NOT blocked even if plat.fg is chrome
                plat.fg = ForegroundWindow(300, "chrome.exe", "Browser")
                now[0] += 0.5
                r_cli = daemon.handle_control({"cmd": "toggle"})
                self.assertTrue(r_cli["ok"])
                self.assertEqual(r_cli["state"], "recording")
                now[0] += 0.3
                daemon.handle_trigger("ptt_cancel")

                # scope="all": non-remote apps start recording,
                # while remote desktop clients still yield silently until yield_remote_desktop=False
                daemon.cfg.hotkey.scope = "all"
                self.assertEqual(daemon.cfg.hotkey.scope, "all")
                now[0] += 0.5
                r_rdp_yield = daemon.handle_trigger("toggle", rdp_win, from_hotkey=True)
                self.assertEqual(r_rdp_yield["ignored"], "remote_client")
                r_chrome = daemon.handle_trigger(
                    "toggle", ForegroundWindow(301, "chrome.exe", "Docs"), from_hotkey=True
                )
                self.assertTrue(r_chrome["ok"])
                self.assertEqual(r_chrome["state"], "recording")
                now[0] += 0.3
                daemon.handle_trigger("ptt_cancel")

                daemon.cfg.hotkey.yield_remote_desktop = False
                now[0] += 0.5
                r_any = daemon.handle_trigger("toggle", rdp_win, from_hotkey=True)
                self.assertTrue(r_any["ok"])
                self.assertEqual(r_any["state"], "recording")
                now[0] += 0.3
                daemon.handle_trigger("ptt_cancel")
            finally:
                daemon.close()

        # 4. serve_forever registers hotkey listener with from_hotkey=True
        with tempfile.TemporaryDirectory() as td_srv:
            rt_srv = Path(td_srv)
            plat_srv = _FakePlatform()
            daemon_srv = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env={},
                runtime_dir=rt_srv,
                platform=plat_srv,
                asr_provider=_FakeAsr("监听回调门禁"),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(rt_srv),
            )
            t_srv = threading.Thread(target=daemon_srv.serve_forever, daemon=True)
            t_srv.start()
            _wait_for_control_socket(rt_srv, timeout_sec=3.0)
            assert plat_srv.listener is not None
            try:
                # Non-terminal event from shim listener is ignored
                plat_srv.listener({"event": "toggle", "hwnd": 55, "process": "mstsc", "title": "RDP"})
                self.assertEqual(daemon_srv.state, "idle")
                self.assertEqual(daemon_srv.seq_id, 0)
                self.assertEqual(plat_srv.huds, [])

                # Terminal event from shim listener starts recording (non-blocking enqueue on capture_lane);
                # non-terminal toggle stops it
                plat_srv.listener({"event": "toggle", "hwnd": 77, "process": "WindowsTerminal", "title": "codex"})
                dl_rec = time.monotonic() + 2.0
                while time.monotonic() < dl_rec and daemon_srv.state != "recording":
                    time.sleep(0.01)
                self.assertEqual(daemon_srv.state, "recording")
                daemon_srv._last_trigger_ts = -1e9
                plat_srv.listener({"event": "toggle", "hwnd": 55, "process": "mstsc", "title": "RDP"})
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon_srv.state != "idle":
                    time.sleep(0.02)
                self.assertEqual(daemon_srv.state, "idle")
            finally:
                send_control_command(rt_srv, {"cmd": "shutdown"})
                t_srv.join(timeout=3.0)

    def test_long_audio_chunk_pipeline_refiner_timeout_scaling_and_failed_retry_cli(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.audio_proc import list_failed_audios

        # 1. Refiner timeout scaling preserves short explicit budgets and expands for long transcripts
        self.assertEqual(effective_refiner_timeout_sec(3.0, 120), 3.0)
        self.assertEqual(effective_refiner_timeout_sec(3.0, 2000), 3.0)
        self.assertEqual(effective_refiner_timeout_sec(90.0, 600), 90.0)
        self.assertAlmostEqual(effective_refiner_timeout_sec(90.0, 2100), 150.0, places=2)
        self.assertEqual(effective_refiner_timeout_sec(90.0, 10000), 240.0)

        seen_timeouts: list[float] = []

        def _capture_tx(req: HttpRequest) -> HttpResponse:
            seen_timeouts.append(req.timeout_sec)
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "精修长文输出"}}]}, ensure_ascii=False).encode("utf-8"),
            )

        cfg_slow = Config(refiner=RefinerConfig(provider="siliconflow", timeout_sec=90.0))
        env_sf = {"SILICONFLOW_API_KEY": "sf_fake_key_123456"}
        ref_slow = OpenAICompatibleRefiner(
            cfg_slow,
            resolve_credentials(cfg_slow, env_sf),
            provider_name="siliconflow",
            env=env_sf,
            transport=_capture_tx,
        )
        ref_slow.refine("长" * 1600)
        self.assertAlmostEqual(seen_timeouts[0], 130.0, places=2)

        # 2. Multi-chunk concurrent Stage 1 transcription -> ordered merge -> single Stage 2 refinement pass
        sr = 16000
        voiced_seg_32 = ([3800] * 16 + [-3800] * 16) * int(0.1 * sr)  # 3.2s @ 500 Hz (voiced-band ZCR)
        long_samples = (
            voiced_seg_32
            + [0] * int(0.5 * sr)          # 0.5s pause
            + voiced_seg_32                # 3.2s -> total 6.9s (> max_chunk_sec=4.5s)
        )
        long_wav = pack_pcm16_mono_wav(long_samples)

        class _ChunkRecordingAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self._lk = threading.Lock()
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                with self._lk:
                    self.n += 1
                    idx = self.n
                return AsrResult(f"第{idx}段内容", "dashscope", "qwen3-asr-flash", 25, False)

        class _EchoRefiner(OpenAICompatibleRefiner):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.seen_drafts: list[str] = []

            def refine(self, asr_input, *, session_key="", tracker=None, fallback_context="", **_kw: object):  # type: ignore[override]
                txt = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                self.seen_drafts.append(txt)
                return RefinerResult(f"整篇精修：{txt}", "dashscope", "qwen-turbo-latest", 18)

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            chunk_asr = _ChunkRecordingAsr()
            echo_ref = _EchoRefiner()
            plat_ok = _FakePlatform(wav_bytes=long_wav)
            res_multi = run_pipeline_once(
                long_wav,
                cfg=Config(refiner=RefinerConfig(provider="dashscope")),
                tracker=_isolated_tracker(rt),
                asr_provider=chunk_asr,
                refiner=echo_ref,
                platform=plat_ok,
                audio_source="avfoundation",
                runtime_dir=rt,
                max_chunk_sec=4.5,
                env={},
            )
            self.assertTrue(res_multi.ok)
            self.assertEqual(res_multi.asr_chunks, 2)
            self.assertEqual(len(res_multi.asr_chunk_secs), 2)
            self.assertAlmostEqual(sum(res_multi.asr_chunk_secs), 6.9, delta=0.1)
            self.assertEqual(chunk_asr.n, 2)
            self.assertEqual(len(echo_ref.seen_drafts), 1)
            self.assertIn("，", echo_ref.seen_drafts[0])
            self.assertTrue(res_multi.final_text.startswith("整篇精修："))
            self.assertEqual(list_failed_audios(rt), [])  # successful run never writes to failed/

            # 2b. 2-way parallel chunk transcription: 2 chunks run in a single simultaneous wave; >2 chunks cap at 2 while preserving order
            import array as _array
            import wave as _wave

            self.assertEqual(MAX_ASR_CHUNK_CONCURRENCY, 2)

            def _build_distinct_chunks_wav(num_chunks: int) -> bytes:
                segs: list[int] = []
                for k in range(num_chunks):
                    amp = 2000 + k * 600
                    segs.extend([amp, -amp] * int(1.0 * sr))  # 2.0s voiced segment
                    if k + 1 < num_chunks:
                        segs.extend([0] * int(0.5 * sr))  # 0.5s silent pause
                return pack_pcm16_mono_wav(segs)

            def _chunk_id_from_wav(chunk_bytes: bytes) -> int:
                with _wave.open(io.BytesIO(chunk_bytes), "rb") as wf:
                    raw = wf.readframes(wf.getnframes())
                samples = _array.array("h")
                samples.frombytes(raw)
                if sys.byteorder != "little":
                    samples.byteswap()
                peak = max((abs(int(x)) for x in samples), default=0)
                return max(0, int(round((peak - 2000) / 600.0)))

            barrier_2 = threading.Barrier(2, timeout=2.0)

            class _TwoWaveAsr(BaseAsrProvider):
                provider_name = "dashscope"

                def __init__(self) -> None:
                    pass

                def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                    cid = _chunk_id_from_wav(wav_bytes)
                    barrier_2.wait()
                    return AsrResult(f"第{cid + 1}段", "dashscope", "qwen3-asr-flash", 10, False)

            two_res, two_cnt, _ = _transcribe_wav_chunks(
                _build_distinct_chunks_wav(2),
                eff_asr=_TwoWaveAsr(),
                asr_ctx=AsrContext("", "", ""),
                floor_dbfs=-50.0,
                max_chunk_sec=3.0,
            )
            self.assertEqual(two_cnt, 2)
            self.assertEqual(two_res.text, "第1段，第2段")

            class _CapTwoAsr(BaseAsrProvider):
                provider_name = "dashscope"

                def __init__(self) -> None:
                    self._lk = threading.Lock()
                    self.active = 0
                    self.peak_active = 0
                    self._arrived = 0
                    self._two_ready = threading.Event()

                def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                    cid = _chunk_id_from_wav(wav_bytes)
                    with self._lk:
                        self.active += 1
                        if self.active > self.peak_active:
                            self.peak_active = self.active
                        self._arrived += 1
                        wait_for_wave = self._arrived <= 2
                        if self._arrived >= 2:
                            self._two_ready.set()
                    try:
                        if wait_for_wave:
                            self._two_ready.wait(timeout=2.0)
                        return AsrResult(f"第{cid + 1}段", "dashscope", "qwen3-asr-flash", 12, False)
                    finally:
                        with self._lk:
                            self.active -= 1

            cap_asr = _CapTwoAsr()
            five_res, five_cnt, _ = _transcribe_wav_chunks(
                _build_distinct_chunks_wav(5),
                eff_asr=cap_asr,
                asr_ctx=AsrContext("", "", ""),
                floor_dbfs=-50.0,
                max_chunk_sec=3.0,
            )
            self.assertEqual(five_cnt, 5)
            self.assertEqual(cap_asr.peak_active, 2)
            self.assertEqual(five_res.text, "第1段，第2段，第3段，第4段，第5段")

            # 3. Daemon ASR failure stashes WAV labeled with cwd basename; subsequent successful recording NEVER deletes it!
            class _BoomThenOkAsr(BaseAsrProvider):
                provider_name = "dashscope"

                def __init__(self) -> None:
                    self.calls = 0

                def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                    self.calls += 1
                    if self.calls == 1:
                        raise RuntimeError("DashScope HTTP 400: The audio is too long")
                    return AsrResult("恢复成功后的完整文本", "dashscope", "qwen3-asr-flash", 15, False)

            boom_asr = _BoomThenOkAsr()
            plat_d = _FakePlatform(wav_bytes=long_wav)
            plat_d.fg = ForegroundWindow(
                0, "Ghostty", "agy", bundle_id="com.mitchellh.ghostty", cwd="/Users/demo/repos/post-studio"
            )
            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env={},
                runtime_dir=rt,
                platform=plat_d,
                asr_provider=boom_asr,
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(rt),
            )
            try:
                daemon.handle_trigger("toggle", plat_d.fg)
                daemon._last_trigger_ts = -1e9
                r_stop1 = daemon.handle_trigger("toggle", plat_d.fg)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_stop1["seq_id"]:
                    time.sleep(0.02)
                self.assertFalse(daemon.last_result["ok"])
                saved_path_str = daemon.last_result.get("saved_audio") or ""
                self.assertTrue(saved_path_str.endswith(".wav"))
                self.assertIn("post-studio", Path(saved_path_str).name)
                self.assertTrue(Path(saved_path_str).is_file())

                # Second recording succeeds -> first failed recording MUST remain intact on disk!
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle", plat_d.fg)
                daemon._last_trigger_ts = -1e9
                r_stop2 = daemon.handle_trigger("toggle", plat_d.fg)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_stop2["seq_id"]:
                    time.sleep(0.02)
                self.assertTrue(daemon.last_result["ok"])
                self.assertTrue(Path(saved_path_str).is_file())
            finally:
                daemon.close()

            # 4. Paste + clipboard double failure emits 'error' HUD and also stashes failed WAV
            plat_clip_fail = _FakePlatform(
                wav_bytes=_voiced_wav(),
                paste_outcome=PasteOutcome(False, False, "clipboard_failed", "Ghostty"),
            )
            plat_clip_fail.fg = ForegroundWindow(0, "Ghostty", "zsh", bundle_id="com.mitchellh.ghostty", cwd="/tmp/other-proj")
            daemon2 = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env={},
                runtime_dir=rt,
                platform=plat_clip_fail,
                asr_provider=_FakeAsr("剪贴板挂了"),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(rt),
            )
            try:
                daemon2.handle_trigger("toggle", plat_clip_fail.fg)
                daemon2._last_trigger_ts = -1e9
                r_cf = daemon2.handle_trigger("toggle", plat_clip_fail.fg)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon2.last_result.get("seq_id") != r_cf["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(plat_clip_fail.huds[-1], "paste_failed_retry")
                self.assertFalse(daemon2.last_result["ok"])
                self.assertEqual(daemon2.last_result["delivery_status"], "undelivered_recoverable")
                self.assertIn("other-proj", Path(daemon2.last_result["saved_audio"]).name)
            finally:
                daemon2.close()

            # 5. CLI 'retry --list' & 'retry post-studio --dry-run' recover the exact target recording cleanly
            iso_home = Path(td) / "home"
            iso_home.mkdir(parents=True)
            cli_env = _win_isolated_os_env({"HOME": str(iso_home), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)})
            out_list = io.StringIO()
            with unittest.mock.patch.dict(os.environ, cli_env, clear=True), redirect_stdout(out_list):
                rc_l = cli_mod.main(["retry", "--list"])
            self.assertEqual(rc_l, 0)
            self.assertIn("post-studio", out_list.getvalue())
            self.assertIn("other-proj", out_list.getvalue())

            before_files = list_failed_audios(rt)
            out_run, err_run = io.StringIO(), io.StringIO()
            with (
                unittest.mock.patch.dict(os.environ, cli_env, clear=True),
                unittest.mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_FakeAsr("找回的 post-studio 长语音内容")),
                redirect_stdout(out_run),
                redirect_stderr(err_run),
            ):
                rc_r = cli_mod.main(["retry", "post-studio", "--refiner", "off", "--dry-run", "--title", "agy"])
            self.assertEqual(rc_r, 0)
            self.assertEqual(out_run.getvalue().strip(), "找回的 post-studio 长语音内容")
            self.assertEqual(list_failed_audios(rt), before_files)  # retry Neither deletes nor duplicates stashed WAVs!

    def test_no_microphone_fail_fast_and_mid_recording_disconnect_recovery(self) -> None:
        import subprocess
        from agent_voice_input.config import AudioConfig
        from agent_voice_input.hud import format_hud_text
        from agent_voice_input.ffmpeg_recorder import FfmpegWavRecorder
        from agent_voice_input.platform_macos import MacOSPlatform, probe_macos_host
        from agent_voice_input.platform_wsl import NoMicrophoneError, WslPlatform

        self.assertEqual(format_hud_text("no_mic", "zh"), "✕ 无可用麦克风")
        self.assertEqual(format_hud_text("no_mic", "en"), "✕ No microphone found")
        self.assertEqual(format_hud_text("mic_disconnected", "zh"), "✕ 麦克风已断开")
        self.assertEqual(format_hud_text("mic_disconnected", "en"), "✕ Microphone disconnected")

        # 1. MacOSPlatform + Daemon fail-fast on rc=251 ("Audio device not found"): immediate no_mic HUD + error beep!
        no_dev_src = (
            "import sys\n"
            "sys.stderr.write('[AVFoundation indev] Audio device not found\\n')\n"
            "sys.stderr.flush()\n"
            "sys.exit(251)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            ff_env = _win_isolated_os_env({"HOME": td})
            hud_events: list[tuple[str, int]] = []
            beeps: list[str] = []
            mplat = MacOSPlatform(Config(), env=ff_env, cache_dir=Path(td) / "cache", shim_cmd_factory=lambda: None)
            mplat._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", no_dev_src])
            mplat.hud = lambda st, text="", duration_ms=0, **_kw: hud_events.append((st, duration_ms))  # type: ignore[method-assign]
            mplat.beep = lambda kind: beeps.append(kind)  # type: ignore[method-assign]
            mplat.resolve_foreground_window = lambda win=None: ForegroundWindow(0, "Ghostty", "agy", "com.mitchellh.ghostty")  # type: ignore[method-assign]

            cfg_off = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg_off,
                env=ff_env,
                runtime_dir=rt,
                platform=mplat,
                asr_provider=_FakeAsr("unused"),
                refiner=create_refiner(cfg_off),
                tracker=_isolated_tracker(rt),
            )
            try:
                resp = daemon.handle_trigger("toggle", ForegroundWindow(0, "Ghostty", "agy", "com.mitchellh.ghostty"))
                self.assertFalse(resp["ok"])
                self.assertEqual(resp["state"], "idle")
                self.assertEqual(resp.get("skipped_reason"), "no_mic")
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(daemon.last_result.get("skipped_reason"), "no_mic")
                self.assertIn("Audio device not found", daemon.last_result.get("error", ""))
                self.assertEqual(hud_events[-1], ("no_mic", 0))
                self.assertEqual(beeps, ["error"])  # never played 'start'!
            finally:
                daemon.close()

            # 2. WSL2 WASAPI E_NOTFOUND (0x80070490) fails fast with NoMicrophoneError without dead pulse fallback
            wplat = WslPlatform(Config(), env={})
            wplat._use_winmm = True
            wsl_rpc_calls: list[dict[str, object]] = []
            wplat._ensure_shim = lambda *, ignore_cooldown=False, stop_evt=None, deadline=None, cancel_token=None: True  # type: ignore[method-assign]
            wplat._current_shim_writer = lambda: object()  # type: ignore[method-assign]
            wplat._shim_rpc = lambda req, timeout_sec=4.0, **_kw: (wsl_rpc_calls.append(req) or {"ok": False, "rec_error": "wasapi_endpoint_hr_0x80070490"})  # type: ignore[method-assign]
            wplat._ff_rec = FfmpegWavRecorder(
                cmd_factory=lambda _f, _s: (_ for _ in ()).throw(AssertionError("must not fall back to host PulseAudio"))
            )
            with self.assertRaises(NoMicrophoneError):
                wplat.start_recording(rt)
            self.assertEqual(len(wsl_rpc_calls), 1)
            self.assertEqual(wsl_rpc_calls[0].get("cmd"), "rec_start")

            # 3a. Mid-recording disconnect after 0.6s of pure silence (>= min_duration_sec, unvoiced):
            # reports mic_disconnected HUD (2200ms) + single error beep (NOT 'empty' / double beep)!
            short_drop_gate = rt / "short_drop.gate"
            short_drop_src = (
                "import os, pathlib, sys, time\n"
                "os.write(1, (b'\\x01\\x00' * 9600))\n"  # 0.6s @ 16kHz sub-floor unvoiced PCM before disconnect
                "sys.stdout.flush()\n"
                f"gate = pathlib.Path({str(short_drop_gate)!r})\n"
                "dl = time.monotonic() + 5.0\n"
                "while not gate.exists() and time.monotonic() < dl:\n"
                "    time.sleep(0.005)\n"
                "sys.stderr.write('Device unplugged\\n')\n"
                "sys.exit(251)\n"
            )
            hud_short: list[tuple[str, int]] = []
            beep_short: list[str] = []
            mplat_short = MacOSPlatform(Config(), env=ff_env, cache_dir=Path(td) / "cache_short", shim_cmd_factory=lambda: None)
            mplat_short._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", short_drop_src])
            mplat_short.hud = lambda st, text="", duration_ms=0, **_kw: hud_short.append((st, duration_ms))  # type: ignore[method-assign]
            mplat_short.beep = lambda kind: beep_short.append(kind)  # type: ignore[method-assign]
            mplat_short.resolve_foreground_window = lambda win=None: ForegroundWindow(0, "Ghostty", "agy", "com.mitchellh.ghostty")  # type: ignore[method-assign]
            daemon_short = VoiceInputDaemon(
                cfg_off,
                env=ff_env,
                runtime_dir=rt,
                platform=mplat_short,
                asr_provider=_FakeAsr("unused"),
                refiner=create_refiner(cfg_off),
                tracker=_isolated_tracker(rt),
            )
            try:
                r_short_start = daemon_short.handle_trigger("toggle", ForegroundWindow(0, "Ghostty", "agy", "com.mitchellh.ghostty"))
                self.assertTrue(r_short_start["ok"])
                short_drop_gate.write_text("go", encoding="utf-8")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and (
                    daemon_short.state != "idle" or ("mic_disconnected", 0) not in hud_short or not beep_short
                ):
                    time.sleep(0.02)
                self.assertEqual(daemon_short.state, "idle")
                self.assertIsNone(daemon_short._max_dur_timer)
                self.assertEqual(daemon_short.last_result.get("skipped_reason"), "mic_disconnected")
                self.assertEqual(hud_short[-1], ("mic_disconnected", 0))
                self.assertEqual(beep_short.count("error"), 1)
                # Racing max-duration watchdog callback for the disconnected seq_id must exit cleanly without
                # emitting stale HUD updates OR consuming _recorder_lost_stop_absorbed!
                daemon_short._on_max_duration_timeout(int(r_short_start["seq_id"]))
                self.assertEqual(hud_short[-1], ("mic_disconnected", 0))
                # User's instinctive 'stop' tap right after disconnect is absorbed once without wiping mic_disconnected HUD
                daemon_short._last_trigger_ts = -1e9
                r_abs = daemon_short.handle_trigger("toggle", ForegroundWindow(0, "Ghostty", "agy", "com.mitchellh.ghostty"))
                self.assertEqual(r_abs.get("ignored"), "already_stopped")
                self.assertEqual(hud_short[-1], ("mic_disconnected", 0))
            finally:
                daemon_short.close()

            # 3b. Mid-recording Bluetooth disconnect AFTER capturing 0.8s of speech:
            # alerts user, absorbs user's instinctive 'stop' toggle while ASR is in-flight, AND pastes rescued speech!
            mid_drop_gate = rt / "mid_drop.gate"
            mid_drop_src = (
                "import os, pathlib, sys, time\n"
                "os.write(1, (b'\\xe8\\x0e\\x18\\xf1' * 6400))\n"  # 0.8s @ 16kHz s16le voiced audio
                "sys.stdout.flush()\n"
                f"gate = pathlib.Path({str(mid_drop_gate)!r})\n"
                "dl = time.monotonic() + 5.0\n"
                "while not gate.exists() and time.monotonic() < dl:\n"
                "    time.sleep(0.005)\n"
                "sys.stderr.write('Input/output error\\n')\n"
                "sys.exit(251)\n"
            )
            asr_entered = threading.Event()
            release_asr = threading.Event()

            class _SlowRescueAsr(_FakeAsr):
                def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                    asr_entered.set()
                    release_asr.wait(timeout=2.0)
                    return AsrResult("断麦前已说的前半段内容", "fake", "m", 15)

            hud_mid: list[str] = []
            beep_mid: list[str] = []
            pasted_mid: list[str] = []
            mplat2 = MacOSPlatform(Config(), env=ff_env, cache_dir=Path(td) / "cache2", shim_cmd_factory=lambda: None)
            mplat2._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", mid_drop_src])
            mplat2.hud = lambda st, text="", duration_ms=0, **_kw: hud_mid.append(st)  # type: ignore[method-assign]
            mplat2.beep = lambda kind: beep_mid.append(kind)  # type: ignore[method-assign]
            mplat2.resolve_foreground_window = lambda win=None: ForegroundWindow(0, "Ghostty", "agy", "com.mitchellh.ghostty")  # type: ignore[method-assign]
            mplat2.deliver_text = lambda txt, seq_id, target_hwnd=0, *, origin_window=None, **_kw: (pasted_mid.append(txt) or PasteOutcome(True, True, "ok", "Ghostty"))  # type: ignore[method-assign]

            daemon2 = VoiceInputDaemon(
                cfg_off,
                env=ff_env,
                runtime_dir=rt,
                platform=mplat2,
                asr_provider=_SlowRescueAsr(),
                refiner=create_refiner(cfg_off),
                tracker=_isolated_tracker(rt),
            )
            try:
                r_start = daemon2.handle_trigger("toggle", ForegroundWindow(0, "Ghostty", "agy", "com.mitchellh.ghostty"))
                self.assertTrue(r_start["ok"])
                mid_drop_gate.write_text("go", encoding="utf-8")
                self.assertTrue(asr_entered.wait(timeout=2.0))
                # User presses toggle to "finish speaking" while rescue ASR is in-flight: must NOT supersede rescue!
                daemon2._last_trigger_ts = -1e9
                r_stop_tap = daemon2.handle_trigger("toggle", ForegroundWindow(0, "Ghostty", "agy", "com.mitchellh.ghostty"))
                self.assertTrue(r_stop_tap["ok"])
                self.assertEqual(r_stop_tap.get("ignored"), "already_stopped")
                self.assertEqual(r_stop_tap["seq_id"], r_start["seq_id"])
                release_asr.set()
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline and (not pasted_mid or daemon2.state != "idle" or "done" not in hud_mid):
                    time.sleep(0.02)
                self.assertEqual(pasted_mid, ["断麦前已说的前半段内容"])
                self.assertEqual(daemon2.state, "idle")
                self.assertEqual(beep_mid.count("error"), 1)
                self.assertIn("recognizing", hud_mid)
                self.assertIn("mic_disconnected", hud_mid)
                self.assertEqual(hud_mid[-1], "done")
                self.assertIs(daemon2.last_result.get("capture_interrupted"), True)
            finally:
                release_asr.set()
                daemon2.close()

            # 4. probe_macos_host sets avfoundation_ok=False when zero audio input devices exist
            empty_avf_out = "[AVFoundation indev @ 0x1] AVFoundation audio devices:\n[in#0] Error opening input\n"
            with (
                unittest.mock.patch("agent_voice_input.platform_macos.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                unittest.mock.patch(
                    "agent_voice_input.platform_macos.subprocess.run",
                    return_value=subprocess.CompletedProcess(["ffmpeg"], 1, "", empty_avf_out),
                ),
                unittest.mock.patch("agent_voice_input.platform_macos.compile_mac_shim", return_value=(None, "skip")),
            ):
                info = probe_macos_host(Config(), env={"HOME": td}, cache_dir=Path(td) / "c3")
            self.assertEqual(info["audio_devices"], [])
            self.assertFalse(info["avfoundation_ok"])

            # 5. Cross-feature seam: max_duration_sec auto-stop on a live FfmpegWavRecorder subprocess streams
            # live RMS levels (~20 Hz 1600-byte chunks) AND stops ffmpeg cleanly without firing a bogus
            # _on_recorder_lost / mic_disconnected callback!
            live_stream_src = (
                "import os, sys, time\n"
                "chunk = b'\\xe8\\x0e\\x18\\xf1' * 400\n"  # 1600 bytes (50ms @ 16kHz s16le voiced audio)
                "while True:\n"
                "    try:\n"
                "        os.write(1, chunk)\n"
                "    except OSError:\n"
                "        break\n"
                "    time.sleep(0.015)\n"
            )
            cfg_max = Config(
                audio=AudioConfig(max_duration_sec=0.14, min_duration_sec=0.05, min_voiced_sec=0.03, tail_drain_sec=0.0),
                refiner=RefinerConfig(provider="off"),
            )
            hud_max: list[str] = []
            beep_max: list[str] = []
            pasted_max: list[str] = []
            levels_seen: list[float] = []
            mplat_max = MacOSPlatform(cfg_max, env=ff_env, cache_dir=Path(td) / "cache_max", shim_cmd_factory=lambda: None)
            mplat_max._ff_rec = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", live_stream_src])
            mplat_max._has_managed_shim = lambda: True  # type: ignore[method-assign]
            mplat_max.hud_level = lambda lvl: levels_seen.append(lvl)  # type: ignore[method-assign]
            mplat_max.hud = lambda st, text="", duration_ms=0, **_kw: hud_max.append(st)  # type: ignore[method-assign]
            mplat_max.beep = lambda kind: beep_max.append(kind)  # type: ignore[method-assign]
            mplat_max.resolve_foreground_window = lambda win=None: ForegroundWindow(0, "Ghostty", "agy", "com.mitchellh.ghostty")  # type: ignore[method-assign]
            mplat_max.deliver_text = lambda txt, seq_id, target_hwnd=0, *, origin_window=None, **_kw: (pasted_max.append(txt) or PasteOutcome(True, True, "ok", "Ghostty"))  # type: ignore[method-assign]

            daemon_max = VoiceInputDaemon(
                cfg_max,
                env=ff_env,
                runtime_dir=rt,
                platform=mplat_max,
                asr_provider=_FakeAsr("最长录音自动完成不误报断麦"),
                refiner=create_refiner(cfg_max),
                tracker=_isolated_tracker(rt),
            )
            try:
                r_max = daemon_max.handle_trigger("toggle", ForegroundWindow(0, "Ghostty", "agy", "com.mitchellh.ghostty"))
                self.assertTrue(r_max["ok"])
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline and (not pasted_max or daemon_max.state != "idle" or "done" not in hud_max):
                    time.sleep(0.02)
                self.assertEqual(pasted_max, ["最长录音自动完成不误报断麦"])
                self.assertEqual(daemon_max.state, "idle")
                self.assertNotIn("mic_disconnected", hud_max)
                self.assertEqual(hud_max[-1], "done")
                self.assertEqual(beep_max, ["start", "stop"])
                self.assertGreaterEqual(len(levels_seen), 2)
                self.assertTrue(any(v > 0.1 for v in levels_seen))
            finally:
                daemon_max.close()

    def test_daemon_start_recording_precedes_slow_resolver_and_cancels_on_error(self) -> None:
        in_resolver = threading.Event()
        release_resolver = threading.Event()
        events: list[str] = []
        rec_active = [False]
        rec_active_during_resolve = [False]
        fail_resolve = [False]
        fail_cancel = [False]
        start_exc: list[Exception | None] = [None]
        stop_exc: list[Exception | None] = [None]
        hud_records: list[tuple[str, int, dict[str, object]]] = []

        class _SlowResolvePlatform(_FakePlatform):
            def hud(self, state: str, text: str = "", duration_ms: int = 0, **_kw: object) -> None:
                events.append(f"hud:{state}")
                hud_records.append((state, duration_ms, dict(_kw)))
                super().hud(state, text, duration_ms)

            def beep(self, kind: str) -> None:
                events.append(f"beep:{kind}")
                super().beep(kind)

            def start_recording(self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: Any = None) -> None:
                events.append(f"start_rec:loopback={loopback}")
                if start_exc[0] is not None:
                    raise start_exc[0]
                rec_active[0] = True

            def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
                rec_active[0] = False
                if stop_exc[0] is not None:
                    raise stop_exc[0]
                return super().stop_recording()

            def cancel_recording(self) -> None:
                events.append("cancel_rec")
                rec_active[0] = False
                super().cancel_recording()
                if fail_cancel[0]:
                    raise RuntimeError("cancel failed too")

            def resolve_foreground_window(self, window: ForegroundWindow | None = None) -> ForegroundWindow:
                events.append("resolve_enter")
                rec_active_during_resolve[0] = rec_active[0]
                in_resolver.set()
                release_resolver.wait(timeout=2.0)
                if fail_resolve[0]:
                    raise RuntimeError("osascript timed out")
                events.append("resolve_exit")
                return ForegroundWindow(42, "Ghostty", "codex [#12345678]", bundle_id="com.mitchellh.ghostty")

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            plat = _SlowResolvePlatform()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            cfg.audio.beep = True
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("不吞首字"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            try:
                # 1. Slow resolve_foreground_window runs asynchronously off capture_lane without blocking start!
                res_box: list[dict[str, object]] = []
                t = threading.Thread(
                    target=lambda: res_box.append(
                        daemon.handle_trigger(
                            "toggle",
                            ForegroundWindow(0, "Ghostty", "", bundle_id="com.mitchellh.ghostty"),
                            from_hotkey=True,
                        )
                    ),
                    daemon=True,
                )
                t.start()
                self.assertTrue(in_resolver.wait(timeout=2.0))
                t.join(timeout=2.0)
                # handle_trigger returns immediately without waiting for slow resolver!
                self.assertTrue(res_box and res_box[0]["ok"])
                self.assertEqual(daemon.state, "recording")
                self.assertTrue(rec_active[0])
                rec_events = [e for e in events if e not in ("resolve_enter", "resolve_exit")]
                self.assertEqual(
                    rec_events,
                    ["start_rec:loopback=False", "hud:recording", "beep:start"],
                )
                release_resolver.set()
                dl_orig = time.monotonic() + 2.0
                while time.monotonic() < dl_orig and daemon._origin_win.title != "codex [#12345678]":
                    time.sleep(0.01)
                self.assertEqual(daemon._origin_win.title, "codex [#12345678]")

                # Cancel clean before next subcase
                daemon.handle_trigger("ptt_cancel")
                self.assertFalse(rec_active[0])

                # 2. Loopback mode suppresses start beep so prompt tone is never captured into system loopback
                events.clear()
                in_resolver.clear()
                release_resolver.set()
                daemon._last_trigger_ts = -1e9
                r_loop = daemon.handle_trigger("ptt_start", loopback=True)
                self.assertTrue(r_loop["ok"])
                self.assertTrue(in_resolver.wait(timeout=2.0))
                self.assertEqual(
                    [e for e in events if e not in ("resolve_enter", "resolve_exit")],
                    ["start_rec:loopback=True", "hud:recording"],
                )
                daemon.handle_trigger("ptt_cancel")

                # 3. Resolver raises asynchronously -> recording stays alive and probe degrades safely to origin_drifted=True
                events.clear()
                fail_resolve[0] = True
                fail_cancel[0] = False
                daemon._last_trigger_ts = -1e9
                r_deg = daemon.handle_trigger("toggle")
                self.assertTrue(r_deg["ok"])
                self.assertEqual(daemon.state, "recording")
                self.assertTrue(rec_active[0])
                self.assertIsNotNone(daemon._origin_probe)
                assert daemon._origin_probe is not None
                self.assertTrue(daemon._origin_probe.resolve(1.0).origin_drifted)
                daemon.handle_trigger("ptt_cancel")
                self.assertFalse(rec_active[0])

                # 4. start_recording raising NoMicrophoneError / MicrophoneUnavailableError NEVER flashes hud:recording!
                fail_resolve[0] = False
                fail_cancel[0] = False
                for mic_err, exp_hud, exp_reason in (
                    (NoMicrophoneError("no input device"), "hud:no_mic", "no_mic"),
                    (
                        MicrophoneUnavailableError(
                            "bt switching",
                            reason_code="mic_unavailable",
                            hud_state="mic_unavailable",
                        ),
                        "hud:mic_unavailable",
                        "mic_unavailable",
                    ),
                ):
                    events.clear()
                    start_exc[0] = mic_err
                    daemon._last_trigger_ts = -1e9
                    r_mic = daemon.handle_trigger("toggle")
                    self.assertFalse(r_mic["ok"])
                    self.assertEqual(r_mic.get("skipped_reason"), exp_reason)
                    self.assertEqual(daemon.last_result.get("skipped_reason"), exp_reason)
                    self.assertEqual(daemon.state, "idle")
                    self.assertNotIn("hud:recording", events)
                    self.assertNotIn("cancel_rec", events)
                    self.assertEqual(events, ["start_rec:loopback=False", exp_hud, "beep:error"])
                start_exc[0] = None

                # 5. stop_recording raising NoMicrophoneError / MicrophoneUnavailableError (e.g. first TCC dialog denied)
                for stop_err, exp_state, exp_reason, exp_dur in (
                    (
                        MicrophoneUnavailableError(
                            "macOS Microphone access is denied",
                            reason_code="mic_permission",
                            hud_state="mic_permission",
                        ),
                        "mic_permission",
                        "mic_permission",
                        0,
                    ),
                    (NoMicrophoneError("mic unplugged on stop"), "no_mic", "no_mic", 0),
                ):
                    daemon._last_trigger_ts = -1e9
                    self.assertTrue(daemon.handle_trigger("toggle")["ok"])
                    self.assertEqual(daemon.state, "recording")
                    events.clear()
                    hud_records.clear()
                    stop_exc[0] = stop_err
                    daemon._last_trigger_ts = -1e9
                    r_stop = daemon.handle_trigger("toggle")
                    self.assertFalse(r_stop["ok"])
                    self.assertEqual(r_stop.get("skipped_reason"), exp_reason)
                    self.assertEqual(daemon.last_result.get("skipped_reason"), exp_reason)
                    self.assertEqual(daemon.state, "idle")
                    self.assertEqual(events, ["hud:recognizing", f"hud:{exp_state}", "beep:error"])
                    self.assertEqual(hud_records[-1][0], exp_state)
                    self.assertEqual(hud_records[-1][1], exp_dur)
                    self.assertTrue(hud_records[-1][2].get("clear_main"))
                stop_exc[0] = None
            finally:
                daemon.close()

    def test_daemon_recorder_recovered_and_ffmpeg_eof_stall_watchdog(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            hud_calls: list[tuple[str, dict[str, object]]] = []

            class _RecoverablePlatform(_FakePlatform):
                def __init__(self) -> None:
                    super().__init__()
                    self.rec_cb = None

                def set_recorder_recovered_callback(self, cb) -> None:
                    self.rec_cb = cb

                def hud(self, state: str, text: str = "", duration_ms: int = 0, **kw: object) -> None:
                    hud_calls.append((state, dict(kw)))
                    super().hud(state, text, duration_ms)

            plat = _RecoverablePlatform()
            plat.wav_to_return = pack_pcm16_mono_wav([3200, -3200] * 4800)
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("自动恢复后的完整语音"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            try:
                self.assertIsNotNone(plat.rec_cb)
                r_start = daemon.handle_trigger("toggle", ForegroundWindow(42, "Ghostty", "codex"))
                self.assertTrue(r_start["ok"])
                hud_calls.clear()

                # < 250ms recovery: silently recorded without toast HUD
                assert plat.rec_cb is not None
                plat.rec_cb(120)
                self.assertEqual(hud_calls, [])

                # >= 250ms recovery: emits audio_recovered toast with clear_main=False
                plat.rec_cb(320)
                self.assertEqual(hud_calls, [("audio_recovered", {"clear_main": False})])

                daemon._last_trigger_ts = -1e9
                r_stop = daemon.handle_trigger("toggle")
                self.assertTrue(r_stop["ok"])
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_stop["seq_id"]:
                    time.sleep(0.02)
                self.assertTrue(daemon.last_result["ok"])
                self.assertEqual(daemon.last_result.get("recovery_count"), 2)
                self.assertEqual(daemon.last_result.get("recovery_gap_ms"), 440)
            finally:
                daemon.close()

            # FfmpegWavRecorder: rc == 0 unexpected EOF after initial audio fires on_unexpected_exit & records unexpected_eof_rc0
            eof_evt = threading.Event()
            eof_gate = rt / "eof.gate"
            eof_src = (
                "import os, pathlib, sys, time\n"
                "os.write(1, b'\\x10\\x00' * 1600)\n"
                "sys.stdout.flush()\n"
                f"gate = pathlib.Path({str(eof_gate)!r})\n"
                "dl = time.monotonic() + 5.0\n"
                "while not gate.exists() and time.monotonic() < dl:\n"
                "    time.sleep(0.005)\n"
                "sys.exit(0)\n"
            )
            rec_eof = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", eof_src])
            ff_env = _win_isolated_os_env({"HOME": td})
            rec_eof.start(
                "avfoundation",
                ":default",
                rt,
                ff_env,
                verify_startup=True,
                startup_timeout_sec=5.0,
                stall_timeout_sec=1.2,
                on_unexpected_exit=eof_evt.set,
            )
            try:
                eof_gate.write_text("go", encoding="utf-8")
                self.assertTrue(eof_evt.wait(timeout=3.0))
                self.assertEqual(rec_eof.last_returncode, 0)
                self.assertIn("unexpected_eof_rc0", rec_eof.last_stderr)
            finally:
                rec_eof.stop(drain_sec=0.0)

            # FfmpegWavRecorder: stall_timeout_sec=0.12 frame stall watchdog kills frozen stream & tags [stream_stalled]
            stall_evt = threading.Event()
            stall_src = (
                "import os, sys, time\n"
                "os.write(1, b'\\x10\\x00' * 1600)\n"
                "sys.stdout.flush()\n"
                "time.sleep(10.0)\n"
            )
            rec_stall = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", stall_src])
            rec_stall.start(
                "avfoundation",
                ":default",
                rt,
                ff_env,
                verify_startup=True,
                startup_timeout_sec=5.0,
                stall_timeout_sec=0.12,
                on_unexpected_exit=stall_evt.set,
            )
            t_stall = time.monotonic()
            try:
                self.assertTrue(stall_evt.wait(timeout=3.0))
                self.assertLess(time.monotonic() - t_stall, 2.5)
                self.assertIn("[stream_stalled]", rec_stall.last_stderr)
            finally:
                rec_stall.stop(drain_sec=0.0)

            # FfmpegWavRecorder: 0-frame hang during verify_startup fails fast with MicrophoneUnavailableError
            zero_hang = FfmpegWavRecorder(cmd_factory=lambda _f, _s: [sys.executable, "-c", "import time; time.sleep(5)"])
            with self.assertRaises(MicrophoneUnavailableError) as zh_ctx:
                zero_hang.start("avfoundation", ":default", rt, ff_env, verify_startup=True, startup_timeout_sec=0.08)
            self.assertEqual(zh_ctx.exception.hud_state, "mic_unavailable")
            self.assertIn("startup_timeout_no_frames", zero_hang.last_stderr)
            self.assertFalse(zero_hang.is_running)

            # WslPlatform: rec_lost arriving during rec_start RPC before _rec_session.mode='winmm' is delivered cleanly
            from agent_voice_input.config import AudioConfig
            from agent_voice_input.platform_wsl import WslPlatform

            wplat_race = WslPlatform(Config(audio=AudioConfig(wsl_source="wasapi")), env={"HOME": td})
            early_lost_evt = threading.Event()
            wplat_race.set_recorder_lost_callback(lambda seq_id=None: early_lost_evt.set())

            seen_rec_gens: list[int] = []

            def _racing_rpc(payload: dict[str, object], timeout_sec: float = 4.0, **kw: object) -> dict[str, object]:
                if payload.get("cmd") == "rec_start":
                    rg = int(payload.get("rec_gen") or 0)
                    seen_rec_gens.append(rg)
                    if len(seen_rec_gens) == 1:
                        wplat_race._on_shim_internal_event(
                            {"event": "rec_lost", "reason": "wasapi_device_unplugged", "rec_gen": rg}
                        )
                    return {"ok": True}
                return {"ok": True}

            wplat_race._ensure_shim = lambda *, ignore_cooldown=False, stop_evt=None, deadline=None, cancel_token=None: True  # type: ignore[method-assign]
            wplat_race._current_shim_writer = lambda: object()  # type: ignore[method-assign]
            wplat_race._shim_rpc = _racing_rpc  # type: ignore[method-assign]
            wplat_race.start_recording(rt, seq_id=1)
            self.assertEqual(seen_rec_gens, [1])
            self.assertTrue(early_lost_evt.wait(timeout=3.0))
            self.assertEqual(wplat_race.last_audio_error, "wasapi_device_unplugged")
            wplat_race.cancel_recording()

            # Stale queued Windows rec_lost / rec_recovered from rec_gen=1 must NEVER stop a newly started session!
            wplat_stale = WslPlatform(Config(audio=AudioConfig(wsl_source="wasapi")), env={"HOME": td})
            stale_gens: list[int] = []
            wplat_stale._ensure_shim = lambda *, ignore_cooldown=False, stop_evt=None, deadline=None, cancel_token=None: True  # type: ignore[method-assign]
            wplat_stale._current_shim_writer = lambda: object()  # type: ignore[method-assign]
            wplat_stale._shim_rpc = lambda payload, timeout_sec=4.0, **kw: (  # type: ignore[method-assign]
                (stale_gens.append(int(payload.get("rec_gen") or 0)) or {"ok": True})
                if payload.get("cmd") == "rec_start"
                else {"ok": True}
            )
            wplat_stale.is_allowed_terminal = lambda _w: True  # type: ignore[method-assign]
            wplat_stale.get_foreground_window = lambda *, deadline=None, cancel_token=None: ForegroundWindow(1, "WindowsTerminal", "codex")  # type: ignore[method-assign]
            wplat_stale.hud = lambda *a, **k: None  # type: ignore[method-assign]
            wplat_stale.beep = lambda *a, **k: None  # type: ignore[method-assign]
            daemon_w = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=wplat_stale,
                asr_provider=_FakeAsr("ok"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            try:
                self.assertTrue(daemon_w.handle_trigger("ptt_start")["ok"])
                gen1 = stale_gens[-1]
                daemon_w._last_trigger_ts = -1e9
                self.assertTrue(daemon_w.handle_trigger("ptt_cancel")["ok"])
                daemon_w._last_trigger_ts = -1e9
                self.assertTrue(daemon_w.handle_trigger("ptt_start")["ok"])
                self.assertEqual((daemon_w.state, daemon_w.seq_id), ("recording", 3))
                # Replay queued old events from gen1 AND unnumbered legacy events — neither may touch seq=3
                wplat_stale._on_shim_internal_event({"event": "rec_recovered", "gap_ms": 400, "rec_gen": gen1})
                wplat_stale._on_shim_internal_event({"event": "rec_lost", "reason": "wasapi_device_unplugged", "rec_gen": gen1})
                wplat_stale._on_shim_internal_event({"event": "rec_lost", "reason": "wasapi_device_unplugged"})
                self.assertEqual((daemon_w.state, daemon_w.seq_id), ("recording", 3))
                self.assertEqual(daemon_w._rec_recovery_count, 0)
                self.assertEqual(wplat_stale.last_audio_error, "")
            finally:
                daemon_w.close()

            # VoiceInputDaemon: _on_recorder_recovered arriving inside start_recording flushes AFTER recording(clear_toast=True)
            hud_seq_order: list[tuple[str, object]] = []

            class _EarlyRecoverPlatform(_FakePlatform):
                def hud(self, state: str, text: str = "", duration_ms: int = 0, **kw: object) -> None:
                    hud_seq_order.append((state, kw.get("clear_toast")))
                    super().hud(state, text, duration_ms)

                def start_recording(self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: Any = None) -> None:
                    daemon_er._on_recorder_recovered(350)

            plat_er = _EarlyRecoverPlatform()
            daemon_er = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat_er,
                asr_provider=_FakeAsr("ok"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            try:
                self.assertTrue(daemon_er.handle_trigger("toggle")["ok"])
                self.assertEqual(hud_seq_order, [("recording", True), ("audio_recovered", None)])
                # Cancel seq=1 and start a fresh recording seq=3; stale callbacks from seq=1 must be ignored
                daemon_er._last_trigger_ts = -1e9
                self.assertTrue(daemon_er.handle_trigger("ptt_cancel")["ok"])
                daemon_er._last_trigger_ts = -1e9
                r_s3 = daemon_er.handle_trigger("ptt_start")
                self.assertTrue(r_s3["ok"])
                self.assertEqual((daemon_er.state, daemon_er.seq_id), ("recording", 3))
                self.assertEqual((daemon_er._rec_recovery_count, daemon_er._rec_recovery_gap_ms), (1, 350))
                daemon_er._on_recorder_recovered(500, seq_id=1)
                daemon_er._on_recorder_lost(seq_id=1)
                self.assertEqual((daemon_er.state, daemon_er.seq_id), ("recording", 3))
                self.assertEqual((daemon_er._rec_recovery_count, daemon_er._rec_recovery_gap_ms), (1, 350))
            finally:
                daemon_er.close()

    def test_cli_restart_running_hints_stale_stop_cleanup_and_log_trim(self) -> None:
        import io
        from unittest import mock
        from agent_voice_input import cli as cli_mod
        from agent_voice_input import cli_run as cli_run_mod

        parser = cli_mod._build_parser()
        r_pre = parser.parse_args(["--config", "/tmp/c.toml", "--asr", "groq", "restart"])
        r_post = parser.parse_args(["restart", "--config", "/tmp/c.toml", "--refiner", "openrouter", "--effort", "low"])
        self.assertEqual((r_pre.subcmd, r_pre.config, r_pre.asr), ("restart", "/tmp/c.toml", "groq"))
        self.assertEqual(
            (r_post.subcmd, r_post.config, r_post.refiner, r_post.effort),
            ("restart", "/tmp/c.toml", "openrouter", "low"),
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir()
            env = {
                "HOME": str(root),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "DISPLAY": ":99",
            }

            # 1. `start` when already running: prints aligned reload hint with or without CLI overrides
            buf_plain = io.StringIO()
            with (
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    return_value={"ok": True, "pid": 1234, "state": "idle"},
                ),
                mock.patch("sys.stdout", buf_plain),
            ):
                rc1 = cli_run_mod._cmd_start(parser.parse_args(["start"]), env)
            self.assertEqual(rc1, 0)
            self.assertEqual(
                buf_plain.getvalue().strip(),
                f"Daemon    already running (v{__version__}, pid=1234, idle)\n"
                "Next      run 'agent-voice-input restart' to reload config",
            )

            buf_ov = io.StringIO()
            with (
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    return_value={"ok": True, "pid": 1234, "state": "idle"},
                ),
                mock.patch("sys.stdout", buf_ov),
            ):
                rc2 = cli_run_mod._cmd_start(parser.parse_args(["start", "--asr", "groq"]), env)
            self.assertEqual(rc2, 0)
            self.assertEqual(
                buf_ov.getvalue().strip(),
                f"Daemon    already running (v{__version__}, pid=1234, idle)\n"
                "Notice    new CLI flag passed (--asr-provider)\n"
                "Next      run 'agent-voice-input restart' to apply changes",
            )

            # 2. `restart` in main(): stops then starts cleanly; bad config fails BEFORE stopping live daemon
            call_seq: list[str] = []
            iso_env = _win_isolated_os_env(env)
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", return_value=("ok", "")),
                mock.patch.object(cli_run_mod, "_macos_gui_preflight", return_value=cli_run_mod._MacosGuiPreflight(checked=False)),
                mock.patch.object(cli_run_mod, "_cmd_stop", side_effect=lambda _e, **_kw: (call_seq.append("stop") or 0)),
                mock.patch.object(
                    cli_run_mod,
                    "_cmd_start",
                    side_effect=lambda a, _e, **_kw: (call_seq.append(f"start:{getattr(a, 'asr', None)}") or 0),
                ),
            ):
                rc_restart = cli_mod.main(["restart", "--asr", "dashscope"])
            self.assertEqual(rc_restart, 0)
            self.assertEqual(call_seq, ["stop", "start:dashscope"])

            call_seq.clear()
            err_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch.object(cli_run_mod, "_cmd_stop", side_effect=lambda _e, **_kw: (call_seq.append("stop") or 0)),
                mock.patch("sys.stderr", err_buf),
            ):
                rc_bad = cli_mod.main(["restart", "--config", str(root / "missing.toml")])
            self.assertEqual(rc_bad, 2)
            self.assertEqual(call_seq, [])

            # 3. `stop` cleans stale daemon.pid and control endpoint when process is gone, preserves if PermissionError
            pid_file = rt / "daemon.pid"
            sock_file = rt / ("control.json" if os.name == "nt" else "control.sock")
            pid_file.write_text("999991\n", encoding="utf-8")
            sock_file.write_text("stale", encoding="utf-8")

            def fake_kill_dead(pid: int, sig: int) -> None:
                raise ProcessLookupError(3, "No such process")

            dead_probe_patch = (
                mock.patch.object(cli_run_mod, "_probe_pid_liveness", return_value="gone")
                if os.name == "nt"
                else mock.patch.object(cli_run_mod.os, "kill", side_effect=fake_kill_dead)
            )
            with (
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=ConnectionRefusedError("dead")),
                dead_probe_patch,
                mock.patch("sys.stdout", io.StringIO()),
            ):
                self.assertEqual(cli_run_mod._cmd_stop(env), 0)
            self.assertFalse(pid_file.exists())
            self.assertFalse(sock_file.exists())

            # Alive process (PermissionError on kill(pid, 0) / perm liveness) does NOT unlink active files
            pid_file.write_text("999992\n", encoding="utf-8")
            sock_file.write_text("alive", encoding="utf-8")

            def fake_kill_perm(pid: int, sig: int) -> None:
                raise PermissionError(1, "Operation not permitted")

            perm_probe_patch = (
                mock.patch.object(cli_run_mod, "_probe_pid_liveness", return_value="perm")
                if os.name == "nt"
                else mock.patch.object(cli_run_mod.os, "kill", side_effect=fake_kill_perm)
            )
            with (
                mock.patch("agent_voice_input.control_ipc.send_control_command", return_value={"ok": True}),
                perm_probe_patch,
                mock.patch("sys.stdout", io.StringIO()),
            ):
                self.assertEqual(cli_run_mod._cmd_stop(env), 0)
            self.assertTrue(pid_file.exists())
            self.assertTrue(sock_file.exists())

            # 4. `_trim_log_file_if_needed`: <=1 MiB untouched; >1 MiB keeps ~256 KiB line-aligned 0600; symlink ignored
            harden_private_path(rt, mode=0o700, is_dir=True)
            log_path = rt / "daemon.log"
            small_payload = b"small line\n" * 100
            log_path.write_bytes(small_payload)
            cli_run_mod._trim_log_file_if_needed(log_path)
            self.assertEqual(log_path.read_bytes(), small_payload)

            lines = [f"line-{i:06d} 中文日志内容校验不截半个UTF8字符\n".encode("utf-8") for i in range(25000)]
            big_payload = b"".join(lines)
            self.assertGreater(len(big_payload), 1_048_576)
            log_path.write_bytes(big_payload)
            if os.name != "nt":
                os.chmod(log_path, 0o644)
            cli_run_mod._trim_log_file_if_needed(log_path)

            trimmed = log_path.read_bytes()
            self.assertLessEqual(len(trimmed), 262_144)
            self.assertGreater(len(trimmed), 250_000)
            decoded = trimmed.decode("utf-8")  # Must be valid UTF-8 starting cleanly on a line boundary!
            self.assertTrue(decoded.startswith("line-"))
            self.assertTrue(decoded.endswith("line-024999 中文日志内容校验不截半个UTF8字符\n"))
            assert_private_file_mode(self, log_path, 0o600, allow_inherited_from_private_parent=True)
            self.assertEqual([p.name for p in rt.iterdir() if ".trim." in p.name], [])

            # Symlink guard: target file > 1 MiB MUST NOT be truncated or replaced via symlink
            if os.name != "nt":
                target_big = root / "external_target.log"
                target_big.write_bytes(big_payload)
                sym_log = rt / "sym_daemon.log"
                sym_log.symlink_to(target_big)
                cli_run_mod._trim_log_file_if_needed(sym_log)
                self.assertTrue(sym_log.is_symlink())
                self.assertEqual(target_big.stat().st_size, len(big_payload))

            # 5. Daemon `status` reports shim_ok & redacted shim_error; `_cmd_start` surfaces degraded shim & early-exit log tail
            sec = "sk-super-secret-start-diag-token"
            env_sec = {**env, "DASHSCOPE_API_KEY": sec}
            plat_deg = _FakePlatform()
            daemon_deg = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env=env_sec,
                runtime_dir=rt / "rt_status",
                platform=plat_deg,
                asr_provider=_FakeAsr(),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(rt),
            )
            try:
                st_ok = daemon_deg.handle_control({"cmd": "status"})
                self.assertTrue(st_ok["shim_ok"])
                self.assertNotIn("shim_error", st_ok)

                plat_deg._shim_disabled = True  # type: ignore[attr-defined]
                plat_deg.last_shim_error = f"Xcode CLT missing token={sec}"  # type: ignore[attr-defined]
                st_deg = daemon_deg.handle_control({"cmd": "status"})
                self.assertFalse(st_deg["shim_ok"])
                self.assertIn("Xcode CLT missing", st_deg["shim_error"])
                self.assertNotIn(sec, st_deg["shim_error"])
            finally:
                daemon_deg.close()

            # `_cmd_start` when already running in degraded shim mode prints WARN to stderr
            warn_out, warn_err = io.StringIO(), io.StringIO()
            with (
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    return_value={
                        "ok": True,
                        "pid": 2468,
                        "state": "idle",
                        "shim_ok": False,
                        "shim_error": "Xcode Command Line Tools not installed; run 'xcode-select --install'",
                    },
                ),
                mock.patch("sys.stdout", warn_out),
                mock.patch("sys.stderr", warn_err),
            ):
                self.assertEqual(cli_run_mod._cmd_start(parser.parse_args(["start"]), env_sec), 0)
            self.assertIn(f"already running (v{__version__}, pid=2468", warn_out.getvalue())
            self.assertIn("xcode-select --install", warn_err.getvalue())

            # `_cmd_start` on early exit prints ONLY newly appended daemon.log lines and redacts secrets
            rt_early = root / "rt_early"
            rt_early.mkdir()
            early_log = rt_early / "daemon.log"
            early_log.write_text("OLD_YESTERDAY_ERROR_MUST_NOT_SHOW\n", encoding="utf-8")

            class _DeadProc:
                pid = 77777
                returncode = 1

                def poll(self) -> int:
                    return 1

            def fake_early_popen(_cmd, *, stdout=None, stderr=None, **_kw):
                msg = f"RuntimeError: Add-Type C# compile failed with key={sec}\n"
                if os.name == "nt":
                    self.assertEqual(stdout, cli_run_mod.subprocess.DEVNULL)
                    self.assertEqual(stderr, cli_run_mod.subprocess.DEVNULL)
                    with open(early_log, "a", encoding="utf-8") as lf:
                        lf.write(msg)
                else:
                    assert stdout is not None
                    stdout.write(msg)
                    stdout.flush()
                return _DeadProc()

            early_err = io.StringIO()
            with (
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=ConnectionRefusedError("down")),
                mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                mock.patch("sys.platform", "linux"),
                mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
                mock.patch("agent_voice_input.platform_linux._probe_x11_display_auth", return_value=("ok", "")),
                mock.patch.object(cli_run_mod.subprocess, "Popen", side_effect=fake_early_popen),
                mock.patch("sys.stderr", early_err),
            ):
                rc_early = cli_run_mod._cmd_start(
                    parser.parse_args(["start"]),
                    {**env_sec, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_early), "DISPLAY": ":0"},
                    cfg=Config(refiner=RefinerConfig(provider="off")),
                )
            self.assertEqual(rc_early, 1)
            err_txt = early_err.getvalue()
            self.assertIn("daemon exited early (rc=1)", err_txt)
            self.assertIn("Add-Type C# compile failed", err_txt)
            self.assertNotIn("OLD_YESTERDAY_ERROR_MUST_NOT_SHOW", err_txt)
            self.assertNotIn(sec, err_txt)

            # 6. CLI `toggle` uses timeout_sec >= 20.0 (covering 15s first-time TCC prompt) and distinguishes
            #    TimeoutError / socket.timeout from "daemon is not running"; `_window_from_mapping` parses tmux fields
            import socket as sock_mod
            from agent_voice_input.daemon import _window_from_mapping

            mapped_win = _window_from_mapping(
                {
                    "hwnd": 42,
                    "process": "Terminal",
                    "tty": "/dev/ttys904",
                    "tmux_socket": "/tmp/avi.sock",
                    "tmux_pane": "%3",
                }
            )
            self.assertEqual((mapped_win.tmux_socket, mapped_win.tmux_pane), ("/tmp/avi.sock", "%3"))

            seen_toggle_timeouts: list[float] = []

            def fake_toggle_ok(_rt_dir: Path, payload: dict[str, object], timeout_sec: float = 8.0) -> dict[str, object]:
                self.assertEqual(payload.get("cmd"), "toggle")
                seen_toggle_timeouts.append(timeout_sec)
                return {"ok": True, "state": "recording", "seq_id": 1}

            toggle_out = io.StringIO()
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=fake_toggle_ok),
                mock.patch("sys.stdout", toggle_out),
            ):
                rc_tog_ok = cli_mod.main(["toggle", "--json"])
            self.assertEqual(rc_tog_ok, 0)
            self.assertEqual(len(seen_toggle_timeouts), 1)
            self.assertGreaterEqual(seen_toggle_timeouts[0], 20.0)
            self.assertEqual(json.loads(toggle_out.getvalue())["state"], "recording")

            toggle_human = io.StringIO()
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=fake_toggle_ok),
                mock.patch("sys.stdout", toggle_human),
            ):
                rc_tog_h = cli_mod.main(["toggle"])
            self.assertEqual(rc_tog_h, 0)
            self.assertIn("recording (seq=1)", toggle_human.getvalue())

            for timeout_exc in (TimeoutError("timed out"), sock_mod.timeout("socket timed out")):
                tog_to_err = io.StringIO()
                with (
                    mock.patch.dict(os.environ, iso_env, clear=True),
                    mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=timeout_exc),
                    mock.patch("sys.stderr", tog_to_err),
                ):
                    rc_tog_to = cli_mod.main(["toggle"])
                self.assertEqual(rc_tog_to, 1)
                self.assertIn("timed out", tog_to_err.getvalue().lower())
                self.assertNotIn("daemon is not running", tog_to_err.getvalue())

            tog_down_err = io.StringIO()
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=ConnectionRefusedError("refused")),
                mock.patch("sys.stderr", tog_down_err),
            ):
                rc_tog_down = cli_mod.main(["toggle"])
            self.assertEqual(rc_tog_down, 1)
            self.assertIn("agent-voice-input daemon is not running", tog_down_err.getvalue())

            st_to_out = io.StringIO()
            with (
                mock.patch.dict(os.environ, iso_env, clear=True),
                mock.patch("agent_voice_input.control_ipc.send_control_command", side_effect=TimeoutError("status timeout")),
                mock.patch("sys.stdout", st_to_out),
            ):
                rc_st_to = cli_mod.main(["status", "--json"])
            self.assertEqual(rc_st_to, 1)
            st_to_obj = json.loads(st_to_out.getvalue())
            self.assertFalse(st_to_obj["ok"])
            self.assertEqual(st_to_obj["state"], "unresponsive")
            self.assertIn("timed out", st_to_obj["error"])


class SerialPipelineAndPasteBoundaryTests(unittest.TestCase):
    def test_serial_multi_utterance_fifo_no_separator_and_ptt_cancel_resumes_bg_stage(self) -> None:
        from agent_voice_input.refiner_core import BaseRefiner

        order_lock = threading.Lock()
        events: list[str] = []
        asr_inflight = [0]
        max_asr_inflight = [0]
        refine_inflight = [0]
        max_refine_inflight = [0]
        total_inflight = [0]
        max_total_inflight = [0]
        seg1_asr_entered = threading.Event()
        seg1_asr_release = threading.Event()
        seg2_refine_done = threading.Event()
        seg4_refine_entered = threading.Event()
        seg4_refine_release = threading.Event()

        class _OrderedAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self._idx = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                with order_lock:
                    self._idx += 1
                    idx = self._idx
                    asr_inflight[0] += 1
                    total_inflight[0] += 1
                    max_asr_inflight[0] = max(max_asr_inflight[0], asr_inflight[0])
                    max_total_inflight[0] = max(max_total_inflight[0], total_inflight[0])
                    events.append(f"asr_start:{idx}")
                try:
                    if idx == 1:
                        seg1_asr_entered.set()
                        seg1_asr_release.wait(timeout=3.0)
                    txt = f"第{idx}段原话"
                    with order_lock:
                        events.append(f"asr_end:{idx}")
                    return AsrResult(text=txt, provider="dashscope", model="qwen3-asr-flash", latency_ms=8)
                finally:
                    with order_lock:
                        asr_inflight[0] -= 1
                        total_inflight[0] -= 1

        class _OrderedRefiner(BaseRefiner):
            provider_name = "codex"

            def __init__(self) -> None:
                self._idx = 0

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                with order_lock:
                    self._idx += 1
                    idx = self._idx
                    refine_inflight[0] += 1
                    total_inflight[0] += 1
                    max_refine_inflight[0] = max(max_refine_inflight[0], refine_inflight[0])
                    max_total_inflight[0] = max(max_total_inflight[0], total_inflight[0])
                    events.append(f"refine_start:{idx}")
                try:
                    if raw == "第1段原话":
                        seg2_refine_done.wait(timeout=2.0)
                    elif idx == 4:
                        seg4_refine_entered.set()
                        seg4_refine_release.wait(timeout=3.0)
                    out = f"精修:{raw}"
                    with order_lock:
                        events.append(f"refine_end:{idx}")
                    if raw == "第2段原话":
                        seg2_refine_done.set()
                    return RefinerResult(text=out, provider="codex", model="gpt-6-luna", latency_ms=10)
                finally:
                    with order_lock:
                        refine_inflight[0] -= 1
                        total_inflight[0] -= 1

        class _SerialPlat(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.pasted_texts: list[str] = []

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                origin_window: ForegroundWindow | None = None,
                fallback_clipboard_text: str | None = None,
                suppress_beep: object = False,
                is_cancelled: object = None,
                before_clipboard_write: object = None,
                before_commit: object = None,
                same_window_verifier: object = None,
            ) -> PasteOutcome:
                if callable(before_clipboard_write):
                    before_clipboard_write()
                if callable(before_commit) and not before_commit():
                    return PasteOutcome(False, False, "cancelled", "")
                with order_lock:
                    events.append(f"deliver:{text}")
                self.pasted_texts.append(text)
                self.deliveries.append((text, seq_id, target_hwnd))
                return PasteOutcome(True, True, "ok", "WindowsTerminal", used_clipboard_paste=True)

        with tempfile.TemporaryDirectory() as td:
            plat = _SerialPlat()
            cfg = Config(refiner=RefinerConfig(provider="codex"))
            cfg.audio.beep = True
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=Path(td),
                platform=plat,
                asr_provider=_OrderedAsr(),
                refiner=_OrderedRefiner(),
                tracker=_isolated_tracker(Path(td)),
                paste_settle_sec=0.0,
            )
            try:
                # Start & stop segment 1 -> enters ASR and blocks
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                s1 = daemon.handle_trigger("toggle")
                self.assertTrue(seg1_asr_entered.wait(timeout=2.0))
                self.assertEqual(daemon.handle_control({"cmd": "status"})["pending_count"], 1)

                # While segment 1 is still in ASR, record & finish segment 2 and segment 3
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                self.assertEqual(daemon.state, "recording")
                daemon._last_trigger_ts = -1e9
                s2 = daemon.handle_trigger("toggle")
                self.assertEqual(s2["state"], "recognizing")
                self.assertEqual(daemon.handle_control({"cmd": "status"})["pending_count"], 2)

                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                s3 = daemon.handle_trigger("toggle")
                st_snap = daemon.handle_control({"cmd": "status"})
                self.assertEqual(st_snap["pending_count"], 3)
                self.assertNotIn("第1段", json.dumps(st_snap, ensure_ascii=False))

                # Release segment 1 -> Stage 1 runs strictly serially (max_asr_inflight == 1),
                # Stage 2 overlaps (#2 finishes refining BEFORE #1), yet delivery is strictly 1 -> 2 -> 3!
                seg1_asr_release.set()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != s3["seq_id"]:
                    time.sleep(0.02)

                self.assertEqual(max_asr_inflight[0], 1)
                self.assertEqual(max_refine_inflight[0], 2)
                self.assertLessEqual(max_total_inflight[0], 2)
                asr_events = [e for e in events if e.startswith("asr_")]
                self.assertEqual(
                    asr_events,
                    [
                        "asr_start:1",
                        "asr_end:1",
                        "asr_start:2",
                        "asr_end:2",
                        "asr_start:3",
                        "asr_end:3",
                    ],
                )
                self.assertLess(events.index("refine_end:2"), events.index("refine_end:1"))
                deliver_events = [e for e in events if e.startswith("deliver:")]
                self.assertEqual(
                    deliver_events,
                    [
                        "deliver:精修:第1段原话",
                        "deliver:精修:第2段原话",
                        "deliver:精修:第3段原话",
                    ],
                )
                # Exact text without any extra newlines or separators injected
                self.assertEqual(
                    plat.pasted_texts,
                    ["精修:第1段原话", "精修:第2段原话", "精修:第3段原话"],
                )
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(daemon.handle_control({"cmd": "status"})["pending_count"], 0)

                # Segment 4 blocks in refining; starting & cancelling segment 5 via ptt_cancel
                # restores main HUD to 'refining' (not 'idle'/'hide') and never drops segment 4!
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("ptt_start")
                daemon._last_trigger_ts = -1e9
                s4 = daemon.handle_trigger("ptt_stop")
                self.assertTrue(seg4_refine_entered.wait(timeout=2.0))
                self.assertEqual(daemon.state, "refining")

                daemon._last_trigger_ts = -1e9
                r_s5 = daemon.handle_trigger("ptt_start")
                self.assertEqual(r_s5["state"], "recording")
                daemon._last_trigger_ts = -1e9
                r_cancel = daemon.handle_trigger("ptt_cancel")
                self.assertEqual(r_cancel["state"], "refining")
                self.assertEqual(daemon.state, "refining")
                self.assertEqual(plat.hud_events[-1]["state"], "refining")
                self.assertIs(plat.hud_events[-1].get("clear_toast"), True)

                seg4_refine_release.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != s4["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(plat.pasted_texts[-1], "精修:第4段原话")
                self.assertEqual(daemon.state, "idle")
            finally:
                daemon.close()

    def test_clipboard_settle_pacing_sleeps_only_before_clipboard_write(self) -> None:
        from agent_voice_input.refiner_core import BaseRefiner

        now = [100.0]
        timeline: list[tuple[str, float]] = []

        def fake_sleep(sec: float) -> None:
            timeline.append(("sleep", round(sec, 4)))
            now[0] += sec

        class _TimedAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                self.n += 1
                timeline.append((f"asr:{self.n}", round(now[0], 4)))
                if self.n == 2:
                    now[0] += 0.03
                return AsrResult(text=f"段{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        class _TimedRefiner(BaseRefiner):
            provider_name = "codex"

            def __init__(self) -> None:
                self.n = 0

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                self.n += 1
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                timeline.append((f"refine:{self.n}", round(now[0], 4)))
                if self.n == 2:
                    now[0] += 0.02
                return RefinerResult(text=raw, provider="codex", model="gpt-6-luna", latency_ms=5)

        class _SettlePlat(_FakePlatform):
            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                before_clipboard_write: object = None,
                **_kw: object,
            ) -> PasteOutcome:
                timeline.append((f"enter_deliver:{text}", round(now[0], 4)))
                if callable(before_clipboard_write):
                    before_clipboard_write()
                timeline.append((f"write_clipboard:{text}", round(now[0], 4)))
                return PasteOutcome(True, True, "ok", "WindowsTerminal", used_clipboard_paste=True)

        with tempfile.TemporaryDirectory() as td:
            plat = _SettlePlat()
            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="codex")),
                env={},
                runtime_dir=Path(td),
                platform=plat,
                asr_provider=_TimedAsr(),
                refiner=_TimedRefiner(),
                tracker=_isolated_tracker(Path(td)),
                clock_fn=lambda: now[0],
                sleep_fn=fake_sleep,
                paste_settle_sec=0.15,
            )
            try:
                # Enqueue segment 1, start segment 2 while segment 1 commits clipboard, then finish segment 2.
                # Clear trigger debounce directly instead of mutating now[0] while segment 1's worker thread
                # concurrently reads clock_fn() to record _last_clipboard_write_ts.
                daemon.handle_trigger("toggle")
                now[0] += 0.25
                s1 = daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                dl_s1 = time.monotonic() + 2.0
                while time.monotonic() < dl_s1 and daemon.last_result.get("seq_id") != s1["seq_id"]:
                    time.sleep(0.005)
                daemon._last_trigger_ts = -1e9
                s2 = daemon.handle_trigger("toggle")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != s2["seq_id"]:
                    time.sleep(0.01)

                names = [ev for ev, _ in timeline]
                # Zero sleep before asr:2 or refine:2; sleep happens strictly inside deliver_text before write_clipboard:段2!
                idx_asr2 = names.index("asr:2")
                idx_ref2 = names.index("refine:2")
                idx_ent2 = names.index("enter_deliver:段2")
                idx_w2 = names.index("write_clipboard:段2")
                self.assertNotIn("sleep", names[:idx_ent2 + 1])
                sleeps_between = [val for ev, val in timeline[idx_ent2:idx_w2] if ev == "sleep"]
                self.assertGreater(len(sleeps_between), 0)
                # Total settle sleep equals remaining delta 0.15 - (0.03 + 0.02) = 0.10s
                self.assertAlmostEqual(sum(sleeps_between), 0.10, places=3)
                t_w1 = dict(timeline)["write_clipboard:段1"]
                t_w2 = dict(timeline)["write_clipboard:段2"]
                self.assertAlmostEqual(t_w2 - t_w1, 0.15, places=3)
                self.assertLess(idx_asr2, idx_ref2)
            finally:
                daemon.close()

    def test_focus_drift_clipboard_double_newline_concat_no_transient_overwrite_and_idle_reset(self) -> None:
        asr_texts = iter(["第一段", "免贴不污染", "第二段", "第三段自动贴", "甲段", "乙段", "新一轮独立口述"])
        seg1_gate = threading.Event()
        nopaste_gate = threading.Event()

        class _SeqAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                txt = next(asr_texts)
                if txt == "第一段":
                    seg1_gate.wait(timeout=2.0)
                elif txt == "免贴不污染":
                    nopaste_gate.wait(timeout=2.0)
                return AsrResult(text=txt, provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        class _ClipPlat(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.clipboard_history: list[str] = []
                self.mode = "focus_changed"

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                fallback_clipboard_text: str | None = None,
                suppress_beep: object = False,
                before_clipboard_write: object = None,
                **_kw: object,
            ) -> PasteOutcome:
                if callable(before_clipboard_write):
                    before_clipboard_write()
                muted = bool(suppress_beep() if callable(suppress_beep) else suppress_beep)
                if self.mode == "focus_changed":
                    clip_payload = fallback_clipboard_text if fallback_clipboard_text is not None else text
                    self.clipboard_history.append(clip_payload)
                    if not muted:
                        self.beeps.append("focus")
                    return PasteOutcome(False, True, "focus_changed", "Safari")
                self.clipboard_history.append(text)
                return PasteOutcome(True, True, "ok", "WindowsTerminal", used_clipboard_paste=True)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sample_wav = tmp / "sample.wav"
            sample_wav.write_bytes(_voiced_wav())
            plat = _ClipPlat()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            cfg.audio.beep = True
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=tmp,
                platform=plat,
                asr_provider=_SeqAsr(),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(tmp),
                paste_settle_sec=0.0,
            )
            try:
                # Batch 1: start & stop segment 1 (blocked on seg1_gate), then start recording segment 2
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                r_s1 = daemon.handle_trigger("toggle")

                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                self.assertEqual(daemon.state, "recording")
                beeps_on_s2_start = list(plat.beeps)

                # Segment 1 finishes with focus_changed DURING segment 2 recording:
                # copied -> layer="toast", clear_main=False, and ZERO 'focus' beep!
                seg1_gate.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_s1["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(plat.clipboard_history, ["第一段"])
                self.assertEqual(plat.beeps, beeps_on_s2_start)
                self.assertEqual(plat.hud_events[-1]["state"], "copied")
                self.assertEqual(plat.hud_events[-1].get("layer"), "toast")
                self.assertIs(plat.hud_events[-1].get("clear_main"), False)

                # Stop segment 2 as no_paste=True via control rec_stop, while starting segment 3 before idle!
                # Gate "免贴不污染" until segment 3 is actively recording so the worker cannot drain to idle in the gap.
                r_nopaste = daemon.handle_control({"cmd": "rec_stop", "no_paste": True})
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")  # keep batch alive (recording segment 3 -> "第二段")
                self.assertEqual(daemon.state, "recording")
                nopaste_gate.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_nopaste["seq_id"]:
                    time.sleep(0.02)
                # selftest_wav must not pollute clipboard history
                st_wav = daemon.handle_control({"cmd": "selftest_wav", "wav_path": str(sample_wav)})
                self.assertTrue(st_wav["ok"])
                self.assertEqual(st_wav["final_text"], "第二段")
                self.assertEqual(plat.clipboard_history, ["第一段"])
            finally:
                seg1_gate.set()
                nopaste_gate.set()
                daemon.close()

        # Clean deterministic check of S1 focus_changed + S2 focus_changed (no cross-window "\n\n" concat!) -> S3 simulated paste -> Batch 2
        batch_texts = iter(["第一段", "第二段", "本段直接粘贴", "甲段", "乙段", "新一轮独立口述"])

        class _DetAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                return AsrResult(text=next(batch_texts), provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        with tempfile.TemporaryDirectory() as td2:
            plat2 = _ClipPlat()
            cfg2 = Config(refiner=RefinerConfig(provider="off"))
            daemon2 = VoiceInputDaemon(
                cfg2,
                env={},
                runtime_dir=Path(td2),
                platform=plat2,
                asr_provider=_DetAsr(),
                refiner=create_refiner(cfg2),
                tracker=_isolated_tracker(Path(td2)),
                paste_settle_sec=0.0,
            )
            try:
                # Hold worker on S1 inside deliver_text; wait for S1 to enter deliver_text (after Stage 1 ASR)
                # before stopping S2 so the N=2 workers deterministically consume iterator items in FIFO order.
                s1_entered = threading.Event()
                s1_hold = threading.Event()
                orig_deliver = plat2.deliver_text
                deliver_idx = [0]

                def gated_deliver(text: str, seq_id: int, target_hwnd: int = 0, **kw: object) -> PasteOutcome:
                    deliver_idx[0] += 1
                    if deliver_idx[0] == 1:
                        res = orig_deliver(text, seq_id, target_hwnd, **kw)
                        s1_entered.set()
                        s1_hold.wait(timeout=2.0)
                        return res
                    return orig_deliver(text, seq_id, target_hwnd, **kw)

                plat2.deliver_text = gated_deliver  # type: ignore[method-assign]

                daemon2.handle_trigger("toggle")
                daemon2._last_trigger_ts = -1e9
                daemon2.handle_trigger("toggle")  # S1 ("第一段")
                self.assertTrue(s1_entered.wait(timeout=2.0))
                daemon2._last_trigger_ts = -1e9
                daemon2.handle_trigger("toggle")
                daemon2._last_trigger_ts = -1e9
                r_b1_s2 = daemon2.handle_trigger("toggle")  # S2 ("第二段") queued in same batch
                daemon2._last_trigger_ts = -1e9
                daemon2.handle_trigger("toggle")  # start S3 recording so batch stays active after S2!
                s1_hold.set()

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon2.last_result.get("seq_id") != r_b1_s2["seq_id"]:
                    time.sleep(0.02)
                # v0.27.14: clipboard always holds only the latest clean single utterance (zero "\n\n" concat).
                self.assertEqual(plat2.clipboard_history, ["第一段", "第二段"])

                # S3 pastes via simulated Ctrl+V (used_clipboard_paste=True): clipboard gets ONLY "本段直接粘贴".
                plat2.mode = "paste_ok"
                daemon2._last_trigger_ts = -1e9
                r_b1_s3 = daemon2.handle_trigger("toggle")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon2.last_result.get("seq_id") != r_b1_s3["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(plat2.clipboard_history[-1], "本段直接粘贴")
                self.assertEqual(daemon2.state, "idle")

                # Batch 2: S4 ("甲段") + S5 ("乙段") focus_changed -> drains to idle -> Batch 3 ("新一轮独立口述")
                plat2.mode = "focus_changed"
                plat2.clipboard_history.clear()
                s4_entered = threading.Event()
                s4_hold = threading.Event()
                b2_idx = [0]

                def gated_deliver_b2(text: str, seq_id: int, target_hwnd: int = 0, **kw: object) -> PasteOutcome:
                    b2_idx[0] += 1
                    res = orig_deliver(text, seq_id, target_hwnd, **kw)
                    if b2_idx[0] == 1:
                        s4_entered.set()
                        s4_hold.wait(timeout=2.0)
                    return res

                plat2.deliver_text = gated_deliver_b2  # type: ignore[method-assign]
                daemon2._last_trigger_ts = -1e9
                daemon2.handle_trigger("toggle")
                daemon2._last_trigger_ts = -1e9
                daemon2.handle_trigger("toggle")  # "甲段"
                self.assertTrue(s4_entered.wait(timeout=2.0))
                daemon2._last_trigger_ts = -1e9
                daemon2.handle_trigger("toggle")
                daemon2._last_trigger_ts = -1e9
                r_b2_s5 = daemon2.handle_trigger("toggle")  # "乙段"
                s4_hold.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon2.last_result.get("seq_id") != r_b2_s5["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(plat2.clipboard_history, ["甲段", "乙段"])
                self.assertEqual(daemon2.state, "idle")

                # New independent round after idle MUST NOT include "甲段" or "乙段"!
                daemon2._last_trigger_ts = -1e9
                daemon2.handle_trigger("toggle")
                daemon2._last_trigger_ts = -1e9
                r_b3 = daemon2.handle_trigger("toggle")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon2.last_result.get("seq_id") != r_b3["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(plat2.clipboard_history[-1], "新一轮独立口述")
            finally:
                s1_hold.set()
                s4_hold.set()
                daemon2.close()

    def test_wsl_deliver_text_hotkey_held_deferral_no_blind_retry_and_hold_timeout_fallback(self) -> None:
        from agent_voice_input.config import AudioConfig

        class _AliveShim:
            stdin = None
            stdout = None

            def poll(self) -> None:
                return None

            def kill(self) -> None:
                return None

            def wait(self, timeout: float | None = None) -> int:
                del timeout
                return 0

        plat = WslPlatform(Config(), env={})
        plat._shim = _AliveShim()  # type: ignore[assignment]
        plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
        rpc_calls: list[tuple[dict[str, object], bool]] = []
        ks_replies = iter(
            [
                {"ok": True, "hotkey_held": True},
                {"ok": True, "hotkey_held": True},
                {"ok": True, "hotkey_held": False},
            ]
        )

        def fake_rpc(
            payload: dict[str, object],
            timeout_sec: float = 3.0,
            *,
            allow_retry: bool = True,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ) -> dict[str, object]:
            del timeout_sec, deadline, raise_not_sent
            rpc_calls.append((dict(payload), allow_retry))
            if payload.get("cmd") == "key_state":
                return next(ks_replies)
            return {"ok": True, "pasted": True, "clipboard": True, "reason": "ok", "fg_process": "WindowsTerminal"}

        plat._shim_rpc = fake_rpc  # type: ignore[method-assign]
        before_clip_cnt = [0]
        origin = ForegroundWindow(hwnd=321, process="WindowsTerminal", title="codex")
        out = plat.deliver_text(
            "按住右Ctrl松开后上屏",
            seq_id=10,
            target_hwnd=321,
            origin_window=origin,
            before_clipboard_write=lambda: before_clip_cnt.__setitem__(0, before_clip_cnt[0] + 1),
        )
        self.assertTrue(out.pasted)
        self.assertTrue(out.clipboard)
        self.assertTrue(out.used_clipboard_paste)
        self.assertEqual(out.reason, "ok")
        self.assertEqual(before_clip_cnt[0], 1)
        self.assertEqual([p.get("cmd") for p, _ in rpc_calls], ["key_state", "key_state", "key_state", "paste"])
        for payload, allow_retry in rpc_calls:
            self.assertFalse(allow_retry, "non-idempotent paste/key_state RPC must never set allow_retry=True")
        self.assertEqual(rpc_calls[-1][0]["text"], "按住右Ctrl松开后上屏")
        self.assertNotIn("fallback_text", rpc_calls[-1][0])

        # 2. Focus switched while hotkey was held -> upon key release single paste RPC returns focus_changed with clipboard=True
        ks_drift = iter([{"ok": True, "hotkey_held": True}, {"ok": True, "hotkey_held": False}])
        drift_rpcs: list[dict[str, object]] = []

        def fake_rpc_drift(
            payload: dict[str, object],
            timeout_sec: float = 3.0,
            *,
            allow_retry: bool = True,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ) -> dict[str, object]:
            del timeout_sec, allow_retry, deadline, raise_not_sent
            drift_rpcs.append(dict(payload))
            if payload.get("cmd") == "key_state":
                return next(ks_drift)
            return {"ok": True, "pasted": False, "clipboard": True, "reason": "focus_changed", "fg_process": "chrome"}

        plat._shim_rpc = fake_rpc_drift  # type: ignore[method-assign]
        out_drift = plat.deliver_text(
            "松键时已切窗",
            seq_id=11,
            target_hwnd=321,
            origin_window=origin,
        )
        self.assertFalse(out_drift.pasted)
        self.assertTrue(out_drift.clipboard)
        self.assertFalse(out_drift.used_clipboard_paste)
        self.assertEqual(out_drift.reason, "focus_changed")
        self.assertEqual([r.get("cmd") for r in drift_rpcs], ["key_state", "key_state", "paste"])

        # 3. Hold timeout safety net -> sends single force_clipboard_only=True so text safely lands in clipboard
        plat._paste_hold_timeout_sec = 0.08
        timeout_rpcs: list[dict[str, object]] = []

        def fake_held_forever(
            payload: dict[str, object],
            timeout_sec: float = 3.0,
            *,
            allow_retry: bool = True,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ) -> dict[str, object]:
            del timeout_sec, allow_retry, deadline, raise_not_sent
            timeout_rpcs.append(dict(payload))
            if payload.get("cmd") == "key_state":
                return {"ok": True, "hotkey_held": True}
            if payload.get("force_clipboard_only"):
                return {"ok": True, "pasted": False, "clipboard": True, "reason": "focus_changed", "fg_process": "WindowsTerminal"}
            raise AssertionError("must not send normal auto-paste after hold timeout")

        plat._shim_rpc = fake_held_forever  # type: ignore[method-assign]
        out_to = plat.deliver_text(
            "超时兜底写剪贴板",
            seq_id=12,
            target_hwnd=321,
            origin_window=origin,
        )
        self.assertFalse(out_to.pasted)
        self.assertTrue(out_to.clipboard)
        self.assertEqual(out_to.reason, "hotkey_held")
        paste_timeout_rpcs = [r for r in timeout_rpcs if r.get("cmd") == "paste"]
        self.assertEqual(len(paste_timeout_rpcs), 1)
        self.assertTrue(paste_timeout_rpcs[0].get("force_clipboard_only"))
        self.assertEqual(paste_timeout_rpcs[0].get("text"), "超时兜底写剪贴板")
        self.assertNotIn("fallback_text", paste_timeout_rpcs[0])

        # 4. Single-owner contract: hotkey_held detected inside paste RPC is persistently copied by win_shim itself;
        #    Python MUST return immediately in 1 single paste RPC with ZERO second force_clipboard_only RPC!
        plat._paste_hold_timeout_sec = 2.0
        single_rpc_calls: list[dict[str, object]] = []

        def fake_paste_hotkey_held(
            payload: dict[str, object],
            timeout_sec: float = 3.0,
            *,
            allow_retry: bool = True,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ) -> dict[str, object]:
            del timeout_sec, allow_retry, deadline, raise_not_sent
            single_rpc_calls.append(dict(payload))
            if payload.get("cmd") == "key_state":
                return {"ok": True, "hotkey_held": False}
            if payload.get("force_clipboard_only"):
                raise AssertionError("must NOT send second force_clipboard_only RPC after paste hotkey_held")
            return {"ok": True, "pasted": False, "clipboard": True, "reason": "hotkey_held", "fg_process": "WindowsTerminal"}

        plat._shim_rpc = fake_paste_hotkey_held  # type: ignore[method-assign]
        out_held_single = plat.deliver_text(
            "粘贴瞬间按住修饰键",
            seq_id=13,
            target_hwnd=321,
            origin_window=origin,
        )
        self.assertFalse(out_held_single.pasted)
        self.assertTrue(out_held_single.clipboard)
        self.assertFalse(out_held_single.used_clipboard_paste)
        self.assertEqual(out_held_single.reason, "hotkey_held")
        paste_single = [r for r in single_rpc_calls if r.get("cmd") == "paste"]
        self.assertEqual(len(paste_single), 1)
        self.assertNotIn("force_clipboard_only", paste_single[0])
        self.assertEqual(paste_single[0].get("text"), "粘贴瞬间按住修饰键")
        self.assertNotIn("fallback_text", paste_single[0])

        # 5. Post-send paste RPC timeout / unconfirmed reply -> NEVER sends second blind clipboard overwrite;
        #    returns shim_paste_unconfirmed so daemon stashes WAV in failed/ for retry.
        for bad_kind, bad_rpc in (
            ("timeout", lambda payload, timeout_sec=3.0, *, allow_retry=True: (_ for _ in ()).throw(queue.Empty()) if payload.get("cmd") == "paste" else {"ok": True, "hotkey_held": False}),
            ("empty_reply", lambda payload, timeout_sec=3.0, *, allow_retry=True: {} if payload.get("cmd") == "paste" else {"ok": True, "hotkey_held": False}),
            ("error_reply", lambda payload, timeout_sec=3.0, *, allow_retry=True: {"ok": False, "error": "pipe_broken"} if payload.get("cmd") == "paste" else {"ok": True, "hotkey_held": False}),
        ):
            seen_bad: list[dict[str, object]] = []

            def _wrap_bad(
                payload: dict[str, object],
                timeout_sec: float = 3.0,
                *,
                allow_retry: bool = True,
                deadline: float | None = None,
                raise_not_sent: bool = False,
                _fn=bad_rpc,
            ) -> dict[str, object]:
                del deadline, raise_not_sent
                seen_bad.append(dict(payload))
                return _fn(payload, timeout_sec=timeout_sec, allow_retry=allow_retry)

            plat._shim_rpc = _wrap_bad  # type: ignore[method-assign]
            out_bad = plat.deliver_text("超时不盲覆写", seq_id=14, target_hwnd=321, origin_window=origin)
            self.assertFalse(out_bad.pasted, msg=bad_kind)
            self.assertFalse(out_bad.clipboard, msg=bad_kind)
            self.assertFalse(out_bad.used_clipboard_paste, msg=bad_kind)
            self.assertEqual(out_bad.reason, "shim_paste_unconfirmed", msg=bad_kind)
            self.assertFalse(
                any(r.get("force_clipboard_only") for r in seen_bad),
                msg=f"{bad_kind}: must never send blind force_clipboard_only overwrite",
            )

        # 5a. Pre-paste key_state timeout (no paste RPC sent yet) -> attempts bounded clipboard-only fallback
        #     and reports pre-paste reason key_state_unavailable rather than shim_paste_unconfirmed.
        seen_ks_fail: list[dict[str, object]] = []

        def _ks_all_timeout(
            payload: dict[str, object],
            timeout_sec: float = 3.0,
            *,
            allow_retry: bool = True,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ) -> dict[str, object]:
            del timeout_sec, allow_retry, deadline, raise_not_sent
            seen_ks_fail.append(dict(payload))
            raise TimeoutError("ks_timeout")

        plat._shim_rpc = _ks_all_timeout  # type: ignore[method-assign]
        out_ks_fail = plat.deliver_text("键态超时降级", seq_id=14, target_hwnd=321, origin_window=origin)
        self.assertFalse(out_ks_fail.pasted)
        self.assertFalse(out_ks_fail.clipboard)
        self.assertFalse(out_ks_fail.used_clipboard_paste)
        self.assertEqual(out_ks_fail.reason, "key_state_unavailable")
        self.assertEqual([r.get("cmd") for r in seen_ks_fail], ["key_state", "paste"])
        self.assertIs(seen_ks_fail[1].get("force_clipboard_only"), True)

        # 5b. End-to-end with VoiceInputDaemon: paste RPC timeout stashes WAV into failed/ and triggers paste_failed_retry HUD
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            wsl_dplat = WslPlatform(Config(audio=AudioConfig(wsl_source="pulse", tail_drain_sec=0.0)), env={})
            wsl_dplat._shim = _AliveShim()  # type: ignore[assignment]
            wsl_dplat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
            wsl_dplat.get_foreground_window = lambda *, deadline=None, cancel_token=None: origin  # type: ignore[method-assign]
            wsl_dplat.start_recording = lambda *a, **kw: None  # type: ignore[method-assign]
            wsl_dplat.stop_recording = lambda *a, **kw: (_voiced_wav(), "pulse")  # type: ignore[method-assign]
            wsl_dplat.beep = lambda _k: None  # type: ignore[method-assign]
            hud_states: list[str] = []
            wsl_dplat.hud = lambda st, *a, **kw: hud_states.append(st)  # type: ignore[method-assign]
            d_rpcs: list[dict[str, object]] = []

            def _timeout_on_paste(
                payload: dict[str, object],
                timeout_sec: float = 3.0,
                *,
                allow_retry: bool = True,
                deadline: float | None = None,
                raise_not_sent: bool = False,
            ) -> dict[str, object]:
                del timeout_sec, allow_retry, deadline, raise_not_sent
                d_rpcs.append(dict(payload))
                if payload.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                raise queue.Empty()

            wsl_dplat._shim_rpc = _timeout_on_paste  # type: ignore[method-assign]
            daemon_to = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off"), audio=AudioConfig(wsl_source="pulse", tail_drain_sec=0.0)),
                env={},
                runtime_dir=rt,
                platform=wsl_dplat,
                asr_provider=_FakeAsr("超时暂存语音"),
                refiner=None,
                tracker=_isolated_tracker(Path(td)),
            )
            try:
                r_on = daemon_to.handle_trigger("toggle")
                self.assertTrue(r_on.get("ok"), msg=r_on)
                daemon_to._last_trigger_ts = -1e9
                r_off = daemon_to.handle_trigger("toggle")
                self.assertTrue(r_off.get("ok"), msg=r_off)
                self.assertIsNotNone(r_off.get("seq_id"), msg=r_off)
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and daemon_to.last_result.get("seq_id") != r_off["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(daemon_to.last_result.get("seq_id"), r_off["seq_id"], msg=daemon_to.last_result)
                self.assertFalse(daemon_to.last_result.get("ok"), msg=daemon_to.last_result)
                self.assertEqual(daemon_to.last_result.get("skipped_reason"), "shim_paste_unconfirmed", msg=daemon_to.last_result)
                saved_wav = str(daemon_to.last_result.get("saved_audio") or "")
                self.assertTrue(saved_wav and Path(saved_wav).is_file(), f"expected WAV stashed in failed/, got {saved_wav!r}")
                self.assertEqual(Path(saved_wav).parent.name, "failed")
                self.assertIn("paste_failed_retry", hud_states)
                self.assertFalse(any(r.get("force_clipboard_only") for r in d_rpcs))
            finally:
                wsl_dplat._shim = None
                daemon_to.close()

        # 6. WSL origin_drifted MUST respect before_clipboard_write settle interval (A paste -> B drifted copy-only)
        now_t = [200.0]
        order_log: list[tuple[str, float]] = []

        def fake_sleep_ab(sec: float) -> None:
            order_log.append(("sleep", round(sec, 4)))
            now_t[0] += sec

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt_ab"
            rt.mkdir()
            wsl_ab = WslPlatform(Config(audio=AudioConfig(wsl_source="pulse", tail_drain_sec=0.0)), env={})
            wsl_ab._shim = _AliveShim()  # type: ignore[assignment]
            wsl_ab._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
            wsl_ab.beep = lambda _k: None  # type: ignore[method-assign]
            wsl_ab.hud = lambda *a, **kw: None  # type: ignore[method-assign]

            def _rpc_ab(
                payload: dict[str, object],
                timeout_sec: float = 3.0,
                *,
                allow_retry: bool = True,
                deadline: float | None = None,
                raise_not_sent: bool = False,
            ) -> dict[str, object]:
                del timeout_sec, allow_retry, deadline, raise_not_sent
                if payload.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                tag = "fallback_copy" if payload.get("force_clipboard_only") else "paste"
                order_log.append((f"{tag}:{payload.get('text')}", round(now_t[0], 4)))
                if payload.get("force_clipboard_only"):
                    return {"ok": True, "pasted": False, "clipboard": True, "reason": "focus_changed", "fg_process": "chrome"}
                return {"ok": True, "pasted": True, "clipboard": True, "reason": "ok", "fg_process": "WindowsTerminal"}

            wsl_ab._shim_rpc = _rpc_ab  # type: ignore[method-assign]
            daemon_ab = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env={},
                runtime_dir=rt,
                platform=wsl_ab,
                asr_provider=_FakeAsr("unused"),
                refiner=None,
                tracker=_isolated_tracker(Path(td)),
                clock_fn=lambda: now_t[0],
                sleep_fn=fake_sleep_ab,
            )
            try:
                from agent_voice_input.daemon import _QueuedUtterance
                from agent_voice_input.http_transport import CancelToken

                t_a = _QueuedUtterance(
                    seq_id=1,
                    raw_wav=b"",
                    audio_source="winmm",
                    origin_win=origin,
                    enqueued_ts=daemon_ab.clock_fn(),
                    cancel_token=CancelToken(),
                )
                out_a = daemon_ab._deliver_for_utterance(t_a, "第一句A", origin)
                self.assertTrue(out_a.pasted and out_a.used_clipboard_paste)
                # Advance only 30ms (< 1200ms WSL restore settle window) then deliver drifted utterance B
                now_t[0] += 0.03
                drifted_b = ForegroundWindow(hwnd=321, process="WindowsTerminal", title="codex", origin_drifted=True)
                t_b = _QueuedUtterance(
                    seq_id=2,
                    raw_wav=b"",
                    audio_source="winmm",
                    origin_win=drifted_b,
                    enqueued_ts=daemon_ab.clock_fn(),
                    cancel_token=CancelToken(),
                )
                out_b = daemon_ab._deliver_for_utterance(t_b, "切窗句B", drifted_b)
                self.assertFalse(out_b.pasted)
                self.assertTrue(out_b.clipboard)
                self.assertEqual(out_b.reason, "focus_changed")
                # B MUST have slept remaining ~1.17s BEFORE issuing force_clipboard_only!
                self.assertEqual(
                    order_log,
                    [("paste:第一句A", 200.0), ("sleep", 1.17), ("fallback_copy:切窗句B", 201.2)],
                )
            finally:
                wsl_ab._shim = None
                daemon_ab.close()

        # 6b. origin_drifted also handles force_clipboard_only RPC timeout cleanly (no crash -> shim_paste_unconfirmed)
        plat._shim_rpc = lambda payload, timeout_sec=3.0, *, allow_retry=True, deadline=None, raise_not_sent=False: (_ for _ in ()).throw(queue.Empty())  # type: ignore[method-assign]
        drifted_win = ForegroundWindow(hwnd=321, process="WindowsTerminal", title="codex", origin_drifted=True)
        out_drifted_to = plat.deliver_text("漂移超时", seq_id=15, target_hwnd=321, origin_window=drifted_win)
        self.assertFalse(out_drifted_to.pasted)
        self.assertFalse(out_drifted_to.clipboard)
        self.assertEqual(out_drifted_to.reason, "shim_paste_unconfirmed")

        # 6c. WSL paste RPC always passes monotonic deadline_ms and surfaces paste_deadline_exceeded cleanly (clipboard=False)
        deadline_seen: list[dict[str, object]] = []

        def _fake_deadline_exceeded(
            payload: dict[str, object],
            timeout_sec: float = 3.0,
            *,
            allow_retry: bool = True,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ) -> dict[str, object]:
            del timeout_sec, allow_retry, deadline, raise_not_sent
            deadline_seen.append(dict(payload))
            if payload.get("cmd") == "key_state":
                return {"ok": True, "hotkey_held": False}
            return {"ok": True, "pasted": False, "clipboard": False, "reason": "paste_deadline_exceeded", "fg_process": "WindowsTerminal"}

        plat._shim_rpc = _fake_deadline_exceeded  # type: ignore[method-assign]
        out_dl = plat.deliver_text("超时截止不迟贴", seq_id=16, target_hwnd=321, origin_window=origin)
        self.assertFalse(out_dl.pasted)
        self.assertFalse(out_dl.clipboard)
        self.assertEqual(out_dl.reason, "paste_deadline_exceeded")
        out_dl_fb = plat.deliver_text("切窗截止不迟写", seq_id=17, target_hwnd=321, origin_window=drifted_win)
        self.assertFalse(out_dl_fb.pasted)
        self.assertFalse(out_dl_fb.clipboard)
        self.assertEqual(out_dl_fb.reason, "paste_deadline_exceeded")
        paste_dl_reqs = [r for r in deadline_seen if r.get("cmd") == "paste"]
        self.assertEqual(len(paste_dl_reqs), 2)
        for req_item in paste_dl_reqs:
            self.assertEqual(int(req_item.get("deadline_ms") or 0), 3800)

    def test_audio_error_snapshot_queue_full_recorder_lost_absorption_and_fast_close(self) -> None:
        from agent_voice_input.daemon import MAX_PENDING_UTTERANCES

        # 1. Audio error snapshot isolation + exact _recorder_lost_seq absorption
        s1_in_asr = threading.Event()
        s1_rel_asr = threading.Event()

        class _GateFirstAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                self.n += 1
                if self.n == 1:
                    s1_in_asr.set()
                    s1_rel_asr.wait(timeout=3.0)
                return AsrResult(text=f"抢救语音{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        class _LostPlat(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.last_audio_error = ""
                self._lost_cb = None

            def set_recorder_lost_callback(self, cb):
                self._lost_cb = cb

            def start_recording(self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: Any = None) -> None:
                # Starting a new recording resets platform.last_audio_error, just like real WslPlatform/MacOSPlatform
                self.last_audio_error = ""

        with tempfile.TemporaryDirectory() as td:
            now = [50.0]
            plat = _LostPlat()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=Path(td),
                platform=plat,
                asr_provider=_GateFirstAsr(),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(Path(td)),
                clock_fn=lambda: now[0],
            )
            try:
                daemon.handle_trigger("toggle")
                plat.last_audio_error = "usb_mic_yanked_seq1"
                assert plat._lost_cb is not None
                plat._lost_cb(seq_id=daemon.seq_id)
                self.assertTrue(s1_in_asr.wait(timeout=2.0))

                # Even after 2.0s (> 1.5s), while seq 1 salvage is STILL inflight, first toggle stop is absorbed once!
                now[0] += 2.0
                r_abs = daemon.handle_trigger("toggle")
                self.assertEqual(r_abs.get("ignored"), "already_stopped")

                # Next toggle starts seq 2 recording -> resets plat.last_audio_error = ""!
                now[0] += 0.3
                r_s2 = daemon.handle_trigger("toggle")
                self.assertEqual(r_s2["state"], "recording")
                self.assertEqual(plat.last_audio_error, "")

                # Release seq 1 ASR: summary MUST still preserve snapped audio_error="usb_mic_yanked_seq1"!
                s1_rel_asr.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != 1:
                    time.sleep(0.02)
                self.assertTrue(daemon.last_result["ok"])
                self.assertTrue(daemon.last_result.get("capture_interrupted"))
                self.assertEqual(daemon.last_result.get("audio_error"), "usb_mic_yanked_seq1")

                # Finish seq 2 -> clean summary must NOT inherit seq 1's audio_error
                now[0] += 0.3
                r_s2_stop = daemon.handle_trigger("toggle")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_s2_stop["seq_id"]:
                    time.sleep(0.02)
                self.assertNotIn("audio_error", daemon.last_result)

                # Non-inflight recorder_lost (zero wav -> skipped immediately) does NOT absorb after 1.6s (> 1.5s)
                plat.wav_bytes = _zero_wav(0.5)
                now[0] += 0.5
                daemon.handle_trigger("toggle")
                plat.last_audio_error = "silent_unplug"
                lost_seq_zero = daemon.seq_id
                plat._lost_cb(seq_id=lost_seq_zero)
                dl_zero = time.monotonic() + 2.0
                while time.monotonic() < dl_zero and (
                    daemon._recording_active or daemon.last_result.get("seq_id") != lost_seq_zero
                ):
                    time.sleep(0.01)
                now[0] += 1.6
                plat.wav_bytes = _voiced_wav()
                r_after_window = daemon.handle_trigger("toggle")
                self.assertEqual(r_after_window["state"], "recording")
                now[0] += 0.3
                daemon.handle_trigger("ptt_cancel")
            finally:
                daemon.close()

        # 2. Bounded queue MAX_PENDING_UTTERANCES = 8 -> 9th start returns ignored="queue_full" without starting mic
        hold_q = threading.Event()
        q_in_asr = threading.Event()

        class _HoldAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                q_in_asr.set()
                hold_q.wait(timeout=3.0)
                return AsrResult(text="队列项", provider="dashscope", model="qwen3-asr-flash", latency_ms=2)

        with tempfile.TemporaryDirectory() as td_q:
            plat_q = _FakePlatform()
            start_calls = [0]
            plat_q.start_recording = lambda _rt, **_kw: start_calls.__setitem__(0, start_calls[0] + 1)  # type: ignore[method-assign]
            daemon_q = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="off")),
                env={},
                runtime_dir=Path(td_q),
                platform=plat_q,
                asr_provider=_HoldAsr(),
                refiner=create_refiner(Config(refiner=RefinerConfig(provider="off"))),
                tracker=_isolated_tracker(Path(td_q)),
                paste_settle_sec=0.0,
            )
            try:
                for _ in range(MAX_PENDING_UTTERANCES):
                    daemon_q._last_trigger_ts = -1e9
                    r_on = daemon_q.handle_trigger("toggle")
                    self.assertTrue(r_on["ok"])
                    daemon_q._last_trigger_ts = -1e9
                    daemon_q.handle_trigger("toggle")
                self.assertTrue(q_in_asr.wait(timeout=2.0))
                self.assertEqual(start_calls[0], MAX_PENDING_UTTERANCES)
                self.assertEqual(daemon_q.handle_control({"cmd": "status"})["pending_count"], MAX_PENDING_UTTERANCES)

                daemon_q._last_trigger_ts = -1e9
                r_full = daemon_q.handle_trigger("toggle")
                self.assertFalse(r_full["ok"])
                self.assertEqual(r_full.get("ignored"), "queue_full")
                self.assertEqual(start_calls[0], MAX_PENDING_UTTERANCES)
                self.assertEqual(plat_q.hud_events[-1]["state"], "queue_full")
                self.assertIs(plat_q.hud_events[-1].get("clear_main"), False)
            finally:
                hold_q.set()
                daemon_q.close()

        # 3. Fast daemon.close() (< 1.0s) when OpenAIResponsesRefiner is blocked mid-SSE stream
        #    AND JsonlShimMixin _closed respawn guard + per-proc _pending isolation
        with tempfile.TemporaryDirectory() as td_slow:
            tmp_s = Path(td_slow)
            env_s = {"HOME": str(tmp_s), "OPENAI_API_KEY": "sk-slow-close-test-123"}
            in_stream_evt = threading.Event()
            stop_slow_srv_evt = threading.Event()

            def slow_sse_responder(handler, _rec) -> None:
                handler.send_response(200)
                handler.send_header("Transfer-Encoding", "chunked")
                handler.send_header("Connection", "keep-alive")
                handler.end_headers()
                fr = b'data: {"type":"response.output_text.delta","delta":"partial"}\n\n'
                handler.wfile.write(f"{len(fr):x}\r\n".encode("ascii") + fr + b"\r\n")
                handler.wfile.flush()
                in_stream_evt.set()
                stop_slow_srv_evt.wait(timeout=10.0)

            srv_slow = _LocalResponsesServer(responder=slow_sse_responder)
            try:
                cfg_s = Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv_slow.base_url, timeout_sec=15.0))
                ref_s = OpenAIResponsesRefiner(cfg_s, env=env_s)
                daemon_s = VoiceInputDaemon(
                    cfg_s,
                    env=env_s,
                    runtime_dir=tmp_s,
                    platform=_FakePlatform(),
                    asr_provider=_FakeAsr("慢精修关停测试"),
                    refiner=ref_s,
                    tracker=_isolated_tracker(tmp_s),
                )
                daemon_s.handle_trigger("toggle")
                daemon_s._last_trigger_ts = -1e9
                daemon_s.handle_trigger("toggle")
                self.assertTrue(in_stream_evt.wait(timeout=3.0))

                t_close0 = time.monotonic()
                daemon_s.close()
                close_elapsed = time.monotonic() - t_close0
                self.assertLess(close_elapsed, 1.5, f"daemon.close() hung for {close_elapsed:.2f}s on slow OpenAIResponsesRefiner")
            finally:
                stop_slow_srv_evt.set()
                srv_slow.close()

            # JsonlShimMixin: _closed prevents _ensure_shim resurrection, and real _shim_reader(proc_old)
            # flushes ONLY proc_old's _pending entries with 'shim_eof' without touching proc_new's RPCs!
            import io
            import queue as q_mod

            w_closed = WslPlatform(Config(), env={})
            w_closed.close()
            with self.assertRaises(RuntimeError):
                w_closed._ensure_shim()

            class _MockShimProc:
                def __init__(self, stdout_data: str = "", returncode: int | None = 0) -> None:
                    self.stdin = io.StringIO()
                    self.stdout = io.StringIO(stdout_data)
                    self._rc = returncode

                def poll(self) -> int | None:
                    return self._rc

                def kill(self) -> None:
                    self._rc = -9

                def wait(self, timeout: float | None = None) -> int:
                    return 0 if self._rc is None else self._rc

            w_iso = WslPlatform(Config(), env={})
            proc_old = _MockShimProc(
                json.dumps({"type": "reply", "reply": "ping", "seq_id": 2, "ok": True}) + "\n",
                returncode=0,
            )
            proc_new = _MockShimProc("", returncode=None)
            q_old: q_mod.Queue[dict[str, object]] = q_mod.Queue()
            q_new: q_mod.Queue[dict[str, object]] = q_mod.Queue()
            w_iso._shim = proc_new  # type: ignore[assignment]
            w_iso._pending[1] = (proc_old, q_old)  # type: ignore[assignment]
            w_iso._pending[2] = (proc_new, q_new)  # type: ignore[assignment]
            w_iso._shim_reader(proc_old)  # type: ignore[arg-type]
            self.assertEqual(q_old.get_nowait(), {"error": "shim_eof"})
            self.assertTrue(q_new.empty())
            self.assertNotIn(1, w_iso._pending)
            self.assertIs(w_iso._pending[2][0], proc_new)
            self.assertIs(w_iso._shim, proc_new)
            proc_new.stdin.close()
            proc_new.stdout.close()

    def test_normal_followed_by_silent_hud_task_drains_cleanly_without_stranded_main_capsule(self) -> None:
        gate_t1 = threading.Event()
        in_t1 = threading.Event()

        class _StagedAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                self.n += 1
                if self.n in (1, 4):
                    in_t1.set()
                    gate_t1.wait(timeout=2.0)
                return AsrResult(text=f"口述{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=4)

        with tempfile.TemporaryDirectory() as td:
            plat = _FakePlatform()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=Path(td),
                platform=plat,
                asr_provider=_StagedAsr(),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(Path(td)),
                paste_settle_sec=0.0,
            )
            try:
                # Case A: Normal task #1 blocked in ASR; task #2 (silent_hud=True, no_paste=True) already queued behind #1
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                self.assertTrue(in_t1.wait(timeout=2.0))
                self.assertTrue(daemon._main_hud_visible)

                daemon._last_trigger_ts = -1e9
                daemon.handle_control({"cmd": "rec_start", "no_paste": True, "silent_hud": True})
                daemon._last_trigger_ts = -1e9
                r_silent2 = daemon.handle_control({"cmd": "rec_stop"})
                self.assertEqual(daemon.handle_control({"cmd": "status"})["pending_count"], 2)

                gate_t1.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_silent2["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(daemon.state, "idle")
                self.assertFalse(daemon._main_hud_visible)
                # Task #1 emitted its own 'done' instead of lighting up 'recognizing' for silent task #2!
                self.assertEqual(plat.huds, ["recording", "recognizing", "done"])

                # Subsequent normal task #3 still lights up 'recognizing' -> 'done' cleanly
                plat.huds.clear()
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                r_norm3 = daemon.handle_trigger("toggle")
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_norm3["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(plat.huds, ["recording", "recognizing", "done"])
                self.assertFalse(daemon._main_hud_visible)

                # Case B: Normal task #4 finishes WHILE silent task #5 is actively recording -> when #5 finishes, 'hide' clears stale main HUD!
                plat.huds.clear()
                in_t1.clear()
                gate_t1.clear()
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                r_norm4 = daemon.handle_trigger("toggle")
                self.assertTrue(in_t1.wait(timeout=2.0))
                self.assertTrue(daemon._main_hud_visible)

                daemon._last_trigger_ts = -1e9
                daemon.handle_control({"cmd": "rec_start", "no_paste": True, "silent_hud": True})
                gate_t1.set()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_norm4["seq_id"]:
                    time.sleep(0.02)
                # Now stop silent task #5 -> drains to idle and explicitly hides stranded main HUD!
                daemon._last_trigger_ts = -1e9
                r_silent5 = daemon.handle_control({"cmd": "rec_stop"})
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_silent5["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(daemon.state, "idle")
                self.assertFalse(daemon._main_hud_visible)
                self.assertEqual(plat.huds[-1], "hide")

                # Case C: Normal #6 -> Silent #7 -> Normal #8 queued; worker pops #8 right as foreground starts recording #9.
                # Background worker MUST re-check under _trigger_lock and NEVER overwrite #9's 'recording' main capsule!
                plat.huds.clear()
                in_t1.clear()
                gate_t1.clear()
                popped_t8 = threading.Event()
                allow_worker_trigger_lock = threading.Event()
                target_seq8 = [-1]

                orig_recompute = daemon._recompute_state_locked

                def hooked_recompute() -> str:
                    st = orig_recompute()
                    if (
                        target_seq8[0] > 0
                        and any(t.seq_id == target_seq8[0] and t.claimed for t in daemon._pipeline_tasks)
                        and threading.current_thread().name.startswith("avi-pipeline-worker-")
                        and not popped_t8.is_set()
                    ):
                        popped_t8.set()
                    return st

                daemon._recompute_state_locked = hooked_recompute  # type: ignore[method-assign]

                orig_hlock = daemon._hud_lock

                class _GateWorkerHudLock:
                    def __enter__(self_lock) -> Any:
                        if popped_t8.is_set() and threading.current_thread().name.startswith("avi-pipeline-worker-"):
                            allow_worker_trigger_lock.wait(timeout=2.0)
                        return orig_hlock.__enter__()

                    def __exit__(self_lock, exc_type: Any, exc: Any, tb: Any) -> Any:
                        return orig_hlock.__exit__(exc_type, exc, tb)

                daemon._hud_lock = _GateWorkerHudLock()  # type: ignore[assignment]
                try:
                    # Block task #6 in ASR while we enqueue silent #7 and normal #8
                    in_s6 = threading.Event()
                    gate_s6 = threading.Event()
                    orig_transcribe = daemon.asr_provider.transcribe

                    def gated_transcribe(wav_b: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                        res_asr = orig_transcribe(wav_b, context)
                        if res_asr.text == "口述6":
                            in_s6.set()
                            gate_s6.wait(timeout=2.0)
                        return res_asr

                    daemon.asr_provider.transcribe = gated_transcribe  # type: ignore[method-assign]
                    daemon._last_trigger_ts = -1e9
                    daemon.handle_trigger("toggle")
                    daemon._last_trigger_ts = -1e9
                    daemon.handle_trigger("toggle")
                    self.assertTrue(in_s6.wait(timeout=2.0))

                    daemon._last_trigger_ts = -1e9
                    daemon.handle_control({"cmd": "rec_start", "no_paste": True, "silent_hud": True})
                    daemon._last_trigger_ts = -1e9
                    daemon.handle_control({"cmd": "rec_stop"})

                    daemon._last_trigger_ts = -1e9
                    daemon.handle_trigger("toggle")
                    daemon._last_trigger_ts = -1e9
                    r_norm8 = daemon.handle_trigger("toggle")
                    target_seq8[0] = r_norm8["seq_id"]

                    gate_s6.set()
                    self.assertTrue(popped_t8.wait(timeout=2.0))
                    # Worker just popped #8 (after silent #7 left _main_hud_visible=False) and is paused before _trigger_lock;
                    # foreground starts recording #9 now!
                    daemon._last_trigger_ts = -1e9
                    r_rec9 = daemon.handle_trigger("ptt_start")
                    self.assertEqual(r_rec9["state"], "recording")
                    self.assertEqual(plat.huds[-1], "recording")

                    allow_worker_trigger_lock.set()
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_norm8["seq_id"]:
                        time.sleep(0.02)
                    self.assertEqual(daemon.state, "recording")
                    self.assertEqual(daemon._main_hud_state, "recording")
                    self.assertEqual(plat.huds[-1], "recording")

                    daemon._last_trigger_ts = -1e9
                    daemon.handle_trigger("ptt_cancel")
                finally:
                    allow_worker_trigger_lock.set()
                    daemon._hud_lock = orig_hlock  # type: ignore[assignment]
                    daemon._recompute_state_locked = orig_recompute  # type: ignore[method-assign]
            finally:
                daemon.close()

    def test_custom_multiline_refiner_prompt_across_codex_gemini_and_openai_compat(self) -> None:
        from agent_voice_input.prompts import REFINER_SYSTEM_PROMPT, REFINER_TASK_REMINDER_INLINE
        from agent_voice_input.refiner_core import resolve_refiner_prompt

        from agent_voice_input.prompts import CODEX_NO_TOOLS_NOTE, EXTRA_INSTRUCTIONS_HEADER
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_file = tmp / "config.toml"
            extra_items = (
                "Keep technical acronyms in English",
                "Prefer concise bullet lists when dictating steps",
            )
            cfg_file.write_text(
                '[refiner]\nprovider = "codex"\nextra_instructions = """\n'
                "  - Keep technical acronyms in English  \n"
                "\n"
                "  * Prefer concise bullet lists when dictating steps\n"
                '"""\n',
                encoding="utf-8",
            )
            cfg_loaded, _ = load_config(config_path=cfg_file, env={"HOME": str(tmp)}, home_dir=tmp)
            self.assertEqual(cfg_loaded.refiner.extra_instructions, extra_items)
            from agent_voice_input.prompts import INLINE_HOTWORDS_SYSTEM_ADDENDUM

            expected_prompt_base = (
                f"{REFINER_SYSTEM_PROMPT}\n\n{EXTRA_INSTRUCTIONS_HEADER}\n"
                f"- {extra_items[0]}\n- {extra_items[1]}{CODEX_NO_TOOLS_NOTE}"
            )
            expected_prompt = f"{expected_prompt_base}{INLINE_HOTWORDS_SYSTEM_ADDENDUM}"
            self.assertEqual(resolve_refiner_prompt(cfg_loaded), expected_prompt)
            self.assertEqual(
                resolve_refiner_prompt(cfg_loaded, inline_hotwords_enabled=False), expected_prompt_base
            )

            # Switching refiner.provider via CLI preserves user's refiner.extra_instructions
            cfg_switched, _ = load_config(
                config_path=cfg_file,
                cli_overrides={"refiner.provider": "openrouter"},
                env={"HOME": str(tmp)},
                home_dir=tmp,
            )
            self.assertEqual(cfg_switched.refiner.provider, "openrouter")
            self.assertEqual(resolve_refiner_prompt(cfg_switched), expected_prompt)

            # Empty/blank extra_instructions leaves built-in REFINER_SYSTEM_PROMPT + CODEX_NO_TOOLS_NOTE byte-identical when inline_commands=False
            cfg_blank = Config(refiner=RefinerConfig(extra_instructions="  \n\t  "))
            self.assertEqual(cfg_blank.refiner.extra_instructions, ())
            self.assertEqual(
                resolve_refiner_prompt(cfg_blank),
                f"{REFINER_SYSTEM_PROMPT}{CODEX_NO_TOOLS_NOTE}{INLINE_HOTWORDS_SYSTEM_ADDENDUM}",
            )
            self.assertEqual(
                resolve_refiner_prompt(cfg_blank, inline_hotwords_enabled=False),
                f"{REFINER_SYSTEM_PROMPT}{CODEX_NO_TOOLS_NOTE}",
            )
            bad_json = tmp / "bad.json"
            bad_json.write_text(json.dumps({"refiner": {"extra_instructions": 123}}), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(config_path=bad_json, env={"HOME": str(tmp)}, home_dir=tmp)
            # Legacy refiner.prompt fails with clear migration ConfigError
            legacy_json = tmp / "legacy.json"
            legacy_json.write_text(json.dumps({"refiner": {"prompt": "old custom"}}), encoding="utf-8")
            with self.assertRaises(ConfigError) as cm_leg_p:
                load_config(config_path=legacy_json, env={"HOME": str(tmp)}, home_dir=tmp)
            self.assertIn("refiner.extra_instructions", str(cm_leg_p.exception))

            # 1. OpenAIResponsesRefiner stateless /responses sends built-in prompt + extra_instructions (with no-tools constraint)
            srv_prompt = _LocalResponsesServer()
            cfg_resp = Config(
                refiner=RefinerConfig(
                    provider="openai",
                    api="responses",
                    base_url=srv_prompt.base_url,
                    extra_instructions=extra_items,
                    timeout_sec=4.0,
                )
            )
            cref = OpenAIResponsesRefiner(cfg_resp, env={"HOME": str(tmp), "OPENAI_API_KEY": "sk-unit-dummy-000001"})
            try:
                r1 = cref.refine("你评估一下看", session_key="sess-p")
                self.assertEqual(r1.text, "CLEAN#1:你评估一下看")
                r2 = cref.refine("第二句无状态复用", session_key="sess-p")
                self.assertEqual(r2.text, "CLEAN#2:第二句无状态复用")
                cfg_resp.refiner.extra_instructions = ("Updated instruction v2",)
                r3 = cref.refine("改提示词后立即生效", session_key="sess-p")
                self.assertEqual(r3.text, "CLEAN#3:改提示词后立即生效")
            finally:
                cref.close()
                srv_prompt.close()
            self.assertEqual(len(srv_prompt.requests), 3)
            p_b0 = srv_prompt.requests[0]["body"]
            p_b2 = srv_prompt.requests[2]["body"]
            assert isinstance(p_b0, dict) and isinstance(p_b2, dict)
            self.assertTrue(p_b0["instructions"].startswith(expected_prompt))
            self.assertIn("no tools available", p_b0["instructions"].lower())
            self.assertIn("- Updated instruction v2", p_b2["instructions"])
            self.assertTrue(p_b2["instructions"].startswith(REFINER_SYSTEM_PROMPT))
            self.assertIn(REFINER_TASK_REMINDER_INLINE, p_b0["input"][-1]["content"][0]["text"])

            # 2. OpenAICompatibleRefiner & GeminiRefiner receive built-in prompt + extra_instructions + reminder
            oai_seen: list[HttpRequest] = []
            cfg_oai = Config(
                refiner=RefinerConfig(
                    provider="openai-compatible",
                    base_url="http://127.0.0.1:8000/v1",
                    model="local-qwen",
                    extra_instructions=extra_items,
                )
            )
            oai_ref = create_refiner(
                cfg_oai,
                env={},
                transport=lambda req: (
                    oai_seen.append(req)
                    or HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"choices": [{"message": {"content": "oai ok"}}]}).encode("utf-8"),
                    )
                ),
            )
            self.assertEqual(oai_ref.refine("测试问题？").text, "oai ok")
            oai_payload = json.loads(oai_seen[0].body.decode("utf-8"))
            self.assertEqual(oai_payload["messages"][0], {"role": "system", "content": expected_prompt})
            self.assertIn(REFINER_TASK_REMINDER_INLINE, oai_payload["messages"][1]["content"])

            gem_seen: list[HttpRequest] = []
            cfg_gem = Config(refiner=RefinerConfig(provider="gemini", extra_instructions=extra_items))
            gem_env = {"GEMINI_API_KEY": "gem_test_" + ("k" * 16)}
            gem_ref = create_refiner(
                cfg_gem,
                resolve_credentials(cfg_gem, gem_env),
                env=gem_env,
                transport=lambda req: (
                    gem_seen.append(req)
                    or HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"candidates": [{"content": {"parts": [{"text": "gem ok"}]}}]}).encode("utf-8"),
                    )
                ),
            )
            self.assertEqual(gem_ref.refine("测试 Gemini 问题？").text, "gem ok")
            gem_payload = json.loads(gem_seen[0].body.decode("utf-8"))
            self.assertEqual(gem_payload["systemInstruction"], {"parts": [{"text": expected_prompt}]})
            self.assertIn(REFINER_TASK_REMINDER_INLINE, gem_payload["contents"][0]["parts"][0]["text"])

    def test_stateless_responses_cookies_idle_reconnect_api_routing_and_codex_30m_refresh(self) -> None:
        # 1. Config effective_api(), official openai default responses vs custom base_url chat-completions,
        #    explicit api override priority, gemini/codex incompatibility & legacy max_turns_per_thread
        self.assertEqual(RefinerConfig(provider="codex").effective_api(), "responses")
        self.assertEqual(RefinerConfig(provider="gemini").effective_api(), "gemini")
        self.assertEqual(RefinerConfig(provider="off").effective_api(), "off")
        self.assertEqual(RefinerConfig(provider="openai").effective_api(), "responses")
        self.assertEqual(RefinerConfig(provider="openai", base_url="https://api.openai.com/v1").effective_api(), "responses")
        self.assertEqual(RefinerConfig(provider="openai", base_url="https://us.api.openai.com/v1").effective_api(), "chat-completions")
        self.assertEqual(
            RefinerConfig(provider="openai", base_url="https://api.openai.com/v1/chat/completions").effective_api(),
            "chat-completions",
        )
        self.assertEqual(
            RefinerConfig(provider="openai", base_url="https://relay.example.com/v1").effective_api(),
            "chat-completions",
        )
        self.assertEqual(
            RefinerConfig(provider="openai", base_url="http://127.0.0.1:8080/v1").effective_api(),
            "chat-completions",
        )
        self.assertEqual(RefinerConfig(provider="openai", api="chat-completions").effective_api(), "chat-completions")
        self.assertEqual(
            RefinerConfig(provider="openai", api="responses", base_url="https://relay.example.com/v1").effective_api(),
            "responses",
        )
        self.assertEqual(RefinerConfig(provider="auto").effective_api("openai"), "responses")
        self.assertEqual(
            RefinerConfig(provider="auto", base_url="https://relay.example.com/v1").effective_api("openai"),
            "chat-completions",
        )
        for compat_prov in ("openrouter", "dashscope", "volcengine", "groq", "siliconflow"):
            self.assertEqual(RefinerConfig(provider=compat_prov).effective_api(), "chat-completions")
            self.assertEqual(RefinerConfig(provider=compat_prov, api="responses").effective_api(), "responses")

        with tempfile.TemporaryDirectory() as td_cfg:
            oai_test_env = {"HOME": td_cfg, "OPENAI_API_KEY": "sk-oai-" + ("6" * 14)}
            p_compat = Path(td_cfg) / "legacy.toml"
            p_compat.write_text('[refiner]\nprovider = "openai"\napi = "responses"\nsession_max_turns = 42\n', encoding="utf-8")
            loaded_c, _ = load_config(config_path=p_compat, env={"HOME": td_cfg}, home_dir=Path(td_cfg))
            self.assertEqual(loaded_c.refiner.effective_api(), "responses")
            self.assertEqual(loaded_c.refiner.session_max_turns, 42)
            ref_oai_resp = create_refiner(loaded_c, env=oai_test_env)
            self.assertIsInstance(ref_oai_resp, OpenAIResponsesRefiner)
            self.assertEqual(ref_oai_resp.provider_name, "openai")
            ref_oai_resp.close()

            # Default provider="openai" (without explicit api) -> OpenAIResponsesRefiner;
            # custom third-party base_url -> OpenAICompatibleRefiner; explicit api always wins
            ref_oai_def = create_refiner(Config(refiner=RefinerConfig(provider="openai")), env=oai_test_env)
            self.assertIsInstance(ref_oai_def, OpenAIResponsesRefiner)
            self.assertEqual(ref_oai_def.provider_name, "openai")
            ref_oai_def.close()

            ref_oai_proxy = create_refiner(
                Config(refiner=RefinerConfig(provider="openai", base_url="https://relay.example.com/v1")),
                env=oai_test_env,
            )
            self.assertIsInstance(ref_oai_proxy, OpenAICompatibleRefiner)

            ref_oai_chat = create_refiner(
                Config(refiner=RefinerConfig(provider="openai", api="chat-completions")),
                env=oai_test_env,
            )
            self.assertIsInstance(ref_oai_chat, OpenAICompatibleRefiner)

            ref_oai_proxy_resp = create_refiner(
                Config(refiner=RefinerConfig(provider="openai", api="responses", base_url="https://relay.example.com/v1")),
                env=oai_test_env,
            )
            self.assertIsInstance(ref_oai_proxy_resp, OpenAIResponsesRefiner)
            ref_oai_proxy_resp.close()

            for bad_toml in (
                '[refiner]\nprovider = "gemini"\napi = "responses"\n',
                '[refiner]\nprovider = "gemini"\napi = "chat-completions"\n',
                '[refiner]\nprovider = "codex"\napi = "chat-completions"\n',
                '[refiner]\nprovider = "openai"\napi = "invalid-proto"\n',
            ):
                bad_p = Path(td_cfg) / "bad_api.toml"
                bad_p.write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_config(config_path=bad_p, env={"HOME": td_cfg}, home_dir=Path(td_cfg))

        # 2. OpenAIResponsesRefiner: transparent 1x Keep-Alive idle-disconnect reconnect (zero max_retries consumed!),
        #    token usage extraction, and identity-switch pool reset!
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop_second_socket = [True]

            def idle_drop_responder(handler, rec) -> None:
                seq = int(rec["seq"])
                if seq == 1:
                    _LocalResponsesServer.send_sse_200(
                        handler,
                        _sse_completed_frames(
                            ["R1-OK"],
                            usage={"input_tokens": 5000, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 12},
                        ),
                    )
                    return
                if seq == 2 and drop_second_socket[0]:
                    drop_second_socket[0] = False
                    # Simulate edge closing an idle Keep-Alive TCP connection before sending status line!
                    handler.close_connection = True
                    try:
                        handler.connection.shutdown(2)
                    except Exception:
                        pass
                    handler.connection.close()
                    return
                _LocalResponsesServer.send_sse_200(
                    handler,
                    _sse_completed_frames(
                        [f"R{seq}-OK"],
                        usage={"input_tokens": 5010, "input_tokens_details": {"cached_tokens": 4864}, "output_tokens": 14, "output_tokens_details": {"reasoning_tokens": 4}},
                    ),
                )

            srv = _LocalResponsesServer(responder=idle_drop_responder)
            try:
                env_oai_ka = {"HOME": str(tmp), "OPENAI_API_KEY": "sk-oai-keepalive-alpha"}
                # max_retries = 0 proves idle-disconnect reconnect does NOT consume max_retries budget!
                cfg = Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv.base_url, max_retries=0, timeout_sec=5.0))
                ref = OpenAIResponsesRefiner(cfg, env=env_oai_ka)
                try:
                    res1 = ref.refine("第一轮建立长连接", session_key="codex:s1", fallback_context="ctx_body")
                    self.assertEqual(res1.text, "R1-OK")
                    self.assertEqual((res1.input_tokens, res1.cached_input_tokens, res1.output_tokens, res1.reasoning_tokens), (5000, 0, 12, 0))

                    # Req 2 hits simulated idle Keep-Alive disconnect on reused socket, reconnects 1x transparently!
                    res2 = ref.refine("第二轮断连重发", session_key="codex:s1", fallback_context="ctx_body")
                    self.assertEqual((res2.text, res2.used_fallback, res2.retries), ("R3-OK", "", 0))
                    self.assertEqual((res2.input_tokens, res2.cached_input_tokens, res2.output_tokens, res2.reasoning_tokens), (5010, 4864, 14, 4))
                finally:
                    ref.close()

                # Also verify provider="openai" + api="responses" wire format via OpenAIResponsesRefiner
                srv.requests.clear()
                cfg_oai_r = Config(
                    refiner=RefinerConfig(
                        provider="openai",
                        api="responses",
                        model="gpt-5-mini",
                        base_url=f"http://127.0.0.1:{srv.port}/v1",
                        effort="low",
                    )
                )
                env_oai = {"HOME": str(tmp), "OPENAI_API_KEY": "sk-oai-direct-responses-999"}
                ref_oai = create_refiner(cfg_oai_r, resolve_credentials(cfg_oai_r, env_oai), env=env_oai)
                self.assertIsInstance(ref_oai, OpenAIResponsesRefiner)
                try:
                    out_oai = ref_oai.refine("标准平台 Responses 测试", session_key="claude:s9", fallback_context="log_1")
                    self.assertEqual(out_oai.provider, "openai")
                    self.assertEqual(out_oai.used_fallback, "")
                    req_oai = srv.requests[-1]
                    self.assertEqual(req_oai["path"], "/v1/responses")
                    h_oai = req_oai["headers"]
                    assert isinstance(h_oai, dict)
                    self.assertEqual(h_oai.get("authorization"), "Bearer sk-oai-direct-responses-999")
                    self.assertNotIn("chatgpt-account-id", h_oai)
                    self.assertNotIn("originator", h_oai)
                finally:
                    ref_oai.close()
            finally:
                srv.close()

        # 3. ChatGPT OAuth (OpenAIResponsesRefiner provider_name="chatgpt"):
        #    HTTP 401 triggers 1 OAuth refresh + immediate retry, and strict env={"HOME": empty_dir} hermetic isolation!
        with tempfile.TemporaryDirectory() as td_auth:
            tmp_a = Path(td_auth)
            home_401 = tmp_a / "home_401"
            _write_chatgpt_oauth_store(home_401, access_token="oauth-stale-401", refresh_token="rt-401-old", account_sub="sub-401")
            refresh_requests: list[tuple[str, str]] = []
            api_bearers: list[str] = []

            def _oauth_refresh_http(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> tuple[int, bytes]:
                _ = (headers, timeout)
                refresh_requests.append((method, url))
                return (
                    200,
                    json.dumps(
                        {
                            "access_token": "oauth-fresh-401",
                            "refresh_token": "rt-401-new",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": "openid profile email offline_access chatgpt.tokens.use.direct",
                        }
                    ).encode("utf-8"),
                )

            def _tx_401(req: HttpRequest) -> HttpResponse:
                api_bearers.append(req.headers.get("Authorization", ""))
                if req.headers.get("Authorization") != "Bearer oauth-fresh-401":
                    return HttpResponse(401, {}, b'{"error":{"message":"Token expired"}}')
                return HttpResponse(200, {"content-type": "text/event-stream"}, "".join(_sse_completed_frames(["401刷新恢复成功"])).encode("utf-8"))

            ref_401 = OpenAIResponsesRefiner(
                Config(refiner=RefinerConfig(provider="chatgpt", max_retries=0)),
                provider_name="chatgpt",
                env={"HOME": str(home_401)},
                oauth_http_request_fn=_oauth_refresh_http,
                transport=_tx_401,
            )
            try:
                r_401 = ref_401.refine("遇401自动刷新重试")
                self.assertEqual((r_401.text, r_401.used_fallback), ("401刷新恢复成功", ""))
                self.assertEqual(api_bearers, ["Bearer oauth-stale-401", "Bearer oauth-fresh-401"])
                self.assertEqual(len(refresh_requests), 1)
            finally:
                ref_401.close()

            # Strict hermetic isolation: env={"HOME": empty_hermetic} with NO chatgpt.json
            # MUST NEVER read host ~/.agent-voice-input/auth/chatgpt.json or ~/.codex!
            home_hermetic = tmp_a / "home_hermetic_empty"
            home_hermetic.mkdir(parents=True)
            herm_calls: list[HttpRequest] = []
            ref_herm = OpenAIResponsesRefiner(
                Config(refiner=RefinerConfig(provider="chatgpt", max_retries=0)),
                provider_name="chatgpt",
                env={"HOME": str(home_hermetic)},
                transport=lambda req: herm_calls.append(req) or HttpResponse(200, {}, b""),
            )
            try:
                r_herm = ref_herm.refine("严格隔离不碰宿主机")
                self.assertEqual((r_herm.text, r_herm.used_fallback), ("严格隔离不碰宿主机", "asr_draft"))
                self.assertEqual(herm_calls, [])
            finally:
                ref_herm.close()

    def test_message_boundary_chunking_git_status_toggle_and_anti_chat_wire_format(self) -> None:
        import concurrent.futures
        import subprocess
        from agent_voice_input._remote_probe import (
            DEFAULT_REFINER_CHUNK_CHARS,
            DEFAULT_REFINER_CONTEXT_MAX_CHARS,
        )
        from agent_voice_input.session_model import chunk_turns_for_refiner

        self.assertEqual(RefinerConfig().context_max_chars, 200000)
        self.assertEqual(DEFAULT_REFINER_CONTEXT_MAX_CHARS, 200000)
        self.assertEqual(DEFAULT_REFINER_CHUNK_CHARS, 50000)

        # 1. Deterministic immutable chunk boundaries: adding a new turn freezes earlier sealed chunks
        turns_base = [
            ("user", "U1-" + ("a" * 9000)),
            ("assistant", "A1-" + ("b" * 9000)),
            ("user", "U2-" + ("c" * 8000)),
        ]
        c_before = chunk_turns_for_refiner(turns_base, max_chars=200000, chunk_chars=16000)
        self.assertEqual(len(c_before), 3)
        self.assertIn("[Speaker]", c_before[0])
        self.assertIn("[CLI Agent]", c_before[1])
        self.assertNotIn("[Assistant]", "\n".join(c_before))

        turns_grown = [*turns_base, ("assistant", "A2-new-reply")]
        c_after = chunk_turns_for_refiner(turns_grown, max_chars=200000, chunk_chars=16000)
        self.assertEqual(c_before[0], c_after[0])
        self.assertEqual(c_before[1], c_after[1])
        self.assertIn("A2-new-reply", c_after[-1])

        # Whole-chunk 1/4-window eviction when total exceeds max_chars keeps surviving chunks byte-identical
        c_evicted = chunk_turns_for_refiner(turns_grown, max_chars=20000, chunk_chars=10000)
        self.assertEqual(len(c_evicted), 2)
        self.assertEqual(c_evicted[0], c_after[1])
        self.assertEqual(c_evicted[1], c_after[2])

        # 2. End-to-end wire payload verification: single user message + git status tail + zero assistant messages
        from agent_voice_input import session_ctx as session_ctx_mod

        with (
            tempfile.TemporaryDirectory() as td,
            win_live_registry_pid_context(),
            _isolated_git_os_environ(),
        ):
            tmp = Path(td)
            (tmp / "feature_alpha.py").write_text("x = 1\n", encoding="utf-8")

            if shutil.which("git"):
                subprocess.run(["git", "init", "-q"], cwd=str(tmp), env=_isolated_git_env(tmp), check=True)
                git_status_ctx: contextlib.AbstractContextManager[object] = contextlib.nullcontext()
            else:
                def _fake_git_status(cwd: str, **_kw: object) -> tuple[str, list[str]]:
                    if Path(cwd).resolve() == tmp.resolve() and (tmp / "feature_alpha.py").is_file():
                        return "?? feature_alpha.py", ["feature_alpha.py"]
                    return "", []

                git_status_ctx = unittest.mock.patch.object(
                    session_ctx_mod,
                    "read_git_status_summary",
                    side_effect=_fake_git_status,
                )

            with git_status_ctx:
                sid = "ef012345-0000-0000-0000-000000000099"
                sdir = tmp / ".codex" / "sessions" / "2026" / "11" / "16"
                sdir.mkdir(parents=True)
                rollout = sdir / f"rollout-2026-{sid}.jsonl"
                rollout.write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": str(tmp)}})
                    + "\n"
                    + json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "先看下旧逻辑" + ("x" * 30000)}]}}})
                    + "\n"
                    + json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "AgentMessage", "content": [{"type": "text", "text": "旧逻辑已读完" + ("y" * 30000)}]}}})
                    + "\n",
                    encoding="utf-8",
                )
                _write_test_registry_entry(tmp, cli="codex", session_id=sid, jsonl_path=str(rollout), cwd=str(tmp))
                tracker = SessionTracker(home_dir=tmp, env=_win_base_subproc_env(), runtime_dir=tmp, proc_root=tmp / "empty_proc")
                snap = tracker.sync_session(window_title="codex [#ef012345]")
                assert snap is not None

                # Verify config parsing & validation for include_git_status and context_max_chars
                cfg_toml = tmp / "ctx.toml"
                cfg_toml.write_text(
                    "[refiner]\n"
                    'provider = "openai-compatible"\n'
                    'base_url = "http://127.0.0.1:8080/v1"\n'
                    'model = "qwen-local"\n'
                    "include_git_status = true\n"
                    "context_max_chars = 200000\n",
                    encoding="utf-8",
                )
                cfg_on, _ = load_config(config_path=cfg_toml, env={"HOME": str(tmp)}, home_dir=tmp)
                self.assertIs(cfg_on.refiner.include_git_status, True)
                self.assertEqual(cfg_on.refiner.context_max_chars, 200000)

                bad_ctx = tmp / "bad_ctx.toml"
                bad_ctx.write_text("[refiner]\ncontext_max_chars = -1\n", encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_config(config_path=bad_ctx, env={"HOME": str(tmp)}, home_dir=tmp)

                # OpenAI-compatible wire payload: strictly 1 system + 1 user message (zero consecutive user / assistant msgs)
                oai_reqs: list[HttpRequest] = []
                oai_ref = create_refiner(
                    cfg_on,
                    env={},
                    transport=lambda req: (
                        oai_reqs.append(req)
                        or HttpResponse(
                            200,
                            {"content-type": "application/json"},
                            json.dumps({"choices": [{"message": {"content": "修好的结果"}}]}).encode("utf-8"),
                        )
                    ),
                )
                oai_ref.refine("feature alpha 点 py 怎么样了？", session_key=snap.session_key, tracker=tracker)
                body_on = json.loads(oai_reqs[-1].body.decode("utf-8"))
                msgs_on = body_on["messages"]
                self.assertEqual([m["role"] for m in msgs_on], ["system", "user"])
                user_on = msgs_on[1]["content"]
                self.assertEqual(user_on.count('<session_reference_log read_only="true">'), 2)
                final_pos_on = user_on.index("<workspace_git_status")
                prefix_on = user_on[:final_pos_on]
                # git_status sits inside the final block right before <asr_draft_to_clean>, never in the leading 50K prefix!
                self.assertNotIn("feature_alpha.py", prefix_on)
                self.assertIn("<workspace_git_status", user_on[final_pos_on:])
                self.assertIn("feature_alpha.py", user_on[final_pos_on:])
                self.assertLess(
                    user_on.index("</workspace_git_status>"),
                    user_on.index("<asr_draft_to_clean>"),
                )
                self.assertLess(
                    user_on.index("</asr_draft_to_clean>"),
                    user_on.index("<task_reminder>"),
                )

                # Flip include_git_status=False -> leading prefix stays 100% byte-identical, git block omitted!
                cfg_off = Config(
                    refiner=RefinerConfig(
                        provider="openai-compatible",
                        base_url="http://127.0.0.1:8080/v1",
                        model="qwen-local",
                        include_git_status=False,
                        context_max_chars=200000,
                    )
                )
                oai_ref_off = create_refiner(
                    cfg_off,
                    env={},
                    transport=lambda req: (
                        oai_reqs.append(req)
                        or HttpResponse(
                            200,
                            {"content-type": "application/json"},
                            json.dumps({"choices": [{"message": {"content": "无 git 状态结果"}}]}).encode("utf-8"),
                        )
                    ),
                )
                oai_ref_off.refine("第二句提问？", session_key=snap.session_key, tracker=tracker)
                msgs_off = json.loads(oai_reqs[-1].body.decode("utf-8"))["messages"]
                self.assertEqual([m["role"] for m in msgs_off], ["system", "user"])
                user_off = msgs_off[1]["content"]
                self.assertEqual(prefix_on, user_off[: user_off.index("<asr_draft_to_clean>")])
                self.assertNotIn('<workspace_git_status read_only="true">', user_off)
                self.assertNotIn("</workspace_git_status>", user_off)
                self.assertNotIn("feature_alpha.py", user_off)

                # Gemini native wire payload uses 3-turn stateless implicit-cache layout when stable prefix blocks exist
                gem_reqs: list[HttpRequest] = []
                gem_env = {"GEMINI_API_KEY": "gem_boundary_" + ("z" * 16)}
                cfg_gem = Config(refiner=RefinerConfig(provider="gemini", include_git_status=True))
                gem_ref = create_refiner(
                    cfg_gem,
                    resolve_credentials(cfg_gem, gem_env),
                    env=gem_env,
                    transport=lambda req: (
                        gem_reqs.append(req)
                        or HttpResponse(
                            200,
                            {"content-type": "application/json"},
                            json.dumps({"candidates": [{"content": {"parts": [{"text": "gem boundary ok"}]}}]}).encode("utf-8"),
                        )
                    ),
                )
                gem_ref.refine("检查一下 feature alpha", session_key=snap.session_key, tracker=tracker)
                gem_body = json.loads(gem_reqs[-1].body.decode("utf-8"))
                self.assertEqual([c["role"] for c in gem_body["contents"]], ["user"])
                self.assertEqual(len(gem_body["contents"][0]["parts"]), 3)
                self.assertIn('<session_reference_log read_only="true">', gem_body["contents"][0]["parts"][0]["text"])
                self.assertIn('<session_reference_log read_only="true">', gem_body["contents"][0]["parts"][1]["text"])
                self.assertIn("<workspace_git_status", gem_body["contents"][0]["parts"][2]["text"])

                # 3. Stateless Responses wire layout: N developer <session_reference_log> items + 1 trailing user draft+git item,
                #    plus safe concurrent same-session execution!
                srv_ov = _LocalResponsesServer()
                ref_ov = OpenAIResponsesRefiner(
                    Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv_ov.base_url, include_git_status=True, timeout_sec=5.0)),
                    env={"HOME": str(tmp), "OPENAI_API_KEY": "sk-unit-dummy-000001"},
                )
                try:
                    r_wire = ref_ov.refine("检查多块 developer 布局", session_key=snap.session_key, tracker=tracker)
                    self.assertEqual(r_wire.used_fallback, "")
                    w_body = srv_ov.requests[-1]["body"]
                    assert isinstance(w_body, dict)
                    w_in = w_body["input"]
                    self.assertEqual([it["role"] for it in w_in], ["developer", "developer", "user"])
                    self.assertNotIn("feature_alpha.py", w_in[0]["content"][0]["text"])
                    self.assertNotIn("feature_alpha.py", w_in[1]["content"][0]["text"])
                    self.assertIn("<workspace_git_status", w_in[2]["content"][0]["text"])
                    self.assertIn("feature_alpha.py", w_in[2]["content"][0]["text"])
                    self.assertLess(
                        w_in[2]["content"][0]["text"].index("</workspace_git_status>"),
                        w_in[2]["content"][0]["text"].index("<asr_draft_to_clean>"),
                    )

                    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                        fa = pool.submit(ref_ov.refine, "同会话并发A", session_key="sess-same")
                        fb = pool.submit(ref_ov.refine, "同会话并发B", session_key="sess-same")
                        ra, rb = fa.result(timeout=5.0), fb.result(timeout=5.0)
                    self.assertTrue(ra.text.endswith(":同会话并发A"))
                    self.assertTrue(rb.text.endswith(":同会话并发B"))
                finally:
                    ref_ov.close()
                    srv_ov.close()

    def test_refiner_general_mode_strips_code_context_and_switches_prompt(self) -> None:
        import subprocess
        from agent_voice_input.prompts import CODEX_NO_TOOLS_NOTE
        from agent_voice_input.prompts import REFINER_GENERAL_SYSTEM_PROMPT, REFINER_SYSTEM_PROMPT
        from agent_voice_input.refiner_core import resolve_refiner_prompt
        from agent_voice_input.workspace_ctx import SessionMatch

        expected_agent = f"{REFINER_SYSTEM_PROMPT}{CODEX_NO_TOOLS_NOTE}"
        expected_general = f"{REFINER_GENERAL_SYSTEM_PROMPT}{CODEX_NO_TOOLS_NOTE}"
        self.assertEqual(resolve_refiner_prompt(None, mode="agent"), expected_agent)
        self.assertEqual(resolve_refiner_prompt(None, mode="general"), expected_general)
        self.assertNotEqual(REFINER_SYSTEM_PROMPT, REFINER_GENERAL_SYSTEM_PROMPT)
        self.assertIn("Mode: general text input", REFINER_GENERAL_SYSTEM_PROMPT)
        # User extra_instructions appends safely after the mode-appropriate built-in prompt
        cfg_custom = Config(refiner=RefinerConfig(extra_instructions=("Keep replies concise",)))
        gen_with_extra = resolve_refiner_prompt(cfg_custom, mode="general")
        self.assertTrue(gen_with_extra.startswith(REFINER_GENERAL_SYSTEM_PROMPT))
        self.assertIn("- Keep replies concise", gen_with_extra)

        with tempfile.TemporaryDirectory() as td, _isolated_git_os_environ():
            tmp = Path(td)
            if shutil.which("git"):
                subprocess.run(["git", "init", "-q"], cwd=str(tmp), env=_isolated_git_env(tmp), check=True)
            (tmp / "secret_repo_module.py").write_text("x = 1\n", encoding="utf-8")
            jpath = tmp / "rollout-gen.jsonl"
            jpath.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "session_meta", "payload": {"id": "gen-1", "source": "cli", "cwd": str(tmp)}}),
                        json.dumps(
                            {
                                "type": "event_msg",
                                "payload": {
                                    "type": "item_completed",
                                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": "讨论 SessionTracker 代码"}]},
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            tracker = SessionTracker(home_dir=tmp, runtime_dir=tmp / "rt", proc_root=tmp / "no_proc")
            snap = tracker.sync_session(
                match=SessionMatch(cli="codex", session_id="gen-1", jsonl_path=str(jpath), cwd=str(tmp), matched_by="test")
            )
            assert snap is not None

            # 1. OpenAICompatibleRefiner in general mode
            oai_reqs: list[HttpRequest] = []
            oai_ref = create_refiner(
                Config(refiner=RefinerConfig(provider="openai-compatible", base_url="http://127.0.0.1:8080/v1", model="qwen-local")),
                env={},
                transport=lambda req: (
                    oai_reqs.append(req)
                    or HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"choices": [{"message": {"content": "周末约饭结果"}}]}).encode("utf-8"),
                    )
                ),
            )
            oai_res = oai_ref.refine(
                "周末一起吃饭吧",
                session_key=snap.session_key,
                tracker=tracker,
                fallback_context="FALLBACK_LEAK",
                mode="general",
            )
            self.assertEqual(oai_res.context_chunks, 0)
            self.assertEqual(oai_res.context_chars, 0)
            from agent_voice_input.prompts import INLINE_HOTWORDS_SYSTEM_ADDENDUM

            expected_general_cfg = f"{expected_general}{INLINE_HOTWORDS_SYSTEM_ADDENDUM}"
            oai_body = json.loads(oai_reqs[-1].body.decode("utf-8"))
            self.assertEqual(oai_body["messages"][0]["content"], expected_general_cfg)
            oai_user = oai_body["messages"][1]["content"]
            self.assertNotIn('read_only="true"', oai_user)
            self.assertNotIn("</session_reference_log>", oai_user)
            self.assertNotIn("</workspace_git_status>", oai_user)
            self.assertNotIn("SessionTracker", oai_user)
            self.assertNotIn("secret_repo_module.py", oai_user)
            self.assertNotIn("FALLBACK_LEAK", oai_user)

            # 2. GeminiRefiner in general mode
            gem_reqs: list[HttpRequest] = []
            gem_env = {"GEMINI_API_KEY": "gem_gen_" + ("z" * 16)}
            cfg_gem = Config(refiner=RefinerConfig(provider="gemini"))
            gem_ref = create_refiner(
                cfg_gem,
                resolve_credentials(cfg_gem, gem_env),
                env=gem_env,
                transport=lambda req: (
                    gem_reqs.append(req)
                    or HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"candidates": [{"content": {"parts": [{"text": "gem general ok"}]}}]}).encode("utf-8"),
                    )
                ),
            )
            gem_ref.refine("周末一起吃饭吧", session_key=snap.session_key, tracker=tracker, mode="general")
            gem_body = json.loads(gem_reqs[-1].body.decode("utf-8"))
            self.assertEqual(gem_body["systemInstruction"]["parts"][0]["text"], expected_general_cfg)
            gem_txt = json.dumps(gem_body["contents"], ensure_ascii=False)
            self.assertNotIn("</session_reference_log>", gem_txt)
            self.assertNotIn("</workspace_git_status>", gem_txt)
            self.assertNotIn("secret_repo_module.py", gem_txt)

            # 3. OpenAIResponsesRefiner (/responses) + run_pipeline_once in general mode
            srv_gen = _LocalResponsesServer()
            env_gen = {"HOME": str(tmp), "OPENAI_API_KEY": "sk-gen-mode-1234"}
            ref_gen = OpenAIResponsesRefiner(
                Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv_gen.base_url, timeout_sec=5.0)),
                env=env_gen,
            )
            seen_asr_hw: list[list[str]] = []

            class _SpyAsr:
                provider_name = "dashscope"

                def transcribe(self, wav_bytes: bytes, context: object = None, **_kw: object) -> AsrResult:
                    hw = list(getattr(context, "hotwords", ()))
                    seen_asr_hw.append(hw)
                    return AsrResult(text="今天天气真好", provider="dashscope", model="qwen3-asr-flash", latency_ms=20)

            try:
                pipe_gen = run_pipeline_once(
                    _voiced_wav(),
                    cfg=Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv_gen.base_url)),
                    tracker=tracker,
                    asr_provider=_SpyAsr(),
                    refiner=ref_gen,
                    window_title_override="[codex:#gen-1]",
                    dry_run=True,
                    env=env_gen,
                    mode="general",
                )
                self.assertTrue(pipe_gen.ok)
                self.assertIsNone(pipe_gen.session)
                self.assertEqual(seen_asr_hw, [[]])
                gen_req = srv_gen.requests[-1]["body"]
                assert isinstance(gen_req, dict)
                self.assertIn("Mode: general text input", gen_req["instructions"])
                self.assertEqual(len(gen_req["input"]), 1)
                self.assertEqual(gen_req["input"][0]["role"], "user")
                only_txt = gen_req["input"][0]["content"][0]["text"]
                self.assertNotIn("</session_reference_log>", only_txt)
                self.assertNotIn("</workspace_git_status>", only_txt)
            finally:
                ref_gen.close()
                srv_gen.close()

    def test_gpt_anti_compression_scope_across_responses_chatgpt_and_gemini(self) -> None:
        from agent_voice_input.config import GeneralHistoryConfig
        from agent_voice_input.openai_oauth import REQUIRED_SCOPE, STORE_FILENAME, STORE_VERSION
        from agent_voice_input.prompts import (
            AGENT_MODE_GUIDANCE,
            GPT_ANTI_COMPRESSION_ADDENDUM,
            REFINER_GENERAL_HISTORY_SYSTEM_PROMPT,
            REFINER_GENERAL_SYSTEM_PROMPT,
            REFINER_SYSTEM_PROMPT,
        )
        from agent_voice_input.refiner_core import resolve_refiner_prompt

        self.assertIn("点 harness -> .harness, 斜杠 compact -> /compact, --force", AGENT_MODE_GUIDANCE)
        for shared_prompt in (
            REFINER_SYSTEM_PROMPT,
            REFINER_GENERAL_SYSTEM_PROMPT,
            REFINER_GENERAL_HISTORY_SYSTEM_PROMPT,
        ):
            self.assertNotIn(GPT_ANTI_COMPRESSION_ADDENDUM, shared_prompt)

        sse_ok = (
            'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"精修完成"}\n\n'
            'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed"}}\n\n'
        ).encode("utf-8")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 1. OpenAIResponsesRefiner (both API-key openai and official ChatGPT OAuth)
            auth_dir = tmp / ".agent-voice-input" / "auth"
            auth_dir.mkdir(parents=True, exist_ok=True)
            harden_private_path(auth_dir, mode=0o700, is_dir=True)
            now = int(time.time())
            store_file = auth_dir / STORE_FILENAME
            store_file.write_text(
                json.dumps(
                    {
                        "version": STORE_VERSION,
                        "active_profile": "default",
                        "profiles": {
                            "default": {
                                "client_id": "oaiapp_prompt_scope_test",
                                "ext_agent_host_id": "urn:uuid:11111111-2222-3333-4444-555555555555",
                                "status": "connected",
                                "access_token": "oauth-tok-prompt-scope",
                                "refresh_token": "oauth-ref-prompt-scope",
                                "token_type": "Bearer",
                                "scope": f"openid profile email offline_access {REQUIRED_SCOPE}",
                                "expires_at": now + 3600,
                                "earliest_refresh_at": now + 1800,
                                "obtained_at": now,
                                "refreshed_at": now,
                                "account_sub": "sub-prompt-scope",
                                "account_email": "user@example.test",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            harden_private_path(store_file, mode=0o600, is_dir=False)

            for prov, extra_env, extra_kwargs in (
                ("openai", {"HOME": str(tmp), "OPENAI_API_KEY": "sk-resp-scope-0001"}, {}),
                ("chatgpt", {"HOME": str(tmp)}, {"auth_dir": auth_dir}),
            ):
                seen_bodies: list[dict[str, object]] = []

                def _capture_sse(req: HttpRequest, _bag: list[dict[str, object]] = seen_bodies) -> HttpResponse:
                    _bag.append(json.loads(req.body.decode("utf-8")))
                    return HttpResponse(200, {"content-type": "text/event-stream"}, sse_ok)

                cfg = Config(
                    refiner=RefinerConfig(
                        provider=prov,
                        general_history=GeneralHistoryConfig(enabled=True, scope="global"),
                    )
                )
                ref = OpenAIResponsesRefiner(cfg, env=extra_env, transport=_capture_sse, **extra_kwargs)
                try:
                    self.assertEqual(ref.refine("看下点 harness 目录", mode="agent").used_fallback, "")
                    self.assertEqual(ref.refine("明天中午吃面", mode="general").used_fallback, "")
                    self.assertEqual(
                        ref.refine(
                            "把菜单发给我",
                            mode="general",
                            general_history=("[12-16 12:00 Notes] 明天中午吃面",),
                        ).used_fallback,
                        "",
                    )
                finally:
                    ref.close()

                self.assertEqual(len(seen_bodies), 3, prov)
                inst_agent = str(seen_bodies[0]["instructions"])
                inst_gen_plain = str(seen_bodies[1]["instructions"])
                inst_gen_hist = str(seen_bodies[2]["instructions"])

                self.assertEqual(
                    inst_agent,
                    f"{resolve_refiner_prompt(cfg, mode='agent')}{GPT_ANTI_COMPRESSION_ADDENDUM}",
                    prov,
                )
                self.assertIn("点 harness -> .harness", inst_agent, prov)
                self.assertEqual(
                    inst_gen_plain,
                    resolve_refiner_prompt(cfg, mode="general", has_personal_history=False),
                    prov,
                )
                self.assertNotIn(GPT_ANTI_COMPRESSION_ADDENDUM, inst_gen_plain, prov)
                self.assertEqual(
                    inst_gen_hist,
                    resolve_refiner_prompt(cfg, mode="general", has_personal_history=True),
                    prov,
                )
                self.assertIn("<personal_dictation_log>", inst_gen_hist, prov)
                self.assertNotIn(GPT_ANTI_COMPRESSION_ADDENDUM, inst_gen_hist, prov)

            # 2. GeminiRefiner and OpenAICompatibleRefiner never mount GPT_ANTI_COMPRESSION_ADDENDUM
            gem_bodies: list[dict[str, object]] = []
            gem_env = {"GEMINI_API_KEY": "gem_scope_" + ("x" * 16)}
            cfg_gem = Config(refiner=RefinerConfig(provider="gemini"))
            gem_ref = create_refiner(
                cfg_gem,
                resolve_credentials(cfg_gem, gem_env),
                env=gem_env,
                transport=lambda req: (
                    gem_bodies.append(json.loads(req.body.decode("utf-8")))
                    or HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"candidates": [{"content": {"parts": [{"text": "gem ok"}]}}]}).encode("utf-8"),
                    )
                ),
            )
            gem_ref.refine("看下点 harness", mode="agent")
            gem_ref.refine("今天天气不错", mode="general")
            self.assertEqual(len(gem_bodies), 2)
            gem_agent_sys = gem_bodies[0]["systemInstruction"]["parts"][0]["text"]  # type: ignore[index]
            gem_gen_sys = gem_bodies[1]["systemInstruction"]["parts"][0]["text"]  # type: ignore[index]
            self.assertIn("点 harness -> .harness", gem_agent_sys)
            self.assertNotIn(GPT_ANTI_COMPRESSION_ADDENDUM, gem_agent_sys)
            self.assertNotIn(GPT_ANTI_COMPRESSION_ADDENDUM, gem_gen_sys)

            compat_bodies: list[dict[str, object]] = []
            compat_ref = create_refiner(
                Config(
                    refiner=RefinerConfig(
                        provider="openai-compatible",
                        base_url="http://127.0.0.1:8080/v1",
                        model="qwen-local",
                    )
                ),
                env={},
                transport=lambda req: (
                    compat_bodies.append(json.loads(req.body.decode("utf-8")))
                    or HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"choices": [{"message": {"content": "compat ok"}}]}).encode("utf-8"),
                    )
                ),
            )
            compat_ref.refine("看下点 harness", mode="agent")
            compat_sys = compat_bodies[0]["messages"][0]["content"]  # type: ignore[index]
            self.assertIn("点 harness -> .harness", compat_sys)
            self.assertNotIn(GPT_ANTI_COMPRESSION_ADDENDUM, compat_sys)

    def test_responses_parallel_asr_socket_prewarm_and_hermetic_oauth_dir(self) -> None:
        from agent_voice_input.config import resolve_oauth_auth_dir

        # Hermetic empty env={} MUST NEVER leak into host HOME!
        self.assertIsNone(resolve_oauth_auth_dir({}))

        with contextlib.ExitStack() as stack:
            td = stack.enter_context(tempfile.TemporaryDirectory())
            stack.enter_context(win_live_registry_pid_context())
            tmp = Path(td)
            home_p = tmp / "home"
            env_p = {"HOME": str(home_p), "OPENAI_API_KEY": "sk-unit-dummy-000001"}
            agy_cid = "fedcba98-0000-4000-8000-000000000001"
            agy_pres = home_p / ".gemini" / "antigravity-cli" / "presence"
            agy_pres.mkdir(parents=True)
            if os.name != "nt":
                import fcntl

                agy_lock_fd = os.open(str(agy_pres / f"{agy_cid}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
                stack.callback(os.close, agy_lock_fd)
                fcntl.flock(agy_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                (agy_pres / f"{agy_cid}.lock").write_bytes(b"")
            agy_logs = home_p / ".gemini" / "antigravity-cli" / "brain" / agy_cid / ".system_generated" / "logs"
            agy_logs.mkdir(parents=True)
            agy_file = agy_logs / "transcript_full.jsonl"
            agy_file.write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\n预热会话\n</USER_REQUEST>"}) + "\n",
                encoding="utf-8",
            )
            rt_pre = tmp / "rt_pre"
            rt_pre.mkdir(mode=0o700)
            _write_test_registry_entry(rt_pre, cli="agy", session_id=agy_cid, jsonl_path=str(agy_file), cwd=str(tmp))
            tracker = SessionTracker(home_dir=home_p, runtime_dir=rt_pre, proc_root=None)

            srv_pre = _LocalResponsesServer()
            stack.callback(srv_pre.close)
            cfg_pre = Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv_pre.base_url, timeout_sec=5.0))
            ref_pre = OpenAIResponsesRefiner(cfg_pre, env=env_p)
            stack.callback(ref_pre.close)
            saw_tcp_prewarm_during_asr = [False]

            class _SlowInspectAsr(BaseAsrProvider):
                provider_name = "dashscope"

                def __init__(self) -> None:
                    pass

                def transcribe(self, wav_bytes: bytes, context: object = None, *, is_cancelled: object = None, **_kw: object) -> AsrResult:
                    deadline_w = time.monotonic() + 3.0
                    while time.monotonic() < deadline_w:
                        # Verify prepare_session() connected TCP socket BEFORE any HTTP request is sent!
                        if srv_pre.accepted_conns >= 1 and len(srv_pre.requests) == 0:
                            saw_tcp_prewarm_during_asr[0] = True
                            break
                        time.sleep(0.01)
                    return AsrResult(text="并行预热语音草稿", provider="dashscope", model="qwen3-asr-flash", latency_ms=80)

            pipe_res = run_pipeline_once(
                _voiced_wav(),
                cfg=cfg_pre,
                tracker=tracker,
                asr_provider=_SlowInspectAsr(),
                refiner=ref_pre,
                window_title_override="[agy:#fedcba98]",
                dry_run=True,
                env={"HOME": str(home_p)},
            )
            self.assertTrue(pipe_res.ok)
            self.assertTrue(saw_tcp_prewarm_during_asr[0])
            self.assertEqual(pipe_res.final_text, "CLEAN#1:并行预热语音草稿")
            # Only 1 TCP connection total (reused from prepare_session prewarm)!
            self.assertEqual(srv_pre.accepted_conns, 1)
            # Windows time.monotonic() (GetTickCount64) has 15.625ms tick granularity;
            # allow multi-tick CI jitter while staying well below the 250ms cold-init threshold.
            self.assertLessEqual(pipe_res.refined.init_ms if pipe_res.refined else 999, 80)

    def test_pipeline_forwards_ui_language_to_builtin_hotword_filter(self) -> None:
        from agent_voice_input.config import AsrConfig, UiConfig

        seen_hotwords: list[list[str]] = []

        class _CaptureAsr:
            provider_name = "dashscope"

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **kw) -> AsrResult:
                seen_hotwords.append(list(context.hotwords) if context is not None else [])
                return AsrResult(text="hello", provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        class _PassRefiner:
            def refine(self, asr_res: Any, **kw) -> RefinerResult:
                txt = asr_res.text if isinstance(asr_res, AsrResult) else str(asr_res)
                return RefinerResult(text=txt, provider="none", model="none", latency_ms=1)

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hw_file = root / "home" / ".agent-voice-input" / "hotwords" / "personal.txt"
            hw_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            hw_file.write_text("自定义术语\n", encoding="utf-8")
            env_en = {"HOME": str(root / "home"), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(root / "rt"), "LANG": "en_US.UTF-8"}
            env_zh = {**env_en, "LANG": "zh_CN.UTF-8"}
            voiced = _voiced_wav()

            for lang, cur_env in (("en", env_en), ("auto", env_en), ("auto", env_zh), ("zh", env_en)):
                cfg = Config(
                    asr=AsrConfig(),
                    ui=UiConfig(language=lang),
                )
                res = run_pipeline_once(
                    voiced,
                    cfg=cfg,
                    asr_provider=_CaptureAsr(),
                    refiner=_PassRefiner(),  # type: ignore[arg-type]
                    origin_window=ForegroundWindow(1, "WindowsTerminal.exe", "bash"),
                    mode="agent",
                    dry_run=True,
                    env=cur_env,
                )
                self.assertTrue(res.ok)

        hw_en, hw_auto_en, hw_auto_zh, hw_zh = seen_hotwords
        for hw_non_cjk in (hw_en, hw_auto_en):
            self.assertIn("自定义术语", hw_non_cjk)
            self.assertIn("Codex", hw_non_cjk)
            self.assertIn("Claude Code", hw_non_cjk)
            self.assertNotIn("豆包", hw_non_cjk)
        for hw_cjk in (hw_auto_zh, hw_zh):
            self.assertIn("自定义术语", hw_cjk)
            self.assertIn("Codex", hw_cjk)
            self.assertIn("Claude Code", hw_cjk)
            self.assertIn("豆包", hw_cjk)


class ObservabilityAndDiagLogTests(unittest.TestCase):
    def test_refiner_token_usage_extraction_and_none_vs_zero_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)

            def usage_responder(handler, rec) -> None:
                n = int(rec["seq"])
                if n == 1:
                    # Omitted input_tokens_details / output_tokens_details -> normalized to 0 when input/output present
                    _LocalResponsesServer.send_sse_200(
                        handler,
                        _sse_completed_frames(["OUT-1"], usage={"input_tokens": 4200, "output_tokens": 28}),
                    )
                elif n == 2:
                    _LocalResponsesServer.send_sse_200(
                        handler,
                        _sse_completed_frames(
                            [],
                            output_only="OUT-2",
                            usage={
                                "input_tokens": 4210,
                                "input_tokens_details": {"cached_tokens": 4096},
                                "output_tokens": 31,
                                "output_tokens_details": {"reasoning_tokens": 12},
                            },
                        ),
                    )
                else:
                    _LocalResponsesServer.send_sse_200(handler, _sse_completed_frames(["OUT-3"], usage=None))

            srv_u = _LocalResponsesServer(responder=usage_responder)
            cfg_resp_u = Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv_u.base_url, timeout_sec=5.0))
            ref_codex = OpenAIResponsesRefiner(cfg_resp_u, env={"HOME": str(tmp), "OPENAI_API_KEY": "sk-usage-test-1234"})
            try:
                c1 = ref_codex.refine("第一轮冷启动", session_key="agy:u1", fallback_context="ctx_alpha")
                self.assertEqual(c1.text, "OUT-1")
                self.assertEqual((c1.input_tokens, c1.cached_input_tokens, c1.output_tokens, c1.reasoning_tokens), (4200, 0, 28, 0))
                self.assertIsNotNone(c1.cached_input_tokens)
                self.assertGreaterEqual(c1.init_ms, 0)
                self.assertEqual(c1.context_chunks, 1)
                self.assertGreater(c1.context_chars, 0)

                c2 = ref_codex.refine("第二轮热命中", session_key="agy:u1", fallback_context="ctx_alpha")
                self.assertEqual(c2.text, "OUT-2")
                self.assertEqual((c2.input_tokens, c2.cached_input_tokens, c2.output_tokens, c2.reasoning_tokens), (4210, 4096, 31, 12))

                c3 = ref_codex.refine("第三轮无通知上报", session_key="agy:u1", fallback_context="ctx_alpha")
                self.assertEqual(c3.text, "OUT-3")
                self.assertEqual((c3.input_tokens, c3.cached_input_tokens, c3.output_tokens, c3.reasoning_tokens), (None, None, None, None))
            finally:
                ref_codex.close()
                srv_u.close()

            # OpenAICompatibleRefiner: OpenAI details (0 vs hit), DeepSeek cache hit, and omitted details -> None
            oai_payloads = [
                {
                    "choices": [{"message": {"content": "oai-miss"}}],
                    "usage": {
                        "prompt_tokens": 2048,
                        "completion_tokens": 19,
                        "prompt_tokens_details": {"cached_tokens": 0},
                        "completion_tokens_details": {"reasoning_tokens": 0},
                    },
                },
                {
                    "choices": [{"message": {"content": "deepseek-hit"}}],
                    "usage": {
                        "prompt_cache_hit_tokens": 1920,
                        "prompt_cache_miss_tokens": 140,
                        "completion_tokens": 22,
                        "completion_tokens_details": {"reasoning_tokens": 64},
                    },
                },
                {
                    "choices": [{"message": {"content": "bare-gateway"}}],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 15},
                },
            ]
            oai_idx = [0]

            def oai_tx(_req: HttpRequest) -> HttpResponse:
                body = oai_payloads[oai_idx[0]]
                oai_idx[0] += 1
                return HttpResponse(200, {"content-type": "application/json"}, json.dumps(body).encode("utf-8"))

            cfg_oai = Config(
                refiner=RefinerConfig(
                    provider="openai-compatible",
                    base_url="http://127.0.0.1:8000/v1",
                    model="local-ds",
                )
            )
            ref_oai = OpenAICompatibleRefiner(cfg_oai, env={}, transport=oai_tx)
            o1 = ref_oai.refine("测试一", fallback_context="ctx_block")
            self.assertEqual((o1.input_tokens, o1.cached_input_tokens, o1.output_tokens, o1.reasoning_tokens), (2048, 0, 19, 0))
            o2 = ref_oai.refine("测试二", fallback_context="ctx_block")
            self.assertEqual((o2.input_tokens, o2.cached_input_tokens, o2.output_tokens, o2.reasoning_tokens), (2060, 1920, 22, 64))
            o3 = ref_oai.refine("测试三")
            self.assertEqual((o3.input_tokens, o3.cached_input_tokens, o3.output_tokens, o3.reasoning_tokens), (500, None, 15, None))
            self.assertEqual((o3.context_chunks, o3.context_chars), (0, 0))

            # GeminiRefiner: omitted cachedContentTokenCount -> 0 when promptTokenCount exists; absent usageMetadata -> None
            gem_payloads = [
                {
                    "candidates": [{"content": {"parts": [{"text": "gem-0"}]}}],
                    "usageMetadata": {"promptTokenCount": 3100, "candidatesTokenCount": 25},
                },
                {
                    "candidates": [{"content": {"parts": [{"text": "gem-hit"}]}}],
                    "usageMetadata": {
                        "promptTokenCount": 3120,
                        "cachedContentTokenCount": 2980,
                        "candidatesTokenCount": 27,
                        "thoughtsTokenCount": 48,
                    },
                },
                {"candidates": [{"content": {"parts": [{"text": "gem-none"}]}}]},
            ]
            gem_idx = [0]
            gem_env = {"GEMINI_API_KEY": "gem_usage_" + ("a" * 16)}
            cfg_gem = Config(refiner=RefinerConfig(provider="gemini"))
            ref_gem = GeminiRefiner(
                cfg_gem,
                resolve_credentials(cfg_gem, gem_env),
                env=gem_env,
                transport=lambda _r: (
                    gem_idx.__setitem__(0, gem_idx[0] + 1),
                    HttpResponse(200, {"content-type": "application/json"}, json.dumps(gem_payloads[gem_idx[0] - 1]).encode("utf-8")),
                )[1],
            )
            g1 = ref_gem.refine("g1")
            self.assertEqual((g1.input_tokens, g1.cached_input_tokens, g1.output_tokens, g1.reasoning_tokens), (3100, 0, 25, None))
            g2 = ref_gem.refine("g2")
            self.assertEqual((g2.input_tokens, g2.cached_input_tokens, g2.output_tokens, g2.reasoning_tokens), (3120, 2980, 27, 48))
            g3 = ref_gem.refine("g3")
            self.assertEqual((g3.input_tokens, g3.cached_input_tokens, g3.output_tokens, g3.reasoning_tokens), (None, None, None, None))

    def test_daemon_telemetry_jsonl_permissions_256kb_atomic_trim_and_zero_plaintext(self) -> None:
        import stat
        from agent_voice_input.daemon import DIAG_MAX_BYTES, append_diag_record, read_diag_history
        from agent_voice_input.refiner_core import BaseRefiner

        secret_speech = "PRIVATE_USER_SPEECH_UTTERANCE_8821"
        secret_refined = "PRIVATE_REFINED_RESULT_TEXT_7732"
        secret_dialog = "PRIVATE_SESSION_CONTEXT_BODY_6643"
        secret_api_key = "sk-private-secret-" + ("z" * 18)

        class _InstrumentedRefiner(BaseRefiner):
            provider_name = "codex"

            def refine(self, asr_input, *, session_key="", tracker=None, fallback_context="", is_cancelled=None, **_kw: object):
                return RefinerResult(
                    text=secret_refined,
                    provider="codex",
                    model="gpt-6-luna",
                    latency_ms=85,
                    warning=f"minor warn key={secret_api_key}",
                    input_tokens=8192,
                    cached_input_tokens=7680,
                    output_tokens=36,
                    reasoning_tokens=0,
                    init_ms=4,
                    context_chars=12345,
                    context_chunks=2,
                )

        with tempfile.TemporaryDirectory() as td, win_live_registry_pid_context():
            tmp = Path(td)
            rt = tmp / "rt"
            sid = "99887766-0000-4000-8000-000000000099"
            sdir = tmp / "home" / ".codex" / "sessions" / "2026" / "11" / "17"
            sdir.mkdir(parents=True)
            rollout = sdir / f"rollout-2026-{sid}.jsonl"
            rollout.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": sid, "source": "cli", "cwd": ""}})
                + "\n"
                + json.dumps({"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": secret_dialog}]}}})
                + "\n",
                encoding="utf-8",
            )
            rt.mkdir(parents=True, mode=0o700)
            _write_test_registry_entry(rt, cli="codex", session_id=sid, jsonl_path=str(rollout), cwd="")
            env = {"OPENAI_API_KEY": secret_api_key, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}
            cfg = Config(refiner=RefinerConfig(provider="codex"))
            plat = _FakePlatform()
            plat.fg = ForegroundWindow(hwnd=101, process="WindowsTerminal", title=f"codex [#{sid[:8]}]")
            tracker = SessionTracker(home_dir=tmp / "home", env=env, runtime_dir=rt, proc_root=tmp / "no_proc")
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr(secret_speech),
                refiner=_InstrumentedRefiner(),
                tracker=tracker,
                paste_settle_sec=0.0,
            )
            try:
                for i in range(25):
                    daemon._last_trigger_ts = -1e9
                    daemon.handle_trigger("toggle")
                    daemon._last_trigger_ts = -1e9
                    r_stop = daemon.handle_trigger("toggle")
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r_stop["seq_id"]:
                        time.sleep(0.01)

                self.assertEqual(len(daemon.recent_results), 20)
                self.assertEqual(daemon.recent_results[0]["seq_id"], 6)
                self.assertEqual(daemon.recent_results[-1]["seq_id"], 25)

                lr = daemon.last_result
                for required_num_key in (
                    "asr_ms",
                    "refine_init_ms",
                    "refine_ms",
                    "deliver_ms",
                    "total_ms",
                    "ctx_chars",
                    "ctx_chunks",
                    "input_tokens",
                    "cached_input_tokens",
                    "output_tokens",
                    "reasoning_tokens",
                ):
                    self.assertIsInstance(lr[required_num_key], int, required_num_key)
                self.assertEqual(lr["asr_provider"], "dashscope")
                self.assertEqual(lr["refiner_provider"], "codex")
                self.assertEqual((lr["ctx_chars"], lr["ctx_chunks"]), (12345, 2))
                self.assertEqual((lr["input_tokens"], lr["cached_input_tokens"], lr["output_tokens"], lr["reasoning_tokens"]), (8192, 7680, 36, 0))

                tpath = rt / "diag.jsonl"
                self.assertTrue(tpath.is_file())
                assert_private_file_mode(self, tpath, 0o600, allow_inherited_from_private_parent=True)
                raw_diag = tpath.read_text(encoding="utf-8")
                combined_dump = json.dumps(
                    {"last": lr, "recent": list(daemon.recent_results)},
                    ensure_ascii=False,
                ) + "\n" + raw_diag
                for forbidden in (secret_speech, secret_refined, secret_dialog, secret_api_key):
                    self.assertNotIn(forbidden, combined_dump)
                self.assertIn("[REDACTED]", combined_dump)
            finally:
                daemon.close()

            # Default DIAG_MAX_BYTES is 10 MB; verify atomic 0600 80%-tail truncation using max_bytes override
            self.assertEqual(DIAG_MAX_BYTES, 10 * 1024 * 1024)
            trim_cap = 256 * 1024
            rt_trim = tmp / "rt_trim"
            rt_trim.mkdir(mode=0o700)
            for seq in range(1, 900):
                append_diag_record(
                    rt_trim,
                    {
                        "ts": 1700000000.0 + seq * 0.01,
                        "seq_id": seq,
                        "ok": True,
                        "asr_provider": "dashscope",
                        "refiner_provider": "codex",
                        "asr_ms": 300,
                        "refine_init_ms": 0,
                        "refine_ms": 400,
                        "deliver_ms": 20,
                        "total_ms": 720,
                        "ctx_chars": 150000,
                        "ctx_chunks": 3,
                        "input_tokens": 42000,
                        "cached_input_tokens": 41500,
                        "output_tokens": 40,
                        "reasoning_tokens": 0,
                        "pad": "x" * 180,
                    },
                    max_bytes=trim_cap,
                )
            trim_file = rt_trim / "diag.jsonl"
            st_trim = trim_file.stat()
            self.assertLessEqual(st_trim.st_size, trim_cap)
            # 80% tail retention (~204 KB) minus at most one split line, plus subsequent appends up to trim_cap
            self.assertGreater(st_trim.st_size, int(trim_cap * 0.75))
            assert_private_file_mode(self, trim_file, 0o600)
            self.assertEqual([p.name for p in rt_trim.iterdir() if ".tmp" in p.name], [])

            raw_lines = trim_file.read_bytes().splitlines()
            self.assertGreater(len(raw_lines), 100)
            parsed_trimmed = [json.loads(ln.decode("utf-8")) for ln in raw_lines]
            self.assertEqual(parsed_trimmed[-1]["seq_id"], 899)
            self.assertGreater(parsed_trimmed[0]["seq_id"], 1)
            self.assertEqual(
                [r["seq_id"] for r in read_diag_history(rt_trim, limit=3)],
                [897, 898, 899],
            )

    def test_diag_jsonl_80pct_trim_and_backward_chunked_tail_reader(self) -> None:
        import os as _os
        import stat
        from unittest import mock
        from agent_voice_input import control_ipc as ipc_mod
        from agent_voice_input.control_ipc import (
            DIAG_MAX_BYTES,
            append_diag_record,
            read_diag_history,
        )

        self.assertEqual(DIAG_MAX_BYTES, 10 * 1024 * 1024)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Exact 80% trim check with small max_bytes
            rt_small = root / "rt_small"
            rt_small.mkdir(mode=0o700)
            small_cap = 10_000
            line_sample = json.dumps({"seq_id": 100, "ok": True, "pad": "a" * 60}, separators=(",", ":")) + "\n"
            line_len = len(line_sample.encode("utf-8"))
            # Push just past small_cap to trigger a single trim
            n_writes = (small_cap // line_len) + 2
            for seq in range(1, n_writes + 1):
                append_diag_record(
                    rt_small,
                    {"seq_id": seq, "ok": True, "pad": "a" * 60},
                    max_bytes=small_cap,
                )
            small_diag = rt_small / "diag.jsonl"
            sz = small_diag.stat().st_size
            assert_private_file_mode(self, small_diag, 0o600)
            self.assertLessEqual(sz, (small_cap * 4) // 5)
            self.assertGreater(sz, (small_cap * 4) // 5 - line_len * 2)
            rows_small = read_diag_history(rt_small, limit=500)
            self.assertEqual(rows_small[-1]["seq_id"], n_writes)
            self.assertGreater(rows_small[0]["seq_id"], 1)

            # 2. limit <= 0 returns [] immediately
            self.assertEqual(read_diag_history(rt_small, limit=0), [])
            self.assertEqual(read_diag_history(rt_small, limit=-5), [])

            # 3. Cross-chunk UTF-8 multi-byte character split + bad JSON & non-dict skipping
            rt_utf8 = root / "rt_utf8"
            rt_utf8.mkdir(mode=0o700)
            diag_utf8 = rt_utf8 / "diag.jsonl"
            chunks: list[bytes] = []
            # Build earlier valid records with multi-byte UTF-8 ("中文测试🚀")
            for seq in range(1, 200):
                rec = {"seq_id": seq, "ok": True, "tag": f"中文测试🚀_{seq:03d}_" + ("字" * 40)}
                chunks.append((json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
            # Deliberately place a UTF-8 record right across the 64 KiB boundary from EOF,
            # followed by corrupt/non-dict lines totaling ~64 KiB so read_diag_history(limit=10)
            # MUST cross the 64 KiB chunk boundary in the middle of a multi-byte UTF-8 sequence.
            target_utf8_rec = {"seq_id": 200, "ok": True, "tag": "边界汉字🎯" * 20}
            target_utf8_line = (json.dumps(target_utf8_rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            tail_junk: list[bytes] = []
            # Pad tail to just under 65536 bytes so the 64 KiB seek lands inside target_utf8_line's multi-byte chars
            bad_line = b"{not-valid-json-line\n"
            non_dict_lines = [b"[1,2,3]\n", b"\"just-a-string\"\n", b"12345\n", b"null\n", b"   \n"]
            tail_valid = [
                (json.dumps({"seq_id": 201, "ok": True, "tag": "尾1"}, ensure_ascii=False) + "\n").encode("utf-8"),
                (json.dumps({"seq_id": 202, "ok": True, "tag": "尾2"}, ensure_ascii=False) + "\n").encode("utf-8"),
            ]
            tail_bytes_len = sum(len(x) for x in tail_valid) + sum(len(x) for x in non_dict_lines)
            while tail_bytes_len < 65536 - (len(target_utf8_line) // 2):
                tail_junk.append(bad_line)
                tail_bytes_len += len(bad_line)
            diag_utf8.write_bytes(b"".join(chunks) + target_utf8_line + b"".join(tail_junk) + b"".join(non_dict_lines) + b"".join(tail_valid))

            got = read_diag_history(rt_utf8, limit=10)
            self.assertEqual([r["seq_id"] for r in got], [193, 194, 195, 196, 197, 198, 199, 200, 201, 202])
            self.assertEqual(got[7]["tag"], "边界汉字🎯" * 20)
            self.assertNotIn("\ufffd", got[7]["tag"])

            # 4. max_scan_bytes cap discards partial first line at min_pos > 0
            rt_cap = root / "rt_cap"
            rt_cap.mkdir(mode=0o700)
            cap_lines = [
                (json.dumps({"seq_id": i, "ok": True, "pad": "p" * 180}, separators=(",", ":")) + "\n").encode("utf-8")
                for i in range(1, 101)
            ]
            (rt_cap / "diag.jsonl").write_bytes(b"".join(cap_lines))
            capped = read_diag_history(rt_cap, limit=100, max_scan_bytes=4096)
            self.assertGreater(len(capped), 5)
            self.assertLess(len(capped), 30)
            self.assertEqual(capped[-1]["seq_id"], 100)
            self.assertGreater(capped[0]["seq_id"], 70)

            # 4b. max_scan_bytes lower-bound alignment edge cases at min_pos > 0:
            #     exact line-start alignment (4x1024 B and 1x4096 B), mid-line cut, and min_pos on '\n'
            def _fixed_len_line(seq_id: int, total_bytes: int) -> bytes:
                base = (
                    json.dumps({"seq_id": seq_id, "ok": True, "pad": ""}, separators=(",", ":")).encode("utf-8")
                    + b"\n"
                )
                pad_len = total_bytes - len(base)
                self.assertGreaterEqual(pad_len, 0)
                line = (
                    json.dumps(
                        {"seq_id": seq_id, "ok": True, "pad": "x" * pad_len},
                        separators=(",", ":"),
                    ).encode("utf-8")
                    + b"\n"
                )
                self.assertEqual(len(line), total_bytes)
                return line

            # 4b-i. Exact alignment: 4096 B holds exactly 4 records of 1024 B each (preceded by '\n')
            rt_exact4 = root / "rt_exact4"
            rt_exact4.mkdir(mode=0o700)
            exact4_bytes = b"".join(_fixed_len_line(i, 1024) for i in range(1, 7))
            self.assertEqual(len(exact4_bytes), 6144)
            self.assertEqual(exact4_bytes[2048 - 1 : 2048], b"\n")
            (rt_exact4 / "diag.jsonl").write_bytes(exact4_bytes)
            got_exact4 = read_diag_history(rt_exact4, limit=10, max_scan_bytes=4096)
            self.assertEqual([r["seq_id"] for r in got_exact4], [3, 4, 5, 6])

            # 4b-ii. Exact alignment: 4096 B holds exactly 1 record of 4096 B (preceded by '\n')
            rt_exact1 = root / "rt_exact1"
            rt_exact1.mkdir(mode=0o700)
            exact1_bytes = _fixed_len_line(10, 512) + _fixed_len_line(11, 4096)
            self.assertEqual(len(exact1_bytes), 512 + 4096)
            self.assertEqual(exact1_bytes[512 - 1 : 512], b"\n")
            (rt_exact1 / "diag.jsonl").write_bytes(exact1_bytes)
            got_exact1 = read_diag_history(rt_exact1, limit=10, max_scan_bytes=4096)
            self.assertEqual([r["seq_id"] for r in got_exact1], [11])

            # 4b-iii. Mid-line cut: min_pos lands inside seq 20 -> partial first line is discarded
            rt_mid = root / "rt_mid"
            rt_mid.mkdir(mode=0o700)
            mid_bytes = (
                b"".join(_fixed_len_line(i, 1024) for i in range(20, 24))
                + _fixed_len_line(24, 500)
            )
            mid_min_pos = len(mid_bytes) - 4096
            self.assertEqual(mid_min_pos, 500)
            self.assertNotEqual(mid_bytes[mid_min_pos - 1 : mid_min_pos], b"\n")
            (rt_mid / "diag.jsonl").write_bytes(mid_bytes)
            got_mid = read_diag_history(rt_mid, limit=10, max_scan_bytes=4096)
            self.assertEqual([r["seq_id"] for r in got_mid], [21, 22, 23, 24])

            # 4b-iv. Lower bound lands directly on '\n' terminating seq 30 -> returns seq 31..34 only
            rt_nl = root / "rt_nl"
            rt_nl.mkdir(mode=0o700)
            nl_bytes = (
                b"".join(_fixed_len_line(i, 1024) for i in range(30, 34))
                + _fixed_len_line(34, 1023)
            )
            nl_min_pos = len(nl_bytes) - 4096
            self.assertEqual(nl_min_pos, 1023)
            self.assertEqual(nl_bytes[nl_min_pos - 1 : nl_min_pos], b"}")
            self.assertEqual(nl_bytes[nl_min_pos : nl_min_pos + 1], b"\n")
            (rt_nl / "diag.jsonl").write_bytes(nl_bytes)
            got_nl = read_diag_history(rt_nl, limit=10, max_scan_bytes=4096)
            self.assertEqual([r["seq_id"] for r in got_nl], [31, 32, 33, 34])

            # 5. ~10 MB file tail-only read verifies we read ONLY the tail chunk (~64 KB), not the whole 10 MB
            rt_big = root / "rt_big"
            rt_big.mkdir(mode=0o700)
            big_path = rt_big / "diag.jsonl"
            filler_line = (json.dumps({"seq_id": 0, "ok": True, "pad": "z" * 450}, separators=(",", ":")) + "\n").encode("utf-8")
            tail_records = [
                (json.dumps({"seq_id": 90000 + i, "ok": True, "total_ms": 100 + i}, separators=(",", ":")) + "\n").encode("utf-8")
                for i in range(1, 21)
            ]
            # ~10 MB filler + 20 distinct tail records
            repeat_cnt = (10 * 1024 * 1024) // len(filler_line)
            with open(big_path, "wb") as bf:
                block = filler_line * 200
                rem = repeat_cnt
                while rem >= 200:
                    bf.write(block)
                    rem -= 200
                if rem > 0:
                    bf.write(filler_line * rem)
                bf.writelines(tail_records)
            self.assertGreaterEqual(big_path.stat().st_size, 9 * 1024 * 1024)

            bytes_read_counter = [0]
            orig_fdopen = _os.fdopen

            class _CountingReader:
                def __init__(self, fobj: Any) -> None:
                    self._f = fobj

                def fileno(self) -> int:
                    return self._f.fileno()

                def seek(self, offset: int, whence: int = 0) -> int:
                    return self._f.seek(offset, whence)

                def read(self, n: int = -1) -> bytes:
                    data = self._f.read(n)
                    bytes_read_counter[0] += len(data)
                    return data

                def __enter__(self) -> "_CountingReader":
                    self._f.__enter__()
                    return self

                def __exit__(self, *args: Any) -> Any:
                    return self._f.__exit__(*args)

            with mock.patch.object(
                ipc_mod.os,
                "fdopen",
                side_effect=lambda fd, mode="r", *a, **kw: _CountingReader(orig_fdopen(fd, mode, *a, **kw)),
            ):
                tail_10 = read_diag_history(rt_big, limit=10)
            self.assertEqual([r["seq_id"] for r in tail_10], list(range(90011, 90021)))
            self.assertLessEqual(bytes_read_counter[0], 128 * 1024)

    def test_cli_status_history_backward_compat_online_merge_and_offline_fallback(self) -> None:
        import io
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.daemon import append_diag_record

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rt = tmp / "rt_cli"
            rt.mkdir(mode=0o700)
            cfg_file = tmp / "cfg.toml"
            cfg_file.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")

            # Seed 2 historical records from a previous daemon lifecycle in diag.jsonl
            for old_seq in (101, 102):
                append_diag_record(
                    rt,
                    {"ts": 1700000100.0 + old_seq, "seq_id": old_seq, "ok": True, "total_ms": 500 + old_seq},
                )

            env_patch = {
                "HOME": str(tmp),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "AGENT_VOICE_INPUT_CONFIG": str(cfg_file),
            }
            plat = _FakePlatform()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env=env_patch,
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("新守护进程口述"),
                paste_settle_sec=0.0,
            )
            srv_thread = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_thread.start()
            try:
                _wait_for_control_socket(rt, timeout_sec=3.0)

                # Run 2 live utterances on the current daemon (seq 1, 2)
                for _ in range(2):
                    daemon._last_trigger_ts = -1e9
                    daemon.handle_trigger("toggle")
                    daemon._last_trigger_ts = -1e9
                    rs = daemon.handle_trigger("toggle")
                    w_dl = time.monotonic() + 2.0
                    while time.monotonic() < w_dl and daemon.last_result.get("seq_id") != rs["seq_id"]:
                        time.sleep(0.01)

                iso_env_patch = _win_isolated_os_env(env_patch)
                with unittest.mock.patch.dict(os.environ, iso_env_patch, clear=True):
                    # 1. Default `status --json` without --history omits recent_results
                    buf_plain = io.StringIO()
                    with unittest.mock.patch("sys.stdout", buf_plain):
                        rc_plain = cli_mod.main(["--config", str(cfg_file), "status", "--json"])
                    self.assertEqual(rc_plain, 0)
                    obj_plain = json.loads(buf_plain.getvalue())
                    self.assertTrue(obj_plain["ok"])
                    self.assertEqual(obj_plain["last_result"]["seq_id"], 2)
                    self.assertNotIn("recent_results", obj_plain)

                    # 1b. Default `status` without --json prints human-readable rows
                    buf_human = io.StringIO()
                    with unittest.mock.patch("sys.stdout", buf_human):
                        rc_human = cli_mod.main(["--config", str(cfg_file), "status", "--history", "3"])
                    self.assertEqual(rc_human, 0)
                    txt_human = buf_human.getvalue()
                    self.assertIn("Daemon    running (", txt_human)
                    self.assertIn("Last      #2 ", txt_human)
                    self.assertIn("History   3 record(s)", txt_human)

                    # 2. `status --history --json` (default const=10) merges prior diag.jsonl (101, 102) + live (1, 2) without duplicates
                    buf_hist = io.StringIO()
                    with unittest.mock.patch("sys.stdout", buf_hist):
                        rc_hist = cli_mod.main(["--config", str(cfg_file), "status", "--history", "--json"])
                    self.assertEqual(rc_hist, 0)
                    obj_hist = json.loads(buf_hist.getvalue())
                    self.assertEqual([r["seq_id"] for r in obj_hist["recent_results"]], [101, 102, 1, 2])

                    # 3. `status --history 3 --json` caps at last 3
                    buf_h3 = io.StringIO()
                    with unittest.mock.patch("sys.stdout", buf_h3):
                        rc_h3 = cli_mod.main(["--config", str(cfg_file), "status", "--history", "3", "--json"])
                    self.assertEqual(rc_h3, 0)
                    obj_h3 = json.loads(buf_h3.getvalue())
                    self.assertEqual([r["seq_id"] for r in obj_h3["recent_results"]], [102, 1, 2])
            finally:
                daemon.close()
                srv_thread.join(timeout=2.0)

            # 4. Offline daemon fallback: plain `status --json` stays compact; `status --history 2 --json` reads diag.jsonl
            with unittest.mock.patch.dict(os.environ, _win_isolated_os_env(env_patch), clear=True):
                buf_off_plain = io.StringIO()
                with unittest.mock.patch("sys.stdout", buf_off_plain):
                    rc_off_plain = cli_mod.main(["--config", str(cfg_file), "status", "--json"])
                self.assertEqual(rc_off_plain, 1)
                self.assertEqual(
                    json.loads(buf_off_plain.getvalue()),
                    {
                        "ok": False,
                        "state": "stopped",
                        "failed_audio_count": 0,
                        "archive": {
                            "save_transcripts": False,
                            "save_audio": False,
                            "audio_max_count": 1000,
                        },
                    },
                )

                buf_off_human = io.StringIO()
                with unittest.mock.patch("sys.stdout", buf_off_human):
                    rc_off_human = cli_mod.main(["--config", str(cfg_file), "status"])
                self.assertEqual(rc_off_human, 1)
                self.assertIn("not running (stopped)", buf_off_human.getvalue())
                self.assertIn("agent-voice-input start", buf_off_human.getvalue())

                buf_off_hist = io.StringIO()
                with unittest.mock.patch("sys.stdout", buf_off_hist):
                    rc_off_hist = cli_mod.main(["--config", str(cfg_file), "status", "--history", "2", "--json"])
                self.assertEqual(rc_off_hist, 1)
                obj_off_hist = json.loads(buf_off_hist.getvalue())
                self.assertFalse(obj_off_hist["ok"])
                self.assertEqual(obj_off_hist["state"], "stopped")
                self.assertEqual([r["seq_id"] for r in obj_off_hist["recent_results"]], [1, 2])
                self.assertEqual(obj_off_hist["last_result"]["seq_id"], 2)

    def test_diagnose_live_works_without_logs_sqlite(self) -> None:
        import importlib.util
        import io
        from agent_voice_input.daemon import append_diag_record

        diag_script = _REPO_ROOT / ".agents" / "skills" / "voice-eval" / "scripts" / "diagnose_live.py"
        if not diag_script.is_file() and not (_REPO_ROOT / ".agents").exists():
            self.skipTest("repo-only .agents/skills/voice-eval is pruned from sdist")
        self.assertTrue(diag_script.is_file())
        spec = importlib.util.spec_from_file_location("avi_diagnose_live_test", diag_script)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rt = tmp / "rt_no_sqlite"
            rt.mkdir(mode=0o700)
            cfg_file = tmp / "cfg.toml"
            cfg_file.write_text('[refiner]\nprovider = "codex"\n', encoding="utf-8")
            append_diag_record(
                rt,
                {
                    "ts": 1700000500.0,
                    "seq_id": 7,
                    "ok": True,
                    "session_key": "agy:secret-session-uuid",
                    "asr_provider": "dashscope",
                    "refiner_provider": "codex",
                    "asr_ms": 320,
                    "refine_init_ms": 0,
                    "refine_ms": 410,
                    "deliver_ms": 25,
                    "total_ms": 755,
                    "ctx_chars": 98000,
                    "ctx_chunks": 2,
                    "input_tokens": 28000,
                    "cached_input_tokens": 27500,
                    "output_tokens": 30,
                    "reasoning_tokens": 0,
                },
            )
            self.assertFalse((rt / "codex-home" / "logs_2.sqlite").exists())
            buf = io.StringIO()
            with (
                unittest.mock.patch.dict(os.environ, _win_isolated_os_env({"HOME": str(tmp), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}), clear=True),
                unittest.mock.patch("sys.stdout", buf),
            ):
                rc = mod.main(["--config", str(cfg_file), "--runtime-dir", str(rt), "--last", "5", "--json"])
            self.assertEqual(rc, 0)
            out_json = json.loads(buf.getvalue())
            self.assertNotIn("legacy_codex_sqlite", out_json["storage"])
            self.assertEqual(len(out_json["recent_results"]), 1)
            self.assertNotIn("secret-session-uuid", buf.getvalue())
            self.assertTrue(out_json["recent_results"][0]["session_tag"].startswith("agy#"))


class Step3ReviewFixesAndRecordingArchiveTests(unittest.TestCase):
    def test_p1_codex_unchanged_proactive_cooldown_and_401_same_token_no_resend(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 1. ChatGPT OAuth HTTP 401 refreshes ONCE (passing rejected_access_token & profile),
            #    and if the refreshed token ALSO returns 401 it stops retrying (2 HTTP requests, 1 refresh, asr_draft)!
            home_dead = tmp / "home_dead"
            _write_chatgpt_oauth_store(home_dead, access_token="oauth-dead-1", refresh_token="rt-dead-1", account_sub="sub-dead")
            refresh_count = [0]
            http_bearers: list[str] = []

            def _oauth_refresh_dead(_m: str, _u: str, _h: dict[str, str], _b: bytes | None, _t: float) -> tuple[int, bytes]:
                refresh_count[0] += 1
                return (
                    200,
                    json.dumps(
                        {
                            "access_token": f"oauth-dead-refreshed-{refresh_count[0]}",
                            "refresh_token": f"rt-dead-refreshed-{refresh_count[0]}",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": "openid profile email offline_access chatgpt.tokens.use.direct",
                        }
                    ).encode("utf-8"),
                )

            def _always_401(req: HttpRequest) -> HttpResponse:
                http_bearers.append(req.headers.get("Authorization", ""))
                return HttpResponse(401, {}, b'{"error":{"message":"revoked"}}')

            ref_dead = OpenAIResponsesRefiner(
                Config(refiner=RefinerConfig(provider="chatgpt", max_retries=2)),
                provider_name="chatgpt",
                env={"HOME": str(home_dead)},
                oauth_http_request_fn=_oauth_refresh_dead,
                transport=_always_401,
            )
            try:
                r_dead = ref_dead.refine("二次401停重试")
                self.assertEqual((r_dead.text, r_dead.used_fallback), ("二次401停重试", "asr_draft"))
                self.assertEqual(refresh_count[0], 1)
                self.assertEqual(http_bearers, ["Bearer oauth-dead-1", "Bearer oauth-dead-refreshed-1"])
            finally:
                ref_dead.close()

    def test_p1_responses_non_codex_reasoning_effort_model_gating(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            srv = _LocalResponsesServer()
            try:
                env_oai = {"HOME": str(tmp), "OPENAI_API_KEY": "sk-oai-" + ("8" * 16)}
                # 1. Non-reasoning OpenAI models on api="responses" omit `reasoning` field completely
                for non_rsn_model in ("gpt-4o-mini", "gpt-4o", "gpt-4.1"):
                    srv.requests.clear()
                    cfg_nr = Config(
                        refiner=RefinerConfig(
                            provider="openai",
                            api="responses",
                            model=non_rsn_model,
                            effort="low",
                            base_url=f"http://127.0.0.1:{srv.port}/v1",
                        )
                    )
                    ref_nr = create_refiner(cfg_nr, resolve_credentials(cfg_nr, env_oai), env=env_oai)
                    try:
                        res_nr = ref_nr.refine("非推理模型省略 reasoning")
                        self.assertEqual(res_nr.used_fallback, "")
                        sent_body = srv.requests[-1]["body"]
                        assert isinstance(sent_body, dict)
                        self.assertNotIn("reasoning", sent_body, non_rsn_model)
                    finally:
                        ref_nr.close()

                # 2. Reasoning OpenAI model effort mapping on /responses:
                #    gpt-5/mini/nano max/xhigh -> high & none -> minimal; o1/o3/o4 & non-luna gpt-6 none/minimal -> low;
                #    gpt-5.4/gpt-6-luna none -> none & max -> xhigh; default -> omitted
                for oai_m, oai_e, exp_rsn in (
                    ("gpt-5", "max", {"effort": "high"}),
                    ("gpt-5-mini", "max", {"effort": "high"}),
                    ("gpt-5-mini", "xhigh", {"effort": "high"}),
                    ("gpt-5-nano", "xhigh", {"effort": "high"}),
                    ("gpt-5-mini", "none", {"effort": "minimal"}),
                    ("o1", "none", {"effort": "low"}),
                    ("o3", "none", {"effort": "low"}),
                    ("o4-mini", "minimal", {"effort": "low"}),
                    ("gpt-5.4", "none", {"effort": "none"}),
                    ("gpt-6-luna", "none", {"effort": "none"}),
                    ("gpt-6-luna", "max", {"effort": "xhigh"}),
                    ("gpt-6-luna", "default", None),
                    ("gpt-6-astra", "none", {"effort": "low"}),
                    ("gpt-6-sol", "none", {"effort": "low"}),
                    ("gpt-6.2-sol", "none", {"effort": "low"}),
                    ("gpt-6.1-terra", "none", {"effort": "low"}),
                    ("gpt-6.1-terra", "low", {"effort": "low"}),
                ):
                    srv.requests.clear()
                    cfg_rsn = Config(
                        refiner=RefinerConfig(
                            provider="openai",
                            api="responses",
                            model=oai_m,
                            effort=oai_e,
                            base_url=f"http://127.0.0.1:{srv.port}/v1",
                        )
                    )
                    ref_rsn = create_refiner(cfg_rsn, resolve_credentials(cfg_rsn, env_oai), env=env_oai)
                    try:
                        ref_rsn.refine("推理模型 effort 映射")
                        body_rsn = srv.requests[-1]["body"]
                        assert isinstance(body_rsn, dict)
                        self.assertEqual(body_rsn.get("reasoning"), exp_rsn, (oai_m, oai_e))
                    finally:
                        ref_rsn.close()

                # 3. ChatGPT OAuth mode: omits reasoning on gpt-4o-mini, clamps o3 none->low, maps max->xhigh on gpt-6-luna
                home_cg = tmp / "home_cg"
                _write_chatgpt_oauth_store(home_cg)
                cg_bodies: list[dict[str, object]] = []

                def _cg_gate_tx(req: HttpRequest) -> HttpResponse:
                    cg_bodies.append(json.loads(req.body.decode("utf-8")))
                    return HttpResponse(200, {"content-type": "text/event-stream"}, "".join(_sse_completed_frames(["ok"])).encode("utf-8"))

                for c_model, c_eff, expected_rsn in (
                    ("gpt-4o-mini", "low", None),
                    ("o3", "none", {"effort": "low"}),
                    ("gpt-6-luna", "none", {"effort": "none"}),
                    ("gpt-6-luna", "max", {"effort": "xhigh"}),
                ):
                    cg_bodies.clear()
                    ref_cg = OpenAIResponsesRefiner(
                        Config(refiner=RefinerConfig(provider="chatgpt", model=c_model, effort=c_eff)),
                        provider_name="chatgpt",
                        env={"HOME": str(home_cg)},
                        transport=_cg_gate_tx,
                    )
                    try:
                        ref_cg.refine("ChatGPT OAuth 模式门控")
                        self.assertEqual(cg_bodies[-1].get("reasoning"), expected_rsn)
                    finally:
                        ref_cg.close()
            finally:
                srv.close()

    def test_p2_truncated_chunked_sse_retries_and_atomic_conn_release_on_close_or_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            env_sse = {"HOME": str(tmp), "OPENAI_API_KEY": "sk-unit-dummy-000001"}

            # 1. Truncated chunked stream after response.output_text.done WITHOUT response.completed
            #    MUST NOT accept partial text—must retry and recover on full response.completed!
            def truncated_then_ok(handler, rec) -> None:
                if int(rec["seq"]) == 1:
                    handler.send_response(200)
                    handler.send_header("Transfer-Encoding", "chunked")
                    handler.send_header("Connection", "keep-alive")
                    handler.end_headers()
                    premature_frames = [
                        'data: {"type":"response.output_text.delta","delta":"半截错误残片"}\n\n',
                        'data: {"type":"response.output_text.done","text":"半截错误残片"}\n\n',
                    ]
                    for fr in premature_frames:
                        b = fr.encode("utf-8")
                        handler.wfile.write(f"{len(b):x}\r\n".encode("ascii") + b + b"\r\n")
                    handler.wfile.flush()
                    # Drop TCP socket mid-chunked WITHOUT sending 0\r\n\r\n or response.completed!
                    handler.close_connection = True
                    try:
                        handler.connection.shutdown(2)
                    except Exception:
                        pass
                    handler.connection.close()
                    return
                _LocalResponsesServer.send_sse_200(handler, _sse_completed_frames(["完整精修结果"]))

            srv_trunc = _LocalResponsesServer(responder=truncated_then_ok)
            try:
                ref_t = OpenAIResponsesRefiner(
                    Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv_trunc.base_url, max_retries=2)),
                    env=env_sse,
                    sleep_fn=lambda _s: None,
                    rand_fn=lambda: 0.0,
                )
                try:
                    res_t = ref_t.refine("测试半截断流")
                    self.assertEqual((res_t.text, res_t.used_fallback, res_t.retries), ("完整精修结果", "", 1))
                finally:
                    ref_t.close()

                # Also verify compatible gateway `data: [DONE]` marker works cleanly
                from agent_voice_input.refiner_responses import _parse_responses_sse_lines

                done_lines = iter(
                    [
                        'data: {"type":"response.output_text.delta","delta":"兼容网关OK"}\n'.encode("utf-8"),
                        b"\n",
                        b"data: [DONE]\n",
                        b"\n",
                    ]
                )
                txt_d, _, _ = _parse_responses_sse_lines(
                    lambda: next(done_lines, b""),
                    provider_name="openai-compatible",
                    resp_headers={},
                )
                self.assertEqual(txt_d, "兼容网关OK")
            finally:
                srv_trunc.close()

            # 2. Atomic _finish_conn guard: switching account or closing mid-flight never leaks conn back into pool
            in_flight_evt = threading.Event()
            proceed_evt = threading.Event()

            def slow_responder(handler, _rec) -> None:
                in_flight_evt.set()
                proceed_evt.wait(timeout=2.0)
                _LocalResponsesServer.send_sse_200(handler, _sse_completed_frames(["并发切号完成"]))

            srv_race = _LocalResponsesServer(responder=slow_responder)
            try:
                ref_race = OpenAIResponsesRefiner(
                    Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv_race.base_url, timeout_sec=5.0)),
                    env=env_sse,
                )
                try:
                    out_holder: list[RefinerResult] = []
                    th = threading.Thread(target=lambda: out_holder.append(ref_race.refine("并发请求")))
                    th.start()
                    self.assertTrue(in_flight_evt.wait(timeout=2.0))
                    # Simulate concurrent account identity switch while connection is active
                    from agent_voice_input.refiner_responses import _ResponsesAuthTarget

                    ref_race._sync_auth_identity(
                        _ResponsesAuthTarget(
                            url=f"{srv_race.base_url}/responses",
                            bearer_token="tok-new",
                            identity_key="http://127.0.0.1|acct:switched-mid-flight",
                            is_chatgpt_oauth=False,
                        )
                    )
                    proceed_evt.set()
                    th.join(timeout=2.0)
                    self.assertEqual(len(out_holder), 1)
                    with ref_race._pool._lock:
                        total_idle = sum(len(v) for v in ref_race._pool._idle.values())
                    self.assertEqual(total_idle, 0)
                finally:
                    ref_race.close()
            finally:
                srv_race.close()

    def test_p3_redact_secrets_oauth_jwt_and_find_agy_bin_dict_env(self) -> None:
        from agent_voice_input.config import find_agy_bin, redact_secrets

        fake_jwt = _make_fake_jwt(exp=4102444800, account_id="acct-secret-9988")
        rt_val = "rt_" + ("1" * 12)
        id_val = "id_" + ("2" * 12)
        at_c_val = "at_" + ("3" * 12)
        at_s_val = "at_" + ("4" * 12)
        acct_val = "acct_" + ("5" * 10)
        rt_q_val = "rt_" + ("6" * 10)
        acct_q_val = "acct_" + ("7" * 10)
        kv_val = "kv_" + ("8" * 10)
        sample = (
            f'json={{"access_token": "{fake_jwt}", "refresh_token": "{rt_val}", '
            f'"id_token": "{id_val}", "authToken": "{at_c_val}", "auth_token": "{at_s_val}", '
            f'"account_id": "{acct_val}"}} '
            f"bare_jwt={fake_jwt} query=https://example.com/cb?refresh_token={rt_q_val}&account_id={acct_q_val} "
            f"kv_line=authToken={kv_val}"
        )
        redacted = redact_secrets(sample, env={})
        for secret_piece in (
            fake_jwt,
            rt_val,
            id_val,
            at_c_val,
            at_s_val,
            acct_val,
            rt_q_val,
            acct_q_val,
            kv_val,
        ):
            self.assertNotIn(secret_piece, redacted)
        self.assertNotIn("eyJ", redacted)

        # find_agy_bin: dict(os.environ) with matching HOME checks ~/.local/bin/agy,
        # whereas isolated HOME stays strictly hermetic!
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "fake_home"
            local_bin = fake_home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            fake_agy = write_fake_exe_stub(local_bin, "agy")
            nonexistent_dir = str(tmp / "nonexistent-dir") if os.name == "nt" else "/nonexistent-dir"
            fake_os_env = _win_isolated_os_env({"HOME": str(fake_home), "PATH": nonexistent_dir})
            with unittest.mock.patch.dict(os.environ, fake_os_env, clear=True):
                copied_prod_env = dict(os.environ)
                self.assertEqual(find_agy_bin(copied_prod_env), str(fake_agy))
                other_home = tmp / "other_isolated_home"
                other_home.mkdir()
                other_env = {"HOME": str(other_home), "PATH": nonexistent_dir}
                if os.name == "nt":
                    other_env["USERPROFILE"] = str(other_home)
                self.assertIsNone(find_agy_bin(other_env))

    def test_save_recordings_mp3_archive_permissions_ring_prune_and_ffmpeg_restore(self) -> None:
        import inspect
        import math
        import stat
        import subprocess
        from agent_voice_input.audio_proc import (
            AudioError,
            archive_recording_audio,
            ensure_16k_mono_s16_wav,
            list_saved_recordings,
            process_wav,
            prune_saved_recordings_dir,
            resolve_ffmpeg_bin,
            spawn_recording_archive,
        )
        from agent_voice_input.config import ArchiveConfig, UTTERANCE_ID_RE, resolve_archive_audio_dir

        speech_band_wav = pack_pcm16_mono_wav(
            [int(5000 * math.sin(2.0 * math.pi * 440.0 * i / 16000.0)) for i in range(9600)]
        )
        try:
            ffmpeg_exe: str | None = resolve_ffmpeg_bin()
        except AudioError:
            ffmpeg_exe = None
        has_ffmpeg = ffmpeg_exe is not None
        if not has_ffmpeg and _is_ci() and os.name != "nt":
            self.fail("ffmpeg must be installed in CI for recording archive test (silent downgrade forbidden)")
        has_mp3_encoder = False
        if has_ffmpeg:
            assert ffmpeg_exe is not None
            enc_proc = subprocess.run(
                [ffmpeg_exe, "-nostdin", "-hide_banner", "-encoders"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            has_mp3_encoder = "libmp3lame" in enc_proc.stdout

        # 1. Defaults & validation
        self.assertIs(ArchiveConfig().save_audio, False)
        self.assertIs(ArchiveConfig().save_transcripts, False)
        self.assertEqual(ArchiveConfig().audio_max_count, 1000)
        for fn in (prune_saved_recordings_dir, archive_recording_audio, spawn_recording_archive):
            self.assertEqual(inspect.signature(fn).parameters["max_count"].default, 1000)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # Hermetic path resolution under HOME and AGENT_VOICE_INPUT_HOME
            self.assertEqual(
                resolve_archive_audio_dir({"HOME": str(tmp)}),
                tmp / ".agent-voice-input" / "audio",
            )
            self.assertEqual(
                resolve_archive_audio_dir({"HOME": str(tmp), "AGENT_VOICE_INPUT_HOME": str(tmp / "avi_home")}),
                tmp / "avi_home" / "audio",
            )

            for bad_toml in (
                "[archive]\naudio_max_count = -1\n",
                '[archive]\nsave_audio = "not_a_bool"\n',
                "[audio]\nsave_recordings = true\n",
                "[audio]\nsave_recordings_max_count = 100\n",
            ):
                bad_f = tmp / "bad_audio.toml"
                bad_f.write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_config(config_path=bad_f, env={"HOME": str(tmp)}, home_dir=tmp)

            ok_f = tmp / "ok_audio.toml"
            ok_f.write_text("[archive]\nsave_audio = true\naudio_max_count = 3\n", encoding="utf-8")
            cfg_rec, env_rec = load_config(config_path=ok_f, env={"HOME": str(tmp)}, home_dir=tmp)
            self.assertIs(cfg_rec.archive.save_audio, True)
            self.assertEqual(cfg_rec.archive.audio_max_count, 3)

            # 2. Archive 5 recordings with deterministic timestamps & max_count=3 -> retains newest 3 as 0600
            rec_dir = resolve_archive_audio_dir(env_rec)
            created_names: list[str] = []
            for i in range(5):
                out_p = archive_recording_audio(
                    speech_band_wav,
                    rec_dir,
                    max_count=3,
                    now_ts=1_750_100_000.0 + i * 10.0,
                )
                assert out_p is not None
                self.assertRegex(out_p.stem, UTTERANCE_ID_RE)
                if has_ffmpeg:
                    if has_mp3_encoder:
                        self.assertEqual(out_p.suffix, ".mp3")
                    else:
                        self.assertIn(out_p.suffix, (".mp3", ".m4a"))
                else:
                    self.assertEqual(out_p.suffix, ".wav")
                created_names.append(out_p.name)

            assert_private_dir_mode(self, rec_dir, 0o700)
            kept = list_saved_recordings(rec_dir)
            self.assertEqual([p.name for p in kept], list(reversed(created_names[-3:])))
            for p in kept:
                assert_private_file_mode(self, p, 0o600, allow_inherited_from_private_parent=True)
                if has_ffmpeg:
                    if has_mp3_encoder:
                        # 0.6s @ 64 kbps CBR MP3 (~8 KB/s) yields ~4.8 KB (> 4000 B vs ~2.4 KB at 32 kbps)
                        self.assertEqual(p.suffix, ".mp3")
                        self.assertGreater(p.stat().st_size, 4000)
                    else:
                        self.assertIn(p.suffix, (".mp3", ".m4a"))
                        self.assertGreater(p.stat().st_size, 0)
                else:
                    self.assertEqual(p.suffix, ".wav")
                    self.assertEqual(p.read_bytes(), speech_band_wav)

            # 3. Restore archived recording -> 16kHz mono PCM WAV & verify gate passes (+ no-ffmpeg fallback check)
            if has_ffmpeg:
                restored_wav = ensure_16k_mono_s16_wav(kept[0])
                gate_restored = process_wav(restored_wav, cfg_rec.audio)
                self.assertTrue(gate_restored.passed)
                self.assertGreater(gate_restored.duration_sec, 0.4)

                fb_dir = tmp / "fallback_wav_dir"
                with unittest.mock.patch(
                    "agent_voice_input.audio_proc.resolve_ffmpeg_bin",
                    side_effect=AudioError("no ffmpeg"),
                ):
                    fb_out = archive_recording_audio(
                        speech_band_wav,
                        fb_dir,
                        max_count=3,
                        now_ts=1_750_100_100.0,
                    )
                assert fb_out is not None
                self.assertEqual(fb_out.suffix, ".wav")
                assert_private_file_mode(self, fb_out, 0o600, allow_inherited_from_private_parent=True)
                self.assertEqual(fb_out.read_bytes(), speech_band_wav)
            else:
                gate_restored = process_wav(kept[0].read_bytes(), cfg_rec.audio)
                self.assertTrue(gate_restored.passed)
                self.assertGreater(gate_restored.duration_sec, 0.4)

            # 4. End-to-end VoiceInputDaemon integration with isolated HOME + graceful stop() wait,
            #    while silence and retry sources do NOT archive!
            home_d = tmp / "daemon_home"
            rt_d = tmp / "daemon_rt"
            home_d.mkdir()
            rt_d.mkdir(mode=0o700)
            env_d = {"HOME": str(home_d), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_d)}
            cfg_d = Config(
                archive=ArchiveConfig(save_audio=True, audio_max_count=2),
                refiner=RefinerConfig(provider="off"),
            )
            # Silence input must NOT produce an archived recording
            res_sil = run_pipeline_once(
                _zero_wav(0.6),
                cfg=cfg_d,
                asr_provider=_FakeAsr("不会触发"),
                dry_run=True,
                env=env_d,
            )
            self.assertFalse(res_sil.ok)
            self.assertEqual(list_saved_recordings(resolve_archive_audio_dir(env_d)), [])

            # retry audio_source must NOT duplicate archive
            run_pipeline_once(
                _voiced_wav(),
                cfg=cfg_d,
                asr_provider=_FakeAsr("retry不重复归档"),
                audio_source="retry",
                dry_run=True,
                env=env_d,
            )
            self.assertEqual(list_saved_recordings(resolve_archive_audio_dir(env_d)), [])

            # Live daemon utterances archive asynchronously without blocking & flush cleanly on daemon.stop()
            plat_d = _FakePlatform()
            daemon_d = VoiceInputDaemon(
                cfg_d,
                env=env_d,
                runtime_dir=rt_d,
                platform=plat_d,
                asr_provider=_FakeAsr("守护进程异步归档测试"),
                paste_settle_sec=0.0,
            )
            try:
                for _ in range(3):
                    daemon_d._last_trigger_ts = -1e9
                    daemon_d.handle_trigger("toggle")
                    daemon_d._last_trigger_ts = -1e9
                    rs = daemon_d.handle_trigger("toggle")
                    dl = time.monotonic() + 2.0
                    while time.monotonic() < dl and daemon_d.last_result.get("seq_id") != rs["seq_id"]:
                        time.sleep(0.01)
            finally:
                daemon_d.stop()

            d_saved = list_saved_recordings(resolve_archive_audio_dir(env_d))
            self.assertEqual(len(d_saved), 2)
            if has_ffmpeg:
                expected_exts = (".mp3",) if has_mp3_encoder else (".mp3", ".m4a")
                for p in d_saved:
                    self.assertIn(p.suffix, expected_exts)
                    assert_private_file_mode(self, p, 0o600, allow_inherited_from_private_parent=True)
            else:
                for p in d_saved:
                    self.assertEqual(p.suffix, ".wav")
                    assert_private_file_mode(self, p, 0o600, allow_inherited_from_private_parent=True)

    def test_wsl_wasapi_startup_no_frames_and_reopen_contracts(self) -> None:
        from agent_voice_input.config import AudioConfig, HotkeyConfig, UiConfig
        from agent_voice_input.daemon import _window_from_mapping
        from agent_voice_input.platform_wsl import WslPlatform

        # 1. Error classification parity: exclusive lock / busy vs. startup 0-frame stream vs. inactive endpoint
        err_in_use = WslPlatform._classify_wasapi_start_error("mic_busy:0x8889000A")
        self.assertIsInstance(err_in_use, MicrophoneUnavailableError)
        self.assertEqual(err_in_use.reason_code, "mic_unavailable")
        self.assertEqual(err_in_use.hud_state, "mic_unavailable")

        err_no_stream = WslPlatform._classify_wasapi_start_error("mic_busy:wasapi_startup_no_frames")
        self.assertIsInstance(err_no_stream, MicrophoneUnavailableError)
        self.assertEqual(err_no_stream.reason_code, "mic_no_stream")
        self.assertEqual(err_no_stream.hud_state, "mic_no_stream")

        err_inact = WslPlatform._classify_wasapi_start_error("no_mic:wasapi_endpoint_inactive")
        self.assertIsInstance(err_inact, NoMicrophoneError)
        self.assertEqual(err_inact.reason_code, "no_mic")
        self.assertEqual(err_inact.hud_state, "no_mic")

        # 2. Core Win32/WASAPI startup & reopen gate invariants in win_shim/*.cs
        shim = read_win_shim_source()
        start_rec_block = shim.split("public static bool StartRecording(bool loopback, long recGen, out string error)", 1)[1].split(
            "public static byte[] StopRecording(out string error)", 1
        )[0]
        self.assertLess(
            start_rec_block.index('"mic_busy:wasapi_startup_no_frames"'),
            start_rec_block.index("sess.InitOk = true;"),
        )
        reopen_block = start_rec_block.split("if (reopened) {", 1)[1]
        self.assertLess(
            reopen_block.index("WasapiReopenVerifyTimeoutMs"),
            reopen_block.index('EnqueueAudioEvent("rec_recovered"'),
        )
        self.assertIn("PeekMessage(out pm, IntPtr.Zero, 0, 0, 0);", start_rec_block)
        self.assertIn("HasPendingStopOrQuitCmd()", start_rec_block)

        # 3. End-to-end WSL stdio JSONL shim:
        #    (a) PTT <850ms release on charging-case 0-frame startup shows ONLY single mic_unavailable toast;
        #    (b) PTT <850ms release when first frame succeeds closes cleanly via queued ptt_stop;
        #    (c) Direct concurrent cancel_recording() both AFTER and BEFORE rec_start stdin write preserves order & stops device.
        mock_shim_code = (
            "import json, sys, threading\n"
            "for _s in (sys.stdin, sys.stdout):\n"
            "    if hasattr(_s, 'reconfigure'):\n"
            "        _s.reconfigure(encoding='utf-8')\n"
            "lock = threading.Lock()\n"
            "def emit(obj):\n"
            "    with lock:\n"
            "        sys.stdout.write(json.dumps(obj) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "emit({'event': 'ready', 'ui_culture': 'zh-CN'})\n"
            "cmds = []\n"
            "rec_cmds = []\n"
            "hold_evt = threading.Event()\n"
            "device_recording = [False]\n"
            "scenario = ['fail_0frames_ptt']\n"
            "for raw in iter(sys.stdin.readline, ''):\n"
            "    if not raw.strip():\n"
            "        continue\n"
            "    msg = json.loads(raw)\n"
            "    op = msg.get('cmd')\n"
            "    seq = int(msg.get('seq_id') or 0)\n"
            "    with lock:\n"
            "        cmds.append(msg)\n"
            "        if op in ('rec_start', 'rec_stop'):\n"
            "            rec_cmds.append(op)\n"
            "    if op == 'set_scenario':\n"
            "        scenario[0] = str(msg.get('mode') or '')\n"
            "        hold_evt.clear()\n"
            "        with lock:\n"
            "            cmds.clear()\n"
            "            rec_cmds.clear()\n"
            "        emit({'type': 'reply', 'reply': 'set_scenario', 'seq_id': seq, 'ok': True})\n"
            "    elif op == 'inject_hotkey':\n"
            "        emit({'type': 'reply', 'reply': 'inject_hotkey', 'seq_id': seq, 'ok': True})\n"
            "        emit({'event': msg.get('hk_event'), 'hwnd': 77, 'process': 'WindowsTerminal', 'title': 'codex'})\n"
            "    elif op == 'rec_start':\n"
            "        sc = scenario[0]\n"
            "        if sc == 'fail_0frames_ptt':\n"
            "            emit({'event': 'ptt_stop', 'hwnd': 77, 'process': 'WindowsTerminal', 'title': 'codex'})\n"
            "            device_recording[0] = False\n"
            "            emit({'type': 'reply', 'reply': 'rec_start', 'seq_id': seq, 'ok': False, 'rec_error': 'mic_busy:wasapi_startup_no_frames'})\n"
            "        elif sc == 'ok_early_ptt_stop':\n"
            "            emit({'event': 'ptt_stop', 'hwnd': 77, 'process': 'WindowsTerminal', 'title': 'codex'})\n"
            "            device_recording[0] = True\n"
            "            emit({'type': 'reply', 'reply': 'rec_start', 'seq_id': seq, 'ok': True, 'rec_error': ''})\n"
            "        elif sc == 'hold_inflight':\n"
            "            emit({'event': 'test_rec_start_received', 'seq_id': seq})\n"
            "            def _delayed_abort(s=seq):\n"
            "                hold_evt.wait(timeout=3.0)\n"
            "                device_recording[0] = False\n"
            "                emit({'type': 'reply', 'reply': 'rec_start', 'seq_id': s, 'ok': False, 'rec_error': 'mic_busy:wasapi_aborted'})\n"
            "            threading.Thread(target=_delayed_abort, daemon=True).start()\n"
            "        else:\n"
            "            device_recording[0] = True\n"
            "            emit({'type': 'reply', 'reply': 'rec_start', 'seq_id': seq, 'ok': True, 'rec_error': ''})\n"
            "    elif op == 'rec_stop':\n"
            "        was_rec = device_recording[0]\n"
            "        device_recording[0] = False\n"
            "        hold_evt.set()\n"
            "        emit({'type': 'reply', 'reply': 'rec_stop', 'seq_id': seq, 'ok': False, 'pcm_bytes': 0, 'wav_b64': '', 'rec_error': 'wasapi_zero_packets' if was_rec else 'not_recording'})\n"
            "    elif op == 'dump_state':\n"
            "        with lock:\n"
            "            snap_cmds = list(cmds)\n"
            "            snap_rec = list(rec_cmds)\n"
            "        emit({'type': 'reply', 'reply': 'dump_state', 'seq_id': seq, 'ok': True, 'cmds': snap_cmds, 'rec_cmds': snap_rec, 'device_recording': device_recording[0]})\n"
            "    elif op == 'quit':\n"
            "        device_recording[0] = False\n"
            "        hold_evt.set()\n"
            "        break\n"
            "    else:\n"
            "        emit({'type': 'reply', 'reply': op, 'seq_id': seq, 'ok': True})\n"
        )
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            cfg = Config(
                hotkey=HotkeyConfig(trigger_mode="push_to_talk", debounce_ms=0),
                audio=AudioConfig(wsl_source="auto", beep=True),
                ui=UiConfig(language="zh"),
            )
            wplat = WslPlatform(
                cfg,
                env=_win_isolated_os_env({"HOME": td}),
                shim_cmd_factory=lambda: [sys.executable, "-X", "utf8", "-u", "-c", mock_shim_code],
            )
            wplat._primary_winmm = True
            wplat._use_winmm = True
            pulse_called = False

            def _forbid_pulse(*_a: object, **_k: object) -> None:
                nonlocal pulse_called
                pulse_called = True
                raise AssertionError("PulseAudio fallback must not run on WASAPI busy/cancel/shutdown")

            wplat._ff_rec.start = _forbid_pulse  # type: ignore[method-assign]
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=wplat,
                asr_provider=_FakeAsr("unused"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            rec_start_seen = threading.Event()
            hotkey_done_count = 0
            hotkey_cv = threading.Condition()

            def _on_shim_event(m: dict[str, object]) -> None:
                nonlocal hotkey_done_count
                ev = str(m.get("event") or "")
                if ev == "test_rec_start_received":
                    rec_start_seen.set()
                    return
                if ev in ("toggle", "ptt_start", "ptt_stop", "ptt_cancel"):
                    daemon.handle_trigger(ev, _window_from_mapping(m), from_hotkey=True)
                    with hotkey_cv:
                        hotkey_done_count += 1
                        hotkey_cv.notify_all()

            try:
                wplat.start_event_listener(_on_shim_event)

                # (a) Charging-case 0-frame failure + <850ms PTT release -> single mic_no_stream toast, idle state
                wplat._shim_rpc({"cmd": "inject_hotkey", "hk_event": "ptt_start"}, timeout_sec=2.0)
                with hotkey_cv:
                    self.assertTrue(hotkey_cv.wait_for(lambda: hotkey_done_count >= 2, timeout=2.0))
                self.assertEqual(daemon.state, "idle")
                self.assertFalse(pulse_called)
                self.assertEqual(daemon.last_result.get("skipped_reason"), "mic_no_stream")
                self.assertIn("mic_busy:wasapi_startup_no_frames", daemon.last_result.get("error", ""))

                st_a = wplat._shim_rpc({"cmd": "dump_state"}, timeout_sec=2.0) or {}
                hud_a = [c for c in (st_a.get("cmds") or []) if c.get("cmd") == "hud"]
                beep_a = [c.get("kind") for c in (st_a.get("cmds") or []) if c.get("cmd") == "beep"]
                self.assertEqual([c.get("state") for c in hud_a], ["mic_no_stream"])
                self.assertEqual(hud_a[0].get("layer"), "toast")
                self.assertIs(hud_a[0].get("clear_main"), True)
                self.assertEqual(hud_a[0].get("duration_ms"), 4500)
                self.assertEqual(hud_a[0].get("text"), "! 麦克风无音频流，请检查耳机/设备")
                self.assertEqual(beep_a, ["error"])
                self.assertEqual(st_a.get("rec_cmds"), ["rec_start"])
                self.assertIs(st_a.get("device_recording"), False)

                # (b) <850ms PTT release when first frame arrives -> queued ptt_stop stops capture cleanly
                with hotkey_cv:
                    hotkey_done_count = 0
                wplat._shim_rpc({"cmd": "set_scenario", "mode": "ok_early_ptt_stop"}, timeout_sec=2.0)
                wplat._shim_rpc({"cmd": "inject_hotkey", "hk_event": "ptt_start"}, timeout_sec=2.0)
                with hotkey_cv:
                    self.assertTrue(hotkey_cv.wait_for(lambda: hotkey_done_count >= 2, timeout=2.0))
                # Wait for background utterance worker to finish processing empty audio back to idle
                with daemon._queue_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(
                            lambda: daemon.state == "idle" and daemon._active_workers == 0 and not daemon._pipeline_tasks,
                            timeout=2.0,
                        )
                    )
                st_b = wplat._shim_rpc({"cmd": "dump_state"}, timeout_sec=2.0) or {}
                self.assertEqual(st_b.get("rec_cmds"), ["rec_start", "rec_stop"])
                self.assertIs(st_b.get("device_recording"), False)
                self.assertEqual(daemon.state, "idle")

                # (c1) Concurrent cancel_recording() AFTER rec_start is received by shim -> ordered ['rec_start', 'rec_stop']
                rec_start_seen.clear()
                wplat._shim_rpc({"cmd": "set_scenario", "mode": "hold_inflight"}, timeout_sec=2.0)
                start_err: list[BaseException] = []
                start_done = threading.Event()

                def _bg_start() -> None:
                    try:
                        wplat.start_recording(rt, seq_id=99)
                    except BaseException as exc:
                        start_err.append(exc)
                    finally:
                        start_done.set()

                threading.Thread(target=_bg_start, daemon=True).start()
                self.assertTrue(rec_start_seen.wait(timeout=2.0))
                wplat.cancel_recording()
                self.assertTrue(start_done.wait(timeout=2.0))
                self.assertEqual(len(start_err), 1)
                self.assertIsInstance(start_err[0], MicrophoneUnavailableError)
                st_c1 = wplat._shim_rpc({"cmd": "dump_state"}, timeout_sec=2.0) or {}
                self.assertEqual(st_c1.get("rec_cmds"), ["rec_start", "rec_stop"])
                self.assertIs(st_c1.get("device_recording"), False)
                self.assertIsNone(wplat._rec_session)

                # (c2) Concurrent cancel_recording() BEFORE rec_start writes to stdin -> never inverted ['rec_stop', 'rec_start']
                wplat._shim_rpc({"cmd": "set_scenario", "mode": "ok_immediate"}, timeout_sec=2.0)
                orig_ensure = wplat._ensure_shim
                entered_ensure = threading.Event()
                release_ensure = threading.Event()

                def _paused_ensure(
                    *,
                    ignore_cooldown: bool = False,
                    stop_evt: object = None,
                    deadline: float | None = None,
                    cancel_token: object = None,
                ) -> bool:
                    ok = orig_ensure(
                        ignore_cooldown=ignore_cooldown,
                        stop_evt=stop_evt,
                        deadline=deadline,
                        cancel_token=cancel_token,
                    )
                    if not entered_ensure.is_set():
                        entered_ensure.set()
                        release_ensure.wait(timeout=2.0)
                    return ok

                wplat._ensure_shim = _paused_ensure  # type: ignore[method-assign]
                pre_err: list[BaseException] = []
                pre_done = threading.Event()

                def _bg_pre_start() -> None:
                    try:
                        wplat.start_recording(rt, seq_id=100)
                    except BaseException as exc:
                        pre_err.append(exc)
                    finally:
                        pre_done.set()

                try:
                    threading.Thread(target=_bg_pre_start, daemon=True).start()
                    self.assertTrue(entered_ensure.wait(timeout=2.0))
                    wplat.cancel_recording()
                    release_ensure.set()
                    self.assertTrue(pre_done.wait(timeout=2.0))
                finally:
                    wplat._ensure_shim = orig_ensure  # type: ignore[method-assign]

                self.assertEqual(len(pre_err), 1)
                self.assertIsInstance(pre_err[0], MicrophoneUnavailableError)
                st_c2 = wplat._shim_rpc({"cmd": "dump_state"}, timeout_sec=2.0) or {}
                self.assertEqual(st_c2.get("rec_cmds"), [])
                self.assertIs(st_c2.get("device_recording"), False)
                self.assertIsNone(wplat._rec_session)
                self.assertFalse(pulse_called)

                # (d) Shutdown/close during in-flight rec_start with wsl_source='auto' must NEVER spawn PulseAudio fallback
                rec_start_seen.clear()
                wplat._shim_rpc({"cmd": "set_scenario", "mode": "hold_inflight"}, timeout_sec=2.0)
                close_err: list[BaseException] = []
                close_done = threading.Event()

                def _bg_close_start() -> None:
                    try:
                        wplat.start_recording(rt, seq_id=101)
                    except BaseException as exc:
                        close_err.append(exc)
                    finally:
                        close_done.set()

                threading.Thread(target=_bg_close_start, daemon=True).start()
                self.assertTrue(rec_start_seen.wait(timeout=2.0))
                daemon.close()
                self.assertTrue(close_done.wait(timeout=2.0))
                self.assertEqual(len(close_err), 1)
                self.assertFalse(pulse_called)
            finally:
                daemon.close()

    def test_wsl_wasapi_startup_reopen_count_diag_success_and_failure(self) -> None:
        import base64
        import struct
        from unittest import mock
        from agent_voice_input.audio_proc import pack_pcm16_mono_wav
        from agent_voice_input.config import AudioConfig, HotkeyConfig, RefinerConfig
        from agent_voice_input.diagnose import DIAG_FILENAME
        from agent_voice_input.platform_common import _ShimWriteTimeout
        from agent_voice_input.platform_wsl import WslPlatform

        voiced_wav = pack_pcm16_mono_wav(struct.pack("<6400h", *([6000 if (i % 8 < 4) else -6000 for i in range(6400)])))
        voiced_b64 = base64.b64encode(voiced_wav).decode("ascii")
        mock_shim_code = (
            "import json, sys\n"
            "for _s in (sys.stdin, sys.stdout):\n"
            "    if hasattr(_s, 'reconfigure'):\n"
            "        _s.reconfigure(encoding='utf-8')\n"
            "def emit(obj):\n"
            "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
            "    sys.stdout.flush()\n"
            f"VOICED_B64 = {voiced_b64!r}\n"
            "emit({'event': 'ready', 'ui_culture': 'en-US'})\n"
            "mode = ['ok_reopen']\n"
            "for raw in iter(sys.stdin.readline, ''):\n"
            "    if not raw.strip():\n"
            "        continue\n"
            "    msg = json.loads(raw)\n"
            "    op = msg.get('cmd')\n"
            "    seq = int(msg.get('seq_id') or 0)\n"
            "    if op == 'set_mode':\n"
            "        mode[0] = str(msg.get('mode') or '')\n"
            "        emit({'type': 'reply', 'reply': 'set_mode', 'seq_id': seq, 'ok': True})\n"
            "    elif op == 'rec_start':\n"
            "        m = mode[0]\n"
            "        if m == 'ok_reopen':\n"
            "            emit({'type': 'reply', 'reply': 'rec_start', 'seq_id': seq, 'ok': True, 'rec_error': '', 'startup_reopen_count': 1})\n"
            "        elif m == 'ok_clean':\n"
            "            emit({'type': 'reply', 'reply': 'rec_start', 'seq_id': seq, 'ok': True, 'rec_error': ''})\n"
            "        elif m == 'fail_reopen':\n"
            "            emit({'type': 'reply', 'reply': 'rec_start', 'seq_id': seq, 'ok': False, 'rec_error': 'mic_busy:wasapi_startup_no_frames', 'startup_reopen_count': 1})\n"
            "        elif m == 'ok_bad_types':\n"
            "            emit({'type': 'reply', 'reply': 'rec_start', 'seq_id': seq, 'ok': True, 'rec_error': '', 'startup_reopen_count': True})\n"
            "        else:\n"
            "            emit({'type': 'reply', 'reply': 'rec_start', 'seq_id': seq, 'ok': False, 'rec_error': 'mic_busy:wasapi_startup_no_frames', 'startup_reopen_count': 0})\n"
            "    elif op == 'rec_stop':\n"
            "        emit({'type': 'reply', 'reply': 'rec_stop', 'seq_id': seq, 'ok': True, 'rec_gen': int(msg.get('rec_gen') or 0), 'pcm_bytes': 12800, 'wav_b64': VOICED_B64, 'rec_error': ''})\n"
            "    elif op == 'paste':\n"
            "        emit({'type': 'reply', 'reply': 'paste', 'seq_id': seq, 'ok': True, 'pasted': True, 'clipboard': False, 'reason': 'ok', 'fg_process': 'WindowsTerminal'})\n"
            "    elif op == 'fg_window':\n"
            "        emit({'type': 'reply', 'reply': 'fg_window', 'seq_id': seq, 'ok': True, 'hwnd': 77, 'pid': 123, 'process': 'WindowsTerminal', 'title': 'codex'})\n"
            "    elif op == 'key_state':\n"
            "        emit({'type': 'reply', 'reply': 'key_state', 'seq_id': seq, 'ok': True, 'hotkey_held': False})\n"
            "    elif op == 'quit':\n"
            "        break\n"
            "    else:\n"
            "        emit({'type': 'reply', 'reply': op, 'seq_id': seq, 'ok': True})\n"
        )
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            cfg = Config(
                hotkey=HotkeyConfig(trigger_mode="tap_toggle", debounce_ms=0),
                audio=AudioConfig(wsl_source="auto", tail_drain_sec=0.0, beep=False),
                refiner=RefinerConfig(provider="off"),
            )
            wplat = WslPlatform(
                cfg,
                env=_win_isolated_os_env({"HOME": td}),
                shim_cmd_factory=lambda: [sys.executable, "-X", "utf8", "-u", "-c", mock_shim_code],
            )
            wplat._primary_winmm = True
            wplat._use_winmm = True
            pulse_called = False

            def _forbid_pulse(*_a: object, **_k: object) -> None:
                nonlocal pulse_called
                pulse_called = True
                raise AssertionError("PulseAudio fallback must not run on WASAPI startup reopen failure")

            wplat._ff_rec.start = _forbid_pulse  # type: ignore[method-assign]
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=wplat,
                asr_provider=_FakeAsr("hello world"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            win = ForegroundWindow(77, "WindowsTerminal", "codex")
            try:
                # 1) ok=True with startup_reopen_count=1 -> diag.jsonl records startup_reopen_count=1
                self.assertTrue(daemon.handle_trigger("toggle", win)["ok"])
                self.assertEqual(wplat.startup_stats(), {"reopen_count": 1})
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", win)["ok"])
                with daemon._commit_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(
                            lambda: daemon.state == "idle" and daemon._active_workers == 0 and not daemon._pipeline_tasks,
                            timeout=3.0,
                        )
                    )

                # 2) ok=False with startup_reopen_count=1 -> exception carries attribute -> diag.jsonl records 1, no PulseAudio fallback
                wplat._shim_rpc({"cmd": "set_mode", "mode": "fail_reopen"}, timeout_sec=2.0)
                daemon._last_trigger_ts = -1e9
                r_fail = daemon.handle_trigger("toggle", win)
                self.assertFalse(r_fail["ok"])
                self.assertEqual(r_fail.get("skipped_reason"), "mic_no_stream")
                self.assertFalse(pulse_called)

                # 3) ok=True without startup_reopen_count -> omitted sparsely (no leak from prior utterances)
                wplat._shim_rpc({"cmd": "set_mode", "mode": "ok_clean"}, timeout_sec=2.0)
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", win)["ok"])
                self.assertEqual(wplat.startup_stats(), {})
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", win)["ok"])
                with daemon._commit_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(
                            lambda: daemon.state == "idle" and daemon._active_workers == 0 and not daemon._pipeline_tasks,
                            timeout=3.0,
                        )
                    )

                # 4) ok=True with invalid boolean startup_reopen_count -> ignored/omitted
                wplat._shim_rpc({"cmd": "set_mode", "mode": "ok_bad_types"}, timeout_sec=2.0)
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", win)["ok"])
                self.assertEqual(wplat.startup_stats(), {})
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", win)["ok"])
                with daemon._commit_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(
                            lambda: daemon.state == "idle" and daemon._active_workers == 0 and not daemon._pipeline_tasks,
                            timeout=3.0,
                        )
                    )

                # 5) ok=False with startup_reopen_count=0 -> omitted sparsely
                wplat._shim_rpc({"cmd": "set_mode", "mode": "fail_zero"}, timeout_sec=2.0)
                daemon._last_trigger_ts = -1e9
                r_fail0 = daemon.handle_trigger("toggle", win)
                self.assertFalse(r_fail0["ok"])
                self.assertFalse(pulse_called)

                # 6) ok=True with startup_reopen_count=1, then stop_recording() raises _ShimWriteTimeout(not_sent)
                #    -> failure diag record MUST retain startup_reopen_count=1
                wplat._shim_rpc({"cmd": "set_mode", "mode": "ok_reopen"}, timeout_sec=2.0)
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", win)["ok"])
                self.assertEqual(wplat.startup_stats(), {"reopen_count": 1})
                daemon._last_trigger_ts = -1e9
                with mock.patch.object(
                    wplat,
                    "stop_recording",
                    side_effect=_ShimWriteTimeout("stop write timed out before send", write_status="not_sent"),
                ):
                    r_stop_fail = daemon.handle_trigger("toggle", win)
                self.assertFalse(r_stop_fail["ok"])

                # 7) Next clean recording after failed stop MUST NOT inherit prior startup_reopen_count
                wplat._shim_rpc({"cmd": "set_mode", "mode": "ok_clean"}, timeout_sec=2.0)
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", win)["ok"])
                self.assertEqual(wplat.startup_stats(), {})
                daemon._last_trigger_ts = -1e9
                self.assertTrue(daemon.handle_trigger("toggle", win)["ok"])
                with daemon._commit_cv:
                    self.assertTrue(
                        daemon._commit_cv.wait_for(
                            lambda: daemon.state == "idle" and daemon._active_workers == 0 and not daemon._pipeline_tasks,
                            timeout=3.0,
                        )
                    )
            finally:
                daemon.close()

            lines = [
                json.loads(ln)
                for ln in (rt / DIAG_FILENAME).read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(lines), 7)
            self.assertTrue(lines[0]["ok"])
            self.assertEqual(lines[0]["startup_reopen_count"], 1)
            self.assertFalse(lines[1]["ok"])
            self.assertEqual(lines[1]["skipped_reason"], "mic_no_stream")
            self.assertEqual(lines[1]["startup_reopen_count"], 1)
            self.assertTrue(lines[2]["ok"])
            self.assertNotIn("startup_reopen_count", lines[2])
            self.assertTrue(lines[3]["ok"])
            self.assertNotIn("startup_reopen_count", lines[3])
            self.assertFalse(lines[4]["ok"])
            self.assertNotIn("startup_reopen_count", lines[4])
            self.assertFalse(lines[5]["ok"])
            self.assertEqual(lines[5]["startup_reopen_count"], 1)
            self.assertTrue(lines[6]["ok"])
            self.assertNotIn("startup_reopen_count", lines[6])

    def test_v091_noop_passthrough_telemetry_openrouter_refiner_cache_and_pipeline_single_hop(self) -> None:
        from unittest import mock
        from agent_voice_input import prompts
        from agent_voice_input.daemon import build_pipeline_summary, run_pipeline_once
        from agent_voice_input.prompts import REFINER_SYSTEM_PROMPT
        from agent_voice_input.refiner_core import NoopRefiner, attach_single_hop_context
        from agent_voice_input.workspace_ctx import SessionMatch

        # 1. prompts.py shared constants match refiner exports and enforce backtick/silence rules on single-hop
        self.assertEqual(prompts.REFINER_SYSTEM_PROMPT, REFINER_SYSTEM_PROMPT)
        self.assertIn("never `refiner.py`", prompts.SINGLE_HOP_SYSTEM_PROMPT)
        self.assertIn("output nothing at all", prompts.SINGLE_HOP_SYSTEM_PROMPT)

        # 2. NoopRefiner forwards single-hop AsrResult token & context telemetry cleanly
        sh_asr_res = AsrResult(
            text="一步到位结果",
            provider="dashscope",
            model="qwen3.8-omni-flash",
            latency_ms=890,
            is_single_hop_refined=True,
            input_tokens=12321,
            cached_input_tokens=10752,
            output_tokens=15,
            reasoning_tokens=0,
            context_chars=65432,
            context_chunks=2,
            audio_tokens=210,
        )
        noop_res = NoopRefiner().refine(sh_asr_res)
        self.assertEqual(noop_res.used_fallback, "single_hop_passthrough")
        self.assertEqual(noop_res.input_tokens, 12321)
        self.assertEqual(noop_res.cached_input_tokens, 10752)
        self.assertEqual(noop_res.output_tokens, 15)
        self.assertEqual(noop_res.reasoning_tokens, 0)
        self.assertEqual(noop_res.audio_tokens, 210)
        self.assertEqual(noop_res.context_chars, 65432)
        self.assertEqual(noop_res.context_chunks, 2)

        # 3. OpenRouter Stage 2 refiner attaches cache_control on last sealed block for google/*,
        #    while DashScope keeps user.content as a single plain string
        seen_reqs: list[HttpRequest] = []

        def tx(req: HttpRequest) -> HttpResponse:
            seen_reqs.append(req)
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "精修文本"}}]}).encode("utf-8"),
            )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jpath = root / "sess.jsonl"
            jpath.write_text(
                "\n".join(
                    json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": ("长历史块内容_" * 5000) + f"#{i}"})
                    for i in range(4)
                )
                + "\n",
                encoding="utf-8",
            )
            tracker = SessionTracker(home_dir=root, runtime_dir=root / "rt", proc_root=root / "no_proc", env={})
            snap = tracker.sync_session(
                match=SessionMatch(cli="agy", session_id="s-cache", jsonl_path=str(jpath), cwd="", matched_by="test"),
                include_git_info=False,
            )
            assert snap is not None

            env = {"OPENROUTER_API_KEY": "sk-or-" + ("x" * 16), "DASHSCOPE_API_KEY": "sk-ali-" + ("y" * 16)}
            cfg_or = Config(refiner=RefinerConfig(provider="openrouter"))
            or_ref = create_refiner(cfg_or, resolve_credentials(cfg_or, env), env=env, transport=tx)
            or_out = or_ref.refine("初稿", session_key=snap.session_key, tracker=tracker)
            self.assertGreaterEqual(or_out.context_chunks, 2)
            or_msg_content = json.loads(seen_reqs[0].body.decode("utf-8"))["messages"][1]["content"]
            self.assertIsInstance(or_msg_content, list)
            sealed_idx = or_out.context_chunks - 2
            self.assertEqual(or_msg_content[sealed_idx].get("cache_control"), {"type": "ephemeral"})
            self.assertNotIn("cache_control", or_msg_content[or_out.context_chunks - 1])

            seen_reqs.clear()
            cfg_ali = Config(refiner=RefinerConfig(provider="dashscope"))
            ali_ref = create_refiner(cfg_ali, resolve_credentials(cfg_ali, env), env=env, transport=tx)
            ali_ref.refine("初稿", session_key=snap.session_key, tracker=tracker)
            ali_msg_content = json.loads(seen_reqs[0].body.decode("utf-8"))["messages"][1]["content"]
            self.assertIsInstance(ali_msg_content, str)

            # 4. run_pipeline_once attaches 50K blocks for terminal single-hop ASR, skips sync in coding_gui,
            #    and propagates single-hop token telemetry into build_pipeline_summary
            seen_ctxs: list[Any] = []

            class _FakeSingleHopAsr:
                provider_name = "dashscope"
                single_hop = True

                def transcribe(self, wav_bytes: bytes, context=None, **kw) -> AsrResult:
                    seen_ctxs.append(context)
                    return sh_asr_res

            voiced = _voiced_wav()
            tracker_term = mock.MagicMock(wraps=tracker)
            tracker_term.sync_session.return_value = snap
            res_term = run_pipeline_once(
                voiced,
                cfg=Config(refiner=RefinerConfig(provider="codex")),
                tracker=tracker_term,
                asr_provider=_FakeSingleHopAsr(),  # type: ignore[arg-type]
                origin_window=ForegroundWindow(1, "WindowsTerminal.exe", "agy [#s-cache]"),
                dry_run=True,
                env=env,
            )
            self.assertTrue(res_term.ok)
            self.assertGreaterEqual(len(seen_ctxs[0].context_blocks), 2)
            summary_term = build_pipeline_summary(1, res_term, dry_run=True)
            self.assertEqual(summary_term["input_tokens"], 12321)
            self.assertEqual(summary_term["cached_input_tokens"], 10752)
            self.assertEqual(summary_term["cache_hit_pct"], 87.3)
            self.assertNotIn("asr_input_tokens", summary_term)

            # coding_gui MUST isolate background CLI sessions in single-hop mode too
            seen_ctxs.clear()
            res_ide = run_pipeline_once(
                voiced,
                cfg=Config(refiner=RefinerConfig(provider="codex")),
                tracker=tracker,
                asr_provider=_FakeSingleHopAsr(),  # type: ignore[arg-type]
                origin_window=ForegroundWindow(2, "Code.exe", "refiner.py - Visual Studio Code"),
                dry_run=True,
                env=env,
            )
            self.assertTrue(res_ide.ok)
            self.assertEqual(seen_ctxs[0].context_blocks, ())
            self.assertEqual(seen_ctxs[0].mode, "agent")

            # attach_single_hop_context in general mode AND context_max_chars=0/include_git_status=False
            # clears legacy dialog_text & git_status so single-hop ASR never leaks disabled context!
            base_with_legacy = tracker.build_asr_context(snap, mode="agent")
            self.assertTrue(base_with_legacy.dialog_text)
            gen_ctx = attach_single_hop_context(
                Config(),
                base_with_legacy,
                tracker=tracker,
                session_key=snap.session_key,
                mode="general",
            )
            self.assertEqual(gen_ctx.mode, "general")
            self.assertEqual(gen_ctx.context_blocks, ())
            self.assertEqual(gen_ctx.git_block, "")
            self.assertEqual(gen_ctx.dialog_text, "")
            self.assertEqual(gen_ctx.git_status, "")
            self.assertTrue(gen_ctx.single_hop_prepared)

            cfg_zero_ctx = Config(refiner=RefinerConfig(context_max_chars=0, include_git_status=False))
            zero_ctx = attach_single_hop_context(
                cfg_zero_ctx,
                AsrContext(hotwords=["SessionTracker"], dialog_text="SECRET_DIALOG_LEAK", git_status="SECRET_GIT_LEAK"),
                tracker=tracker,
                session_key=snap.session_key,
                mode="agent",
            )
            self.assertEqual(zero_ctx.context_blocks, ())
            self.assertEqual(zero_ctx.git_block, "")
            self.assertEqual(zero_ctx.dialog_text, "")
            self.assertEqual(zero_ctx.git_status, "")
            self.assertTrue(zero_ctx.single_hop_prepared)

            sh_reqs: list[HttpRequest] = []
            from agent_voice_input.asr_providers import create_asr_provider

            def sh_tx(r: HttpRequest) -> HttpResponse:
                sh_reqs.append(r)
                return HttpResponse(200, {"content-type": "application/json"}, json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8"))

            cfg_sh_ali = Config()
            cfg_sh_ali.asr.provider = "dashscope"
            cfg_sh_ali.asr.model = "qwen3.8-omni-flash"
            sh_prov = create_asr_provider(cfg_sh_ali, resolve_credentials(cfg_sh_ali, env), env=env, transport=sh_tx)
            sh_prov.transcribe(voiced, context=zero_ctx)
            sh_user_txt = json.dumps(json.loads(sh_reqs[0].body.decode("utf-8"))["messages"][1]["content"], ensure_ascii=False)
            self.assertNotIn("SECRET_DIALOG_LEAK", sh_user_txt)
            self.assertNotIn("SECRET_GIT_LEAK", sh_user_txt)
            self.assertNotIn("<session_context>", sh_user_txt)

            # Direct programmatic create_refiner rejects openai-compatible missing base_url / model (never leaks to api.openai.com)
            with self.assertRaises(ConfigError):
                create_refiner(Config(refiner=RefinerConfig(provider="openai-compatible", model="deepseek-flash")), env=env)
            with self.assertRaises(ConfigError):
                create_refiner(Config(refiner=RefinerConfig(provider="openai-compatible", base_url="https://api.deepseek.com/v1")), env=env)

            # _clean_out strips echoed <asr_draft_to_clean> wrapper unless literal tag existed in input draft
            from agent_voice_input.refiner_core import _clean_out

            self.assertEqual(_clean_out("<asr_draft_to_clean>\n精修正文", "原始初稿"), "精修正文")
            self.assertEqual(_clean_out("<asr_draft_to_clean>\n精修正文\n</asr_draft_to_clean>", "原始初稿"), "精修正文")
            self.assertEqual(_clean_out("<asr_draft_to_clean> 字面讨论", "<asr_draft_to_clean> 字面讨论"), "<asr_draft_to_clean> 字面讨论")

            # _cmd_doctor reports single-hop passthrough bypass and succeeds (rc=0) even without Codex login
            import io
            from agent_voice_input import cli_doctor as cli_doctor_mod

            cfg_doc_sh = Config(refiner=RefinerConfig(provider="codex"))
            cfg_doc_sh.asr.provider = "dashscope"
            cfg_doc_sh.asr.model = "qwen3.8-omni-flash"
            buf_doc_sh = io.StringIO()
            no_codex_env = {"HOME": str(root / "empty_home"), "AGENT_VOICE_INPUT_RUNTIME_DIR": str(root / "rt_doc"), "DASHSCOPE_API_KEY": env["DASHSCOPE_API_KEY"], "PATH": ""}
            with (
                mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=False),
                mock.patch("agent_voice_input.platform_windows.is_native_windows", return_value=False),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.platform", "linux"),
                mock.patch("sys.stdout", buf_doc_sh),
            ):
                rc_doc_sh = cli_doctor_mod._cmd_doctor(cfg_doc_sh, no_codex_env)
            self.assertEqual(rc_doc_sh, 0, buf_doc_sh.getvalue())
            self.assertIn("bypassed (single-hop ASR passthrough", buf_doc_sh.getvalue())


class V092aInflightCancelAndConcurrentStage2Tests(unittest.TestCase):
    def test_slow_sse_stream_instant_cancel_failed_stash_and_zero_pool_pollution(self) -> None:
        from agent_voice_input.cancel import CancelToken
        from agent_voice_input.http_transport import _KEEPALIVE_POOL, urllib_http_transport
        from agent_voice_input.audio_proc import list_failed_audios

        first_delta_received = threading.Event()
        release_server_hang = threading.Event()

        def responder(handler: http.server.BaseHTTPRequestHandler, rec: dict[str, object]) -> None:
            if rec["seq"] == 1:
                handler.send_response(200)
                handler.send_header("Transfer-Encoding", "chunked")
                handler.send_header("Connection", "keep-alive")
                handler.end_headers()
                partial = (
                    f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': 'POISON_LEFTOVER_CHUNK'}, ensure_ascii=False)}\n\n"
                ).encode("utf-8")
                handler.wfile.write(f"{len(partial):x}\r\n".encode("ascii") + partial + b"\r\n")
                handler.wfile.flush()
                first_delta_received.set()
                release_server_hang.wait(timeout=15.0)
                handler.close_connection = True
                return
            _LocalResponsesServer.send_sse_200(
                handler,
                _sse_completed_frames(["第二句干净连接成功"]),
            )

        srv = _LocalResponsesServer(responder=responder)
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                rt = root / "runtime"
                rt.mkdir()
                cfg = Config(refiner=RefinerConfig(provider="openai", api="responses", base_url=srv.base_url, timeout_sec=10.0))
                env = {"OPENAI_API_KEY": "sk-unit-test-v092a"}
                ref = OpenAIResponsesRefiner(cfg, env=env)
                plat = _FakePlatform()
                daemon = VoiceInputDaemon(
                    cfg,
                    env=env,
                    runtime_dir=rt,
                    platform=plat,
                    asr_provider=_FakeAsr("第一句原始草稿绝不能回退上屏"),
                    refiner=ref,
                    tracker=_isolated_tracker(rt),
                    paste_settle_sec=0.0,
                )
                try:
                    daemon.handle_trigger("toggle")
                    daemon._last_trigger_ts = -1e9
                    s1 = daemon.handle_trigger("toggle")
                    self.assertTrue(first_delta_received.wait(timeout=10.0))

                    t_c0 = time.monotonic()
                    c_resp = daemon.handle_cancel()
                    cancel_ms = (time.monotonic() - t_c0) * 1000.0
                    self.assertTrue(c_resp["ok"], c_resp)
                    self.assertEqual(c_resp["cancelled_ids"], [s1["seq_id"]])
                    # handle_cancel() caps its commit-drain wait_for() at 250ms while _commit_worker_loop
                    # runs save_failed_audio() (os.fsync); under CI disk jitter a single fsync can hit that
                    # 250ms cap, so bound well below the 15s server hang / 10s HTTP timeout instead of 150ms.
                    self.assertLess(cancel_ms, 1000.0, f"cancel took too long: {cancel_ms:.1f}ms")
                    self.assertEqual(daemon.state, "idle")
                    self.assertEqual(daemon.handle_control({"cmd": "status"})["pending_count"], 0)
                    self.assertEqual(plat.deliveries, [], "cancelled request must NEVER fall back to asr_draft or paste!")
                    self.assertEqual(plat.hud_events[-1]["state"], "cancelled")
                    self.assertIs(plat.hud_events[-1].get("clear_main"), True)

                    # If handle_cancel() returned at its 250ms wait cap while fsync was still finishing,
                    # wait briefly for _commit_worker_loop to publish the cancelled summary & stashed WAV.
                    cancel_dl = time.monotonic() + 10.0
                    while time.monotonic() < cancel_dl and daemon.last_result.get("seq_id") != s1["seq_id"]:
                        time.sleep(0.01)
                    self.assertEqual(daemon.last_result["skipped_reason"], "cancelled")
                    self.assertFalse(daemon.last_result["ok"])

                    failed_wavs = list_failed_audios(rt)
                    self.assertEqual(len(failed_wavs), 1)
                    assert_private_file_mode(self, failed_wavs[0], 0o600, allow_inherited_from_private_parent=True)

                    # Immediately run utterance #2 on the SAME OpenAIResponsesRefiner pool -> MUST open a fresh socket
                    daemon.asr_provider = _FakeAsr("第二句语音")
                    daemon._last_trigger_ts = -1e9
                    daemon.handle_trigger("toggle")
                    daemon._last_trigger_ts = -1e9
                    s2 = daemon.handle_trigger("toggle")
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline and daemon.last_result.get("seq_id") != s2["seq_id"]:
                        time.sleep(0.02)
                    self.assertTrue(daemon.last_result["ok"], daemon.last_result)
                    self.assertEqual([d[0] for d in plat.deliveries], ["第二句干净连接成功"])
                    self.assertEqual(srv.accepted_conns, 2)
                    self.assertNotEqual(srv.requests[0]["client_port"], srv.requests[1]["client_port"])
                finally:
                    release_server_hang.set()
                    daemon.close()
        finally:
            release_server_hang.set()
            srv.close()

        # Also verify global _KEEPALIVE_POOL (_execute_keepalive) mid-read abort & SSLSocket.shutdown redline
        import ssl

        ssl_shutdown_called = [False]
        orig_ssl_shutdown = ssl.SSLSocket.shutdown

        def _forbid_ssl_shutdown(self_sock: ssl.SSLSocket, *a: object, **kw: object) -> object:
            ssl_shutdown_called[0] = True
            return orig_ssl_shutdown(self_sock, *a, **kw)

        ka_hang_entered = threading.Event()
        ka_release = threading.Event()

        def ka_responder(handler: http.server.BaseHTTPRequestHandler, rec: dict[str, object]) -> None:
            if rec["seq"] == 1:
                handler.send_response(200)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", "128")
                handler.send_header("Connection", "keep-alive")
                handler.end_headers()
                handler.wfile.write(b'{"partial":')
                handler.wfile.flush()
                ka_hang_entered.set()
                ka_release.wait(timeout=15.0)
                handler.close_connection = True
                return
            _LocalResponsesServer.send_json(handler, 200, {"choices": [{"message": {"content": "干净响应"}}]})

        srv_ka = _LocalResponsesServer(responder=ka_responder)
        loopback_no_proxy_env = {
            "HTTP_PROXY": "",
            "http_proxy": "",
            "HTTPS_PROXY": "",
            "https_proxy": "",
            "ALL_PROXY": "",
            "all_proxy": "",
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "no_proxy": "127.0.0.1,localhost,::1",
        }
        try:
            with (
                unittest.mock.patch.dict(os.environ, loopback_no_proxy_env, clear=False),
                unittest.mock.patch.object(ssl.SSLSocket, "shutdown", _forbid_ssl_shutdown),
            ):
                tok = CancelToken()
                err_box: list[Exception] = []

                def _bg_req() -> None:
                    try:
                        urllib_http_transport(
                            HttpRequest(
                                url=f"http://127.0.0.1:{srv_ka.port}/v1/chat/completions",
                                method="POST",
                                headers={"Content-Type": "application/json"},
                                body=b"{}",
                                timeout_sec=8.0,
                                cancel_token=tok,
                            )
                        )
                    except Exception as exc:
                        err_box.append(exc)

                th = threading.Thread(target=_bg_req, daemon=True)
                th.start()
                try:
                    self.assertTrue(ka_hang_entered.wait(timeout=10.0))
                    t0 = time.monotonic()
                    self.assertTrue(tok.cancel("cancelled"))
                    th.join(timeout=10.0)
                    self.assertFalse(th.is_alive())
                    self.assertLess((time.monotonic() - t0) * 1000.0, 1000.0)
                    self.assertEqual(len(err_box), 1)
                    self.assertFalse(ssl_shutdown_called[0])

                    # Next request to same origin on _KEEPALIVE_POOL gets a brand-new connection
                    r2 = urllib_http_transport(
                        HttpRequest(
                            url=f"http://127.0.0.1:{srv_ka.port}/v1/chat/completions",
                            method="POST",
                            headers={"Content-Type": "application/json"},
                            body=b"{}",
                            timeout_sec=10.0,
                        )
                    )
                    self.assertEqual(r2.status, 200)
                    self.assertEqual(srv_ka.accepted_conns, 2)
                finally:
                    ka_release.set()
                    th.join(timeout=10.0)
        finally:
            ka_release.set()
            _KEEPALIVE_POOL.close_all()
            srv_ka.close()

    def test_stage1_backoff_and_doubao_query_polling_cancel_and_retry_source_no_restash(self) -> None:
        from agent_voice_input.asr_doubao import DoubaoAsrProvider
        from agent_voice_input.asr_providers import DashScopeAsrProvider
        from agent_voice_input.cancel import CancelToken
        from agent_voice_input.audio_proc import list_failed_audios

        reset_rate_limit_pacers()
        voiced = _voiced_wav()

        # 1. Stage 1 HTTP 503 retry backoff (5s via Retry-After) wakes promptly (<1.5s CI bound) via CancelToken bound Event
        attempt_1_done = threading.Event()

        def tx_503(_req: HttpRequest) -> HttpResponse:
            attempt_1_done.set()
            return HttpResponse(
                503,
                {"content-type": "application/json", "retry-after": "5"},
                b'{"error":{"message":"overloaded"}}',
            )

        cfg_ds = Config()
        cfg_ds.asr.provider = "dashscope"
        cfg_ds.asr.max_retries = 2
        cfg_ds.asr.timeout_sec = 10.0
        env_ds = {"DASHSCOPE_API_KEY": "sk-ds-test"}
        ds_prov = DashScopeAsrProvider(cfg_ds, resolve_credentials(cfg_ds, env_ds), env=env_ds, transport=tx_503)

        backoff_waiting = threading.Event()

        class _SpyCancelToken(CancelToken):
            def bind_event(self, ev: threading.Event) -> None:
                orig_wait = ev.wait

                def _spy_wait(timeout: float | None = None) -> bool:
                    if attempt_1_done.is_set():
                        backoff_waiting.set()
                    return orig_wait(timeout)

                ev.wait = _spy_wait  # type: ignore[method-assign]
                super().bind_event(ev)

        tok_backoff = _SpyCancelToken()
        res_box: list[object] = []

        def _run_ds() -> None:
            res_box.append(
                run_pipeline_once(
                    voiced,
                    cfg=Config(refiner=RefinerConfig(provider="off")),
                    asr_provider=ds_prov,
                    cancel_token=tok_backoff,
                    audio_source="winmm",
                    dry_run=True,
                    env=env_ds,
                )
            )

        th_ds = threading.Thread(target=_run_ds, daemon=True)
        th_ds.start()
        self.assertTrue(attempt_1_done.wait(timeout=3.0))
        self.assertTrue(backoff_waiting.wait(timeout=3.0), "retry backoff did not enter 5s cancelable wait")
        t_b0 = time.monotonic()
        self.assertTrue(tok_backoff.cancel("cancelled"))
        th_ds.join(timeout=3.0)
        self.assertFalse(th_ds.is_alive())
        self.assertLess((time.monotonic() - t_b0) * 1000.0, 1500.0)
        self.assertEqual(res_box[0].skipped_reason, "cancelled")  # type: ignore[union-attr]

        # 2. Doubao /query polling (5s interval after first /query) wakes promptly (<1.5s CI bound) on CancelToken and retry never re-stashes failed/
        query_entered = threading.Event()
        poll_waiting = threading.Event()

        def tx_doubao(req: HttpRequest) -> HttpResponse:
            if "/flash" in req.url:
                return HttpResponse(
                    200,
                    {"x-api-status-code": "45000030", "x-api-message": "resource not granted"},
                    b"{}",
                )
            if "/submit" in req.url:
                return HttpResponse(200, {"x-api-status-code": "20000000"}, b"{}")
            query_entered.set()
            return HttpResponse(200, {"x-api-status-code": "20000001"}, b"{}")

        class _DoubaoSpyCancelToken(CancelToken):
            def bind_event(self, ev: threading.Event) -> None:
                orig_wait = ev.wait

                def _spy_wait(timeout: float | None = None) -> bool:
                    if query_entered.is_set():
                        poll_waiting.set()
                    return orig_wait(timeout)

                ev.wait = _spy_wait  # type: ignore[method-assign]
                super().bind_event(ev)

        cfg_db = Config(refiner=RefinerConfig(provider="off"))
        cfg_db.asr.provider = "doubao"
        cfg_db.asr.timeout_sec = 12.0
        env_db = {"DOUBAO_ASR_APP_ID": "app-1", "DOUBAO_ASR_API_KEY": "tok-1"}
        db_prov = DoubaoAsrProvider(cfg_db, resolve_credentials(cfg_db, env_db), env=env_db, transport=tx_doubao)

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            tok_db = _DoubaoSpyCancelToken()
            db_res_box: list[object] = []

            def _run_db() -> None:
                db_res_box.append(
                    run_pipeline_once(
                        voiced,
                        cfg=cfg_db,
                        asr_provider=db_prov,
                        cancel_token=tok_db,
                        audio_source="retry",
                        runtime_dir=rt,
                        dry_run=True,
                        env=env_db,
                    )
                )

            with unittest.mock.patch(
                "agent_voice_input.asr_doubao._doubao_poll_wait_sec",
                side_effect=lambda _elapsed: 5.0 if query_entered.is_set() else 0.0,
            ):
                th_db = threading.Thread(target=_run_db, daemon=True)
                th_db.start()
                self.assertTrue(query_entered.wait(timeout=3.0))
                self.assertTrue(poll_waiting.wait(timeout=3.0), "Doubao /query did not enter 5s cancelable poll wait")
                t_q0 = time.monotonic()
                self.assertTrue(tok_db.cancel("cancelled"))
                th_db.join(timeout=3.0)
            self.assertFalse(th_db.is_alive())
            self.assertLess((time.monotonic() - t_q0) * 1000.0, 1500.0)
            out_db = db_res_box[0]
            self.assertFalse(out_db.ok)  # type: ignore[union-attr]
            self.assertEqual(out_db.skipped_reason, "cancelled")  # type: ignore[union-attr]
            self.assertEqual(out_db.saved_audio, "")  # type: ignore[union-attr]
            self.assertEqual(list_failed_audios(rt), [], "retry source must NOT re-stash WAV on cancel")

            # Legacy bare is_cancelled callback keeps 'superseded' & >=15s threshold backward compatibility
            res_legacy = run_pipeline_once(
                voiced,
                cfg=cfg_db,
                asr_provider=_FakeAsr("legacy"),
                is_cancelled=lambda: True,
                audio_source="winmm",
                runtime_dir=rt,
                dry_run=True,
                env=env_db,
            )
            self.assertEqual(res_legacy.skipped_reason, "superseded")
            self.assertEqual(list_failed_audios(rt), [])

            # 3. ChatGPT OAuth refresh cancellation decoupling:
            #    #1 cancels before/during OAuth token fetch -> returns cancelled without poisoning store; #2 refreshes cleanly!
            home_dir = rt / "oauth_cancel_home"
            _write_chatgpt_oauth_store(
                home_dir,
                access_token="oauth-expiring-soon",
                refresh_token="rt-expiring-soon",
                account_sub="sub-cancel-v092a",
                expires_at=int(time.time()) + 30,
                earliest_refresh_at=int(time.time()) - 10,
            )
            refresh_calls = [0]

            def _oauth_refresh_v092a(_m: str, _u: str, _h: dict[str, str], _b: bytes | None, _t: float) -> tuple[int, bytes]:
                refresh_calls[0] += 1
                return (
                    200,
                    json.dumps(
                        {
                            "access_token": "oauth-fresh-v092a",
                            "refresh_token": "rt-unit-000002",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": "openid profile email offline_access chatgpt.tokens.use.direct",
                        }
                    ).encode("utf-8"),
                )

            def _tx_v092a(req: HttpRequest) -> HttpResponse:
                self.assertEqual(req.headers.get("Authorization"), "Bearer oauth-fresh-v092a")
                body = json.loads(req.body.decode("utf-8"))
                last_txt = body["input"][-1]["content"][0]["text"]
                draft = (
                    last_txt.split("<asr_draft_to_clean>\n", 1)[1].split("\n</asr_draft_to_clean>", 1)[0]
                    if "<asr_draft_to_clean>\n" in last_txt
                    else last_txt
                )
                return HttpResponse(
                    200,
                    {"content-type": "text/event-stream"},
                    "".join(_sse_completed_frames([f"CLEAN:{draft}"])).encode("utf-8"),
                )

            cfg_cg = Config(refiner=RefinerConfig(provider="chatgpt", timeout_sec=8.0))
            cref = OpenAIResponsesRefiner(
                cfg_cg,
                provider_name="chatgpt",
                env={"HOME": str(home_dir)},
                oauth_http_request_fn=_oauth_refresh_v092a,
                transport=_tx_v092a,
            )
            try:
                tok_cg1 = CancelToken()
                tok_cg1.cancel("cancelled")
                r_cg1 = cref.refine("请求一被取消", cancel_token=tok_cg1)
                self.assertEqual(r_cg1.used_fallback, "cancelled")
                self.assertEqual(refresh_calls[0], 0)

                r_cg2 = cref.refine("请求二正常刷新")
                self.assertEqual(r_cg2.used_fallback, "")
                self.assertIn("请求二正常刷新", r_cg2.text)
                self.assertEqual(refresh_calls[0], 1)
            finally:
                cref.close()

    def test_out_of_order_stage2_strict_seq_delivery_per_utterance_origin_window_and_queue_wait_ms(self) -> None:
        from agent_voice_input.daemon import read_diag_history
        from agent_voice_input.refiner_core import BaseRefiner

        win_a = ForegroundWindow(hwnd=101, process="WindowsTerminal", title="claude · proj-a [#1111aaaa]")
        win_b = ForegroundWindow(hwnd=202, process="WindowsTerminal", title="codex · proj-b [#2222bbbb]")
        refine_done_order: list[str] = []
        r1_asr_entered = threading.Event()
        s2_waiting_commit = threading.Event()
        s2_refined_evt = threading.Event()

        class _SeqAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self._lock = threading.Lock()
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                with self._lock:
                    self.n += 1
                    idx = self.n
                if idx == 1:
                    r1_asr_entered.set()
                return AsrResult(text=f"草稿{idx}", provider="dashscope", model="qwen3-asr-flash", latency_ms=10)

        class _OutOfOrderRefiner(BaseRefiner):
            provider_name = "codex"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                if raw == "草稿1":
                    # Wait deterministically until utterance #2 reaches _can_commit_locked() and is blocked behind #1
                    s2_refined_evt.wait(timeout=6.0)
                    refine_done_order.append("1")
                    return RefinerResult(text="精修A", provider="codex", model="gpt-6-luna", latency_ms=120)
                refine_done_order.append("2")
                return RefinerResult(text="精修B", provider="codex", model="gpt-6-luna", latency_ms=8)

        class _FocusAwarePlat(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.current_fg = win_b
                self.delivery_log: list[tuple[int, str, int, str]] = []
                self.clipboard_writes: list[str] = []

            def resolve_foreground_window(self, hint: ForegroundWindow | None = None) -> ForegroundWindow:
                return hint if (hint and hint.hwnd > 0) else self.current_fg

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                origin_window: ForegroundWindow | None = None,
                fallback_clipboard_text: str | None = None,
                before_clipboard_write: object = None,
                before_commit: object = None,
                **_kw: object,
            ) -> PasteOutcome:
                if callable(before_clipboard_write):
                    before_clipboard_write()
                if callable(before_commit) and not before_commit():
                    return PasteOutcome(False, False, "cancelled", "")
                eff_hwnd = origin_window.hwnd if origin_window is not None else target_hwnd
                if eff_hwnd != self.current_fg.hwnd:
                    clip = fallback_clipboard_text if fallback_clipboard_text is not None else text
                    self.clipboard_writes.append(clip)
                    self.delivery_log.append((seq_id, text, eff_hwnd, "focus_changed"))
                    return PasteOutcome(False, True, "focus_changed", self.current_fg.process)
                self.clipboard_writes.append(text)
                self.delivery_log.append((seq_id, text, eff_hwnd, "ok"))
                return PasteOutcome(True, True, "ok", self.current_fg.process, used_clipboard_paste=True)

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            plat = _FocusAwarePlat()
            cfg = Config(refiner=RefinerConfig(provider="codex"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_SeqAsr(),
                refiner=_OutOfOrderRefiner(),
                tracker=_isolated_tracker(rt),
                paste_settle_sec=0.0,
            )
            try:
                r1_seq_box: list[int] = []
                orig_can_commit = daemon._can_commit_locked

                def _spy_can_commit(task: Any) -> bool:
                    can = orig_can_commit(task)
                    if not can and r1_seq_box and task.seq_id > r1_seq_box[0]:
                        s2_waiting_commit.set()
                        s2_refined_evt.set()
                    return can

                daemon._can_commit_locked = _spy_can_commit  # type: ignore[method-assign]

                # Utterance #1 recorded in Window A
                daemon.handle_trigger("toggle", win_a)
                daemon._last_trigger_ts = -1e9
                r1 = daemon.handle_trigger("toggle", win_a)
                r1_seq_box.append(int(r1["seq_id"]))
                # Ensure #1 claims draft #1 in _SeqAsr before #2 starts
                self.assertTrue(r1_asr_entered.wait(timeout=3.0), "utterance #1 did not enter Stage 1 ASR")

                # User switches to Window B and records Utterance #2 while #1 is in flight
                plat.current_fg = win_b
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle", win_b)
                daemon._last_trigger_ts = -1e9
                r2 = daemon.handle_trigger("toggle", win_b)

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and daemon.last_result.get("seq_id") != r2["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(daemon.last_result.get("seq_id"), r2["seq_id"])
                self.assertTrue(
                    s2_waiting_commit.is_set(),
                    "utterance #2 did not block on _can_commit_locked() behind #1",
                )

                # Stage 2 completed out of order (2 before 1), yet Stage 3 committed strictly 1 -> 2
                # with independent origin_window checks (#1 focus_changed vs Window A, #2 pasted into Window B)!
                self.assertEqual(refine_done_order, ["2", "1"])
                self.assertEqual(
                    plat.delivery_log,
                    [
                        (r1["seq_id"], "精修A", 101, "focus_changed"),
                        (r2["seq_id"], "精修B", 202, "ok"),
                    ],
                )
                hist = read_diag_history(rt, limit=10)
                self.assertEqual([h["seq_id"] for h in hist], [r1["seq_id"], r2["seq_id"]])
                for rec in hist:
                    self.assertIn("queue_wait_ms", rec)
                    self.assertIsInstance(rec["queue_wait_ms"], int)
                    self.assertGreaterEqual(rec["queue_wait_ms"], 0)
            finally:
                s2_refined_evt.set()
                daemon.close()

    def test_layered_cancel_recording_vs_inflight_seq_target_hold_cancel_try_commit_and_cli(self) -> None:
        import io
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.audio_proc import list_failed_audios
        from agent_voice_input.refiner_core import BaseRefiner

        s1_in_refine = threading.Event()
        s1_release = threading.Event()
        sc2_lock = threading.Lock()
        sc2_entered = [0]
        sc2_both_in_refine = threading.Event()
        unstoppable_hang = threading.Event()
        s2_fast_done = threading.Event()

        class _FlexWavPlatform(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.wav_queue: list[bytes] = []
                self.pasted_texts: list[str] = []
                self.commit_hook: object = None

            def stop_recording(self, drain: bool = True) -> tuple[bytes, str]:
                _ = drain
                if self.wav_queue:
                    return self.wav_queue.pop(0), "winmm"
                return _voiced_wav(), "winmm"

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                before_clipboard_write: object = None,
                before_commit: object = None,
                **_kw: object,
            ) -> PasteOutcome:
                if callable(before_clipboard_write):
                    before_clipboard_write()
                if callable(before_commit) and not before_commit():
                    return PasteOutcome(False, False, "cancelled", "")
                if callable(self.commit_hook):
                    self.commit_hook(seq_id)
                self.pasted_texts.append(text)
                self.deliveries.append((text, seq_id, target_hwnd))
                return PasteOutcome(True, True, "ok", "WindowsTerminal", used_clipboard_paste=True)

        mode_box = ["scenario1"]

        class _ScenarioAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.idx = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, *, cancel_token: object = None, **_kw: object) -> AsrResult:
                self.idx += 1
                return AsrResult(text=f"句{self.idx}", provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        class _ScenarioRefiner(BaseRefiner):
            provider_name = "codex"

            def refine(self, asr_input: object, *, cancel_token: object = None, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                sc = mode_box[0]
                if sc == "scenario1" and raw == "句1":
                    s1_in_refine.set()
                    s1_release.wait(timeout=3.0)
                    if cancel_token is not None and getattr(cancel_token, "is_cancelled")():
                        return RefinerResult(text=raw, provider="codex", model="gpt-6-luna", latency_ms=5, used_fallback="cancelled")
                    return RefinerResult(text="精修句1", provider="codex", model="gpt-6-luna", latency_ms=10)
                if sc == "scenario2":
                    ev = threading.Event()
                    if cancel_token is not None:
                        getattr(cancel_token, "bind_event")(ev)
                    with sc2_lock:
                        sc2_entered[0] += 1
                        if sc2_entered[0] >= 2:
                            sc2_both_in_refine.set()
                    s1_in_refine.set()
                    ev.wait(timeout=3.0)
                    return RefinerResult(text=raw, provider="codex", model="gpt-6-luna", latency_ms=5, used_fallback="cancelled")
                if sc == "scenario3":
                    if raw == "句11":
                        s1_in_refine.set()
                        # Simulates a wedged thread that ignores cancellation for 3s; slot.done_evt MUST still wake 0ms!
                        unstoppable_hang.wait(timeout=3.0)
                        return RefinerResult(text="慢句11", provider="codex", model="gpt-6-luna", latency_ms=50)
                    out = f"快{raw}"
                    s2_fast_done.set()
                    return RefinerResult(text=out, provider="codex", model="gpt-6-luna", latency_ms=5)
                return RefinerResult(text=f"精修{raw}", provider="codex", model="gpt-6-luna", latency_ms=5)

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            plat = _FlexWavPlatform()
            cfg = Config(refiner=RefinerConfig(provider="codex"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_ScenarioAsr(),
                refiner=_ScenarioRefiner(),
                tracker=_isolated_tracker(rt),
                paste_settle_sec=0.0,
            )
            srv_th = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_th.start()
            _wait_for_control_socket(rt, timeout_sec=3.0)
            try:
                # 1. Idle hold_cancel -> ignored ('not_inflight')
                r_idle_hc = daemon.handle_cancel(only_inflight=True)
                self.assertFalse(r_idle_hc["ok"])
                self.assertEqual(r_idle_hc["ignored"], "not_inflight")

                # 2. #1 in Stage 2 + #2 actively recording:
                #    - explicit only_inflight=True still ignores while recording ('not_inflight');
                #    - hold_cancel uses layered cancel: cancels ONLY active recording #2, restores 'refining' + toast,
                #      never stashes cancelled recording in failed/, and lets #1 deliver!
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                r_u1 = daemon.handle_trigger("toggle")
                self.assertTrue(s1_in_refine.wait(timeout=2.0))

                daemon._last_trigger_ts = -1e9
                r_u2_rec = daemon.handle_trigger("toggle")
                self.assertEqual(daemon.state, "recording")

                r_only_inf = daemon.handle_cancel(only_inflight=True)
                self.assertFalse(r_only_inf["ok"])
                self.assertEqual(r_only_inf["ignored"], "not_inflight")
                self.assertEqual(daemon.state, "recording")

                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800})
                self.assertEqual(daemon.state, "refining")
                self.assertEqual(daemon._main_hud_state, "refining")
                self.assertEqual(plat.hud_events[-1]["state"], "cancelled")
                self.assertIs(plat.hud_events[-1].get("clear_main"), False)
                self.assertEqual(list_failed_audios(rt), [])

                s1_release.set()
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl and daemon.last_result.get("seq_id") != r_u1["seq_id"]:
                    time.sleep(0.02)
                with daemon._commit_cv:
                    sc1_drained = daemon._commit_cv.wait_for(
                        lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                        timeout=2.0,
                    )
                self.assertTrue(sc1_drained)
                self.assertEqual(plat.pasted_texts, ["精修句1"])

                # 3. Multi-utterance background cancel via hold_cancel:
                #    2 voiced utterances + 1 silent utterance -> all 3 cancelled, ONLY 2 voiced WAVs stashed!
                s1_in_refine.clear()
                sc2_both_in_refine.clear()
                with sc2_lock:
                    sc2_entered[0] = 0
                mode_box[0] = "scenario2"
                silence_bytes = pack_pcm16_mono_wav(b"\x00\x00" * 8000, sample_rate=16000)
                plat.wav_queue = [_voiced_wav(), _voiced_wav(), silence_bytes]
                for _ in range(3):
                    daemon._last_trigger_ts = -1e9
                    daemon.handle_trigger("toggle")
                    daemon._last_trigger_ts = -1e9
                    daemon.handle_trigger("toggle")
                # Deterministically wait until both voiced utterances have entered Stage 2 (with the 3rd silent
                # utterance queued behind MAX_STAGE2_CONCURRENCY=2) before firing hold_cancel, then wait for all
                # 3 cancelled slots to finish commit/stash draining (handle_cancel's internal wait caps at 0.25s).
                self.assertTrue(sc2_both_in_refine.wait(timeout=3.0))
                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 1600})
                with daemon._commit_cv:
                    sc2_drained = daemon._commit_cv.wait_for(
                        lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                        timeout=3.0,
                    )
                self.assertTrue(sc2_drained, "cancelled utterances did not finish draining/stashing")
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(len(list_failed_audios(rt)), 2)

                # 4. --seq N (via CLI 'agent-voice-input cancel --seq N') cancels stuck head #1 in 0ms
                #    and immediately releases already-finished #2 to paste!
                s1_in_refine.clear()
                s2_fast_done.clear()
                daemon.asr_provider.idx = 10  # type: ignore[attr-defined]
                mode_box[0] = "scenario3"
                plat.pasted_texts.clear()
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                u_slow = daemon.handle_trigger("toggle")  # "句11"
                # Wait for u_slow to claim "句11" and enter Stage 2 before submitting u_fast,
                # avoiding Stage 1 worker lock inversion where u_fast grabs "句11" instead.
                self.assertTrue(s1_in_refine.wait(timeout=2.0))
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                u_fast = daemon.handle_trigger("toggle")  # "句12"
                self.assertTrue(s2_fast_done.wait(timeout=2.0))
                self.assertEqual(plat.pasted_texts, [], "#2 must wait while #1 is head of _commit_queue")

                cfg_cli = Path(td) / "cfg.toml"
                cfg_cli.write_text('[refiner]\nprovider = "off"\n', encoding="utf-8")
                buf_cli = io.StringIO()
                t_seq0 = time.monotonic()
                with (
                    unittest.mock.patch.dict(os.environ, {"AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt)}, clear=False),
                    unittest.mock.patch("sys.stdout", buf_cli),
                ):
                    rc_cli = cli_mod.main(["--config", str(cfg_cli), "cancel", "--seq", str(u_slow["seq_id"]), "--json"])
                self.assertEqual(rc_cli, 0, buf_cli.getvalue())
                cli_json = json.loads(buf_cli.getvalue().strip())
                self.assertEqual(cli_json["cancelled_ids"], [u_slow["seq_id"]])

                dl_fast = time.monotonic() + 2.0
                while time.monotonic() < dl_fast and daemon.last_result.get("seq_id") != u_fast["seq_id"]:
                    time.sleep(0.01)
                self.assertLess((time.monotonic() - t_seq0) * 1000.0, 1500.0)
                self.assertEqual(plat.pasted_texts, ["快句12"])
                unstoppable_hang.set()

                # 5. try_commit() CAS race: once committed inside deliver_text, concurrent cancel returns already_committed
                mode_box[0] = "scenario4"
                race_results: list[dict[str, object]] = []
                plat.commit_hook = lambda seq_val: race_results.append(daemon.handle_cancel(seq_id=seq_val))
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                u_commit = daemon.handle_trigger("toggle")
                dl_c = time.monotonic() + 2.0
                while time.monotonic() < dl_c and daemon.last_result.get("seq_id") != u_commit["seq_id"]:
                    time.sleep(0.01)
                self.assertTrue(daemon.last_result["ok"])
                self.assertEqual(len(race_results), 1)
                self.assertFalse(race_results[0]["ok"])
                self.assertEqual(race_results[0]["ignored"], "already_committed")
                self.assertEqual(race_results[0]["committed_ids"], [u_commit["seq_id"]])
            finally:
                s1_release.set()
                unstoppable_hang.set()
                daemon.close()
                srv_th.join(timeout=2.0)

    def test_hold_cancel_full_state_matrix_layered_yield_and_pre_paste_intercept(self) -> None:
        from agent_voice_input.audio_proc import list_failed_audios
        from agent_voice_input.cancel import sleep_cooperative
        from agent_voice_input.refiner_core import BaseRefiner

        refine_entered = threading.Event()
        refine_gate = threading.Event()
        deliver_wait_entered = threading.Event()
        deliver_exited = threading.Event()
        mode_box = ["hold_refine"]

        class _MatrixPlatform(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.start_count = 0
                self.cancel_rec_count = 0
                self.pasted_texts: list[str] = []

            def start_recording(self, runtime_dir: Path, *, loopback: bool = False, seq_id: int | None = None, cancel_token: Any = None) -> None:
                _ = (loopback, seq_id)
                self.start_count += 1
                super().start_recording(runtime_dir)

            def cancel_recording(self) -> None:
                self.cancel_rec_count += 1
                super().cancel_recording()

            def stop_recording(self, drain: bool = True) -> tuple[bytes, str]:
                _ = drain
                return _voiced_wav(), "winmm"

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                is_cancelled: object = None,
                before_clipboard_write: object = None,
                before_commit: object = None,
                **_kw: object,
            ) -> PasteOutcome:
                if callable(before_clipboard_write):
                    before_clipboard_write()
                cancelled_fn = (lambda: bool(is_cancelled())) if callable(is_cancelled) else (lambda: False)
                if mode_box[0] == "pre_paste_wait":
                    deliver_wait_entered.set()
                    # Simulate waiting in key_state release loop while user holds hotkey toward 800ms
                    sleep_cooperative(2.0, sleep_fn=time.sleep, is_cancelled=cancelled_fn)
                    deliver_exited.set()
                if cancelled_fn() or (callable(before_commit) and not before_commit()):
                    return PasteOutcome(False, False, "cancelled", "")
                self.pasted_texts.append(text)
                self.deliveries.append((text, seq_id, target_hwnd))
                return PasteOutcome(True, True, "ok", "WindowsTerminal", used_clipboard_paste=True)

        class _MatrixAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, *, cancel_token: object = None, **_kw: object) -> AsrResult:
                return AsrResult(text="测试语音内容", provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        class _MatrixRefiner(BaseRefiner):
            provider_name = "codex"

            def refine(self, asr_input: object, *, cancel_token: object = None, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                if mode_box[0] == "hold_refine":
                    ev = threading.Event()
                    if cancel_token is not None:
                        getattr(cancel_token, "bind_event")(ev)
                    refine_entered.set()
                    while not ev.is_set() and not refine_gate.is_set():
                        ev.wait(timeout=0.05)
                    if cancel_token is not None and getattr(cancel_token, "is_cancelled")():
                        return RefinerResult(text=raw, provider="codex", model="gpt-6-luna", latency_ms=5, used_fallback="cancelled")
                return RefinerResult(text=f"精修:{raw}", provider="codex", model="gpt-6-luna", latency_ms=5)

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            plat = _MatrixPlatform()
            cfg = Config(
                hotkey=HotkeyConfig(debounce_ms=0, scope="all", yield_remote_desktop=True),
                refiner=RefinerConfig(provider="codex"),
            )
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_MatrixAsr(),
                refiner=_MatrixRefiner(),
                tracker=_isolated_tracker(rt),
                paste_settle_sec=0.0,
            )
            try:
                def _wait_pipeline_drained(msg: str) -> None:
                    with daemon._commit_cv:
                        drained = daemon._commit_cv.wait_for(
                            lambda: daemon._raw_pending_count_locked() == 0 and daemon._active_workers == 0,
                            timeout=5.0,
                        )
                    self.assertTrue(drained, msg)

                # 1) idle + hold_cancel in tap_toggle -> no mic open, no failed/ stash, emits gentle rate-limited tap-mode hint
                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800, "process": "WindowsTerminal"})
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(plat.start_count, 0)
                self.assertEqual(len(plat.hud_events), 1)
                self.assertEqual(plat.hud_events[0]["state"], "empty")
                self.assertEqual(plat.hud_events[0]["duration_ms"], 3600)
                self.assertIs(plat.hud_events[0].get("clear_main"), False)
                self.assertEqual(list_failed_audios(rt), [])
                # Immediate repeat within cooldown is suppressed
                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800, "process": "WindowsTerminal"})
                self.assertEqual(len(plat.hud_events), 1)

                # 2) recording only + hold_cancel (even when focus moved to yielded remote desktop mstsc!)
                #    -> active recording MUST bypass yield, cancel recording, discard audio (no failed/), show cancelled toast
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                self.assertEqual(daemon.state, "recording")
                self.assertEqual(plat.start_count, 1)
                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800, "process": "mstsc.exe", "title": "Remote"})
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(plat.cancel_rec_count, 1)
                self.assertEqual(plat.hud_events[-1]["state"], "cancelled")
                self.assertIs(plat.hud_events[-1].get("clear_main"), True)
                self.assertEqual(list_failed_audios(rt), [])

                # 3) inflight only + hold_cancel:
                #    - first verify non-recording hold_cancel in yielded remote desktop IS yielded;
                #    - then hold_cancel in normal window cancels inflight, never opens mic, stashes voiced WAV in failed/
                refine_entered.clear()
                refine_gate.clear()
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                self.assertTrue(refine_entered.wait(timeout=2.0))
                starts_before_hc = plat.start_count

                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800, "process": "mstsc.exe", "title": "Remote"})
                self.assertEqual(daemon.state, "refining", "non-recording hold_cancel in mstsc should still yield")

                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800, "process": "WindowsTerminal", "title": "term"})
                _wait_pipeline_drained("cancelled inflight utterance did not finish draining/stashing")
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(plat.start_count, starts_before_hc, "hold_cancel must never trigger new recording")
                self.assertEqual(plat.hud_events[-1]["state"], "cancelled")
                self.assertIs(plat.hud_events[-1].get("clear_main"), True)
                self.assertEqual(len(list_failed_audios(rt)), 1)

                # 4) recording + inflight: two consecutive hold_cancel events perform layered cancel
                refine_entered.clear()
                refine_gate.clear()
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                self.assertTrue(refine_entered.wait(timeout=2.0))
                # Start back-to-back recording #2 while #1 is refining
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                self.assertEqual(daemon.state, "recording")
                failed_before_layered = len(list_failed_audios(rt))

                # First hold_cancel cancels ONLY recording #2, restores 'refining' main pill + toast, no new failed/ WAV
                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800, "process": "WindowsTerminal"})
                self.assertEqual(daemon.state, "refining")
                self.assertEqual(daemon._main_hud_state, "refining")
                self.assertEqual(plat.hud_events[-1]["state"], "cancelled")
                self.assertIs(plat.hud_events[-1].get("clear_main"), False)
                self.assertEqual(len(list_failed_audios(rt)), failed_before_layered)

                # Second hold_cancel cancels background refining #1, stashes its WAV in failed/, transitions to idle
                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800, "process": "WindowsTerminal"})
                _wait_pipeline_drained("layered-cancel background utterance did not finish draining/stashing")
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(plat.hud_events[-1]["state"], "cancelled")
                self.assertIs(plat.hud_events[-1].get("clear_main"), True)
                self.assertEqual(len(list_failed_audios(rt)), failed_before_layered + 1)

                # 5) Pre-paste key-release wait intercept: hold_cancel aborts delivery immediately (<200ms)
                mode_box[0] = "pre_paste_wait"
                deliver_wait_entered.clear()
                deliver_exited.clear()
                failed_before_paste = len(list_failed_audios(rt))
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                self.assertTrue(deliver_wait_entered.wait(timeout=2.0))

                t_hc0 = time.monotonic()
                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800, "process": "WindowsTerminal"})
                self.assertTrue(deliver_exited.wait(timeout=2.0))
                self.assertLess((time.monotonic() - t_hc0) * 1000.0, 1000.0)
                _wait_pipeline_drained("intercepted pre-paste utterance did not finish draining/stashing")
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(plat.pasted_texts, [], "intercepted utterance must never paste")
                self.assertEqual(len(list_failed_audios(rt)), failed_before_paste + 1)

                # 6) Critical-section yield atomicity: if recording finishes on capture_lane while hold_cancel
                #    from a yielded remote-desktop window is queued behind it, hold_cancel MUST yield on the lane
                #    instead of cancelling the earlier background refining task!
                mode_box[0] = "hold_refine"
                refine_entered.clear()
                refine_gate.clear()
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                self.assertTrue(refine_entered.wait(timeout=2.0))
                daemon.handle_trigger("toggle", ForegroundWindow(hwnd=1, process="WindowsTerminal", title="term"), from_hotkey=True)
                self.assertEqual(daemon.state, "recording")

                stop_entered = threading.Event()
                release_stop = threading.Event()
                orig_cancel_rec = plat.cancel_recording

                def _gated_cancel_rec() -> None:
                    stop_entered.set()
                    release_stop.wait(timeout=6.0)
                    orig_cancel_rec()

                hc_done = threading.Event()

                def _late_yield_hc() -> None:
                    daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800, "process": "mstsc.exe", "title": "Remote"})
                    hc_done.set()

                plat.cancel_recording = _gated_cancel_rec  # type: ignore[method-assign]
                try:
                    t_end_rec = threading.Thread(
                        target=lambda: daemon.handle_trigger("ptt_cancel"),
                        daemon=True,
                    )
                    t_end_rec.start()
                    self.assertTrue(stop_entered.wait(timeout=3.0))
                    t_hc = threading.Thread(target=_late_yield_hc, daemon=True)
                    t_hc.start()
                    with daemon._capture_cv:
                        hc_enqueued = daemon._capture_cv.wait_for(
                            lambda: len(daemon._capture_q) >= 1, timeout=3.0
                        )
                        daemon._capture_cv.notify()
                    self.assertTrue(hc_enqueued, "yielded hold_cancel did not enqueue behind cancel_recording")
                    release_stop.set()
                    t_end_rec.join(timeout=3.0)
                    self.assertTrue(hc_done.wait(timeout=3.0))
                    t_hc.join(timeout=3.0)
                finally:
                    release_stop.set()
                    plat.cancel_recording = orig_cancel_rec  # type: ignore[method-assign]
                self.assertEqual(daemon.state, "refining", "yielded hold_cancel must not cancel background refining after recording ended")
                # Cleanly cancel the remaining background refining task
                daemon._on_platform_event({"event": "hold_cancel", "hold_ms": 800, "process": "WindowsTerminal"})
                self.assertEqual(daemon.state, "idle")
            finally:
                refine_gate.set()
                daemon.close()

    def test_slow_background_hud_never_overwrites_recording_and_drain_hides_main_hud(self) -> None:
        from agent_voice_input.refiner_core import BaseRefiner

        bg_hud_entered = threading.Event()
        bg_hud_release = threading.Event()
        asr_hold = threading.Event()

        class _SlowHudPlat(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.main_history: list[str] = []

            def hud(
                self,
                state: str,
                *,
                duration_ms: int = 0,
                layer: str | None = None,
                clear_main: bool | None = None,
                clear_toast: bool | None = None,
                bg_count: int = 0,
            ) -> None:
                if state in ("recognizing", "refining"):
                    bg_hud_entered.set()
                    bg_hud_release.wait(timeout=6.0)
                super().hud(
                    state,
                    duration_ms=duration_ms,
                    layer=layer,
                    clear_main=clear_main,
                    clear_toast=clear_toast,
                    bg_count=bg_count,
                )
                eff_lyr = (layer or "").strip().lower()
                if eff_lyr != "toast":
                    if state in ("recording", "recognizing", "refining"):
                        self.main_history.append(state)
                    elif state in ("done", "hide", "hide_all") or clear_main is True:
                        self.main_history.append(f"clear:{state}")

        class _GateAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                asr_hold.wait(timeout=2.0)
                return AsrResult(text="防覆盖口述", provider="dashscope", model="qwen3-asr-flash", latency_ms=5)

        class _QuickRefiner(BaseRefiner):
            provider_name = "codex"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                return RefinerResult(text=raw, provider="codex", model="gpt-6-luna", latency_ms=5)

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            plat = _SlowHudPlat()
            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="codex")),
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_GateAsr(),
                refiner=_QuickRefiner(),
                tracker=_isolated_tracker(rt),
                paste_settle_sec=0.0,
            )
            t_stop1: threading.Thread | None = None
            t_rec2: threading.Thread | None = None
            try:
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                s1_box: list[dict[str, Any]] = []
                t_stop1 = threading.Thread(
                    target=lambda: s1_box.append(daemon.handle_trigger("toggle")),
                    daemon=True,
                )
                t_stop1.start()
                self.assertTrue(bg_hud_entered.wait(timeout=2.0))

                # Start recording #2 concurrently while #1's slow 'recognizing' HUD call is mid-flight,
                # confirm #2 is queued on capture_lane, then release HUD and let #1 drain while #2 records!
                daemon._last_trigger_ts = -1e9
                r_rec2_box: list[dict[str, Any]] = []
                t_rec2 = threading.Thread(
                    target=lambda: r_rec2_box.append(daemon.handle_trigger("toggle")),
                    daemon=True,
                )
                t_rec2.start()
                with daemon._capture_cv:
                    rec2_enqueued = daemon._capture_cv.wait_for(
                        lambda: len(daemon._capture_q) >= 1, timeout=3.0
                    )
                    daemon._capture_cv.notify()
                self.assertTrue(rec2_enqueued, "recording #2 did not queue while slow recognizing HUD was active")

                bg_hud_release.set()
                t_stop1.join(timeout=3.0)
                t_rec2.join(timeout=3.0)
                self.assertEqual(len(s1_box), 1)
                self.assertEqual(len(r_rec2_box), 1)
                s1 = s1_box[0]
                r_rec2 = r_rec2_box[0]
                self.assertEqual(r_rec2["state"], "recording")
                idx_rec2 = len(plat.main_history) - 1
                self.assertEqual(plat.main_history[idx_rec2], "recording")

                asr_hold.set()
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl and daemon.last_result.get("seq_id") != s1["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(daemon.last_result.get("seq_id"), s1["seq_id"])

                # While #2 is recording, ZERO non-recording main-capsule calls (recognizing/refining/done) may overwrite it!
                # The only allowed main update is refreshing recording's bg_count badge (1 -> 0) when #1 drains.
                self.assertTrue(all(st == "recording" for st in plat.main_history[idx_rec2:]))
                self.assertEqual(daemon._main_hud_state, "recording")
                self.assertEqual(daemon._main_hud_bg_count, 0)

                # Cancel recording #2 -> drains completely to idle with main HUD hidden (zero dangling HUD)
                daemon.handle_cancel()
                self.assertEqual(daemon.state, "idle")
                self.assertFalse(daemon._main_hud_visible)
                self.assertEqual(daemon._main_hud_state, "")
                self.assertEqual(daemon._main_hud_bg_count, 0)
            finally:
                bg_hud_release.set()
                asr_hold.set()
                if t_stop1 is not None:
                    t_stop1.join(timeout=2.0)
                if t_rec2 is not None:
                    t_rec2.join(timeout=2.0)
                daemon.close()

    def test_rapid_fire_recording_bg_count_badge_refresh_and_clear_main_invariants(self) -> None:
        from agent_voice_input.refiner_core import BaseRefiner

        gate1 = threading.Event()
        gate2 = threading.Event()
        s2_entered = threading.Event()
        s2_second_entered = threading.Event()

        class _HudRecordPlat(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.hud_log: list[tuple[str, dict[str, object]]] = []
                self.copy_next_seq: set[int] = set()

            def hud(self, state: str, text: str = "", duration_ms: int = 0, **kw: object) -> None:
                super().hud(state, text=text, duration_ms=duration_ms, **kw)
                self.hud_log.append((state, dict(kw)))

            def deliver_text(self, text: str, seq_id: int, target_hwnd: int = 0, **kw: object) -> PasteOutcome:
                if seq_id in self.copy_next_seq:
                    if callable(bc := kw.get("before_commit")) and not bc():
                        return PasteOutcome(False, False, "cancelled", "WindowsTerminal")
                    return PasteOutcome(False, True, "focus_changed", "chrome")
                return super().deliver_text(text, seq_id, target_hwnd=target_hwnd, **kw)

        class _FastAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.n = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                self.n += 1
                return AsrResult(text=f"连发句子{self.n}", provider="dashscope", model="qwen3-asr-flash", latency_ms=4)

        class _GatedRefiner(BaseRefiner):
            provider_name = "codex"

            def __init__(self) -> None:
                self.n = 0
                self._lk = threading.Lock()

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                with self._lk:
                    self.n += 1
                    idx = self.n
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                if idx == 1:
                    s2_entered.set()
                    gate1.wait(timeout=3.0)
                elif idx == 2:
                    s2_second_entered.set()
                    gate2.wait(timeout=3.0)
                return RefinerResult(text=raw, provider="codex", model="gpt-6-luna", latency_ms=5)

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            plat = _HudRecordPlat()
            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="codex")),
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FastAsr(),
                refiner=_GatedRefiner(),
                tracker=_isolated_tracker(rt),
                paste_settle_sec=0.0,
            )
            try:
                # 1. Start & stop #1 (enters Stage 2 refiner and blocks on gate1)
                daemon.handle_trigger("toggle")
                self.assertEqual(plat.hud_log[-1], ("recording", {"clear_toast": True}))
                daemon._last_trigger_ts = -1e9
                s1 = daemon.handle_trigger("toggle")
                self.assertTrue(s2_entered.wait(timeout=2.0))

                # 2. Start & stop #2 while #1 is in-flight -> recording receives bg_count=1
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                self.assertEqual(plat.hud_log[-1], ("recording", {"clear_toast": True, "bg_count": 1}))
                self.assertEqual(daemon._main_hud_bg_count, 1)
                daemon._last_trigger_ts = -1e9
                s2 = daemon.handle_trigger("toggle")
                plat.copy_next_seq.add(int(s2["seq_id"]))
                self.assertTrue(s2_second_entered.wait(timeout=2.0))

                # 3. Start #3 while BOTH #1 & #2 are in-flight -> recording receives bg_count=2
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                self.assertEqual(plat.hud_log[-1], ("recording", {"clear_toast": True, "bg_count": 2}))
                self.assertEqual(daemon._main_hud_bg_count, 2)
                log_mark = len(plat.hud_log)

                # Release #1 while #3 is still recording -> refreshes bg_count 2 -> 1 with clear_toast=False
                gate1.set()
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl and daemon.last_result.get("seq_id") != s1["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(daemon._main_hud_bg_count, 1)
                self.assertIn(("recording", {"clear_toast": False, "bg_count": 1}), plat.hud_log[log_mark:])

                # Release #2 (focus-switched -> copied toast) while #3 is still recording:
                # refreshes recording badge 1 -> 0 (clear_toast=False) BEFORE emitting copied toast (clear_main=False)!
                log_mark2 = len(plat.hud_log)
                gate2.set()
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl and daemon.last_result.get("seq_id") != s2["seq_id"]:
                    time.sleep(0.02)
                self.assertEqual(daemon._main_hud_bg_count, 0)
                tail2 = plat.hud_log[log_mark2:]
                self.assertEqual(
                    tail2,
                    [
                        ("recording", {"clear_toast": False}),
                        ("copied", {"layer": "toast", "clear_main": False}),
                    ],
                )

                # 4. Cancel recording #3 when zero background tasks remain -> cancelled toast sets clear_main=True
                log_mark3 = len(plat.hud_log)
                res_c3 = daemon.handle_cancel()
                self.assertTrue(res_c3["ok"])
                self.assertEqual(daemon.state, "idle")
                self.assertFalse(daemon._main_hud_visible)
                self.assertEqual(plat.hud_log[log_mark3:], [("cancelled", {"clear_main": True})])

                # 5. Cancel background task while a new recording is active -> refreshes bg_count & keeps recording main
                gate1.clear()
                s2_entered.clear()
                gate3 = threading.Event()
                # Re-gate next refine by replacing refiner with a fresh gated refiner
                class _BlockRefiner(BaseRefiner):
                    provider_name = "codex"

                    def refine(self, asr_input: object, *, cancel_token: object = None, **_kw: object) -> RefinerResult:
                        s2_entered.set()
                        gate3.wait(timeout=2.0)
                        raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                        return RefinerResult(text=raw, provider="codex", model="gpt-6-luna", latency_ms=5)

                daemon.refiner = _BlockRefiner()
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                s4 = daemon.handle_trigger("toggle")
                self.assertTrue(s2_entered.wait(timeout=2.0))
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                self.assertEqual(plat.hud_log[-1], ("recording", {"clear_toast": True, "bg_count": 1}))
                log_mark4 = len(plat.hud_log)
                res_c4 = daemon.handle_cancel(seq_id=int(s4["seq_id"]))
                gate3.set()
                self.assertTrue(res_c4["ok"])
                self.assertEqual(daemon._main_hud_bg_count, 0)
                self.assertEqual(
                    plat.hud_log[log_mark4:],
                    [
                        ("recording", {"clear_toast": False}),
                        ("cancelled", {"clear_main": False}),
                    ],
                )
                daemon.handle_cancel()
                self.assertEqual(daemon.state, "idle")
                self.assertFalse(daemon._main_hud_visible)
            finally:
                gate1.set()
                gate2.set()
                daemon.close()

    def test_recorder_lost_stale_bg_snapshot_does_not_resurrect_permanent_main_hud(self) -> None:
        """If the last visible background task finishes after _on_recorder_lost releases _lock
        (e.g. during telemetry write), HUD emission MUST re-read state under _hud_lock and
        NEVER re-emit a stale recognizing/refining main pill."""
        from agent_voice_input.refiner_core import BaseRefiner

        voiced = _voiced_wav()
        s1_in_asr = threading.Event()
        s1_release = threading.Event()

        class _GatedAsr(BaseAsrProvider):
            provider_name = "mock_asr"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: object = None, **_kw: object) -> AsrResult:
                s1_in_asr.set()
                s1_release.wait(timeout=3.0)
                return AsrResult(text="first sentence", provider="mock_asr", model="mock-asr", latency_ms=10)

        class _PassRefiner(BaseRefiner):
            provider_name = "codex"

            def __init__(self) -> None:
                self.refined_inputs: list[str] = []

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                raw = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                self.refined_inputs.append(raw)
                return RefinerResult(text=raw, provider="codex", model="gpt-6-luna", latency_ms=5)

        class _LostPlat(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.hud_log: list[tuple[str, dict[str, Any]]] = []
                self.stop_calls = 0

            def hud(self, state: str, text: str = "", duration_ms: int = 0, **kw: Any) -> None:
                super().hud(state, text=text, duration_ms=duration_ms, **kw)
                self.hud_log.append((state, dict(kw)))

            def stop_recording(self, drain: bool = True) -> tuple[bytes, str]:
                self.stop_calls += 1
                if self.stop_calls == 1:
                    return voiced, "mock"
                return b"", "mock"

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            plat = _LostPlat()
            refiner = _PassRefiner()
            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="codex")),
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_GatedAsr(),
                refiner=refiner,
                tracker=_isolated_tracker(rt),
                paste_settle_sec=0.0,
            )
            orig_append = daemon._append_diag
            hooked = [False]

            def _racing_append(rec: dict[str, Any]) -> None:
                orig_append(rec)
                if not hooked[0] and rec.get("skipped_reason") == "mic_disconnected":
                    hooked[0] = True
                    # Utterance #1 finishes RIGHT HERE between releasing _lock and emitting error HUD!
                    s1_release.set()
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and daemon._visible_inflight_count_locked() > 0:
                        time.sleep(0.01)

            daemon._append_diag = _racing_append  # type: ignore[method-assign]
            try:
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                s1 = daemon.handle_trigger("toggle")
                self.assertTrue(s1["ok"])
                self.assertTrue(s1_in_asr.wait(timeout=2.0))

                daemon._last_trigger_ts = -1e9
                s2 = daemon.handle_trigger("toggle")
                self.assertTrue(s2["ok"])
                seq2 = int(s2["seq_id"])

                mark = len(plat.hud_log)
                daemon._on_recorder_lost(seq_id=seq2)

                tail = plat.hud_log[mark:]
                # Must NOT resurrect recognizing/refining after #1 finished; mic_disconnected clears main!
                disc_idx = next(i for i, (st, _) in enumerate(tail) if st == "mic_disconnected")
                self.assertEqual(tail[disc_idx][1].get("clear_main"), True)
                self.assertNotIn("recognizing", [st for st, _ in tail[disc_idx:]])
                self.assertNotIn("refining", [st for st, _ in tail[disc_idx:]])
                self.assertEqual(refiner.refined_inputs, ["first sentence"])
                self.assertEqual([text for text, _, _ in plat.deliveries], ["first sentence"])
                self.assertFalse(daemon._main_hud_visible)
                self.assertEqual(daemon.state, "idle")
            finally:
                s1_release.set()
                daemon.close()

    def test_silent_task_coexisting_with_visible_task_preserves_visible_main_hud_on_error_and_cancel(self) -> None:
        """When a silent_hud task is in refining (global state=refining) while a visible task is in
        recognizing (visible_only=recognizing), stop-error and cancel HUD paths MUST preserve the
        visible task's main pill instead of clearing it due to global_state != visible_stage."""
        from agent_voice_input.daemon import _QueuedUtterance, _Stage1State
        from agent_voice_input.hud import MainHudState
        from agent_voice_input.platform_common import MicrophoneUnavailableError
        from agent_voice_input.refiner_core import BaseRefiner

        voiced = _voiced_wav()

        class _ErrStopPlat(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.hud_log: list[tuple[str, dict[str, Any]]] = []

            def hud(self, state: str, text: str = "", duration_ms: int = 0, **kw: Any) -> None:
                super().hud(state, text=text, duration_ms=duration_ms, **kw)
                self.hud_log.append((state, dict(kw)))

            def stop_recording(self, drain: bool = True) -> tuple[bytes, str]:
                raise MicrophoneUnavailableError("device busy", reason_code="mic_unavailable", hud_state="mic_unavailable")

        class _NoopAsr(BaseAsrProvider):
            provider_name = "mock_asr"

            def __init__(self) -> None:
                pass

            def transcribe(self, wav_bytes: bytes, context: object = None, **_kw: object) -> AsrResult:
                return AsrResult(text="ok", provider="mock_asr", model="mock-asr", latency_ms=1)

        class _NoopRefiner(BaseRefiner):
            provider_name = "codex"

            def refine(self, asr_input: object, **_kw: object) -> RefinerResult:
                return RefinerResult(text="ok", provider="codex", model="gpt-6-luna", latency_ms=1)

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            now_box = [100.0]
            plat = _ErrStopPlat()
            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="codex")),
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_NoopAsr(),
                refiner=_NoopRefiner(),
                tracker=_isolated_tracker(rt),
                clock_fn=lambda: now_box[0],
                paste_settle_sec=0.0,
            )
            try:
                # Seed a silent task in refining + visible tasks in recognizing (global != visible)
                silent_task = _QueuedUtterance(
                    seq_id=101,
                    raw_wav=voiced,
                    audio_source="mock",
                    origin_win=ForegroundWindow(1, "WindowsTerminal.exe", "term"),
                    enqueued_ts=daemon.clock_fn(),
                    no_paste=False,
                    silent_hud=True,
                    stage="refining",
                    claimed=True,
                    st=_Stage1State(t_total0=0.0),
                )
                vis_task = _QueuedUtterance(
                    seq_id=102,
                    raw_wav=voiced,
                    audio_source="mock",
                    origin_win=ForegroundWindow(1, "WindowsTerminal.exe", "term"),
                    enqueued_ts=daemon.clock_fn(),
                    no_paste=False,
                    silent_hud=False,
                )
                extra_vis = _QueuedUtterance(
                    seq_id=103,
                    raw_wav=voiced,
                    audio_source="mock",
                    origin_win=ForegroundWindow(1, "WindowsTerminal.exe", "term"),
                    enqueued_ts=daemon.clock_fn(),
                    no_paste=False,
                    silent_hud=False,
                )
                with daemon._lock:
                    daemon._pipeline_tasks.append(silent_task)
                    daemon._pipeline_tasks.append(vis_task)
                    daemon._pipeline_tasks.append(extra_vis)
                    daemon.seq_id = 103
                    daemon._last_main_hud = MainHudState(state="recognizing")
                    self.assertEqual(daemon._recompute_state_locked(), "refining")
                    self.assertEqual(daemon._derive_bg_stage_locked(visible_only=True), "recognizing")

                # 1. Start + failing stop_recording must NOT emit clear_main=True while vis_task is active
                daemon._last_trigger_ts = -1e9
                r_start = daemon.handle_trigger("toggle")
                self.assertTrue(r_start["ok"])
                plat.hud_log.clear()
                daemon._last_trigger_ts = -1e9
                r_stop = daemon.handle_trigger("toggle")
                self.assertFalse(r_stop["ok"])
                self.assertEqual(r_stop["state"], "refining")
                self.assertTrue(daemon._main_hud_visible)
                self.assertEqual(daemon._main_hud_state, "recognizing")
                # First HUD event on stop MUST derive from visible tasks (recognizing), NEVER leak silent task's refining!
                self.assertEqual(
                    plat.hud_log,
                    [("recognizing", {}), ("mic_unavailable", {"clear_main": False})],
                )

                # 2. Cancelling extra_vis while vis_task & silent_task remain must keep vis_task main pill
                # Advance past Step 1's 4.5s centered mic_unavailable protection window before testing cancel toast.
                now_box[0] = 110.0
                plat.hud_log.clear()
                r_can = daemon.handle_cancel(seq_id=103)
                self.assertTrue(r_can["ok"])
                self.assertEqual(r_can["state"], "refining")
                self.assertTrue(daemon._main_hud_visible)
                self.assertEqual(daemon._main_hud_state, "recognizing")
                self.assertEqual(plat.hud_log, [("cancelled", {"clear_main": False})])
            finally:
                with daemon._lock:
                    daemon._pipeline_tasks.clear()
                daemon.close()

    def test_win_shim_dll_cache_and_clip_guard_static_contracts(self) -> None:
        win_sources = list_win_shim_sources()
        self.assertGreaterEqual(len(win_sources), 7)
        for src_path in win_sources:
            raw_bytes = src_path.read_bytes()
            self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"), f"{src_path.name} must have no UTF-8 BOM")
            self.assertTrue(all(b < 128 for b in raw_bytes), f"{src_path.name} must stay strictly 7-bit ASCII")
            self.assertNotIn(b"\r", raw_bytes, f"{src_path.name} must use LF line endings")
        shim = read_win_shim_source()
        with tempfile.TemporaryDirectory() as empty_td:
            missing_ps1 = Path(empty_td) / "missing_win_shim.ps1"
            self.assertEqual(list_win_shim_sources(missing_ps1), [])
            with self.assertRaises(FileNotFoundError):
                read_win_shim_source(missing_ps1)
        for required_tok in (
            "CSharpCodeProvider",
            "CompileAssemblyFromSource",
            "VoiceWinShim_",
            ".tmp.dll",
            "[System.IO.File]::Move",
            "IsHungAppWindow",
            "CreateWindowEx",
            "new IntPtr(-3)",
            "ExcludeClipboardContentFromMonitorProcessing",
            "CanIncludeInClipboardHistory",
            "CanUploadToCloudClipboard",
            "ClipboardViewerIgnore",
            "Clipboard Viewer Ignore",
            "AgentVoiceInputTransient",
            "AgentVoiceInputRestored",
            "ClipRestoreDelayMs = 1200",
            "ArmPendingClipRestore",
            "IsCurrentTransientClipOwned",
            "CancelPendingClipRestore",
            "WriteClipTextOnce",
            "FlushPendingClipRestore",
            "Set-ClipboardText",
            "Send-PasteFallbackReply",
            "RunClipStateSelfCheck",
            '$Mode -eq "clip-self-check"',
            "MaxClipSnapshotBytes = 10 * 1024 * 1024",
            "IsDeadlineExceeded",
            "paste_deadline_exceeded",
            "clipboard_changed",
            "deadline_ms",
            "store.HasFormatWhenOpen(CF_DIBV5) ? CF_DIBV5 : CF_DIB",
            "step8 read exception refused voice paste",
            'if ($noFallbackWrite) { "input_held" } else { "hotkey_held" }',
            "Test-WinPasteTargetMatch",
            "deferred_probe",
        ):
            self.assertIn(required_tok, shim, msg=required_tok)
        for forbidden_tok in (
            ".CompiledAssembly",
            "GetText",
            "QueueUserWorkItem",
            "$fbOk",
            "$fbTxt",
            "Set-ClipboardTransient $fbTxt",
        ):
            self.assertNotIn(forbidden_tok, shim, msg=forbidden_tok)
        # In WriteClipTextCore:
        # - Never auto-arms restore timer inside WriteClipTextCore (explicit ArmPendingClipRestore after SendPasteChord).
        # - Both branches check isDeadlineExceededFn() BEFORE EmptyWhenOpen(), never between EmptyWhenOpen() and SetFormatBytesWhenOpen().
        # - Persistent branch checks requireOwnedTransient BEFORE EmptyWhenOpen(), cancels prior restore ONLY after
        #   SetFormatBytesWhenOpen() succeeds, and recovers st.SavedClip in the same open lock if SetFormatBytesWhenOpen() fails.
        # - Transient branch stops prior timer ONLY AFTER EmptyWhenOpen() succeeds (never stopping timer on failed EmptyWhenOpen),
        #   and restores nextSnap in the same open lock if SetFormatBytesWhenOpen fails.
        wc_block = shim.split("private static bool WriteClipTextCore(", 1)[1].split("private static void FlushClipRestoreCore(", 1)[0]
        self.assertNotIn("armTimerFn", wc_block)
        persist_part, transient_part = wc_block.split("bool preHung = store.IsOwnerHung();", 1)
        persist_before_empty, persist_after_empty = persist_part.split("store.EmptyWhenOpen()", 1)
        self.assertIn("requireOwnedTransient && !IsCurrentTransientClipOwnedCore(st, store)", persist_before_empty)
        self.assertIn('failReason = "clipboard_changed";', persist_before_empty)
        self.assertLess(
            persist_after_empty.index("store.SetFormatBytesWhenOpen("),
            persist_after_empty.index("CancelClipRestoreCore(st, stopTimerFn);"),
        )
        self.assertIn("RestoreSnapDataWhenOpen(store, st.SavedClip);", persist_after_empty)
        transient_before_empty, transient_after_empty = transient_part.split("store.EmptyWhenOpen()", 1)
        self.assertIn("CaptureOpenClip(", transient_before_empty)
        self.assertNotIn("stopTimerFn()", transient_before_empty)
        self.assertIn("if (stopTimerFn != null) stopTimerFn();", transient_after_empty)
        self.assertLess(
            transient_after_empty.index("if (stopTimerFn != null) stopTimerFn();"),
            transient_after_empty.index("store.SetFormatBytesWhenOpen("),
        )
        self.assertIn("nextSnap = ClipSnap.Unrestorable;", transient_part)
        self.assertIn("RestoreSnapDataWhenOpen(store, nextSnap);", transient_part)
        for branch_name, branch_src in (("persistent", persist_part), ("transient", transient_part)):
            before_empty, after_empty = branch_src.split("store.EmptyWhenOpen()", 1)
            self.assertIn("isDeadlineExceededFn()", before_empty, msg=f"{branch_name} branch missing pre-EmptyWhenOpen deadline check")
            before_set = after_empty.split("store.SetFormatBytesWhenOpen(", 1)[0]
            self.assertNotIn("isDeadlineExceededFn()", before_set, msg=f"{branch_name} branch must not abort on deadline after EmptyWhenOpen()")
        # In win_shim.ps1 paste branch:
        # - All three post-transient persistent downgrades (focus_changed, hotkey_held, send_input_failed)
        #   require transient ownership ($true) and skip FlushPendingClipRestore() on clipboard_changed.
        # - Post-write paste_deadline_exceeded (strictly AFTER Set-ClipboardTransient) flushes pending restore immediately.
        # - Pre-SendPasteChord ownership check rejects external clipboard changes with clipboard_changed without overwriting.
        # - ArmPendingClipRestore() is called ONLY after SendPasteChord returns $true.
        ps1_text = SHIM_SCRIPT.read_text(encoding="ascii")
        fb_fn_block = ps1_text.split("function Send-PasteFallbackReply(", 1)[1].split("function Get-TitleHostTag(", 1)[0]
        self.assertIn("$clipRes = Set-ClipboardText $txt $false $startTick $deadlineMs $fromTransient", fb_fn_block)
        self.assertIn('if ($fromTransient -and (-not $clipOk) -and $clipRes.reason -ne "clipboard_changed") { [VoiceWinShim]::FlushPendingClipRestore() }', fb_fn_block)
        paste_block = ps1_text.split('elseif ($op -eq "paste") {', 1)[1].split('} elseif ($op -eq "rec_start") {', 1)[0]
        post_transient_block = paste_block.split("Set-ClipboardText $txt $true $cmdEnqueuedTick $pasteDeadlineMs", 1)[1]
        self.assertEqual(
            post_transient_block.count("$noFallbackWrite $true $suppressBeep"),
            2,
        )
        self.assertEqual(
            paste_block.count("Send-PasteFallbackReply $seq $txt "),
            4,
        )
        self.assertLess(
            post_transient_block.index("[VoiceWinShim]::IsCurrentTransientClipOwned()"),
            post_transient_block.index("[VoiceWinShim]::SendPasteChord($pasteChord,"),
        )
        self.assertLess(
            post_transient_block.index("[VoiceWinShim]::SendPasteChord($pasteChord,"),
            post_transient_block.index("[VoiceWinShim]::ArmPendingClipRestore()"),
        )
        dl_branch = post_transient_block.split(
            'elseif ($pasteDeadlineMs -gt 0 -and [VoiceWinShim]::IsDeadlineExceeded($cmdEnqueuedTick, $pasteDeadlineMs)) {',
            1,
        )[1].split("} elseif (", 1)[0]
        self.assertIn("[VoiceWinShim]::FlushPendingClipRestore()", dl_branch)
        self.assertIn('reason = "paste_deadline_exceeded"', dl_branch)
        self.assertNotIn("Send-PasteFallbackReply", dl_branch)
        self.assertNotIn("Set-ClipboardText", dl_branch)
        own_branch = post_transient_block.split("} elseif (-not [VoiceWinShim]::IsCurrentTransientClipOwned()) {", 1)[1].split("} else {", 1)[0]
        self.assertIn("[VoiceWinShim]::CancelPendingClipRestore()", own_branch)
        self.assertIn('reason = "clipboard_changed"', own_branch)
        self.assertNotIn("Send-PasteFallbackReply", own_branch)
        self.assertNotIn("Set-ClipboardText", own_branch)
        sent_true_branch = post_transient_block.split("if ($sent) {", 1)[1].split("} else {", 1)[0]
        self.assertIn("[VoiceWinShim]::ArmPendingClipRestore()", sent_true_branch)
        # Read-only cache directory CS0016 write failures must fall back to uncached Add-Type without masking real C# errors.
        compile_err_block = ps1_text.split("if ($cr.Errors.HasErrors) {", 1)[1].split("} elseif (Test-Path -LiteralPath $tmpDll) {", 1)[0]
        self.assertIn('"CS0016"', compile_err_block)
        self.assertIn('"CS1567"', compile_err_block)
        self.assertIn("$onlyOutputWriteErr", compile_err_block)
        cs0016_branch, real_err_branch = compile_err_block.split("if ($hasNonWarningErr -and $onlyOutputWriteErr) {", 1)[1].split("} else {", 1)
        self.assertIn("falling back to uncached Add-Type", cs0016_branch)
        self.assertNotIn("$csCompileError =", cs0016_branch)
        self.assertIn("$csCompileError =", real_err_branch)
        self.assertIn('Write-InitFailureAndExit ("C# compile failed: " + $csCompileError)', ps1_text)
        self.assertIn("Add-Type -ReferencedAssemblies System.Windows.Forms, System.Drawing -TypeDefinition $mergedCsSource", ps1_text)

    def test_jsonl_shim_unready_hang_reap_backoff_pulse_fallback_and_self_heal(self) -> None:
        import subprocess
        from unittest import mock
        from agent_voice_input.config import AudioConfig
        from agent_voice_input.platform_wsl import WslPlatform

        # 1. Concurrent _ensure_shim() callers coalesce into 1 Popen and ALL wait until 'ready'
        slow_ready_shim = (
            "import json, sys\n"
            "sys.stdout.write(json.dumps({'event': 'ready', 'ui_culture': 'zh-CN'}) + '\\n'); sys.stdout.flush()\n"
            "for ln in sys.stdin:\n"
            "    req = json.loads(ln)\n"
            "    if req.get('cmd') == 'quit': break\n"
            "    sys.stdout.write(json.dumps({'type': 'reply', 'reply': req['cmd'], 'seq_id': req['seq_id'], 'ok': True}) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        conc_spawns = [0]
        conc_lock = threading.Lock()
        all_waiting = threading.Event()
        waiting_tids: set[int] = set()

        def conc_factory() -> list[str]:
            with conc_lock:
                conc_spawns[0] += 1
            all_waiting.wait(timeout=3.0)
            return [sys.executable, "-X", "utf8", "-u", "-c", slow_ready_shim]

        plat_conc = WslPlatform(Config(), env=_win_base_subproc_env(), shim_cmd_factory=conc_factory)
        orig_cond_wait = plat_conc._shim_cond.wait

        def _track_cond_wait(timeout: float | None = None) -> bool:
            waiting_tids.add(threading.get_ident())
            if len(waiting_tids) >= 4:
                all_waiting.set()
            return orig_cond_wait(timeout=timeout)

        plat_conc._shim_cond.wait = _track_cond_wait  # type: ignore[method-assign]
        try:
            barrier = threading.Barrier(5)
            results: list[tuple[bool, bool]] = []
            res_lock = threading.Lock()

            def _worker() -> None:
                barrier.wait(timeout=2.0)
                ok = plat_conc._ensure_shim()
                with res_lock:
                    results.append((ok, plat_conc._spawned_ready))

            threads = [threading.Thread(target=_worker) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=3.0)
            self.assertEqual(conc_spawns[0], 1)
            self.assertEqual(len(waiting_tids), 4)
            self.assertEqual(results, [(True, True)] * 5)
        finally:
            all_waiting.set()
            plat_conc.close()

        # 2. Hung unready process is killed & reaped, enters exponential backoff (1->2->4->8s),
        #    cooldown fast-fails HUD (<1.0s CI bound) & falls back wsl_source='auto' to pulse (<1.5s CI bound vs 8s cooldown), then self-heals!
        hung_then_healthy = (
            "import json, sys, time\n"
            "mode = sys.argv[1]\n"
            "if mode == 'hang':\n"
            "    time.sleep(30.0)\n"
            "    sys.exit(0)\n"
            "sys.stdout.write(json.dumps({'event': 'ready'}) + '\\n')\n"
            "sys.stdout.write(json.dumps({'event': 'toggle', 'hwnd': 501, 'process': 'WindowsTerminal', 'title': 'healed'}) + '\\n')\n"
            "sys.stdout.flush()\n"
            "for ln in sys.stdin:\n"
            "    req = json.loads(ln)\n"
            "    if req.get('cmd') == 'quit': break\n"
            "    sys.stdout.write(json.dumps({'type': 'reply', 'reply': req['cmd'], 'seq_id': req['seq_id'], 'ok': True}) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )
        shim_mode = ["hang"]
        spawned_procs: list[subprocess.Popen[str]] = []
        orig_popen = subprocess.Popen

        def tracking_popen(*args: Any, **kwargs: Any) -> Any:
            p = orig_popen(*args, **kwargs)
            if args and isinstance(args[0], list) and len(args[0]) >= 4 and args[0][-1] in ("hang", "healthy"):
                spawned_procs.append(p)
            return p

        fake_pcm = (
            "import sys, time\n"
            "sys.stdout.buffer.write(b'\\x10\\x00' * 800)\n"
            "sys.stdout.buffer.flush()\n"
            "time.sleep(5.0)\n"
        )
        with tempfile.TemporaryDirectory() as td, mock.patch(
            "agent_voice_input.platform_common.subprocess.Popen", side_effect=tracking_popen
        ):
            rt = Path(td)
            plat_hang = WslPlatform(
                Config(audio=AudioConfig(wsl_source="auto")),
                env=_win_base_subproc_env(),
                shim_cmd_factory=lambda: [sys.executable, "-X", "utf8", "-u", "-c", hung_then_healthy, shim_mode[0]],
            )
            plat_hang._primary_winmm = True
            plat_hang._use_winmm = True
            plat_hang._shim_ready_timeout = 0.12
            plat_hang._ff_rec._cmd_factory = lambda _f, _s: [sys.executable, "-u", "-c", fake_pcm]
            try:
                t_before1 = time.monotonic()
                ok_hang = plat_hang._ensure_shim()
                t_after1 = time.monotonic()
                self.assertFalse(ok_hang)
                self.assertIsNone(plat_hang._shim)
                self.assertEqual(plat_hang._shim_fail_count, 1)
                self.assertEqual(len(spawned_procs), 1)
                self.assertIsNotNone(spawned_procs[0].poll(), "hung unready shim process must be killed & reaped")
                self.assertGreaterEqual(plat_hang._shim_retry_after, t_before1 + 1.0 - 0.05)
                self.assertLessEqual(plat_hang._shim_retry_after, t_after1 + 1.0 + 0.05)

                # Verify exponential backoff progression 1s -> 2s -> 4s -> 8s -> 8s (via ignore_cooldown)
                # Bracket _shim_retry_after with [t_before, t_after] so slow child reaping cannot skew the check.
                expected_backoffs = [2.0, 4.0, 8.0, 8.0]
                for exp_b in expected_backoffs:
                    t_before_b = time.monotonic()
                    self.assertFalse(plat_hang._ensure_shim(ignore_cooldown=True))
                    t_after_b = time.monotonic()
                    self.assertGreaterEqual(plat_hang._shim_retry_after, t_before_b + exp_b - 0.05)
                    self.assertLessEqual(plat_hang._shim_retry_after, t_after_b + exp_b + 0.05)

                # During cooldown: _ensure_shim() and hud() return promptly without spawning,
                # and start_recording(wsl_source='auto') smoothly falls back to pulse without stalling!
                spawns_before_cd = len(spawned_procs)
                t_cd0 = time.monotonic()
                self.assertFalse(plat_hang._ensure_shim())
                plat_hang.hud("recording")
                self.assertLess(time.monotonic() - t_cd0, 1.0)
                self.assertEqual(len(spawned_procs), spawns_before_cd)

                t_rec0 = time.monotonic()
                plat_hang.start_recording(rt, seq_id=1)
                self.assertLess(time.monotonic() - t_rec0, 1.5)
                self.assertIsNotNone(plat_hang._rec_session)
                assert plat_hang._rec_session is not None
                self.assertEqual(plat_hang._rec_session.mode, "pulse")
                wav_fb, mode_fb = plat_hang.stop_recording(drain=False)
                self.assertEqual(mode_fb, "pulse")
                self.assertGreater(len(wav_fb), 44)

                # Expire cooldown & switch to healthy shim -> automatic recovery of events + RPC!
                healed_evts: list[dict[str, Any]] = []
                healed_done = threading.Event()
                plat_hang._on_event = lambda m: (healed_evts.append(m), healed_done.set())
                plat_hang._ensure_event_worker()
                shim_mode[0] = "healthy"
                plat_hang._shim_ready_timeout = 3.0
                plat_hang._shim_retry_after = 0.0
                r_ping = plat_hang._shim_rpc({"cmd": "ping"}, timeout_sec=3.0) or {}
                self.assertTrue(r_ping.get("ok"))
                self.assertEqual(plat_hang._shim_fail_count, 0)
                self.assertEqual(plat_hang.last_shim_error, "")
                self.assertTrue(healed_done.wait(timeout=2.0))
                self.assertEqual(healed_evts[0]["hwnd"], 501)
            finally:
                plat_hang.close()

        # 3. Bounded 5-attempt _respawn_shim_bg stops spawning after 5 consecutive failures (no infinite loop)
        bound_spawns = [0]
        extra_spawn_evt = threading.Event()

        def always_fail_factory() -> list[str]:
            bound_spawns[0] += 1
            if bound_spawns[0] > 6:
                extra_spawn_evt.set()
            return [sys.executable, "-u", "-c", "import sys; sys.exit(1)"]

        plat_bound = WslPlatform(Config(), env=_win_base_subproc_env(), shim_cmd_factory=always_fail_factory)
        plat_bound._shim_ready_timeout = 0.5
        plat_bound._shim_respawn_delays = (0.02, 0.02, 0.02, 0.02, 0.02)
        try:
            plat_bound.start_event_listener(lambda _e: None)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and (bound_spawns[0] < 6 or plat_bound._respawn_scheduled):
                time.sleep(0.02)
            # 1 initial attempt + 5 bounded background retries = exact 6 spawns
            self.assertEqual(bound_spawns[0], 6)
            self.assertFalse(plat_bound._respawn_scheduled)
            self.assertFalse(extra_spawn_evt.wait(timeout=0.12))
            self.assertEqual(bound_spawns[0], 6)
        finally:
            plat_bound.close()

        # 4. Late/zombie events from an old managed shim process are strictly dropped
        import io
        plat_stale = WslPlatform(Config(), env={})
        stale_evts: list[dict[str, Any]] = []
        plat_stale._on_event = lambda m: stale_evts.append(m)
        plat_stale._ensure_event_worker()
        try:
            class _ZombieShim:
                def __init__(self, lines: str) -> None:
                    self.stdin = io.StringIO()
                    self.stdout = io.StringIO(lines)

                def poll(self) -> int | None:
                    return 0

                def kill(self) -> None:
                    pass

                def wait(self, timeout: float | None = None) -> int:
                    return 0

            zombie = _ZombieShim(
                json.dumps({"event": "ready", "ui_culture": "fr-FR", "caps": ["paste_clip"]}) + "\n"
                + json.dumps({"event": "toggle", "hwnd": 999, "process": "ZombieTerm", "title": "ghost"}) + "\n"
            )
            # Current self._shim is None (already reaped on timeout), while managed_spawn (proc_ready != None) flushes late buffer
            plat_stale._shim_reader(zombie, threading.Event())  # type: ignore[arg-type]
            plat_stale._flush_shim_events()
            self.assertEqual(stale_evts, [])
            self.assertEqual(plat_stale._win_ui_culture, "")
            self.assertEqual(plat_stale._shim_caps, frozenset())
        finally:
            plat_stale.close()

        # 5. Graceful _ensure_shim early-exit (empty cmd / Popen OSError) clears _spawning_shim so restart works
        from agent_voice_input.platform_macos import MacOSPlatform
        graceful_mode = ["empty"]
        graceful_calls = [0]

        def graceful_factory() -> list[str] | None:
            graceful_calls[0] += 1
            if graceful_mode[0] == "empty":
                return None
            if graceful_mode[0] == "oserror":
                return ["/nonexistent/avi_missing_shim_binary"]
            return [sys.executable, "-X", "utf8", "-u", "-c", slow_ready_shim]

        plat_grace = MacOSPlatform(Config(), env=_win_base_subproc_env(), shim_cmd_factory=graceful_factory)
        try:
            plat_grace.start_event_listener(lambda _e: None)
            self.assertFalse(plat_grace._spawning_shim)
            self.assertTrue(plat_grace._shim_disabled)
            plat_grace.close()

            graceful_mode[0] = "oserror"
            plat_grace.start_event_listener(lambda _e: None)
            self.assertFalse(plat_grace._spawning_shim)
            self.assertTrue(plat_grace._shim_disabled)
            plat_grace.close()

            graceful_mode[0] = "ok"
            plat_grace.start_event_listener(lambda _e: None)
            self.assertTrue(plat_grace._spawned_ready)
            self.assertEqual(graceful_calls[0], 3)
        finally:
            plat_grace.close()

        # 6. Ready shim freezing with full stdin pipe never deadlocks close() against concurrent _shim_rpc
        #    (POSIX non-blocking pipe fd + select() backpressure; native Windows uses ReverseTcpShimTransport)
        if os.name != "nt":
            frozen_stdin_shim = (
                "import json, sys, time\n"
                "sys.stdout.write(json.dumps({'event': 'ready'}) + '\\n'); sys.stdout.flush()\n"
                "time.sleep(30.0)\n"
            )
            plat_frozen = WslPlatform(
                Config(),
                env={},
                shim_cmd_factory=lambda: [sys.executable, "-u", "-c", frozen_stdin_shim],
            )
            try:
                self.assertTrue(plat_frozen._ensure_shim())
                assert plat_frozen._shim is not None and plat_frozen._shim.stdin is not None
                shim_fd = int(plat_frozen._shim.stdin.fileno())
                big_blob = "X" * (512 * 1024)
                rpc_finished = threading.Event()
                flood_backpressured = threading.Event()
                orig_write_pipe = plat_frozen._shim_rpc

                def _flood_rpc() -> None:
                    try:
                        orig_write_pipe({"cmd": "hud", "text": big_blob}, timeout_sec=10.0, allow_retry=False)
                    except Exception:
                        pass
                    finally:
                        rpc_finished.set()

                from agent_voice_input import _shim_transport as st_mod

                real_select = st_mod.select.select

                def _spy_select(rlist: Any, wlist: Any, xlist: Any, timeout: Any = None) -> tuple[Any, Any, Any]:
                    res = real_select(rlist, wlist, xlist, timeout)
                    if shim_fd in wlist and not res[1]:
                        flood_backpressured.set()
                    return res

                with mock.patch.object(st_mod.select, "select", side_effect=_spy_select):
                    flood_t = threading.Thread(target=_flood_rpc, daemon=True)
                    flood_t.start()
                    self.assertTrue(
                        flood_backpressured.wait(timeout=3.0),
                        "flood RPC did not observe full-pipe select backpressure",
                    )
                    t_close0 = time.monotonic()
                    plat_frozen.close()
                    self.assertLess(time.monotonic() - t_close0, 3.0)
                    rem_budget = max(0.0, 3.0 - (time.monotonic() - t_close0))
                    self.assertTrue(rpc_finished.wait(timeout=rem_budget))
                    flood_t.join(timeout=max(0.0, 3.0 - (time.monotonic() - t_close0)))
                    self.assertFalse(flood_t.is_alive())
                    self.assertLess(time.monotonic() - t_close0, 3.0)
            finally:
                plat_frozen.close()


class ControlProbeAndSelftestWavTests(unittest.TestCase):
    @staticmethod
    def _write_codex_rollout(
        path: Path,
        sid: str,
        cwd: str,
        turns: list[tuple[str, str]],
        *,
        source: object = "cli",
    ) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(
                {"type": "session_meta", "payload": {"id": sid, "cwd": cwd, "source": source}},
                ensure_ascii=False,
            )
        ]
        for role, text in turns:
            lines.append(
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": role,
                            "content": [
                                {
                                    "type": "input_text" if role == "user" else "output_text",
                                    "text": text,
                                }
                            ],
                        },
                    },
                    ensure_ascii=False,
                )
            )
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_selftest_wav_no_telemetry_dry_run_redline_and_routing_mask(self) -> None:
        from agent_voice_input.audio_proc import get_failed_audio_dir
        from agent_voice_input.config import AudioConfig
        from agent_voice_input.refiner_core import BaseRefiner, build_refiner_context_chunks

        class _CtxTrackingRefiner(BaseRefiner):
            provider_name = "deepseek"

            def __init__(self, cfg: Config) -> None:
                self._cfg = cfg

            def refine(
                self,
                asr: AsrResult,
                *,
                session_key: str = "",
                tracker: object = None,
                fallback_context: str = "",
                mode: str = "agent",
                workspace_cwd: str = "",
                **kw: object,
            ) -> RefinerResult:
                del kw
                blocks = (
                    []
                    if mode == "general"
                    else build_refiner_context_chunks(
                        self._cfg,
                        session_key=session_key,
                        tracker=tracker,  # type: ignore[arg-type]
                        fallback_context=fallback_context,
                        workspace_cwd=workspace_cwd,
                    )[0]
                )
                return RefinerResult(
                    text=f"refined:{asr.text}",
                    provider="deepseek",
                    model="deepseek-chat",
                    latency_ms=3,
                    context_chars=sum(len(b) for b in blocks),
                    context_chunks=len(blocks),
                )

            def close(self) -> None:
                pass

        with (
            tempfile.TemporaryDirectory() as td,
            win_live_registry_pid_context(),
            unittest.mock.patch(
                "agent_voice_input.session_registry.ps_proc_info",
                side_effect=lambda p: ("codex", 1, "/dev/ttys001", ["codex"], True)
                if p == os.getpid()
                else None,
            ),
        ):
            tmp = Path(td)
            home = tmp / "private_home"
            rt = tmp / "rt"
            cache = tmp / "cache"
            repo = home / "secret_parent" / "alpha-repo"
            repo.mkdir(parents=True)
            rt.mkdir(mode=0o700)
            cache.mkdir(mode=0o700)

            full_sid = "abcd1234-5678-90ef-1111-222233334444"
            rollout = self._write_codex_rollout(
                home / ".codex" / "sessions" / "2026" / "11" / "23" / f"rollout-2026-11-23T10-00-00-{full_sid}.jsonl",
                full_sid,
                str(repo),
                [
                    ("user", "请排查 PRIVATE_SELFTEST_DIALOG_5511 的路由问题"),
                    ("assistant", "已确认 alpha-repo 上下文"),
                ],
            )
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=full_sid,
                cwd=str(repo),
                jsonl_path=str(rollout),
                pid=os.getpid(),
            )

            env = {
                "HOME": str(home),
                "XDG_CACHE_HOME": str(cache),
                "XDG_RUNTIME_DIR": str(rt),
            }
            cfg = Config(
                archive=ArchiveConfig(save_audio=True, save_transcripts=True),
                refiner=RefinerConfig(provider="deepseek"),
            )
            plat = _FakePlatform()
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=tmp / "empty_proc", env=env)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("原始语音文本"),
                refiner=_CtxTrackingRefiner(cfg),
                tracker=tracker,
            )
            try:
                wav_file = tmp / "sample.wav"
                wav_file.write_bytes(_voiced_wav())

                # 1. no_diag=True + hostile dry_run=False / no_paste=False attempt
                resp = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "process": "WindowsTerminal.exe",
                        "title": "codex [#abcd1234]",
                        "no_diag": True,
                        "dry_run": False,
                        "no_paste": False,
                    }
                )
                self.assertTrue(resp["ok"], resp)
                self.assertEqual(resp["seq_id"], 0)
                self.assertEqual(resp["final_text"], "refined:原始语音文本")
                # Zero telemetry / state pollution
                self.assertEqual(daemon.seq_id, 0)
                self.assertEqual(daemon.last_result, {})
                self.assertEqual(list(daemon.recent_results), [])
                self.assertFalse(daemon.diag_path.exists())
                # Dry-run redline enforced: zero paste, HUD, beep, failed/, archive audio/
                self.assertEqual(plat.deliveries, [])
                self.assertEqual(plat.huds, [])
                self.assertEqual(plat.beeps, [])
                self.assertFalse(get_failed_audio_dir(rt, create=False).exists())
                rec_dir = cache / "agent-voice-input" / "recordings"
                self.assertEqual(list(rec_dir.glob("*")) if rec_dir.exists() else [], [])

                # Masked routing summary: no full path, no full UUID, no dialog text
                routing = resp["routing"]
                self.assertEqual(routing["mode"], "agent")
                self.assertEqual(routing["session_key_masked"], "codex:abcd1234")
                self.assertEqual(routing["workspace_name"], "alpha-repo")
                self.assertGreater(routing["ctx_chars"], 0)
                self.assertGreaterEqual(routing["ctx_chunks"], 1)
                self.assertEqual(routing["ctx_fallback"], "")
                routing_json = json.dumps(routing, ensure_ascii=False)
                self.assertNotIn("secret_parent", routing_json)
                self.assertNotIn(str(repo), routing_json)
                self.assertNotIn(full_sid, routing_json)
                self.assertNotIn("PRIVATE_SELFTEST_DIALOG_5511", routing_json)

                # 2. Default no_diag=False stays backwards compatible
                resp_legacy = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "process": "WindowsTerminal.exe",
                        "title": "codex [#abcd1234]",
                    }
                )
                self.assertTrue(resp_legacy["ok"], resp_legacy)
                self.assertEqual(resp_legacy["seq_id"], 1)
                self.assertEqual(daemon.seq_id, 1)
                self.assertEqual(daemon.last_result.get("seq_id"), 1)
                self.assertEqual(len(daemon.recent_results), 1)
                self.assertTrue(daemon.diag_path.is_file())
                self.assertEqual(resp_legacy["routing"]["session_key_masked"], "codex:abcd1234")
            finally:
                daemon.close()

    def test_selftest_wav_use_live_window_vs_default(self) -> None:
        class _CountingWindowPlatform(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.fg = ForegroundWindow(hwnd=77, process="WeChat.exe", title="Alice")
                self.fg_calls = 0

            def get_foreground_window(self) -> ForegroundWindow:
                self.fg_calls += 1
                return self.fg

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            plat = _CountingWindowPlatform()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=tmp,
                platform=plat,
                asr_provider=_FakeAsr("测试文本"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(tmp),
            )
            try:
                wav_file = tmp / "sample.wav"
                wav_file.write_bytes(_voiced_wav())

                # Default use_live_window=False -> empty ForegroundWindow(), never calls get_foreground_window()
                r_default = daemon.handle_control(
                    {"cmd": "selftest_wav", "wav_path": str(wav_file), "no_diag": True}
                )
                self.assertTrue(r_default["ok"])
                self.assertEqual(plat.fg_calls, 0)
                self.assertEqual(r_default["routing"]["mode"], "agent")

                # Explicit non-bool string "false" must NOT enable use_live_window
                r_str = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "no_diag": True,
                        "use_live_window": "false",
                    }
                )
                self.assertTrue(r_str["ok"])
                self.assertEqual(plat.fg_calls, 0)

                # use_live_window=True with no window fields -> calls get_foreground_window() (WeChat -> general)
                r_live = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "no_diag": True,
                        "use_live_window": True,
                    }
                )
                self.assertTrue(r_live["ok"])
                self.assertEqual(plat.fg_calls, 1)
                self.assertEqual(r_live["routing"]["mode"], "general")

                # use_live_window=True WITH explicit window field -> explicit window wins, no live lookup
                r_explicit = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "process": "WindowsTerminal.exe",
                        "no_diag": True,
                        "use_live_window": True,
                    }
                )
                self.assertTrue(r_explicit["ok"])
                self.assertEqual(plat.fg_calls, 1)
                self.assertEqual(r_explicit["routing"]["mode"], "agent")

                # Missing wav_path error
                r_missing = daemon.handle_control({"cmd": "selftest_wav", "wav_path": ""})
                self.assertFalse(r_missing["ok"])
                self.assertIn("wav_path not found", r_missing["error"])
            finally:
                daemon.close()

    def test_selftest_wav_nonblocking_control_plane_busy_latch_and_shutdown(self) -> None:
        from agent_voice_input.http_transport import CancelToken

        class _GateAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.entered = threading.Event()
                self.release = threading.Event()
                self.cancelled_seen = threading.Event()

            def transcribe(
                self,
                wav_bytes: bytes,
                context: AsrContext | None = None,
                *,
                is_cancelled: object = None,
                cancel_token: CancelToken | None = None,
            ) -> AsrResult:
                del wav_bytes, context
                ev = threading.Event()
                if cancel_token is not None:
                    cancel_token.bind_event(ev)
                try:
                    self.entered.set()
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        if ev.is_set() or (callable(is_cancelled) and is_cancelled()):
                            self.cancelled_seen.set()
                            raise AsrError("ASR cancelled")
                        if self.release.is_set():
                            return AsrResult("慢速自检文本", "dashscope", "mock", 12)
                        ev.wait(timeout=0.01)
                    return AsrResult("timeout", "dashscope", "mock", 12)
                finally:
                    if cancel_token is not None:
                        cancel_token.unbind_event(ev)

        with _short_tempdir("avi-st-") as td:
            rt = Path(td)
            os.chmod(rt, 0o700)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            asr = _GateAsr()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            plat = _FakePlatform()
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=asr,
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            srv_th = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_th.start()
            try:
                _wait_for_control_socket(rt)

                # 1. Start slow selftest_wav in background client thread
                r1_box: list[dict[str, object]] = []

                def _run_c1() -> None:
                    r1_box.append(
                        send_control_command(
                            rt,
                            {"cmd": "selftest_wav", "wav_path": str(wav_file), "no_diag": True},
                            timeout_sec=5.0,
                        )
                    )

                c1_th = threading.Thread(target=_run_c1, daemon=True)
                c1_th.start()
                self.assertTrue(asr.entered.wait(timeout=2.0), "client 1 never entered ASR")

                # 2. While selftest_wav is blocked in ASR: status & probe_route reply in ms, 2nd selftest_wav gets busy!
                t_st0 = time.monotonic()
                st_resp = send_control_command(rt, {"cmd": "status"}, timeout_sec=3.0)
                self.assertTrue(st_resp.get("ok"), st_resp)
                self.assertLess(time.monotonic() - t_st0, 1.5)

                t_pr0 = time.monotonic()
                pr_resp = send_control_command(
                    rt,
                    {"cmd": "probe_route", "process": "WeChat.exe", "title": "Alice"},
                    timeout_sec=3.0,
                )
                self.assertTrue(pr_resp.get("ok"), pr_resp)
                self.assertEqual(pr_resp.get("mode"), "general")
                self.assertLess(time.monotonic() - t_pr0, 1.5)

                t_busy0 = time.monotonic()
                busy_resp = send_control_command(
                    rt,
                    {"cmd": "selftest_wav", "wav_path": str(wav_file), "no_diag": True},
                    timeout_sec=3.0,
                )
                self.assertFalse(busy_resp.get("ok"))
                self.assertEqual(busy_resp.get("error"), "selftest_wav busy")
                self.assertLess(time.monotonic() - t_busy0, 1.5)

                # 3. Release Client 1 and immediately fire sequential Client 3 -> no false busy!
                asr.release.set()
                c1_th.join(timeout=3.0)
                self.assertEqual(len(r1_box), 1)
                self.assertTrue(r1_box[0].get("ok"), r1_box[0])
                self.assertEqual(r1_box[0].get("final_text"), "慢速自检文本")

                r3 = send_control_command(
                    rt,
                    {"cmd": "selftest_wav", "wav_path": str(wav_file), "no_diag": True},
                    timeout_sec=2.0,
                )
                self.assertTrue(r3.get("ok"), r3)

                # 4. Shutdown while selftest_wav is in flight -> cancels cleanly, joins without hang
                asr.entered.clear()
                asr.release.clear()
                r4_box: list[dict[str, object]] = []

                def _run_c4() -> None:
                    try:
                        r4_box.append(
                            send_control_command(
                                rt,
                                {"cmd": "selftest_wav", "wav_path": str(wav_file), "no_diag": True},
                                timeout_sec=3.0,
                            )
                        )
                    except Exception:
                        pass

                c4_th = threading.Thread(target=_run_c4, daemon=True)
                c4_th.start()
                self.assertTrue(asr.entered.wait(timeout=2.0))

                t_shut0 = time.monotonic()
                shut_resp = send_control_command(rt, {"cmd": "shutdown"}, timeout_sec=2.0)
                self.assertTrue(shut_resp.get("ok"), shut_resp)
                srv_th.join(timeout=3.0)
                self.assertFalse(srv_th.is_alive(), "serve_forever did not exit promptly on shutdown")
                self.assertLess(time.monotonic() - t_shut0, 2.5)
                self.assertTrue(asr.cancelled_seen.wait(timeout=3.0))
                c4_th.join(timeout=3.0)

                # Post-shutdown direct control calls cleanly rejected
                post_st = daemon.handle_control({"cmd": "selftest_wav", "wav_path": str(wav_file)})
                self.assertFalse(post_st["ok"])
                self.assertEqual(post_st["error"], "daemon stopping")
                post_pr = daemon.handle_control({"cmd": "probe_route"})
                self.assertFalse(post_pr["ok"])
                self.assertEqual(post_pr["error"], "daemon stopping")
            finally:
                asr.release.set()
                daemon.close()
                srv_th.join(timeout=2.0)

    def test_probe_route_matrix_zero_cost_read_only_and_isolation(self) -> None:
        import contextlib
        import sqlite3
        from agent_voice_input.refiner_core import BaseRefiner

        class _NeverCallAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.calls = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **kw: object) -> AsrResult:
                del wav_bytes, context, kw
                self.calls += 1
                raise AssertionError("probe_route must never invoke ASR")

        class _NeverCallRefiner(BaseRefiner):
            provider_name = "deepseek"

            def __init__(self) -> None:
                self.calls = 0

            def refine(self, asr: AsrResult, **kw: object) -> RefinerResult:
                del asr, kw
                self.calls += 1
                raise AssertionError("probe_route must never invoke Refiner")

            def close(self) -> None:
                pass

        class _LiveCountingPlatform(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.fg = ForegroundWindow(hwnd=88, process="WeChat.exe", title="Team Chat")
                self.fg_calls = 0

            def get_foreground_window(self) -> ForegroundWindow:
                self.fg_calls += 1
                return self.fg

        with (
            _short_tempdir("avi-pr-") as td,
            win_live_registry_pid_context(),
            unittest.mock.patch(
                "agent_voice_input.session_registry.ps_proc_info",
                side_effect=lambda p: ("codex", 1, "/dev/ttys001", ["codex"], True)
                if p == os.getpid()
                else None,
            ),
        ):
            tmp = Path(td)
            os.chmod(tmp, 0o700)
            home = tmp / "home"
            rt = tmp / "rt"
            rt.mkdir(mode=0o700)
            term_repo = home / "work" / "term-repo"
            agy_repo = home / "work" / "agy-repo"
            codex_repo = home / "work" / "codex-repo"
            for r in (term_repo, agy_repo, codex_repo):
                r.mkdir(parents=True)
            (term_repo / "TermRouter.py").write_text("class TermRouter: pass\n", encoding="utf-8")
            (agy_repo / "AgyKernel.py").write_text("class AgyKernel: pass\n", encoding="utf-8")
            (codex_repo / "CodexBatcher.py").write_text("class CodexBatcher: pass\n", encoding="utf-8")

            # 1. Terminal Codex session + registry entry
            term_sid = "abcd1234-1111-2222-3333-444444444444"
            term_rollout = self._write_codex_rollout(
                home / ".codex" / "sessions" / "2026" / "11" / "23" / f"rollout-2026-11-23T10-00-00-{term_sid}.jsonl",
                term_sid,
                str(term_repo),
                [
                    ("user", "请帮我修复 PRIVATE_DIALOG_SENTENCE_9911 在 TermRouter 中的边界问题"),
                    ("assistant", "已定位 TermRouter 中的问题并给出方案。"),
                ],
                source="cli",
            )
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=term_sid,
                cwd=str(term_repo),
                jsonl_path=str(term_rollout),
                pid=os.getpid(),
            )

            # 2. AGY 2.0 conversation_summaries.db + brain transcript
            agy_cid = "75ae924a-aaaa-bbbb-cccc-dddddddddddd"
            ide_root = home / ".gemini" / "antigravity"
            agy_log = ide_root / "brain" / agy_cid / ".system_generated" / "logs" / "transcript_full.jsonl"
            agy_log.parent.mkdir(parents=True, exist_ok=True)
            agy_log.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "source": "USER_EXPLICIT",
                                "type": "USER_INPUT",
                                "content": "<USER_REQUEST>Refactor PRIVATE_AGY_BODY_8822 in AgyKernel</USER_REQUEST>",
                            },
                            ensure_ascii=False,
                        ),
                        json.dumps(
                            {
                                "source": "MODEL",
                                "type": "PLANNER_RESPONSE",
                                "content": "Updating AgyKernel now.",
                            },
                            ensure_ascii=False,
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            agy_db = ide_root / "conversation_summaries.db"
            with contextlib.closing(sqlite3.connect(str(agy_db))) as conn:
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        source TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        agent_name TEXT
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        agy_cid,
                        "AGY Routing Task",
                        json.dumps([agy_repo.as_uri()]),
                        "2026-11-23T10:05:00Z",
                        "USER_EXPLICIT",
                        None,
                        0,
                        "antigravity",
                    ),
                )
                conn.commit()

            # 3. ChatGPT/Codex desktop SQLite DBs (local repo promotion + cloud chat veto)
            codex_sid = "01a207c8-9999-8888-7777-666666666666"
            codex_rollout = self._write_codex_rollout(
                home / ".codex" / "sessions" / "2026" / "11" / "23" / f"rollout-2026-11-23T10-05-00-{codex_sid}.jsonl",
                codex_sid,
                str(codex_repo),
                [
                    ("user", "分析 PRIVATE_CODEX_BODY_7733 与 CodexBatcher 吞吐"),
                    ("assistant", "正在检查 CodexBatcher 实现。"),
                ],
                source="vscode",
            )
            state_db = home / ".codex" / "state_5.sqlite"
            with contextlib.closing(sqlite3.connect(str(state_db))) as sconn:
                sconn.execute(
                    """
                    CREATE TABLE threads (
                        id TEXT PRIMARY KEY,
                        name TEXT,
                        cwd TEXT,
                        rollout_path TEXT,
                        originator TEXT,
                        archived INTEGER DEFAULT 0,
                        recency_at_ms INTEGER,
                        updated_at INTEGER
                    )
                    """
                )
                sconn.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        codex_sid,
                        "Refactor QuartzBatcher",
                        str(codex_repo),
                        str(codex_rollout),
                        "Codex Desktop",
                        0,
                        1_760_000_100_000,
                        1_760_000_100,
                    ),
                )
                sconn.commit()
            codex_db = home / ".codex" / "sqlite" / "codex.db"
            codex_db.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(str(codex_db))) as cconn:
                cconn.execute(
                    """
                    CREATE TABLE local_thread_catalog (
                        thread_id TEXT,
                        display_title TEXT,
                        source_kind TEXT,
                        host_id TEXT,
                        cwd TEXT,
                        missing_candidate INTEGER DEFAULT 0,
                        source_recency_at TEXT,
                        updated_at INTEGER
                    )
                    """
                )
                cconn.executemany(
                    "INSERT INTO local_thread_catalog VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (codex_sid, "Refactor QuartzBatcher", "codex", "local", str(codex_repo), 0, "2026-11-23T10:05:00Z", 1_760_000_100),
                        (None, "Weekend Travel Plan", "chatgpt", "chatgpt:u1", None, 0, "2026-11-23T12:00:00Z", 1_760_000_900),
                    ],
                )
                cconn.commit()

            env = {"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)}
            cfg = Config(refiner=RefinerConfig(provider="deepseek"))
            asr = _NeverCallAsr()
            refiner = _NeverCallRefiner()
            plat = _LiveCountingPlatform()
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=tmp / "empty_proc", env=env)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=asr,
                refiner=refiner,
                tracker=tracker,
            )
            try:
                all_resps: list[dict[str, object]] = []
                # Pre-populate one real session in production tracker to prove probe_route never touches it
                pre_snap = tracker.sync_session(window_title="codex [#abcd1234]")
                self.assertIsNotNone(pre_snap)
                term_key = f"codex:{term_sid}"
                self.assertIn(term_key, tracker._states)
                prod_keys_before = list(tracker._states.keys())
                term_turns_before = list(tracker._states[term_key].clean_turns)

                # a) Terminal session hit
                r_term = daemon.handle_control(
                    {"cmd": "probe_route", "process": "WindowsTerminal.exe", "title": "codex [#abcd1234]"}
                )
                all_resps.append(r_term)
                self.assertTrue(r_term["ok"])
                self.assertEqual(r_term["window_category"], "terminal")
                self.assertEqual(r_term["mode"], "agent")
                self.assertTrue(r_term["should_sync"])
                self.assertNotIn("hotwords_scope", r_term)
                self.assertNotIn("target_app_hint", r_term)
                self.assertGreater(r_term["hotword_count"], 0)
                self.assertEqual(r_term["session_key_masked"], "codex:abcd1234")
                self.assertTrue(r_term["matched_by"])
                self.assertFalse(r_term["remote_vetoed"])
                self.assertEqual(r_term["workspace_name"], "term-repo")
                self.assertGreater(r_term["ctx_chars"], 0)
                self.assertGreaterEqual(r_term["ctx_chunks"], 1)
                self.assertGreaterEqual(r_term["sync_ms"], 0)

                # b) AGY 2.0 ide_db_title hit
                r_agy = daemon.handle_control(
                    {"cmd": "probe_route", "process": "Antigravity.exe", "title": "AGY Routing Task"}
                )
                all_resps.append(r_agy)
                self.assertTrue(r_agy["ok"])
                self.assertEqual(r_agy["window_category"], "coding_gui")
                self.assertEqual(r_agy["mode"], "agent")
                self.assertFalse(r_agy["should_sync"])
                self.assertEqual(r_agy["session_key_masked"], "agy:75ae924a")
                self.assertEqual(r_agy["matched_by"], "ide_db_title")
                self.assertFalse(r_agy["remote_vetoed"])
                self.assertEqual(r_agy["workspace_name"], "agy-repo")
                self.assertGreater(r_agy["ctx_chars"], 0)
                self.assertGreaterEqual(r_agy["ctx_chunks"], 1)

                # c) ChatGPT/Codex desktop local repo dynamic promotion to agent
                r_cdx_local = daemon.handle_control(
                    {"cmd": "probe_route", "process": "ChatGPT.exe", "title": "Refactor QuartzBatcher"}
                )
                all_resps.append(r_cdx_local)
                self.assertTrue(r_cdx_local["ok"])
                self.assertEqual(r_cdx_local["window_category"], "general_gui")
                self.assertEqual(r_cdx_local["mode"], "agent")
                self.assertFalse(r_cdx_local["should_sync"])
                self.assertEqual(r_cdx_local["session_key_masked"], "codex:01a207c8")
                self.assertEqual(r_cdx_local["matched_by"], "codex_desktop_db")
                self.assertFalse(r_cdx_local["remote_vetoed"])
                self.assertEqual(r_cdx_local["workspace_name"], "codex-repo")
                self.assertGreater(r_cdx_local["ctx_chars"], 0)
                self.assertGreaterEqual(r_cdx_local["ctx_chunks"], 1)

                # d) ChatGPT/Codex desktop cloud chat veto stays general
                r_cdx_cloud = daemon.handle_control(
                    {"cmd": "probe_route", "process": "ChatGPT.exe", "title": "Weekend Travel Plan"}
                )
                all_resps.append(r_cdx_cloud)
                self.assertTrue(r_cdx_cloud["ok"])
                self.assertEqual(r_cdx_cloud["window_category"], "general_gui")
                self.assertEqual(r_cdx_cloud["mode"], "general")
                self.assertFalse(r_cdx_cloud["should_sync"])
                self.assertEqual(r_cdx_cloud["session_key_masked"], "")
                self.assertEqual(r_cdx_cloud["matched_by"], "")
                self.assertFalse(r_cdx_cloud["remote_vetoed"])
                self.assertEqual(r_cdx_cloud["workspace_name"], "")
                self.assertEqual(r_cdx_cloud["ctx_chars"], 0)
                self.assertEqual(r_cdx_cloud["ctx_chunks"], 0)

                # e) general_gui hard isolation from background CLI sessions
                r_wechat = daemon.handle_control(
                    {"cmd": "probe_route", "process": "WeChat.exe", "title": "Alice"}
                )
                all_resps.append(r_wechat)
                self.assertTrue(r_wechat["ok"])
                self.assertEqual(r_wechat["window_category"], "general_gui")
                self.assertEqual(r_wechat["mode"], "general")
                self.assertFalse(r_wechat["should_sync"])
                self.assertEqual(r_wechat["session_key_masked"], "")
                self.assertEqual(r_wechat["matched_by"], "")
                self.assertFalse(r_wechat["remote_vetoed"])
                self.assertEqual(r_wechat["workspace_name"], "")
                self.assertEqual(r_wechat["ctx_chars"], 0)
                self.assertEqual(r_wechat["ctx_chunks"], 0)

                # f) SSH Phase 0 veto (terminal remote host tag + remote IDE window)
                r_ssh = daemon.handle_control(
                    {
                        "cmd": "probe_route",
                        "process": "WindowsTerminal.exe",
                        "title": "[@prod-box] codex [#abcd1234]",
                        "cwd": str(term_repo),
                    }
                )
                all_resps.append(r_ssh)
                self.assertTrue(r_ssh["ok"])
                self.assertEqual(r_ssh["window_category"], "terminal")
                self.assertTrue(r_ssh["should_sync"])
                self.assertTrue(r_ssh["remote_vetoed"])
                self.assertEqual(r_ssh["session_key_masked"], "")
                self.assertEqual(r_ssh["workspace_name"], "")
                self.assertEqual(r_ssh["ctx_chars"], 0)
                self.assertEqual(r_ssh["ctx_chunks"], 0)

                r_rem_ide = daemon.handle_control(
                    {
                        "cmd": "probe_route",
                        "process": "Code.exe",
                        "title": "main.py - term-repo [SSH: prod-box] - Visual Studio Code",
                    }
                )
                all_resps.append(r_rem_ide)
                self.assertTrue(r_rem_ide["ok"])
                self.assertEqual(r_rem_ide["window_category"], "coding_gui")
                self.assertEqual(r_rem_ide["mode"], "agent")
                self.assertFalse(r_rem_ide["should_sync"])
                self.assertTrue(r_rem_ide["remote_vetoed"])
                self.assertEqual(r_rem_ide["session_key_masked"], "")
                self.assertEqual(r_rem_ide["workspace_name"], "")

                # g) use_live_window=False vs True
                self.assertEqual(plat.fg_calls, 0)
                r_empty = daemon.handle_control({"cmd": "probe_route"})
                all_resps.append(r_empty)
                self.assertEqual(plat.fg_calls, 0)
                self.assertEqual(r_empty["mode"], "general")
                r_live = daemon.handle_control({"cmd": "probe_route", "use_live_window": True})
                all_resps.append(r_live)
                self.assertEqual(plat.fg_calls, 1)
                self.assertEqual(r_live["window_category"], "general_gui")
                self.assertEqual(r_live["mode"], "general")

                # h) Global redlines: zero ASR/Refiner/telemetry/state/UI/path/dialog leakage & tracker isolation
                self.assertEqual(asr.calls, 0)
                self.assertEqual(refiner.calls, 0)
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(daemon.seq_id, 0)
                self.assertEqual(daemon.last_result, {})
                self.assertEqual(list(daemon.recent_results), [])
                self.assertFalse(daemon.diag_path.exists())
                self.assertEqual(plat.deliveries, [])
                self.assertEqual(plat.huds, [])
                self.assertEqual(plat.beeps, [])
                self.assertEqual(list(tracker._states.keys()), prod_keys_before)
                self.assertEqual(list(tracker._states[term_key].clean_turns), term_turns_before)

                for resp in all_resps:
                    blob = json.dumps(resp, ensure_ascii=False)
                    for forbidden in (
                        str(home),
                        str(term_repo),
                        str(agy_repo),
                        str(codex_repo),
                        term_sid,
                        agy_cid,
                        codex_sid,
                        "PRIVATE_DIALOG_SENTENCE_9911",
                        "PRIVATE_AGY_BODY_8822",
                        "PRIVATE_CODEX_BODY_7733",
                    ):
                        self.assertNotIn(forbidden, blob)
            finally:
                daemon.close()

    def test_selftest_wav_deliver_validation_rejects_unsafe_or_non_bool(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            wav_file = tmp / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            plat = _FakePlatform()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=tmp,
                platform=plat,
                asr_provider=_FakeAsr("绝不应投递"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(tmp),
            )
            try:
                # 1. Non-bool deliver values rejected strictly
                for bad_val in ("true", "false", 1, 0, None):
                    r_bad = daemon.handle_control(
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "use_live_window": True,
                            "deliver": bad_val,
                        }
                    )
                    self.assertFalse(r_bad["ok"], f"expected rejection for deliver={bad_val!r}")
                    self.assertIn("boolean", str(r_bad.get("error", "")))

                # 2. deliver=True without use_live_window=True rejected
                r_no_live = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "deliver": True,
                    }
                )
                self.assertFalse(r_no_live["ok"])
                self.assertEqual(
                    r_no_live["error"],
                    "deliver requires use_live_window=true without window overrides",
                )

                # 3. deliver=True with use_live_window=True + virtual window override rejected
                for override in (
                    {"process": "WindowsTerminal.exe"},
                    {"title": "codex [#abcd1234]"},
                    {"hwnd": 123},
                ):
                    r_override = daemon.handle_control(
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "use_live_window": True,
                            "deliver": True,
                            **override,
                        }
                    )
                    self.assertFalse(r_override["ok"], f"expected rejection for override={override!r}")
                    self.assertEqual(
                        r_override["error"],
                        "deliver requires use_live_window=true without window overrides",
                    )

                self.assertEqual(plat.deliveries, [])
                self.assertEqual(daemon.seq_id, 0)
                self.assertFalse(daemon.diag_path.exists())
            finally:
                daemon.close()

    def test_selftest_wav_deliver_live_window_real_delivery_and_focus_drift(self) -> None:
        from agent_voice_input.audio_proc import get_failed_audio_dir
        from agent_voice_input.config import AudioConfig

        class _DeliverCapturePlatform(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.fg = ForegroundWindow(hwnd=321, process="WindowsTerminal.exe", title="codex")
                self.fg_calls = 0
                self.delivered_origins: list[ForegroundWindow | None] = []
                self.suppress_beep_args: list[object] = []

            def get_foreground_window(self) -> ForegroundWindow:
                self.fg_calls += 1
                return self.fg

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                origin_window: ForegroundWindow | None = None,
                suppress_beep: object = False,
                **kw: object,
            ) -> PasteOutcome:
                del kw
                self.delivered_origins.append(origin_window)
                self.suppress_beep_args.append(suppress_beep)
                self.deliveries.append((text, seq_id, target_hwnd))
                return self.paste_outcome

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rt = tmp / "rt"
            cache = tmp / "cache"
            rt.mkdir(mode=0o700)
            cache.mkdir(mode=0o700)
            wav_file = tmp / "sample.wav"
            wav_file.write_bytes(_voiced_wav())

            plat = _DeliverCapturePlatform()
            cfg = Config(
                archive=ArchiveConfig(save_audio=True, save_transcripts=True),
                refiner=RefinerConfig(provider="off"),
            )
            env = {"XDG_CACHE_HOME": str(cache), "XDG_RUNTIME_DIR": str(rt)}
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("真实桌面落字测试"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            try:
                # 1. Explicit deliver=True + use_live_window=True + no_diag=True -> real delivery
                r_ok = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "use_live_window": True,
                        "deliver": True,
                        "no_diag": True,
                    }
                )
                self.assertTrue(r_ok["ok"], r_ok)
                self.assertEqual(r_ok["seq_id"], 0)
                self.assertTrue(r_ok["pasted"])
                self.assertTrue(r_ok["clipboard"])
                self.assertEqual(r_ok["paste_reason"], "ok")
                self.assertEqual(r_ok["delivery_status"], "pasted")
                self.assertTrue(r_ok["summary"]["pasted"])
                self.assertEqual(r_ok["summary"]["delivery_status"], "pasted")
                self.assertNotIn("dry_run", r_ok["summary"])
                self.assertEqual(plat.fg_calls, 1)
                self.assertEqual(len(plat.deliveries), 1)
                self.assertEqual(plat.deliveries[0], ("真实桌面落字测试", 0, 321))
                self.assertEqual(plat.delivered_origins[0], plat.fg)
                self.assertIs(plat.suppress_beep_args[0], True)

                # 2. Focus drift during deliver=True safely falls back to clipboard (copied)
                plat.paste_outcome = PasteOutcome(False, True, "focus_changed", "Notepad.exe")
                r_drift = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "use_live_window": True,
                        "deliver": True,
                        "no_diag": True,
                    }
                )
                self.assertTrue(r_drift["ok"], r_drift)
                self.assertFalse(r_drift["pasted"])
                self.assertTrue(r_drift["clipboard"])
                self.assertEqual(r_drift["paste_reason"], "focus_changed")
                self.assertEqual(r_drift["delivery_status"], "copied")

                # 3. Delivery failure during deliver=True never stashes to failed/ or archive audio/
                plat.paste_outcome = PasteOutcome(False, False, "paste_failed", "WindowsTerminal.exe")
                r_fail = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "use_live_window": True,
                        "deliver": True,
                        "no_diag": True,
                    }
                )
                self.assertFalse(r_fail["ok"])
                self.assertFalse(r_fail["pasted"])
                self.assertFalse(r_fail["clipboard"])
                self.assertEqual(r_fail["delivery_status"], "undelivered_unrecoverable")

                # Global zero-pollution invariants across all 3 deliver=True runs
                self.assertEqual(daemon.seq_id, 0)
                self.assertEqual(daemon.last_result, {})
                self.assertEqual(list(daemon.recent_results), [])
                self.assertFalse(daemon.diag_path.exists())
                self.assertEqual(plat.huds, [])
                self.assertEqual(plat.beeps, [])
                self.assertFalse(get_failed_audio_dir(rt, create=False).exists())
                rec_dir = cache / "agent-voice-input" / "recordings"
                self.assertEqual(list(rec_dir.glob("*")) if rec_dir.exists() else [], [])
            finally:
                daemon.close()

    def test_selftest_wav_live_window_pinned_before_wav_gate_and_rejects_empty_window(self) -> None:
        from agent_voice_input import daemon_pipeline as pipeline_mod

        events: list[str] = []
        win_a = ForegroundWindow(hwnd=101, process="WindowsTerminal.exe", title="codex")
        win_b = ForegroundWindow(hwnd=202, process="Notepad.exe", title="other")

        class _DriftPlatform(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.fg = win_a
                self.seen_origin: ForegroundWindow | None = None
                self.seen_suppress_beep: object = None

            def get_foreground_window(self) -> ForegroundWindow:
                events.append("get_fg")
                return self.fg

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                origin_window: ForegroundWindow | None = None,
                suppress_beep: object = False,
                **kw: object,
            ) -> PasteOutcome:
                del text, seq_id, target_hwnd, kw
                events.append("deliver_text")
                self.seen_origin = origin_window
                self.seen_suppress_beep = suppress_beep
                if origin_window is None or origin_window.hwnd != self.fg.hwnd:
                    return PasteOutcome(False, True, "focus_changed", self.fg.process)
                return PasteOutcome(True, True, "ok", self.fg.process, used_clipboard_paste=True)

        class _OrderAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.calls = 0

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **kw: object) -> AsrResult:
                del wav_bytes, context, kw
                self.calls += 1
                events.append("asr")
                return AsrResult("切窗测试文本", "dashscope", "mock", 5)

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            plat = _DriftPlatform()
            asr = _OrderAsr()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=asr,
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            orig_process_wav = pipeline_mod.process_wav

            def _tracked_process_wav(*args: object, **kwargs: object) -> object:
                events.append("process_wav")
                # User switches to Window B while WAV gating runs!
                plat.fg = win_b
                return orig_process_wav(*args, **kwargs)  # type: ignore[arg-type]

            try:
                with unittest.mock.patch.object(pipeline_mod, "process_wav", side_effect=_tracked_process_wav):
                    r_drift = daemon.handle_control(
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "use_live_window": True,
                            "deliver": True,
                            "no_diag": True,
                        }
                    )
                self.assertTrue(r_drift["ok"], r_drift)
                self.assertEqual(events, ["get_fg", "process_wav", "asr", "deliver_text"])
                self.assertEqual(plat.seen_origin, win_a)
                self.assertIs(plat.seen_suppress_beep, True)
                self.assertFalse(r_drift["pasted"])
                self.assertTrue(r_drift["clipboard"])
                self.assertEqual(r_drift["paste_reason"], "focus_changed")
                self.assertEqual(r_drift["delivery_status"], "copied")

                # Empty live foreground window must be rejected immediately on deliver=True
                events.clear()
                asr_before = asr.calls
                plat.fg = ForegroundWindow()
                r_empty = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "use_live_window": True,
                        "deliver": True,
                        "no_diag": True,
                    }
                )
                self.assertFalse(r_empty["ok"])
                self.assertEqual(r_empty["error"], "no live foreground window")
                self.assertEqual(events, ["get_fg"])
                self.assertEqual(asr.calls, asr_before)
            finally:
                daemon.close()

    def test_selftest_wav_deliver_serializes_with_main_dictation_and_respects_clipboard_settle(self) -> None:
        now = [100.0]
        sleeps: list[float] = []

        def _clock() -> float:
            return now[0]

        def _sleep(sec: float) -> None:
            sleeps.append(sec)
            now[0] += sec

        main_in_deliver = threading.Event()
        release_main = threading.Event()
        in_flight = [0]
        max_concurrent = [0]
        deliver_order: list[str] = []
        suppress_beeps: dict[str, object] = {}
        obs_lock = threading.Lock()

        class _SerialDeliverPlatform(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.fg = ForegroundWindow(hwnd=505, process="WindowsTerminal.exe", title="codex")

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                origin_window: ForegroundWindow | None = None,
                suppress_beep: object = False,
                before_clipboard_write: object = None,
                before_commit: object = None,
                **kw: object,
            ) -> PasteOutcome:
                del target_hwnd, origin_window, kw
                with obs_lock:
                    in_flight[0] += 1
                    if in_flight[0] > max_concurrent[0]:
                        max_concurrent[0] = in_flight[0]
                try:
                    if callable(before_clipboard_write):
                        before_clipboard_write()
                    if callable(before_commit) and not before_commit():
                        return PasteOutcome(False, False, "cancelled", "")
                    tag = "selftest" if seq_id == 0 else "main"
                    with obs_lock:
                        suppress_beeps[tag] = suppress_beep
                        deliver_order.append(f"{tag}_start")
                    if tag == "main":
                        main_in_deliver.set()
                        release_main.wait(timeout=3.0)
                    with obs_lock:
                        deliver_order.append(f"{tag}_end")
                    return PasteOutcome(True, True, "ok", "WindowsTerminal.exe", used_clipboard_paste=True)
                finally:
                    with obs_lock:
                        in_flight[0] -= 1

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            plat = _SerialDeliverPlatform()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("串行投递测试"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
                clock_fn=_clock,
                sleep_fn=_sleep,
                paste_settle_sec=0.15,
            )
            try:
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                self.assertTrue(main_in_deliver.wait(timeout=2.0), "main dictation did not enter deliver_text")

                selftest_reached_deliver = threading.Event()
                orig_deliver_for_selftest = daemon._deliver_for_selftest

                def _tracked_deliver_for_selftest(*args: object, **kwargs: object) -> PasteOutcome:
                    selftest_reached_deliver.set()
                    return orig_deliver_for_selftest(*args, **kwargs)  # type: ignore[arg-type]

                daemon._deliver_for_selftest = _tracked_deliver_for_selftest  # type: ignore[method-assign]

                st_res: list[dict[str, object]] = []

                def _run_st() -> None:
                    st_res.append(
                        daemon.handle_control(
                            {
                                "cmd": "selftest_wav",
                                "wav_path": str(wav_file),
                                "use_live_window": True,
                                "deliver": True,
                                "no_diag": True,
                            }
                        )
                    )

                st_th = threading.Thread(target=_run_st, daemon=True)
                st_th.start()
                self.assertTrue(
                    selftest_reached_deliver.wait(timeout=2.0),
                    "selftest did not reach _deliver_for_selftest while main held _deliver_lock",
                )
                # selftest must still be blocked behind _deliver_lock until main finishes
                self.assertEqual(max_concurrent[0], 1)
                self.assertEqual(deliver_order, ["main_start"])

                release_main.set()
                st_th.join(timeout=3.0)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.01)

                self.assertEqual(max_concurrent[0], 1)
                self.assertEqual(deliver_order, ["main_start", "main_end", "selftest_start", "selftest_end"])
                self.assertEqual(len(st_res), 1)
                self.assertTrue(st_res[0]["ok"], st_res[0])
                self.assertTrue(st_res[0]["pasted"])
                self.assertIs(suppress_beeps["selftest"], True)
                self.assertGreaterEqual(sum(sleeps), 0.149)
            finally:
                release_main.set()
                daemon.close()

    def test_probe_route_isolated_tracker_does_not_pollute_ide_disambiguation(self) -> None:
        from agent_voice_input.daemon import _Stage1State, _resolve_stage1_context

        with (
            tempfile.TemporaryDirectory() as td,
            win_live_registry_pid_context(),
            unittest.mock.patch(
                "agent_voice_input.session_registry.ps_proc_info",
                side_effect=lambda p: ("codex", 1, "/dev/ttys001", ["codex"], True)
                if p == os.getpid()
                else None,
            ),
        ):
            tmp = Path(td)
            home = tmp / "home"
            rt = tmp / "rt"
            rt.mkdir(mode=0o700)
            # Real workspace under ~/repos/dup-proj
            real_repo = home / "repos" / "dup-proj"
            real_repo.mkdir(parents=True)
            # Separate unrelated dir with the SAME basename used only by virtual probe_route
            probe_repo = tmp / "sandbox_other" / "dup-proj"
            probe_repo.mkdir(parents=True)

            probe_sid = "1234abcd-1111-2222-3333-444444444444"
            probe_rollout = self._write_codex_rollout(
                home / ".codex" / "sessions" / "2026" / "11" / "23" / f"rollout-2026-11-23T10-00-00-{probe_sid}.jsonl",
                probe_sid,
                str(probe_repo),
                [("user", "sandbox probe turn")],
            )
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=probe_sid,
                cwd=str(probe_repo),
                jsonl_path=str(probe_rollout),
                pid=os.getpid(),
            )

            env = {"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)}
            cfg = Config(refiner=RefinerConfig(provider="off"))
            plat = _FakePlatform()
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=tmp / "empty_proc", env=env)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("ok"),
                refiner=create_refiner(cfg),
                tracker=tracker,
            )
            try:
                self.assertEqual(dict(daemon.tracker._states), {})
                r_probe = daemon.handle_control(
                    {
                        "cmd": "probe_route",
                        "process": "WindowsTerminal.exe",
                        "title": "codex [#1234abcd]",
                    }
                )
                self.assertTrue(r_probe["ok"], r_probe)
                self.assertEqual(r_probe["session_key_masked"], "codex:1234abcd")
                self.assertEqual(r_probe["workspace_name"], "dup-proj")
                # Production tracker MUST have zero state pollution!
                self.assertEqual(dict(daemon.tracker._states), {})
                self.assertEqual(daemon.tracker.active_session_cwds(), [])

                # Real VS Code IDE window with same basename resolves cleanly to ~/repos/dup-proj
                ide_st = _Stage1State(t_total0=time.monotonic())
                _resolve_stage1_context(
                    ide_st,
                    cfg=cfg,
                    env=env,
                    tracker=daemon.tracker,
                    platform=plat,
                    origin_window=ForegroundWindow(
                        hwnd=99,
                        process="Code.exe",
                        title="main.py - dup-proj - Visual Studio Code",
                    ),
                    window_title_override=None,
                    audio_source="live",
                    explicit_mode="auto",
                    cancel_check=None,
                    attach_single_hop=False,
                )
                self.assertEqual(os.path.realpath(ide_st.workspace_cwd), os.path.realpath(real_repo))
            finally:
                daemon.close()

    def test_close_joins_inflight_control_thread_before_closing_refiner_and_tracker(self) -> None:
        from agent_voice_input.http_transport import CancelToken
        from agent_voice_input.refiner_core import BaseRefiner

        order: list[str] = []
        entered_refine = threading.Event()

        class _OrderedBlockingRefiner(BaseRefiner):
            provider_name = "deepseek"

            def refine(
                self,
                asr: AsrResult,
                *,
                cancel_token: CancelToken | None = None,
                is_cancelled: object = None,
                **kw: object,
            ) -> RefinerResult:
                del kw
                ev = threading.Event()
                if cancel_token is not None:
                    cancel_token.bind_event(ev)
                try:
                    entered_refine.set()
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        if ev.is_set() or (callable(is_cancelled) and is_cancelled()):
                            time.sleep(0.05)
                            order.append("control_exited_refine")
                            return RefinerResult(asr.text, "deepseek", "mock", 1, "shutdown")
                        ev.wait(timeout=0.01)
                    return RefinerResult(asr.text, "deepseek", "mock", 1, "")
                finally:
                    if cancel_token is not None:
                        cancel_token.unbind_event(ev)

            def close(self) -> None:
                order.append("refiner_close")

        with _short_tempdir("avi-cl-") as td:
            rt = Path(td)
            os.chmod(rt, 0o700)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            tracker = _isolated_tracker(rt)
            orig_tr_close = tracker.close

            def _tracked_tr_close() -> None:
                order.append("tracker_close")
                orig_tr_close()

            tracker.close = _tracked_tr_close  # type: ignore[method-assign]
            cfg = Config(refiner=RefinerConfig(provider="deepseek"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("关闭顺序测试"),
                refiner=_OrderedBlockingRefiner(),
                tracker=tracker,
            )
            srv_th = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_th.start()
            client_th: threading.Thread | None = None
            try:
                _wait_for_control_socket(rt)

                def _call_st() -> None:
                    try:
                        send_control_command(
                            rt,
                            {"cmd": "selftest_wav", "wav_path": str(wav_file), "no_diag": True},
                            timeout_sec=4.0,
                        )
                    except Exception:
                        pass

                client_th = threading.Thread(target=_call_st, daemon=True)
                client_th.start()
                self.assertTrue(entered_refine.wait(timeout=2.0), "selftest_wav never entered refine")

                daemon.close()
                srv_th.join(timeout=3.0)
                client_th.join(timeout=2.0)

                self.assertIn("control_exited_refine", order)
                self.assertIn("refiner_close", order)
                self.assertIn("tracker_close", order)
                self.assertLess(order.index("control_exited_refine"), order.index("refiner_close"))
                self.assertLess(order.index("control_exited_refine"), order.index("tracker_close"))
            finally:
                daemon.close()
                srv_th.join(timeout=2.0)
                if client_th is not None:
                    client_th.join(timeout=2.0)

    def test_probe_route_and_selftest_sanitize_untrusted_matched_by_and_session_key(self) -> None:
        import hashlib
        from agent_voice_input.session_model import SessionSnapshot
        from agent_voice_input.workspace_ctx import SessionMatch

        class _UntrustedStubTracker:
            def __init__(self, snap: SessionSnapshot) -> None:
                self._snap = snap
                self.home = Path("/tmp")
                self.proc_root = None
                self.last_sync_remote_vetoed = False
                self.last_sync_target_drifted = False

            def sync_session(self, **kw: object) -> SessionSnapshot:
                del kw
                return self._snap

            def build_asr_context(
                self,
                snapshot: SessionSnapshot | None,
                *,
                personal_hotwords: object = (),
                workspace_dynamic_hotwords: object = (),
                extra_hotwords: object = (),
                mode: str = "agent",
                language: str = "auto",
            ) -> AsrContext:
                del snapshot, personal_hotwords, workspace_dynamic_hotwords, extra_hotwords, language
                return AsrContext(hotwords=["demo"], mode=mode)

            def get_refiner_context_with_prior(self, *args: object, **kw: object) -> tuple[str, list[str], str]:
                del args, kw
                return "", [], ""

            def get_state(self, key: str) -> None:
                del key
                return None

            def active_session_cwds(self) -> list[str]:
                return []

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            expected_hash = hashlib.sha256(b"/a/b").hexdigest()[:8]

            for origin, expected_mb in (("remote", "remote"), ("local", "other")):
                bad_match = SessionMatch(
                    cli="codex",
                    session_id="/a/b",
                    jsonl_path="",
                    cwd="",
                    matched_by="/demo/work",
                    origin=origin,
                    host_name="box1" if origin == "remote" else "",
                )
                bad_snap = SessionSnapshot(
                    match=bad_match,
                    clean_turns=(),
                    generation=1,
                    git_status="",
                    hotwords=(),
                    byte_offset=0,
                )
                cfg = Config(refiner=RefinerConfig(provider="off"))
                daemon = VoiceInputDaemon(
                    cfg,
                    env={},
                    runtime_dir=rt,
                    platform=_FakePlatform(),
                    asr_provider=_FakeAsr("安全脱敏文本"),
                    refiner=create_refiner(cfg),
                    tracker=_UntrustedStubTracker(bad_snap),  # type: ignore[arg-type]
                )
                try:
                    r_pr = daemon.handle_control(
                        {
                            "cmd": "probe_route",
                            "process": "WindowsTerminal.exe",
                            "title": "codex",
                        }
                    )
                    self.assertTrue(r_pr["ok"], r_pr)
                    self.assertEqual(r_pr["matched_by"], expected_mb)
                    self.assertEqual(r_pr["session_key_masked"], f"codex:{expected_hash}")
                    pr_blob = json.dumps(r_pr, ensure_ascii=False)
                    self.assertNotIn("/demo/work", pr_blob)
                    self.assertNotIn("/a/b", pr_blob)

                    r_st = daemon.handle_control(
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "process": "WindowsTerminal.exe",
                            "title": "codex",
                            "no_diag": True,
                        }
                    )
                    self.assertTrue(r_st["ok"], r_st)
                    self.assertEqual(r_st["routing"]["session_key_masked"], f"codex:{expected_hash}")
                    st_routing_blob = json.dumps(r_st["routing"], ensure_ascii=False)
                    self.assertNotIn("/demo/work", st_routing_blob)
                    self.assertNotIn("/a/b", st_routing_blob)
                finally:
                    daemon.close()

    def test_probe_route_uses_readonly_active_cwds_snapshot_without_mutating_tracker(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            win_live_registry_pid_context(),
            unittest.mock.patch(
                "agent_voice_input.session_registry.ps_proc_info",
                side_effect=lambda p: ("codex", 1, "/dev/ttys001", ["codex"], True)
                if p == os.getpid()
                else None,
            ),
        ):
            tmp = Path(td)
            home = tmp / "home"
            rt = tmp / "rt"
            rt.mkdir(mode=0o700)
            # Non-default workspace path outside ~/repos, ~/projects, etc.
            custom_repo = tmp / "nondefault_vault" / "stealth-ide-proj"
            custom_repo.mkdir(parents=True)

            term_sid = "abcd5678-1111-2222-3333-444444444444"
            term_rollout = self._write_codex_rollout(
                home / ".codex" / "sessions" / "2026" / "11" / "23" / f"rollout-2026-11-23T11-00-00-{term_sid}.jsonl",
                term_sid,
                str(custom_repo),
                [("user", "work in nondefault vault")],
            )
            write_session_registry_entry(
                rt,
                cli="codex",
                session_id=term_sid,
                cwd=str(custom_repo),
                jsonl_path=str(term_rollout),
                pid=os.getpid(),
            )

            env = {"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)}
            cfg = Config(refiner=RefinerConfig(provider="off"))
            # Verify that without an active terminal session in tracker, IDE lookup does not find the nondefault dir
            cold_tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=tmp / "empty_proc", env=env)
            cold_daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("ok"),
                refiner=create_refiner(cfg),
                tracker=cold_tracker,
            )
            try:
                r_cold = cold_daemon.handle_control(
                    {
                        "cmd": "probe_route",
                        "process": "Code.exe",
                        "title": "app.py - stealth-ide-proj - Visual Studio Code",
                    }
                )
                self.assertTrue(r_cold["ok"], r_cold)
                self.assertEqual(r_cold["workspace_name"], "")
            finally:
                cold_daemon.close()

            # Production tracker has synced the active terminal session in custom_repo
            prod_tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=tmp / "empty_proc", env=env)
            snap = prod_tracker.sync_session(window_title="codex [#abcd5678]")
            self.assertIsNotNone(snap)
            self.assertEqual(
                [os.path.realpath(c) for c in prod_tracker.active_session_cwds()],
                [os.path.realpath(custom_repo)],
            )
            before_states = {
                k: (
                    v.session_id,
                    v.cwd,
                    v.byte_offset,
                    v.generation,
                    v.cold_start_prior_checked,
                    v.cold_start_prior_hotwords_checked,
                )
                for k, v in prod_tracker._states.items()
            }

            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("ok"),
                refiner=create_refiner(cfg),
                tracker=prod_tracker,
            )
            try:
                r_ide = daemon.handle_control(
                    {
                        "cmd": "probe_route",
                        "process": "Code.exe",
                        "title": "app.py - stealth-ide-proj - Visual Studio Code",
                    }
                )
                self.assertTrue(r_ide["ok"], r_ide)
                self.assertEqual(r_ide["mode"], "agent")
                self.assertEqual(r_ide["workspace_name"], "stealth-ide-proj")
                after_states = {
                    k: (
                        v.session_id,
                        v.cwd,
                        v.byte_offset,
                        v.generation,
                        v.cold_start_prior_checked,
                        v.cold_start_prior_hotwords_checked,
                    )
                    for k, v in daemon.tracker._states.items()
                }
                self.assertEqual(after_states, before_states)
            finally:
                daemon.close()

    def test_close_skips_refiner_and_tracker_close_when_control_thread_exceeds_join_deadline(self) -> None:
        from unittest import mock
        from agent_voice_input.refiner_core import BaseRefiner

        entered = threading.Event()
        release_stuck = threading.Event()
        closed_components: list[str] = []

        class _StuckRefiner(BaseRefiner):
            provider_name = "deepseek"

            def refine(self, asr: AsrResult, **kw: object) -> RefinerResult:
                del kw
                entered.set()
                release_stuck.wait(timeout=5.0)
                return RefinerResult(asr.text, "deepseek", "mock", 1, "shutdown")

            def close(self) -> None:
                closed_components.append("refiner")

        with _short_tempdir("avi-stuck-") as td:
            rt = Path(td)
            os.chmod(rt, 0o700)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            tracker = _isolated_tracker(rt)
            orig_tr_close = tracker.close

            def _tracked_tr_close() -> None:
                closed_components.append("tracker")
                orig_tr_close()

            tracker.close = _tracked_tr_close  # type: ignore[method-assign]
            plat = _FakePlatform()
            orig_plat_close = plat.close

            def _tracked_plat_close(*, deadline: float | None = None) -> None:
                closed_components.append("platform")
                orig_plat_close(deadline=deadline)

            plat.close = _tracked_plat_close  # type: ignore[method-assign]

            cfg = Config(refiner=RefinerConfig(provider="deepseek"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("卡死控制线程"),
                refiner=_StuckRefiner(),
                tracker=tracker,
            )
            srv_th = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_th.start()
            client_th: threading.Thread | None = None
            try:
                _wait_for_control_socket(rt)

                def _call_st() -> None:
                    try:
                        send_control_command(
                            rt,
                            {"cmd": "selftest_wav", "wav_path": str(wav_file), "no_diag": True},
                            timeout_sec=4.0,
                        )
                    except Exception:
                        pass

                client_th = threading.Thread(target=_call_st, daemon=True)
                client_th.start()
                self.assertTrue(entered.wait(timeout=2.0), "selftest_wav never entered stuck refine")

                with mock.patch("agent_voice_input.daemon._CLOSE_JOIN_TIMEOUT_SEC", 0.08):
                    t0 = time.monotonic()
                    daemon.close()
                    elapsed = time.monotonic() - t0

                self.assertLess(elapsed, 1.5, "close() must stay bounded when a control thread hangs")
                self.assertNotIn("refiner", closed_components)
                self.assertIn("tracker", closed_components)
                self.assertIn("platform", closed_components)

                # Once the stuck selftest_wav thread exits, deferred cleanup MUST close refiner automatically (once).
                release_stuck.set()
                srv_th.join(timeout=3.0)
                if client_th is not None:
                    client_th.join(timeout=3.0)
                deadline_ref = time.monotonic() + 2.0
                while time.monotonic() < deadline_ref and "refiner" not in closed_components:
                    time.sleep(0.01)
                self.assertEqual(closed_components.count("refiner"), 1)
                self.assertEqual(closed_components.count("tracker"), 1)
            finally:
                release_stuck.set()
                srv_th.join(timeout=3.0)
                if client_th is not None:
                    client_th.join(timeout=3.0)
                with daemon._lock:
                    rem_ctrl = list(daemon._control_threads)
                for th in rem_ctrl:
                    th.join(timeout=2.0)
                daemon.close()

    def test_agy20_same_window_verifier_blocks_session_switch_in_live_and_selftest_deliver(self) -> None:
        import contextlib
        import sqlite3
        from agent_voice_input.daemon import _make_desktop_same_window_verifier

        def _seed_agy_db(home: Path, repo_a: Path, repo_b: Path) -> tuple[str, str]:
            cid_a = "aaaa1111-2222-3333-4444-555555555555"
            cid_b = "bbbb1111-2222-3333-4444-555555555555"
            ide_root = home / ".gemini" / "antigravity"
            for cid, text in (
                (cid_a, "Discuss AlphaRouter session A"),
                (cid_b, "Discuss BetaRouter session B"),
            ):
                p = ide_root / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(
                    json.dumps(
                        {
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": f"<USER_REQUEST>{text}</USER_REQUEST>",
                        },
                        ensure_ascii=False,
                    )
                    + "\n",
                    encoding="utf-8",
                )
            db_path = ide_root / "conversation_summaries.db"
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        source TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        agent_name TEXT
                    )
                    """
                )
                conn.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            cid_a,
                            "Refactor AlphaRouter Pipeline",
                            json.dumps([repo_a.as_uri()]),
                            "2026-11-23T10:05:00Z",
                            "USER_EXPLICIT",
                            None,
                            0,
                            "antigravity",
                        ),
                        (
                            cid_b,
                            "Debug BetaRouter Timeout",
                            json.dumps([repo_b.as_uri()]),
                            "2026-11-23T10:06:00Z",
                            "USER_EXPLICIT",
                            None,
                            0,
                            "antigravity",
                        ),
                    ],
                )
                conn.commit()
            return cid_a, cid_b

        class _VerifyingAgyPlatform(_FakePlatform):
            def __init__(self, initial_fg: ForegroundWindow) -> None:
                super().__init__()
                self.fg = initial_fg
                self.verifiers_seen: int = 0
                self.pasted_texts: list[str] = []
                self.copied_texts: list[str] = []

            def get_foreground_window(self) -> ForegroundWindow:
                return self.fg

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                origin_window: ForegroundWindow | None = None,
                same_window_verifier: object = None,
                before_commit: object = None,
                **kw: object,
            ) -> PasteOutcome:
                del seq_id, target_hwnd, kw
                if callable(before_commit) and not before_commit():
                    return PasteOutcome(False, False, "cancelled", "")
                if origin_window is not None and origin_window.origin_drifted:
                    self.copied_texts.append(text)
                    return PasteOutcome(False, True, "focus_changed", self.fg.process)
                if callable(same_window_verifier):
                    self.verifiers_seen += 1
                    if not same_window_verifier(self.fg):
                        self.copied_texts.append(text)
                        return PasteOutcome(False, True, "focus_changed", self.fg.process)
                self.pasted_texts.append(text)
                return PasteOutcome(True, True, "ok", self.fg.process, used_clipboard_paste=True)

        class _HookAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self, text: str, on_transcribe: object = None) -> None:
                self._text = text
                self._on_transcribe = on_transcribe

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **kw: object) -> AsrResult:
                del wav_bytes, context, kw
                if callable(self._on_transcribe):
                    self._on_transcribe()
                return AsrResult(self._text, "dashscope", "mock", 5)

        self.assertTrue(callable(_make_desktop_same_window_verifier))
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            rt = tmp / "rt"
            rt.mkdir(mode=0o700)
            repo_a = home / "repos" / "alpha-router"
            repo_b = home / "repos" / "beta-router"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            _seed_agy_db(home, repo_a, repo_b)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())

            win_a = ForegroundWindow(hwnd=701, process="Antigravity.exe", title="Refactor AlphaRouter Pipeline")
            win_b = ForegroundWindow(hwnd=701, process="Antigravity.exe", title="Debug BetaRouter Timeout")
            win_a_trunc = ForegroundWindow(hwnd=701, process="Antigravity.exe", title="Refactor AlphaRouter...")

            env = {"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)}
            cfg = Config(refiner=RefinerConfig(provider="off"))

            # 1. Live dictation: same-window switch A -> B must fail closed to clipboard (focus_changed)
            plat = _VerifyingAgyPlatform(win_a)
            next_fg = [win_b]
            asr = _HookAsr("不要串台到会话B", on_transcribe=lambda: setattr(plat, "fg", next_fg[0]))
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=tmp / "empty_proc", env=env)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=asr,
                refiner=create_refiner(cfg),
                tracker=tracker,
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle", win_a)
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(plat.verifiers_seen, 1)
                self.assertEqual(plat.pasted_texts, [])
                self.assertEqual(plat.copied_texts, ["不要串台到会话B"])
                self.assertEqual(daemon.last_result["paste_reason"], "focus_changed")
                self.assertEqual(daemon.last_result["delivery_status"], "copied")

                # 2. Live dictation: same-window truncated title still resolving to session A pastes normally
                plat.fg = win_a
                next_fg[0] = win_a_trunc
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle", win_a)
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.01)
                self.assertEqual(daemon.state, "idle")
                self.assertEqual(plat.verifiers_seen, 2)
                self.assertEqual(plat.pasted_texts, ["不要串台到会话B"])
                self.assertEqual(daemon.last_result["delivery_status"], "pasted")

                # 3. selftest_wav(deliver=True) with same-window switch A -> B safely falls back to clipboard
                plat.fg = win_a
                next_fg[0] = win_b
                r_st = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "use_live_window": True,
                        "deliver": True,
                        "no_diag": True,
                    }
                )
                self.assertTrue(r_st["ok"], r_st)
                self.assertEqual(plat.verifiers_seen, 3)
                self.assertFalse(r_st["pasted"])
                self.assertTrue(r_st["clipboard"])
                self.assertEqual(r_st["paste_reason"], "focus_changed")
                self.assertEqual(r_st["delivery_status"], "copied")
            finally:
                daemon.close()

    def test_selftest_wav_no_telemetry_isolates_tracker_and_preserves_live_ssh_prefetch(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            win_live_registry_pid_context(),
            unittest.mock.patch(
                "agent_voice_input.session_registry.ps_proc_info",
                side_effect=lambda p: ("codex", 1, "/dev/ttys001", ["codex"], True)
                if p == os.getpid()
                else None,
            ),
        ):
            tmp = Path(td)
            home = tmp / "home"
            rt = tmp / "rt"
            rt.mkdir(mode=0o700)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())

            real_repo = tmp / "nondefault_vault" / "prod-ide-proj"
            real_repo.mkdir(parents=True)
            sandbox_repo = tmp / "sandbox_vault" / "selftest-proj"
            sandbox_repo.mkdir(parents=True)

            prod_sid = "1111aaaa-1111-2222-3333-444444444444"
            prod_rollout = self._write_codex_rollout(
                home / ".codex" / "sessions" / "2026" / "11" / "23" / f"rollout-2026-11-23T10-00-00-{prod_sid}.jsonl",
                prod_sid,
                str(real_repo),
                [("user", "prod turn")],
            )
            write_session_registry_entry(
                rt, cli="codex", session_id=prod_sid, cwd=str(real_repo), jsonl_path=str(prod_rollout), pid=os.getpid()
            )
            sb_sid = "2222bbbb-1111-2222-3333-444444444444"
            sb_rollout = self._write_codex_rollout(
                home / ".codex" / "sessions" / "2026" / "11" / "23" / f"rollout-2026-11-23T10-01-00-{sb_sid}.jsonl",
                sb_sid,
                str(sandbox_repo),
                [("user", "sandbox selftest turn")],
            )
            write_session_registry_entry(
                rt, cli="codex", session_id=sb_sid, cwd=str(sandbox_repo), jsonl_path=str(sb_rollout), pid=os.getpid()
            )

            env = {"HOME": str(home), "XDG_RUNTIME_DIR": str(rt)}
            cfg = Config(refiner=RefinerConfig(provider="off"))
            prod_tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=tmp / "empty_proc", env=env)
            self.assertIsNotNone(prod_tracker.sync_session(window_title="codex [#1111aaaa]"))
            before_keys = set(prod_tracker._states.keys())
            before_cwds = list(prod_tracker.active_session_cwds())
            cancel_prefetch_calls: list[object] = []
            orig_cancel_prefetch = prod_tracker.cancel_remote_prefetch

            def _spy_cancel_prefetch(*args: object, **kwargs: object) -> None:
                cancel_prefetch_calls.append((args, kwargs))
                orig_cancel_prefetch(*args, **kwargs)  # type: ignore[arg-type]

            prod_tracker.cancel_remote_prefetch = _spy_cancel_prefetch  # type: ignore[method-assign]
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("隔离自检"),
                refiner=create_refiner(cfg),
                tracker=prod_tracker,
            )
            closed_temp_trackers: list[SessionTracker] = []
            orig_make_probe = daemon._make_probe_tracker

            def _spy_make_probe() -> tuple[object, bool]:
                tr, owns = orig_make_probe()
                if owns and isinstance(tr, SessionTracker):
                    orig_cl = tr.close

                    def _track_close() -> None:
                        closed_temp_trackers.append(tr)
                        orig_cl()

                    tr.close = _track_close  # type: ignore[method-assign]
                return tr, owns

            daemon._make_probe_tracker = _spy_make_probe  # type: ignore[method-assign]
            try:
                # 1. selftest_wav(no_diag=True) on sandbox session must NOT pollute prod_tracker
                r1 = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "process": "WindowsTerminal.exe",
                        "title": "codex [#2222bbbb]",
                        "no_diag": True,
                    }
                )
                self.assertTrue(r1["ok"], r1)
                self.assertEqual(r1["routing"]["session_key_masked"], "codex:2222bbbb")
                self.assertEqual(r1["routing"]["workspace_name"], "selftest-proj")
                self.assertEqual(set(prod_tracker._states.keys()), before_keys)
                self.assertEqual(prod_tracker.active_session_cwds(), before_cwds)
                self.assertEqual(cancel_prefetch_calls, [])
                self.assertEqual(len(closed_temp_trackers), 1)

                # 2. IDE selftest_wav(no_diag=True) still benefits from read-only active_session_cwds snapshot
                r2 = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "process": "Code.exe",
                        "title": "main.py - prod-ide-proj - Visual Studio Code",
                        "no_diag": True,
                    }
                )
                self.assertTrue(r2["ok"], r2)
                self.assertEqual(r2["routing"]["workspace_name"], "prod-ide-proj")
                self.assertEqual(set(prod_tracker._states.keys()), before_keys)
                self.assertEqual(len(closed_temp_trackers), 2)
            finally:
                daemon.close()

    def test_selftest_wav_deliver_aborts_late_paste_on_client_timeout_or_disconnect(self) -> None:
        import socket

        class _GatedAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.entered = threading.Event()
                self.release = threading.Event()

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **kw: object) -> AsrResult:
                del wav_bytes, context, kw
                self.entered.set()
                self.release.wait(timeout=5.0)
                return AsrResult("迟到不应粘贴的文本", "dashscope", "mock", 5)

        class _RecordDeliverPlatform(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.fg = ForegroundWindow(hwnd=808, process="WindowsTerminal.exe", title="codex")
                self.deliver_calls: list[str] = []

            def get_foreground_window(self) -> ForegroundWindow:
                return self.fg

            def deliver_text(self, text: str, seq_id: int, target_hwnd: int = 0, **kw: object) -> PasteOutcome:
                del seq_id, target_hwnd, kw
                self.deliver_calls.append(text)
                return PasteOutcome(True, True, "ok", self.fg.process, used_clipboard_paste=True)

        with _short_tempdir("avi-disc-") as td:
            rt = Path(td)
            os.chmod(rt, 0o700)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            plat = _RecordDeliverPlatform()
            asr = _GatedAsr()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=asr,
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            srv_th = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_th.start()
            try:
                _wait_for_control_socket(rt)

                # Case 1: Client times out via send_control_command(timeout_sec=0.15) while ASR is blocked
                with self.assertRaises((TimeoutError, socket.timeout)):
                    send_control_command(
                        rt,
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "use_live_window": True,
                            "deliver": True,
                            "no_diag": True,
                        },
                        timeout_sec=0.15,
                    )
                self.assertTrue(asr.entered.wait(timeout=2.0))
                asr.release.set()
                # Wait until selftest worker releases _selftest_lock
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if daemon._selftest_lock.acquire(blocking=False):
                        daemon._selftest_lock.release()
                        break
                    time.sleep(0.01)
                self.assertEqual(plat.deliver_calls, [], "Timed-out selftest_wav must NEVER paste after client left")

                # Case 2: Client disconnects mid-ASR; poll until server-side socket observes peer EOF before releasing ASR
                from agent_voice_input.daemon import _is_control_peer_disconnected

                last_srv_conn: list[socket.socket] = []
                orig_handle_client = daemon._handle_control_client

                def _spy_handle_client(conn: socket.socket) -> None:
                    last_srv_conn.append(conn)
                    orig_handle_client(conn)

                daemon._handle_control_client = _spy_handle_client  # type: ignore[method-assign]
                asr.entered.clear()
                asr.release.clear()
                raw_sock, auth_c2 = _open_raw_control_socket(rt, timeout_sec=2.0)
                try:
                    req_bytes = (
                        json.dumps(
                            {
                                "cmd": "selftest_wav",
                                "wav_path": str(wav_file),
                                "use_live_window": True,
                                "deliver": True,
                                "no_diag": True,
                                "timeout_sec": 10.0,
                                **auth_c2,
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                    raw_sock.sendall(req_bytes)
                    self.assertTrue(asr.entered.wait(timeout=3.0))
                finally:
                    raw_sock.close()
                dl_eof = time.monotonic() + 2.0
                while time.monotonic() < dl_eof and (not last_srv_conn or not _is_control_peer_disconnected(last_srv_conn[-1])):
                    time.sleep(0.005)
                self.assertTrue(last_srv_conn and _is_control_peer_disconnected(last_srv_conn[-1]))
                asr.release.set()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if daemon._selftest_lock.acquire(blocking=False):
                        daemon._selftest_lock.release()
                        break
                    time.sleep(0.01)
                self.assertEqual(
                    plat.deliver_calls, [], "Disconnected client's selftest_wav must NEVER paste after peer EOF"
                )

                # Case 3: Client disconnects while selftest_wav is queued waiting for _deliver_lock
                asr.entered.clear()
                asr.release.set()
                selftest_reached_deliver = threading.Event()
                orig_deliver_st = daemon._deliver_for_selftest

                def _spy_deliver_st(*args: object, **kwargs: object) -> PasteOutcome:
                    selftest_reached_deliver.set()
                    return orig_deliver_st(*args, **kwargs)  # type: ignore[arg-type]

                daemon._deliver_for_selftest = _spy_deliver_st  # type: ignore[method-assign]
                with daemon._deliver_lock:
                    raw_sock2, auth_c3 = _open_raw_control_socket(rt, timeout_sec=2.0)
                    with raw_sock2:
                        raw_sock2.sendall(
                            (
                                json.dumps(
                                    {
                                        "cmd": "selftest_wav",
                                        "wav_path": str(wav_file),
                                        "use_live_window": True,
                                        "deliver": True,
                                        "no_diag": True,
                                        "timeout_sec": 10.0,
                                        **auth_c3,
                                    }
                                )
                                + "\n"
                            ).encode("utf-8")
                        )
                        self.assertTrue(selftest_reached_deliver.wait(timeout=3.0))
                        raw_sock2.close()
                        dl_eof2 = time.monotonic() + 2.0
                        while time.monotonic() < dl_eof2 and not _is_control_peer_disconnected(last_srv_conn[-1]):
                            time.sleep(0.005)
                        self.assertTrue(_is_control_peer_disconnected(last_srv_conn[-1]))

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if daemon._selftest_lock.acquire(blocking=False):
                        daemon._selftest_lock.release()
                        break
                    time.sleep(0.01)
                self.assertEqual(
                    plat.deliver_calls, [], "Client disconnect while waiting on _deliver_lock must abort delivery"
                )
            finally:
                asr.release.set()
                daemon.close()
                srv_th.join(timeout=2.0)

    def test_selftest_wav_does_not_break_live_auto_stop_or_recorder_lost_absorption(self) -> None:
        now = [500.0]

        def _clock() -> float:
            return now[0]

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            plat = _FakePlatform()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_FakeAsr("录音测试"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
                clock_fn=_clock,
                sleep_fn=lambda _: None,
            )
            try:
                # 1. Auto-stop absorption survives concurrent selftest_wav(no_diag=False)
                r_start = daemon.handle_trigger("toggle")
                self.assertTrue(r_start["ok"])
                rec_seq = r_start["seq_id"]
                now[0] += 1.0
                r_auto = daemon.handle_trigger("toggle", expected_seq_id=rec_seq)
                self.assertTrue(r_auto["ok"])
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.01)

                r_st = daemon.handle_control({"cmd": "selftest_wav", "wav_path": str(wav_file)})
                self.assertTrue(r_st["ok"], r_st)
                self.assertGreater(daemon.seq_id, rec_seq)

                now[0] += 0.4  # still inside 1.5s auto-stop absorption window
                r_absorb = daemon.handle_trigger("toggle")
                self.assertTrue(r_absorb["ok"])
                self.assertEqual(r_absorb.get("ignored"), "already_stopped")
                self.assertFalse(daemon._recording_active)

                # 2. Recorder-lost absorption survives selftest_wav(no_diag=False) during/after stop_recording
                now[0] += 2.0
                r_start2 = daemon.handle_trigger("toggle")
                self.assertTrue(r_start2["ok"])
                rec_seq2 = r_start2["seq_id"]
                plat.wav_bytes = b""
                orig_stop = plat.stop_recording

                def _stop_with_concurrent_selftest(**kw: object) -> tuple[bytes, str]:
                    # Concurrent selftest_wav increments daemon.seq_id while _on_recorder_lost runs stop_recording!
                    st_mid = daemon.handle_control({"cmd": "selftest_wav", "wav_path": str(wav_file)})
                    self.assertTrue(st_mid["ok"], st_mid)
                    return orig_stop(**kw)  # type: ignore[arg-type]

                plat.stop_recording = _stop_with_concurrent_selftest  # type: ignore[method-assign]
                daemon._on_recorder_lost(seq_id=rec_seq2)
                self.assertGreater(daemon.seq_id, rec_seq2)

                now[0] += 0.4  # still inside 1.5s recorder-lost absorption window
                r_absorb_lost = daemon.handle_trigger("toggle")
                self.assertTrue(r_absorb_lost["ok"])
                self.assertEqual(r_absorb_lost.get("ignored"), "already_stopped")
                self.assertFalse(daemon._recording_active)
            finally:
                daemon.close()

    def test_close_probe_route_stuck_does_not_block_shared_refiner_or_tracker_close(self) -> None:
        from unittest import mock
        from agent_voice_input.refiner_core import BaseRefiner

        entered_probe = threading.Event()
        release_probe = threading.Event()
        closed_components: list[str] = []

        class _TrackedRefiner(BaseRefiner):
            provider_name = "deepseek"

            def refine(self, asr: AsrResult, **kw: object) -> RefinerResult:
                del kw
                return RefinerResult(asr.text, "deepseek", "mock", 1, "")

            def close(self) -> None:
                closed_components.append("refiner")

        with _short_tempdir("avi-prcl-") as td:
            rt = Path(td)
            os.chmod(rt, 0o700)
            tracker = _isolated_tracker(rt)
            orig_tr_close = tracker.close

            def _tracked_tr_close() -> None:
                closed_components.append("tracker")
                orig_tr_close()

            tracker.close = _tracked_tr_close  # type: ignore[method-assign]
            cfg = Config(refiner=RefinerConfig(provider="deepseek"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("ok"),
                refiner=_TrackedRefiner(),
                tracker=tracker,
            )
            orig_make_probe = daemon._make_probe_tracker

            def _slow_make_probe() -> tuple[object, bool]:
                tr, owns = orig_make_probe()
                if owns and isinstance(tr, SessionTracker):
                    orig_sync = tr.sync_session

                    def _blocking_sync(*args: object, **kwargs: object) -> object:
                        entered_probe.set()
                        release_probe.wait(timeout=5.0)
                        return orig_sync(*args, **kwargs)  # type: ignore[arg-type]

                    tr.sync_session = _blocking_sync  # type: ignore[method-assign]
                return tr, owns

            daemon._make_probe_tracker = _slow_make_probe  # type: ignore[method-assign]
            srv_th = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_th.start()
            client_th: threading.Thread | None = None
            try:
                _wait_for_control_socket(rt)

                def _call_probe() -> None:
                    try:
                        send_control_command(
                            rt,
                            {"cmd": "probe_route", "process": "WindowsTerminal.exe", "title": "codex"},
                            timeout_sec=4.0,
                        )
                    except Exception:
                        pass

                client_th = threading.Thread(target=_call_probe, daemon=True)
                client_th.start()
                self.assertTrue(entered_probe.wait(timeout=2.0), "probe_route never entered blocking sync")

                with mock.patch("agent_voice_input.daemon._CLOSE_JOIN_TIMEOUT_SEC", 0.08):
                    daemon.close()

                # probe_route uses an isolated tracker and never touches shared refiner/tracker -> both close immediately!
                self.assertEqual(closed_components.count("refiner"), 1)
                self.assertEqual(closed_components.count("tracker"), 1)
            finally:
                release_probe.set()
                srv_th.join(timeout=3.0)
                if client_th is not None:
                    client_th.join(timeout=3.0)
                daemon.close()

    def test_control_socket_loops_recv_until_newline_handles_chunks_large_and_oversize_frames(self) -> None:
        from agent_voice_input.daemon import CONTROL_REQUEST_MAX_BYTES

        def _raw_exchange_bytes(runtime_dir: Path, chunks: list[bytes], delay_sec: float = 0.0) -> bytes:
            s, _ = _open_raw_control_socket(runtime_dir, timeout_sec=3.0)
            with s:
                for idx, ch in enumerate(chunks):
                    try:
                        s.sendall(ch)
                    except (BrokenPipeError, ConnectionResetError):
                        break
                    if delay_sec > 0 and idx + 1 < len(chunks):
                        time.sleep(delay_sec)
                buf = b""
                while b"\n" not in buf:
                    try:
                        piece = s.recv(16384)
                    except ConnectionResetError:
                        break
                    if not piece:
                        break
                    buf += piece
            return buf

        def _raw_exchange(runtime_dir: Path, chunks: list[bytes], delay_sec: float = 0.0) -> dict[str, object]:
            buf = _raw_exchange_bytes(runtime_dir, chunks, delay_sec=delay_sec)
            return json.loads(buf.decode("utf-8").strip())

        with _short_tempdir("avi-sock-") as td:
            rt = Path(td)
            os.chmod(rt, 0o700)
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("ok"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            srv_th = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_th.start()
            try:
                _wait_for_control_socket(rt)
                if os.name == "nt":
                    ep = json.loads((rt / "control.json").read_text(encoding="utf-8"))
                    auth_fields: dict[str, str] = {"auth_token": str(ep["token"])}
                    frag_wire = (json.dumps({"cmd": "status", **auth_fields}) + "\n").encode("utf-8")
                    frag_chunks = [frag_wire[:6], frag_wire[6:14], frag_wire[14:]]
                else:
                    auth_fields = {}
                    frag_chunks = [b'{"cm', b'd": "sta', b'tus"}\n']

                # 1. Fragmented multi-chunk JSON send across multiple TCP/AF_UNIX writes
                r_frag = _raw_exchange(rt, frag_chunks, delay_sec=0.02)
                self.assertTrue(r_frag.get("ok"), r_frag)
                self.assertEqual(r_frag.get("state"), "idle")

                # 2. Valid JSON larger than 16 KiB (e.g., ~24 KiB title/padding)
                large_title = "X" * 24000
                large_payload = (
                    json.dumps({"cmd": "probe_route", "process": "WeChat.exe", "title": large_title, **auth_fields}) + "\n"
                ).encode("utf-8")
                self.assertGreater(len(large_payload), 16384)
                r_large = _raw_exchange(rt, [large_payload[:9000], large_payload[9000:]], delay_sec=0.01)
                self.assertTrue(r_large.get("ok"), r_large)
                self.assertEqual(r_large.get("mode"), "general")

                # 3. Oversize request (> CONTROL_REQUEST_MAX_BYTES) rejected cleanly without killing server
                if os.name == "nt":
                    # Include valid auth_token so Windows TCP fail-closed rejection is proven to be from frame size,
                    # not auth failure (and confirm an identical short frame with the same token succeeds).
                    short_auth = (json.dumps({"cmd": "status", **auth_fields}) + "\n").encode("utf-8")
                    r_short = _raw_exchange(rt, [short_auth])
                    self.assertTrue(r_short.get("ok"), r_short)
                    oversize = (
                        json.dumps({"cmd": "status", **auth_fields, "pad": "A" * (CONTROL_REQUEST_MAX_BYTES + 1024)})
                        + "\n"
                    ).encode("utf-8")
                    self.assertGreater(len(oversize), CONTROL_REQUEST_MAX_BYTES)
                    self.assertEqual(_raw_exchange_bytes(rt, [oversize]), b"")
                else:
                    oversize = b'{"cmd":"status","pad":"' + (b"A" * (CONTROL_REQUEST_MAX_BYTES + 1024)) + b'"}\n'
                    r_over = _raw_exchange(rt, [oversize])
                    self.assertFalse(r_over.get("ok"), r_over)
                    self.assertIn("exceeds", str(r_over.get("error") or "").lower())

                # Server remains healthy after oversize rejection
                r_after = send_control_command(rt, {"cmd": "status"}, timeout_sec=1.5)
                self.assertTrue(r_after.get("ok"), r_after)
            finally:
                daemon.close()
                srv_th.join(timeout=2.0)

    def test_probe_route_semaphore_limit_busy_and_exception_release(self) -> None:
        entered_count = [0]
        entered_lock = threading.Lock()
        all_four_entered = threading.Event()
        release_probes = threading.Event()
        fail_first = [True]

        with _short_tempdir("avi-psem-") as td:
            rt = Path(td)
            os.chmod(rt, 0o700)
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("ok"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            orig_exec_probe = daemon._execute_probe_route

            def _gated_exec_probe(req: object, **kw: object) -> dict[str, object]:
                if isinstance(req, dict) and req.get("title") == "block_me":
                    with entered_lock:
                        entered_count[0] += 1
                        my_idx = entered_count[0]
                        if entered_count[0] == 4:
                            all_four_entered.set()
                    release_probes.wait(timeout=5.0)
                    if my_idx == 1 and fail_first[0]:
                        fail_first[0] = False
                        raise RuntimeError("injected probe failure")
                return orig_exec_probe(req, **kw)  # type: ignore[arg-type]

            daemon._execute_probe_route = _gated_exec_probe  # type: ignore[method-assign]
            srv_th = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_th.start()
            worker_ths: list[threading.Thread] = []
            results: list[dict[str, object]] = []
            res_lock = threading.Lock()
            try:
                _wait_for_control_socket(rt)

                def _call_blocking() -> None:
                    resp = send_control_command(
                        rt,
                        {"cmd": "probe_route", "process": "WeChat.exe", "title": "block_me"},
                        timeout_sec=5.0,
                    )
                    with res_lock:
                        results.append(resp)

                for _ in range(4):
                    th = threading.Thread(target=_call_blocking, daemon=True)
                    th.start()
                    worker_ths.append(th)

                self.assertTrue(all_four_entered.wait(timeout=3.0), "4 concurrent probe_route slots did not fill")

                # 5th concurrent probe_route MUST fail fast with "probe_route busy"
                r_fifth = send_control_command(
                    rt,
                    {"cmd": "probe_route", "process": "WeChat.exe", "title": "fifth"},
                    timeout_sec=1.5,
                )
                self.assertFalse(r_fifth.get("ok"), r_fifth)
                self.assertEqual(r_fifth.get("error"), "probe_route busy")

                # Release all 4 (one raises an exception) and verify semaphore recovers all 4 permits
                release_probes.set()
                for th in worker_ths:
                    th.join(timeout=3.0)
                self.assertEqual(len(results), 4)
                self.assertEqual(sum(1 for r in results if r.get("ok")), 3)
                self.assertEqual(sum(1 for r in results if not r.get("ok") and "injected" in str(r.get("error"))), 1)

                # Subsequent 4 sequential/fresh probe_route calls succeed cleanly
                r_after = send_control_command(
                    rt,
                    {"cmd": "probe_route", "process": "WeChat.exe", "title": "after_recovery"},
                    timeout_sec=1.5,
                )
                self.assertTrue(r_after.get("ok"), r_after)
                self.assertEqual(r_after.get("mode"), "general")
            finally:
                release_probes.set()
                daemon.close()
                srv_th.join(timeout=2.0)

    @unittest.skipIf(os.name == "nt", "POSIX AF_UNIX SHUT_WR vs close() kqueue/poll semantics only")
    def test_control_peer_disconnected_distinguishes_shut_wr_from_close_and_e2e_delivery(self) -> None:
        import select
        import socket
        from unittest import mock
        from agent_voice_input.daemon import _is_control_peer_disconnected

        # 1. Direct socketpair verification: SHUT_WR must NOT be treated as disconnect; close() MUST be.
        srv_end, cli_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.assertFalse(_is_control_peer_disconnected(None))
            self.assertFalse(_is_control_peer_disconnected(srv_end))
            cli_end.sendall(b'{"cmd":"status"}\n')
            cli_end.shutdown(socket.SHUT_WR)
            self.assertEqual(srv_end.recv(1024), b'{"cmd":"status"}\n')
            self.assertFalse(
                _is_control_peer_disconnected(srv_end),
                "Client half-close shutdown(SHUT_WR) must NOT be treated as disconnected",
            )
            cli_end.close()
            dl_disc = time.monotonic() + 2.0
            while time.monotonic() < dl_disc and not _is_control_peer_disconnected(srv_end):
                time.sleep(0.005)
            self.assertTrue(
                _is_control_peer_disconnected(srv_end),
                "Full client close() MUST be detected as disconnected",
            )
            with (
                mock.patch.object(select, "kqueue", None, create=True),
                mock.patch.object(select, "poll", None, create=True),
            ):
                self.assertFalse(_is_control_peer_disconnected(srv_end))
        finally:
            srv_end.close()
            cli_end.close()

        # 2. End-to-end against real control.sock:
        #    (a) client sends selftest_wav + shutdown(SHUT_WR) -> succeeds & pastes normally;
        #    (b) client sends selftest_wav + close() while ASR is gated -> late paste is blocked.
        class _GatedAsr(BaseAsrProvider):
            provider_name = "dashscope"

            def __init__(self) -> None:
                self.entered = threading.Event()
                self.release = threading.Event()
                self.release.set()

            def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **kw: object) -> AsrResult:
                del wav_bytes, context, kw
                self.entered.set()
                self.release.wait(timeout=5.0)
                return AsrResult("半关闭正常投递测试", "dashscope", "mock", 5)

        class _RecordDeliverPlatform(_FakePlatform):
            def __init__(self) -> None:
                super().__init__()
                self.fg = ForegroundWindow(hwnd=909, process="WindowsTerminal.exe", title="codex")
                self.deliver_calls: list[str] = []

            def get_foreground_window(self) -> ForegroundWindow:
                return self.fg

            def deliver_text(self, text: str, seq_id: int, target_hwnd: int = 0, **kw: object) -> PasteOutcome:
                del seq_id, target_hwnd, kw
                self.deliver_calls.append(text)
                return PasteOutcome(True, True, "ok", self.fg.process, used_clipboard_paste=True)

        with tempfile.TemporaryDirectory(prefix="avi-shutwr-", dir="/tmp") as td:
            rt = Path(td)
            os.chmod(rt, 0o700)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            plat = _RecordDeliverPlatform()
            asr = _GatedAsr()
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=asr,
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            srv_th = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_th.start()
            try:
                _wait_for_control_socket(rt)
                payload = (
                    json.dumps(
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "use_live_window": True,
                            "deliver": True,
                            "no_diag": True,
                            "timeout_sec": 10.0,
                        }
                    )
                    + "\n"
                ).encode("utf-8")

                # (a) Half-close SHUT_WR client (like socat/nc) MUST receive ok=True and deliver normally
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s_half:
                    s_half.settimeout(3.0)
                    s_half.connect(str(rt / "control.sock"))
                    s_half.sendall(payload)
                    s_half.shutdown(socket.SHUT_WR)
                    buf = b""
                    while b"\n" not in buf and (chunk := s_half.recv(16384)):
                        buf += chunk
                resp_half = json.loads(buf.decode("utf-8").strip())
                self.assertTrue(resp_half.get("ok"), resp_half)
                self.assertTrue(resp_half.get("pasted"), resp_half)
                self.assertEqual(plat.deliver_calls, ["半关闭正常投递测试"])

                # (b) Full close() while ASR is blocked MUST block late paste
                last_srv_conn_b: list[socket.socket] = []
                orig_handle_client_b = daemon._handle_control_client

                def _spy_handle_client_b(conn: socket.socket) -> None:
                    last_srv_conn_b.append(conn)
                    orig_handle_client_b(conn)

                daemon._handle_control_client = _spy_handle_client_b  # type: ignore[method-assign]
                plat.deliver_calls.clear()
                asr.entered.clear()
                asr.release.clear()
                s_close = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    s_close.settimeout(2.0)
                    s_close.connect(str(rt / "control.sock"))
                    s_close.sendall(payload)
                    self.assertTrue(asr.entered.wait(timeout=3.0))
                finally:
                    s_close.close()
                dl_eof_b = time.monotonic() + 2.0
                while time.monotonic() < dl_eof_b and (
                    not last_srv_conn_b or not _is_control_peer_disconnected(last_srv_conn_b[-1])
                ):
                    time.sleep(0.005)
                self.assertTrue(last_srv_conn_b and _is_control_peer_disconnected(last_srv_conn_b[-1]))
                asr.release.set()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if daemon._selftest_lock.acquire(blocking=False):
                        daemon._selftest_lock.release()
                        break
                    time.sleep(0.01)
                self.assertEqual(
                    plat.deliver_calls,
                    [],
                    "Full close() peer disconnect must still block late paste",
                )
            finally:
                asr.release.set()
                daemon.close()
                srv_th.join(timeout=2.0)

    def test_control_peer_disconnected_kqueue_branch_flags_and_close(self) -> None:
        import select
        import types
        from unittest import mock
        from agent_voice_input.daemon import _is_control_peer_disconnected

        KQ_FILTER_WRITE = -2
        KQ_EV_ADD = 0x1
        KQ_EV_ONESHOT = 0x10
        KQ_EV_ERROR = 0x4000
        KQ_EV_EOF = 0x8000

        class _FakeConn:
            def __init__(self, fd: int = 42) -> None:
                self._fd = fd

            def fileno(self) -> int:
                return self._fd

        created: list[_FakeKQueue] = []
        captured_kevents: list[tuple[int, int, int]] = []
        next_outcome: list[object] = [[]]

        class _FakeKQueue:
            def __init__(self) -> None:
                self.closed = False
                self.control_calls: list[tuple[list[object], int, int]] = []
                created.append(self)

            def control(self, changelist: list[object], max_events: int, timeout: int) -> list[object]:
                self.control_calls.append((changelist, max_events, timeout))
                outcome = next_outcome[0]
                if isinstance(outcome, BaseException):
                    raise outcome
                assert isinstance(outcome, list)
                return outcome

            def close(self) -> None:
                self.closed = True

        def _fake_kevent(ident: int, *, filter: int, flags: int) -> object:
            captured_kevents.append((ident, filter, flags))
            return types.SimpleNamespace(ident=ident, filter=filter, flags=flags)

        with (
            mock.patch.object(select, "kqueue", _FakeKQueue, create=True),
            mock.patch.object(select, "kevent", _fake_kevent, create=True),
            mock.patch.object(select, "KQ_FILTER_WRITE", KQ_FILTER_WRITE, create=True),
            mock.patch.object(select, "KQ_EV_ADD", KQ_EV_ADD, create=True),
            mock.patch.object(select, "KQ_EV_ONESHOT", KQ_EV_ONESHOT, create=True),
            mock.patch.object(select, "KQ_EV_EOF", KQ_EV_EOF, create=True),
            mock.patch.object(select, "KQ_EV_ERROR", KQ_EV_ERROR, create=True),
        ):
            conn = _FakeConn(42)
            # 1. Empty event list (e.g. write buffer full) -> False, kq.close() called
            next_outcome[0] = []
            self.assertFalse(_is_control_peer_disconnected(conn))  # type: ignore[arg-type]
            self.assertTrue(created[-1].closed)
            self.assertEqual(captured_kevents[-1], (42, KQ_FILTER_WRITE, KQ_EV_ADD | KQ_EV_ONESHOT))
            self.assertEqual(created[-1].control_calls[-1][1:], (1, 0))

            # 2. Writable without KQ_EV_EOF (peer SHUT_WR on macOS/BSD: flags=0x1) -> False, kq.close() called
            next_outcome[0] = [types.SimpleNamespace(flags=KQ_EV_ADD)]
            self.assertFalse(_is_control_peer_disconnected(conn))  # type: ignore[arg-type]
            self.assertTrue(created[-1].closed)

            # 3. KQ_EV_EOF set (peer close() on macOS/BSD: flags=0x8001) -> True, kq.close() called
            next_outcome[0] = [types.SimpleNamespace(flags=KQ_EV_ADD | KQ_EV_EOF)]
            self.assertTrue(_is_control_peer_disconnected(conn))  # type: ignore[arg-type]
            self.assertTrue(created[-1].closed)

            # 4. KQ_EV_ERROR set -> True, kq.close() called
            next_outcome[0] = [types.SimpleNamespace(flags=KQ_EV_ERROR)]
            self.assertTrue(_is_control_peer_disconnected(conn))  # type: ignore[arg-type]
            self.assertTrue(created[-1].closed)

            # 5. OSError inside control() -> True, kq.close() still called via finally
            next_outcome[0] = OSError("bad fd")
            self.assertTrue(_is_control_peer_disconnected(conn))  # type: ignore[arg-type]
            self.assertTrue(created[-1].closed)

    def test_selftest_wav_invalid_or_overflow_timeout_sec_rejects_cleanly_without_locking_gate(self) -> None:
        from unittest import mock

        with _short_tempdir("avi-to-") as td:
            rt = Path(td)
            os.chmod(rt, 0o700)
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())
            cfg = Config(refiner=RefinerConfig(provider="off"))
            daemon = VoiceInputDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("正常自检"),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(rt),
            )
            srv_th = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_th.start()
            try:
                _wait_for_control_socket(rt)

                # Huge integer (10**400 triggers OverflowError in float()), huge finite float, negative, bool, string
                for bad_timeout in (10**400, 1e300, -1.0, True, "5"):
                    with self.subTest(bad_timeout=repr(bad_timeout)[:32]):
                        resp_bad = send_control_command(
                            rt,
                            {
                                "cmd": "selftest_wav",
                                "wav_path": str(wav_file),
                                "no_diag": True,
                                "timeout_sec": bad_timeout,
                            },
                            timeout_sec=2.0,
                        )
                        self.assertFalse(resp_bad.get("ok"), resp_bad)
                        self.assertIn("timeout_sec", str(resp_bad.get("error") or ""))

                # Synchronous handle_control path also rejects overflow cleanly without leaking _selftest_lock
                sync_bad = daemon.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "no_diag": True,
                        "timeout_sec": 10**400,
                    }
                )
                self.assertFalse(sync_bad.get("ok"), sync_bad)
                self.assertIn("timeout_sec", str(sync_bad.get("error") or ""))

                # Even if Thread.start raises after acquiring gate, gate must be released cleanly
                with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("thread_spawn_boom")):
                    resp_boom = send_control_command(
                        rt,
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "no_diag": True,
                            "timeout_sec": 5.0,
                        },
                        timeout_sec=2.0,
                    )
                self.assertFalse(resp_boom.get("ok"), resp_boom)
                self.assertIn("thread_spawn_boom", str(resp_boom.get("error") or ""))

                # Subsequent valid selftest_wav MUST succeed (never stuck on "selftest_wav busy")
                resp_ok = send_control_command(
                    rt,
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "no_diag": True,
                        "timeout_sec": 5.0,
                    },
                    timeout_sec=3.0,
                )
                self.assertTrue(resp_ok.get("ok"), resp_ok)
                self.assertEqual(resp_ok.get("final_text"), "正常自检")
            finally:
                daemon.close()
                srv_th.join(timeout=2.0)

    def test_selftest_wav_isolates_refiner_session_slot_while_preserving_real_session_context(self) -> None:
        from unittest import mock
        from agent_voice_input.refiner_agy import AgyRefiner, _AgyThreadState
        from agent_voice_input.refiner_core import BaseRefiner, build_refiner_request_blocks
        from agent_voice_input.session_model import SessionSnapshot, SessionState
        from agent_voice_input.workspace_ctx import SessionMatch

        with _short_tempdir("avi-iso-ref-") as td:
            root = Path(td)
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            repo = root / "demo-proj"
            repo.mkdir()
            wav_file = rt / "sample.wav"
            wav_file.write_bytes(_voiced_wav())

            real_skey = "codex:real-live-slot-8888"
            real_turns: list[tuple[str, str]] = [
                ("user", "请排查 AgyRefiner 会话槽隔离问题"),
                ("assistant", "好的，我会核对 _threads 键与上下文块构建逻辑。"),
            ]

            def _make_matched_tracker(cwd_val: str) -> SessionTracker:
                tr = _isolated_tracker(rt)
                match = SessionMatch(
                    cli="codex",
                    session_id="real-live-slot-8888",
                    jsonl_path=str(rt / "sess.jsonl"),
                    cwd=cwd_val,
                    matched_by="title_prefix",
                )
                st_obj = SessionState(
                    session_key=real_skey,
                    cli="codex",
                    session_id="real-live-slot-8888",
                    jsonl_path=match.jsonl_path,
                    cwd=cwd_val,
                    clean_turns=list(real_turns),
                )
                snap = SessionSnapshot(
                    match=match,
                    clean_turns=tuple(real_turns),
                    generation=1,
                    git_status="",
                    hotwords=("AgyRefiner", "SessionTracker"),
                    byte_offset=128,
                )
                tr._states[real_skey] = st_obj
                tr.sync_session = lambda **_kw: snap  # type: ignore[method-assign]
                return tr

            # 1. Spy refiner confirms session_key == "" while mode, routing, and real context blocks stay intact
            seen_calls: list[dict[str, object]] = []
            cfg_spy = Config(refiner=RefinerConfig(provider="deepseek", include_git_status=False))

            class _SpyRefiner(BaseRefiner):
                provider_name = "deepseek"

                def refine(self, asr_input: AsrResult | str, *, mode: str = "agent", **kw: object) -> RefinerResult:
                    draft = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                    ctx_blocks, final_block = build_refiner_request_blocks(
                        cfg_spy,
                        draft,
                        session_key=str(kw.get("session_key") or ""),
                        tracker=kw.get("tracker"),  # type: ignore[arg-type]
                        fallback_context=str(kw.get("fallback_context") or ""),
                        mode=mode,
                        workspace_cwd=str(kw.get("workspace_cwd") or ""),
                    )
                    seen_calls.append(
                        {
                            "session_key": kw.get("session_key"),
                            "mode": mode,
                            "ctx_blocks": ctx_blocks,
                            "final_block": final_block,
                        }
                    )
                    return RefinerResult(
                        text=f"refined:{draft}",
                        provider="deepseek",
                        model="mock",
                        latency_ms=3,
                        used_fallback="",
                        context_chars=sum(len(b) for b in ctx_blocks),
                        context_chunks=len(ctx_blocks),
                    )

            for cwd_case in (str(repo), ""):
                seen_calls.clear()
                tr_case = _make_matched_tracker(cwd_case)
                daemon_spy = VoiceInputDaemon(
                    cfg_spy,
                    env={},
                    runtime_dir=rt,
                    platform=_FakePlatform(),
                    asr_provider=_FakeAsr("帮我看看会花槽隔离"),
                    refiner=_SpyRefiner(),
                    tracker=tr_case,
                )
                daemon_spy._make_probe_tracker = lambda _t=tr_case: (_t, False)  # type: ignore[method-assign]
                try:
                    resp = daemon_spy.handle_control(
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "process": "WindowsTerminal.exe",
                            "title": "codex · demo-proj [#real-liv]",
                            "no_diag": True,
                        }
                    )
                    self.assertTrue(resp.get("ok"), resp)
                    self.assertEqual(len(seen_calls), 1)
                    self.assertEqual(seen_calls[0]["session_key"], "")
                    self.assertEqual(seen_calls[0]["mode"], "agent")
                    joined_ctx = "\n".join(seen_calls[0]["ctx_blocks"])  # type: ignore[arg-type]
                    self.assertIn("AgyRefiner", joined_ctx)
                    self.assertIn("_threads", joined_ctx)
                    self.assertEqual(
                        resp["routing"]["session_key_masked"],
                        "codex:real-liv",
                        resp["routing"],
                    )
                finally:
                    daemon_spy.close()

            # 2. Real AgyRefiner stateful _threads slot for the live session is neither read, mutated, nor evicted
            cfg_agy = Config(refiner=RefinerConfig(provider="agy", model="flash", include_git_status=False))
            agy_refiner = AgyRefiner(cfg_agy, env={}, runtime_dir=rt)
            live_state = _AgyThreadState(
                conversation_id="live-acp-conv-001",
                turn_count=3,
                sent_blocks=("<session_reference>old</session_reference>",),
                model="flash",
                effort="medium:0",
                prompt_hash="deadbeef",
            )
            agy_refiner._threads[(real_skey, "agent")] = live_state
            acp_calls: list[dict[str, object]] = []

            def _fake_acp_session(**kw: object) -> tuple[str, str, str, tuple[int | None, ...], int]:
                acp_calls.append(dict(kw))
                return "帮我看看会话槽隔离", "ephemeral-selftest-sid", "flash", (100, 0, 10, None), 5

            agy_refiner._run_acp_session = _fake_acp_session  # type: ignore[method-assign]
            tr_agy = _make_matched_tracker(str(repo))
            daemon_agy = VoiceInputDaemon(
                cfg_agy,
                env={},
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("帮我看看会花槽隔离"),
                refiner=agy_refiner,
                tracker=tr_agy,
            )
            daemon_agy._make_probe_tracker = lambda _t=tr_agy: (_t, False)  # type: ignore[method-assign]
            try:
                with mock.patch("agent_voice_input.refiner_agy.inspect_agy_bin", return_value=("/usr/bin/agy", None)):
                    resp_agy = daemon_agy.handle_control(
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "process": "WindowsTerminal.exe",
                            "title": "codex · demo-proj [#real-liv]",
                            "no_diag": True,
                        }
                    )
                self.assertTrue(resp_agy.get("ok"), resp_agy)
                self.assertEqual(resp_agy.get("final_text"), "帮我看看会话槽隔离")
                self.assertEqual(len(acp_calls), 1)
                self.assertEqual(acp_calls[0]["conversation_id"], "")
                self.assertFalse(acp_calls[0]["track_loaded_session"])
                self.assertIn("AgyRefiner", str(acp_calls[0]["prompt_text"]))
                # Live session slot in AgyRefiner._threads is 100% untouched
                self.assertEqual(list(agy_refiner._threads.keys()), [(real_skey, "agent")])
                self.assertEqual(live_state.conversation_id, "live-acp-conv-001")
                self.assertEqual(live_state.turn_count, 3)
                self.assertEqual(live_state.sent_blocks, ("<session_reference>old</session_reference>",))
            finally:
                daemon_agy.close()

    def test_r3_agy_db_veto_blocks_legacy_brain_fallback_and_isolated_no_cwd_preserves_multichunk_prior(self) -> None:
        """R3 polish items 1 & 6: AGY DB veto blocks legacy brain/ fallback; no-cwd isolated selftest keeps multi-chunk + prior."""
        import contextlib
        import sqlite3
        from agent_voice_input.refiner_core import BaseRefiner, build_refiner_request_blocks
        from agent_voice_input.session_model import SessionSnapshot, SessionState
        from agent_voice_input.workspace_ctx import SessionMatch

        with _short_tempdir("avi-r3-d-") as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            rt.mkdir(mode=0o700)
            repo_a = home / "repos" / "repo-a"
            repo_b = home / "repos" / "repo-b"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            doc_a = repo_a / "app.py"
            doc_a.write_text("print('a')\n", encoding="utf-8")

            ide_root = home / ".gemini" / "antigravity"
            db_path = ide_root / "conversation_summaries.db"
            # Seed a rich legacy brain/ session in repo_a that legacy fallback would match if NOT vetoed
            legacy_tp = ide_root / "brain" / "cid-legacy-a" / ".system_generated" / "logs" / "transcript_full.jsonl"
            legacy_tp.parent.mkdir(parents=True)
            legacy_tp.write_text(
                json.dumps({"source": "SYSTEM", "type": "SYSTEM_INFO", "cwd": str(repo_a), "content": f"Active Workspaces:\n- {repo_a}\n"})
                + "\n"
                + json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>Legacy repo A session</USER_REQUEST>"})
                + "\n"
                + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Legacy reply for repo A."})
                + "\n",
                encoding="utf-8",
            )

            # Seed DB with: (1) cross-repo duplicate title ("Dup Title") and (2) matched title without transcript ("Fresh Title")
            db_path.parent.mkdir(parents=True, exist_ok=True)
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        source TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        agent_name TEXT
                    )
                    """
                )
                conn.executemany(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("cid-dup-a", "Dup Title", json.dumps([repo_a.as_uri()]), "2026-11-23T09:00:10Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-dup-b", "Dup Title", json.dumps([repo_b.as_uri()]), "2026-11-23T09:00:20Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                        ("cid-fresh-no-tp", "Fresh Title", json.dumps([repo_a.as_uri()]), "2026-11-23T09:01:00Z", "CORTEX_TRAJECTORY_SOURCE_CASCADE", "", 0, ""),
                    ],
                )
                conn.commit()

            cfg_off = Config(refiner=RefinerConfig(provider="off", include_git_status=False))
            env_iso = {"HOME": str(home), "WSL_DISTRO_NAME": ""}
            daemon_v = VoiceInputDaemon(
                cfg_off,
                env=env_iso,
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("ok"),
                refiner=create_refiner(cfg_off),
                tracker=SessionTracker(home_dir=home, runtime_dir=rt, env=env_iso),
            )
            try:
                # 1a. Ambiguous DB title MUST veto legacy brain/ fallback even with document pointing inside repo_a!
                r_dup = daemon_v.handle_control(
                    {
                        "cmd": "probe_route",
                        "process": "Antigravity",
                        "bundle_id": "com.google.antigravity",
                        "title": "Dup Title",
                        "document": doc_a.as_uri(),
                    }
                )
                self.assertTrue(r_dup.get("ok"), r_dup)
                self.assertEqual(r_dup["session_key_masked"], "")
                self.assertEqual(r_dup["workspace_name"], "")

                # 1b. Matched DB title with no transcript yet MUST veto legacy brain/ fallback!
                r_nt = daemon_v.handle_control(
                    {
                        "cmd": "probe_route",
                        "process": "Antigravity",
                        "bundle_id": "com.google.antigravity",
                        "title": "Fresh Title",
                        "document": doc_a.as_uri(),
                    }
                )
                self.assertTrue(r_nt.get("ok"), r_nt)
                self.assertEqual(r_nt["session_key_masked"], "")
                self.assertEqual(r_nt["workspace_name"], "")

                # 1c. Unmatched title (clean DB miss) STILL allows legacy document -> brain/ fallback
                r_leg = daemon_v.handle_control(
                    {
                        "cmd": "probe_route",
                        "process": "Antigravity",
                        "bundle_id": "com.google.antigravity",
                        "title": "app.py — repo-a — Antigravity",
                        "document": doc_a.as_uri(),
                    }
                )
                self.assertTrue(r_leg.get("ok"), r_leg)
                self.assertEqual(r_leg["session_key_masked"], "agy:cid-lega")

                # 1d. Corrupt DB MUST veto legacy brain/ fallback!
                db_path.write_bytes(b"corrupt agy db bytes")
                r_corrupt = daemon_v.handle_control(
                    {
                        "cmd": "probe_route",
                        "process": "Antigravity",
                        "bundle_id": "com.google.antigravity",
                        "title": "app.py — repo-a — Antigravity",
                        "document": doc_a.as_uri(),
                    }
                )
                self.assertTrue(r_corrupt.get("ok"), r_corrupt)
                self.assertEqual(r_corrupt["session_key_masked"], "")
                self.assertEqual(r_corrupt["workspace_name"], "")
            finally:
                daemon_v.close()

            # 2. Item 6: No-cwd isolated selftest preserves multi-chunk blocks and prior_chunk (never flattened)
            wav_file = rt / "multi.wav"
            wav_file.write_bytes(_voiced_wav())
            skey_nocwd = "agy:nocwd-multi-9999"
            tr_multi = _isolated_tracker(rt)
            match_nocwd = SessionMatch(
                cli="agy",
                session_id="nocwd-multi-9999",
                jsonl_path=str(rt / "nocwd.jsonl"),
                cwd="",
                matched_by="ide_db_title",
            )
            st_nocwd = SessionState(
                session_key=skey_nocwd,
                cli="agy",
                session_id="nocwd-multi-9999",
                jsonl_path=match_nocwd.jsonl_path,
                cwd="",
                clean_turns=[("user", "chunk one"), ("assistant", "chunk two")],
            )
            snap_nocwd = SessionSnapshot(
                match=match_nocwd,
                clean_turns=tuple(st_nocwd.clean_turns),
                generation=1,
                git_status="",
                hotwords=("ChunkAlpha",),
                byte_offset=64,
            )
            tr_multi._states[skey_nocwd] = st_nocwd
            tr_multi.sync_session = lambda **_kw: snap_nocwd  # type: ignore[method-assign]
            tr_multi.get_refiner_context_with_prior = (  # type: ignore[method-assign]
                lambda sk, **_kw: ("PRIOR_REF_BODY", ["CHUNK_ONE_BODY", "CHUNK_TWO_BODY"], "")
                if sk == skey_nocwd
                else ("", [], "")
            )

            seen_blocks: list[list[str]] = []
            cfg_spy = Config(refiner=RefinerConfig(provider="deepseek", include_git_status=False))

            class _MultiChunkSpyRefiner(BaseRefiner):
                provider_name = "deepseek"

                def refine(self, asr_input: AsrResult | str, *, mode: str = "agent", **kw: object) -> RefinerResult:
                    draft = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                    self.assert_tracker = kw.get("tracker")
                    blocks, _final = build_refiner_request_blocks(
                        cfg_spy,
                        draft,
                        session_key=str(kw.get("session_key") or ""),
                        tracker=kw.get("tracker"),  # type: ignore[arg-type]
                        fallback_context=str(kw.get("fallback_context") or ""),
                        mode=mode,
                        workspace_cwd=str(kw.get("workspace_cwd") or ""),
                    )
                    seen_blocks.append(blocks)
                    return RefinerResult(
                        text=f"ok:{draft}",
                        provider="deepseek",
                        model="mock",
                        latency_ms=1,
                        context_chars=sum(len(b) for b in blocks),
                        context_chunks=len(blocks),
                    )

            spy_ref = _MultiChunkSpyRefiner()
            daemon_mc = VoiceInputDaemon(
                cfg_spy,
                env={},
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_FakeAsr("测试多块保留"),
                refiner=spy_ref,
                tracker=tr_multi,
            )
            daemon_mc._make_probe_tracker = lambda _t=tr_multi: (_t, False)  # type: ignore[method-assign]
            try:
                resp_mc = daemon_mc.handle_control(
                    {
                        "cmd": "selftest_wav",
                        "wav_path": str(wav_file),
                        "process": "WindowsTerminal.exe",
                        "title": "agy [#nocwd-mu]",
                        "no_diag": True,
                    }
                )
                self.assertTrue(resp_mc.get("ok"), resp_mc)
                self.assertTrue(getattr(spy_ref.assert_tracker, "has_bound_session", False))
                self.assertEqual(len(seen_blocks), 1)
                self.assertEqual(len(seen_blocks[0]), 3, seen_blocks[0])
                self.assertTrue(seen_blocks[0][0].startswith("<prior_session_reference"))
                self.assertIn("PRIOR_REF_BODY", seen_blocks[0][0])
                self.assertTrue(seen_blocks[0][1].startswith("<session_reference_log"))
                self.assertIn("CHUNK_ONE_BODY", seen_blocks[0][1])
                self.assertTrue(seen_blocks[0][2].startswith("<session_reference_log"))
                self.assertIn("CHUNK_TWO_BODY", seen_blocks[0][2])
            finally:
                daemon_mc.close()

    def test_selftest_wav_asr_exception_releases_shared_refiner_and_allows_close(self) -> None:
        from agent_voice_input.refiner_core import BaseRefiner

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            wav_file = rt / "boom.wav"
            wav_file.write_bytes(_voiced_wav())

            class _BoomAsr(BaseAsrProvider):
                provider_name = "boom_asr"

                def __init__(self) -> None:
                    pass

                def transcribe(
                    self,
                    wav_bytes: bytes,
                    context: object = None,
                    *,
                    is_cancelled: object = None,
                    cancel_token: object = None,
                ) -> AsrResult:
                    del wav_bytes, context, is_cancelled, cancel_token
                    raise RuntimeError("injected ASR boom")

            close_calls: list[str] = []

            class _TrackedRefiner(BaseRefiner):
                provider_name = "tracked"

                def refine(self, asr_input: AsrResult | str, **kwargs: object) -> RefinerResult:
                    del kwargs
                    txt = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                    return RefinerResult(text=txt, provider="tracked", model="m", latency_ms=1)

                def close(self) -> None:
                    close_calls.append("refiner")

            daemon = VoiceInputDaemon(
                Config(refiner=RefinerConfig(provider="deepseek")),
                env={},
                runtime_dir=rt,
                platform=_FakePlatform(),
                asr_provider=_BoomAsr(),
                refiner=_TrackedRefiner(),
                tracker=_isolated_tracker(rt),
            )
            try:
                with self.assertRaisesRegex(RuntimeError, "injected ASR boom"):
                    daemon.handle_control(
                        {
                            "cmd": "selftest_wav",
                            "wav_path": str(wav_file),
                            "no_diag": True,
                        }
                    )
                with daemon._lock:
                    self.assertEqual(daemon._refiner_users, 0)
            finally:
                daemon.close()
            self.assertEqual(close_calls, ["refiner"])

    def test_stage2_vocabulary_hints_all_channels_gemini_3turn_telemetry_echo_and_hot_reload(self) -> None:
        from agent_voice_input.hotwords import (
            HotwordEntry,
            clear_hotwords_cache,
        )
        from agent_voice_input.hotwords_budget import format_stage2_vocabulary_hints
        from agent_voice_input.refiner import GeminiRefiner, OpenAICompatibleRefiner
        from agent_voice_input.refiner_core import BaseRefiner, _clean_out
        from agent_voice_input.refiner_responses import OpenAIResponsesRefiner

        vocab_blk = format_stage2_vocabulary_hints(
            [HotwordEntry("KestrelDB", ("凯斯特罗",)), HotwordEntry("Ghostty")]
        )
        self.assertTrue(vocab_blk.startswith('<vocabulary_hints read_only="true">'))
        self.assertIn("KestrelDB (ASR has misheard as: 凯斯特罗)", vocab_blk)

        class _MultiChunkTracker:
            has_bound_session = True

            def __init__(self, chunks: list[str], git_ctx: str = "cwd: /repo\nchanged_files: refiner.py") -> None:
                self._chunks = chunks
                self._git_ctx = git_ctx

            def get_refiner_context_with_prior(
                self, session_key: str, *, max_chars: int = 200000, include_git_status: bool = True, allow_prior: bool = True, **_kw: object
            ) -> tuple[str, list[str], str]:
                del session_key, max_chars, allow_prior
                return "", list(self._chunks), (self._git_ctx if include_git_status else "")

            def get_state(self, session_key: str) -> object:
                del session_key
                return object()

        # 1. _clean_out strips echoed <vocabulary_hints> blocks/tags while keeping literal user mentions
        self.assertEqual(_clean_out(f"{vocab_blk}\n检查 KestrelDB 配置", "检查 凯斯特罗 配置"), "检查 KestrelDB 配置")
        self.assertEqual(
            _clean_out("检查 <vocabulary_hints> 标签格式", "检查 <vocabulary_hints> 标签格式"),
            "检查 <vocabulary_hints> 标签格式",
        )

        # 2. OpenAIResponsesRefiner: leading developer[0] = <vocabulary_hints> in both agent & general;
        #    telemetry context_chunks/context_chars exclude static <vocabulary_hints>
        resp_reqs: list[HttpRequest] = []
        oai_env = {"OPENAI_API_KEY": "sk-oai-vocab-" + ("a" * 16)}

        def _resp_sse_tx(req: HttpRequest) -> HttpResponse:
            resp_reqs.append(req)
            ev = {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": f"{vocab_blk}\n已修正 KestrelDB"}],
                        }
                    ],
                },
            }
            return HttpResponse(200, {"content-type": "text/event-stream"}, f"data: {json.dumps(ev)}\n\n".encode("utf-8"))

        cfg_resp = Config(refiner=RefinerConfig(provider="openai", api="responses"))
        ref_resp = OpenAIResponsesRefiner(
            cfg_resp, resolve_credentials(cfg_resp, oai_env), provider_name="openai", env=oai_env, transport=_resp_sse_tx
        )
        try:
            r_agent = ref_resp.refine(
                "检查凯斯特罗",
                session_key="s-1",
                tracker=_MultiChunkTracker(["[User]\n查看代码"]),  # type: ignore[arg-type]
                mode="agent",
                vocabulary_hints=vocab_blk,
            )
            self.assertEqual(r_agent.text, "已修正 KestrelDB")
            self.assertEqual(r_agent.context_chunks, 1)
            self.assertGreater(r_agent.context_chars, 0)
            p_agent = json.loads(resp_reqs[-1].body.decode("utf-8"))
            self.assertEqual([it["role"] for it in p_agent["input"]], ["developer", "developer", "user"])
            self.assertEqual(p_agent["input"][0]["content"][0]["text"], vocab_blk)
            self.assertTrue(p_agent["input"][1]["content"][0]["text"].startswith("<session_reference_log"))

            r_gen = ref_resp.refine("检查凯斯特罗", mode="general", vocabulary_hints=vocab_blk)
            self.assertEqual(r_gen.text, "已修正 KestrelDB")
            self.assertEqual((r_gen.context_chunks, r_gen.context_chars), (0, 0))
            p_gen = json.loads(resp_reqs[-1].body.decode("utf-8"))
            self.assertEqual([it["role"] for it in p_gen["input"]], ["developer", "user"])
            self.assertEqual(p_gen["input"][0]["content"][0]["text"], vocab_blk)
        finally:
            ref_resp.close()

        # 3. OpenAICompatibleRefiner (OpenRouter google/*): skips explicit cache_control for single growing
        #    history block [vocab, log0] and general [vocab], and places cache_control on sealed_0 (idx 1)
        #    once a sealed block exists [vocab, sealed_0, tail_1], with accurate session-only telemetry counts
        or_reqs: list[HttpRequest] = []
        or_env = {"OPENROUTER_API_KEY": "sk-or-vocab-" + ("b" * 16)}

        def _or_tx(req: HttpRequest) -> HttpResponse:
            or_reqs.append(req)
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": "OpenRouter OK"}}]}).encode("utf-8"),
            )

        cfg_or = Config(refiner=RefinerConfig(provider="openrouter", model="google/gemini-3.8-flash"))
        ref_or = OpenAICompatibleRefiner(
            cfg_or, resolve_credentials(cfg_or, or_env), provider_name="openrouter", env=or_env, transport=_or_tx
        )
        res_or_agent = ref_or.refine(
            "看日志",
            session_key="s-2",
            tracker=_MultiChunkTracker(["[User]\n单块日志"]),  # type: ignore[arg-type]
            mode="agent",
            vocabulary_hints=vocab_blk,
        )
        self.assertEqual(res_or_agent.context_chunks, 1)
        or_content_single = json.loads(or_reqs[-1].body.decode("utf-8"))["messages"][1]["content"]
        self.assertIsInstance(or_content_single, str)
        self.assertIn(vocab_blk, or_content_single)
        self.assertNotIn("cache_control", or_reqs[-1].body.decode("utf-8"))

        res_or_multi = ref_or.refine(
            "看日志",
            session_key="s-2-multi",
            tracker=_MultiChunkTracker(["[User]\n封口块日志", "[User]\n动态尾块日志"]),  # type: ignore[arg-type]
            mode="agent",
            vocabulary_hints=vocab_blk,
        )
        self.assertEqual(res_or_multi.context_chunks, 2)
        or_parts_multi = json.loads(or_reqs[-1].body.decode("utf-8"))["messages"][1]["content"]
        self.assertIsInstance(or_parts_multi, list)
        self.assertEqual(or_parts_multi[0]["text"], vocab_blk)
        self.assertNotIn("cache_control", or_parts_multi[0])
        self.assertEqual(or_parts_multi[1].get("cache_control"), {"type": "ephemeral"})
        self.assertNotIn("cache_control", or_parts_multi[2])

        res_or_gen = ref_or.refine("普通聊天", mode="general", vocabulary_hints=vocab_blk)
        self.assertEqual((res_or_gen.context_chunks, res_or_gen.context_chars), (0, 0))
        or_content_gen = json.loads(or_reqs[-1].body.decode("utf-8"))["messages"][1]["content"]
        self.assertIsInstance(or_content_gen, str)
        self.assertIn(vocab_blk, or_content_gen)
        self.assertNotIn("cache_control", or_reqs[-1].body.decode("utf-8"))

        # 4. Native GeminiRefiner 3-turn stateless implicit caching matrix
        gem_reqs: list[HttpRequest] = []
        gem_env = {"GEMINI_API_KEY": "AIza-gem-3turn-" + ("c" * 16)}

        def _gem_tx(req: HttpRequest) -> HttpResponse:
            gem_reqs.append(req)
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"candidates": [{"content": {"parts": [{"text": "Gemini OK"}]}}]}).encode("utf-8"),
            )

        cfg_gem = Config(refiner=RefinerConfig(provider="gemini"))
        ref_gem = GeminiRefiner(cfg_gem, resolve_credentials(cfg_gem, gem_env), env=gem_env, transport=_gem_tx)

        # 4a. Empty context_blocks -> single user turn (no unnecessary placeholder)
        ref_gem.refine("纯草稿", mode="general")
        c_empty = json.loads(gem_reqs[-1].body.decode("utf-8"))["contents"]
        self.assertEqual([c["role"] for c in c_empty], ["user"])

        # 4b. General with <vocabulary_hints> -> single user turn [vocab, draft], ctx_chunks=0 (no synthetic Understood. turn)
        rg_gen = ref_gem.refine("聊天词表", mode="general", vocabulary_hints=vocab_blk)
        self.assertEqual((rg_gen.context_chunks, rg_gen.context_chars), (0, 0))
        c_gen = json.loads(gem_reqs[-1].body.decode("utf-8"))["contents"]
        self.assertEqual([c["role"] for c in c_gen], ["user"])
        self.assertEqual(len(c_gen[0]["parts"]), 2)
        self.assertEqual(c_gen[0]["parts"][0], {"text": vocab_blk})
        self.assertIn("<asr_draft_to_clean>", c_gen[0]["parts"][1]["text"])

        # 4c. Vocab + 1 log block -> single user turn [vocab, log0, draft]
        rg_one = ref_gem.refine(
            "单块日志",
            session_key="s-g1",
            tracker=_MultiChunkTracker(["[User]\n单块对话"]),  # type: ignore[arg-type]
            mode="agent",
            vocabulary_hints=vocab_blk,
        )
        self.assertEqual(rg_one.context_chunks, 1)
        c_one = json.loads(gem_reqs[-1].body.decode("utf-8"))["contents"]
        self.assertEqual([c["role"] for c in c_one], ["user"])
        self.assertEqual(len(c_one[0]["parts"]), 3)
        self.assertEqual(c_one[0]["parts"][0]["text"], vocab_blk)
        self.assertTrue(c_one[0]["parts"][1]["text"].startswith("<session_reference_log"))
        self.assertIn("<asr_draft_to_clean>", c_one[0]["parts"][2]["text"])

        # 4d. Vocab + 2 log blocks -> single user turn [vocab, log0, log1, draft]
        rg_two = ref_gem.refine(
            "双块日志",
            session_key="s-g2",
            tracker=_MultiChunkTracker(["[User]\n封口块一", "[User]\n活跃尾块二"]),  # type: ignore[arg-type]
            mode="agent",
            vocabulary_hints=vocab_blk,
        )
        self.assertEqual(rg_two.context_chunks, 2)
        c_two = json.loads(gem_reqs[-1].body.decode("utf-8"))["contents"]
        self.assertEqual([c["role"] for c in c_two], ["user"])
        self.assertEqual(len(c_two[0]["parts"]), 4)
        self.assertEqual(c_two[0]["parts"][0]["text"], vocab_blk)
        self.assertIn("封口块一", c_two[0]["parts"][1]["text"])
        self.assertIn("活跃尾块二", c_two[0]["parts"][2]["text"])
        self.assertIn("<asr_draft_to_clean>", c_two[0]["parts"][3]["text"])

        # 5. End-to-end daemon_pipeline hotwords.txt -> Stage 2 vocabulary_hints mode split + live hot reload
        with tempfile.TemporaryDirectory() as td:
            clear_hotwords_cache()
            try:
                hw_file = Path(td) / "hotwords.txt"
                hw_file.write_text(
                    "[global]\nGlobalName <- 格洛博\n[chat]\nChatFriend <- 查特\n[coding]\nCodingCrate <- 科丁\n",
                    encoding="utf-8",
                )
                seen_vocab: list[tuple[str, str]] = []

                class _CaptureVocabRefiner(BaseRefiner):
                    provider_name = "capture"

                    def refine(self, asr_input: AsrResult | str, *, mode: str = "agent", vocabulary_hints: str = "", **_kw: object) -> RefinerResult:
                        seen_vocab.append((mode, vocabulary_hints))
                        txt = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                        return RefinerResult(text=txt, provider="capture", model="m", latency_ms=1)

                class _StaticAsr(BaseAsrProvider):
                    provider_name = "static_asr"

                    def __init__(self, text: str) -> None:
                        self._text = text

                    def transcribe(
                        self,
                        wav_bytes: bytes,
                        context: object = None,
                        *,
                        is_cancelled: object = None,
                        cancel_token: object = None,
                    ) -> AsrResult:
                        del wav_bytes, context, is_cancelled, cancel_token
                        return AsrResult(text=self._text, provider="static_asr", model="m", latency_ms=1)

                app_home_p = Path(td) / "avi_home_p"
                hw_file_p = app_home_p / "hotwords" / "personal.txt"
                hw_file_p.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                hw_file_p.write_text(
                    "GlobalName <- 格洛博\nCodingCrate <- 科丁\nChatFriend <- 查特\n",
                    encoding="utf-8",
                )
                env_p = {"AGENT_VOICE_INPUT_HOME": str(app_home_p)}
                cfg_p = Config()
                tracker_p = _isolated_tracker(Path(td))
                fake_asr = _StaticAsr("测试热加载")
                cap_ref = _CaptureVocabRefiner()

                run_pipeline_once(
                    _voiced_wav(),
                    cfg=cfg_p,
                    tracker=tracker_p,
                    asr_provider=fake_asr,
                    refiner=cap_ref,
                    mode="agent",
                    dry_run=True,
                    env=env_p,
                )
                self.assertEqual(seen_vocab[-1][0], "agent")
                agent_block = seen_vocab[-1][1]
                self.assertIn("CodingCrate (ASR has misheard as: 科丁)", agent_block)
                self.assertIn("GlobalName (ASR has misheard as: 格洛博)", agent_block)
                self.assertIn("ChatFriend (ASR has misheard as: 查特)", agent_block)

                run_pipeline_once(
                    _voiced_wav(),
                    cfg=cfg_p,
                    tracker=tracker_p,
                    asr_provider=fake_asr,
                    refiner=cap_ref,
                    mode="general",
                    dry_run=True,
                    env=env_p,
                )
                self.assertEqual(seen_vocab[-1][0], "general")
                # Unified Block 0 is byte-identical across agent and general modes
                self.assertEqual(seen_vocab[-1][1], agent_block)

                # Edit personal.txt on disk without restarting -> reflected on next utterance immediately
                hw_file_p.write_text(
                    "HotReloadedTerm <- 热点词\n",
                    encoding="utf-8",
                )
                run_pipeline_once(
                    _voiced_wav(),
                    cfg=cfg_p,
                    tracker=tracker_p,
                    asr_provider=fake_asr,
                    refiner=cap_ref,
                    mode="general",
                    dry_run=True,
                    env=env_p,
                )
                self.assertIn("HotReloadedTerm (ASR has misheard as: 热点词)", seen_vocab[-1][1])
                self.assertNotIn("GlobalName", seen_vocab[-1][1])
            finally:
                clear_hotwords_cache()

    def test_daemon_stage2_slot_forwards_vocabulary_hints_for_agent_and_general(self) -> None:
        from agent_voice_input.hotwords import clear_hotwords_cache
        from agent_voice_input.refiner_core import BaseRefiner

        with tempfile.TemporaryDirectory() as td:
            clear_hotwords_cache()
            try:
                app_home = Path(td) / "avi_home"
                hw_file = app_home / "hotwords" / "personal.txt"
                hw_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                hw_file.write_text(
                    "GlobalName <- 格洛博\n"
                    "CodingCrate <- 科丁\n"
                    "ChatFriend <- 查特\n",
                    encoding="utf-8",
                )
                env_d = {"AGENT_VOICE_INPUT_HOME": str(app_home)}
                seen_calls: list[tuple[str, str, str]] = []

                class _CaptureStage2Refiner(BaseRefiner):
                    provider_name = "capture_stage2"

                    def refine(
                        self,
                        asr_input: AsrResult | str,
                        *,
                        mode: str = "agent",
                        vocabulary_hints: str = "",
                        **_kw: object,
                    ) -> RefinerResult:
                        seen_calls.append((threading.current_thread().name, mode, vocabulary_hints))
                        txt = asr_input.text if isinstance(asr_input, AsrResult) else str(asr_input)
                        return RefinerResult(text=f"refined:{txt}", provider="capture_stage2", model="m", latency_ms=1)

                plat = _FakePlatform()
                cfg = Config(refiner=RefinerConfig(provider="deepseek"))
                daemon = VoiceInputDaemon(
                    cfg,
                    env=env_d,
                    runtime_dir=Path(td),
                    platform=plat,
                    asr_provider=_FakeAsr("热键队列测试"),
                    refiner=_CaptureStage2Refiner(),
                    tracker=_isolated_tracker(Path(td)),
                    paste_settle_sec=0.0,
                )
                try:
                    # 1. Agent mode (terminal foreground) via real hotkey queue -> linear pipeline worker
                    plat.fg = ForegroundWindow(hwnd=101, process="WindowsTerminal", title="codex")
                    daemon._last_trigger_ts = -1e9
                    self.assertTrue(daemon.handle_trigger("ptt_start")["ok"])
                    daemon._last_trigger_ts = -1e9
                    s1 = daemon.handle_trigger("ptt_stop")
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline and daemon.last_result.get("seq_id") != s1["seq_id"]:
                        time.sleep(0.02)
                    self.assertEqual(daemon.last_result.get("seq_id"), s1["seq_id"])
                    self.assertEqual(len(seen_calls), 1)
                    self.assertTrue(seen_calls[0][0].startswith("avi-pipeline-worker-"), seen_calls[0][0])
                    self.assertEqual(seen_calls[0][1], "agent")
                    self.assertIn("CodingCrate (ASR has misheard as: 科丁)", seen_calls[0][2])
                    self.assertIn("GlobalName (ASR has misheard as: 格洛博)", seen_calls[0][2])
                    self.assertIn("ChatFriend (ASR has misheard as: 查特)", seen_calls[0][2])

                    # 2. General mode (general GUI foreground) via real hotkey queue -> linear pipeline worker
                    plat.fg = ForegroundWindow(hwnd=202, process="WeChat", title="微信")
                    daemon._last_trigger_ts = -1e9
                    self.assertTrue(daemon.handle_trigger("ptt_start")["ok"])
                    daemon._last_trigger_ts = -1e9
                    s2 = daemon.handle_trigger("ptt_stop")
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline and daemon.last_result.get("seq_id") != s2["seq_id"]:
                        time.sleep(0.02)
                    self.assertEqual(daemon.last_result.get("seq_id"), s2["seq_id"])
                    self.assertEqual(len(seen_calls), 2)
                    self.assertTrue(seen_calls[1][0].startswith("avi-pipeline-worker-"), seen_calls[1][0])
                    self.assertEqual(seen_calls[1][1], "general")
                    # Unified personal Block 0 is identical across agent & general
                    self.assertEqual(seen_calls[1][2], seen_calls[0][2])
                finally:
                    daemon.close()
            finally:
                clear_hotwords_cache()

    def test_vocabulary_hints_echo_strip_guard_noop_novocab_literal_draft_and_normal_echo(self) -> None:
        from agent_voice_input.hotwords_budget import format_stage2_vocabulary_hints
        from agent_voice_input.refiner import OpenAICompatibleRefiner
        from agent_voice_input.refiner_core import NoopRefiner

        inline_example = "请保留 <vocabulary_hints>Alpha</vocabulary_hints> 作为示例"
        head_echo = '<vocabulary_hints read_only="true">\nGhostty\n</vocabulary_hints>\n打开 Ghostty'
        vocab_blk = format_stage2_vocabulary_hints(["Ghostty"])

        # 1. NoopRefiner (refiner off) MUST NEVER run strip_vocabulary_hints_echo
        noop = NoopRefiner()
        self.assertEqual(noop.refine(inline_example, vocabulary_hints=vocab_blk).text, inline_example)
        self.assertEqual(noop.refine(head_echo, vocabulary_hints=vocab_blk).text, head_echo)

        # 2. Refiner with NO vocabulary_hints sent -> MUST NOT strip echoed tags
        cfg = Config(refiner=RefinerConfig(provider="deepseek", model="deepseek-chat"))
        env = {"DEEPSEEK_API_KEY": "sk-ds-echo-" + ("f" * 16)}
        canned_reply = [head_echo]

        def _tx(req: HttpRequest) -> HttpResponse:
            del req
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps({"choices": [{"message": {"content": canned_reply[0]}}]}).encode("utf-8"),
            )

        ref = OpenAICompatibleRefiner(
            cfg, resolve_credentials(cfg, env), env=env, transport=_tx, provider_name="deepseek"
        )
        res_no_vocab = ref.refine("打开 Ghostty", mode="general", vocabulary_hints="")
        self.assertEqual(res_no_vocab.text, head_echo)

        # 3. Refiner WITH vocabulary_hints AND original draft literally mentions <vocabulary_hints -> preserve!
        canned_reply[0] = head_echo
        res_lit_draft = ref.refine(
            "保留 <vocabulary_hints>Alpha</vocabulary_hints> 示例",
            mode="general",
            vocabulary_hints=vocab_blk,
        )
        self.assertEqual(res_lit_draft.text, head_echo)

        # 4. Refiner WITH vocabulary_hints AND clean draft:
        #    - leading/trailing echo IS stripped
        #    - inline mid-sentence example IS preserved
        canned_reply[0] = head_echo
        res_stripped = ref.refine("打开 高斯提", mode="general", vocabulary_hints=vocab_blk)
        self.assertEqual(res_stripped.text, "打开 Ghostty")

        canned_reply[0] = inline_example
        res_inline = ref.refine("请保留示例", mode="general", vocabulary_hints=vocab_blk)
        self.assertEqual(res_inline.text, inline_example)

    def test_daemon_pipeline_to_narrow_provider_preserves_30pct_dynamic_reserve_and_bucket_separation(self) -> None:
        from agent_voice_input.asr_providers import create_asr_provider
        from agent_voice_input.config import AsrConfig
        from agent_voice_input.daemon_pipeline import _Stage1State, _resolve_stage1_context, run_probe_route_request
        from agent_voice_input.hotwords import clear_hotwords_cache
        from agent_voice_input.refiner_core import NoopRefiner
        from agent_voice_input.session_model import SessionSnapshot
        from agent_voice_input.workspace_ctx import SessionMatch

        with tempfile.TemporaryDirectory() as td:
            clear_hotwords_cache()
            try:
                tmp = Path(td)
                app_home = tmp / "avi_home"
                hw_file = app_home / "hotwords" / "personal.txt"
                hw_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                # 80 short personal terms (6 chars each -> fits comfortably within Doubao's 500-char cap)
                personal_80 = [f"P{i:03d}x" for i in range(80)]
                hw_file.write_text("\n".join(personal_80) + "\n", encoding="utf-8")

                dynamic_20 = [f"D{i:03d}y" for i in range(20)]

                class _DynamicStubTracker(SessionTracker):
                    def __init__(self, snap_to_return: SessionSnapshot | None, ws_hw: list[str]) -> None:
                        super().__init__(
                            home_dir=tmp / "home",
                            runtime_dir=tmp / "rt",
                            proc_root=tmp / "empty_proc",
                            env={"HOME": str(tmp / "home"), "AGENT_VOICE_INPUT_HOME": str(app_home)},
                        )
                        self._fixed_snap = snap_to_return
                        self._ws_hw = list(ws_hw)

                    def sync_session(self, **kw: object) -> SessionSnapshot | None:
                        del kw
                        return self._fixed_snap

                    def build_workspace_hotwords(self, cwd: str) -> list[str]:
                        del cwd
                        return list(self._ws_hw)

                snap_20 = SessionSnapshot(
                    match=SessionMatch(cli="codex", session_id="s-dyn", jsonl_path=str(tmp / "s.jsonl"), cwd=str(tmp)),
                    clean_turns=(("user", "讨论动态词"),),
                    generation=1,
                    git_status="",
                    hotwords=tuple(dynamic_20),
                    byte_offset=10,
                )

                env_base = {
                    "HOME": str(tmp / "home"),
                    "AGENT_VOICE_INPUT_HOME": str(app_home),
                    "DOUBAO_SPEECH_API_KEY": "db-key-" + ("a" * 16),
                    "OPENAI_API_KEY": "sk-oai-" + ("b" * 16),
                }

                # 1. Doubao (50-term narrow window) through run_pipeline_once -> _resolve_stage1_context -> _coerce_context -> project_stage1_hotwords
                db_reqs: list[HttpRequest] = []

                def db_tx(req: HttpRequest) -> HttpResponse:
                    db_reqs.append(req)
                    return HttpResponse(
                        200,
                        {"content-type": "application/json", "x-api-status-code": "20000000"},
                        json.dumps({"result": {"text": "ok"}}).encode("utf-8"),
                    )

                cfg_db = Config(asr=AsrConfig(provider="doubao", doubao_mode="flash"), refiner=RefinerConfig(provider="off"))
                db_prov = create_asr_provider(cfg_db, resolve_credentials(cfg_db, env_base), env=env_base, transport=db_tx)
                tr_snap = _DynamicStubTracker(snap_20, [])
                res_db = run_pipeline_once(
                    _voiced_wav(),
                    cfg=cfg_db,
                    tracker=tr_snap,
                    asr_provider=db_prov,
                    refiner=NoopRefiner(),
                    origin_window=ForegroundWindow(10, "WindowsTerminal.exe", "codex"),
                    mode="agent",
                    dry_run=True,
                    env=env_base,
                )
                self.assertTrue(res_db.ok)
                db_payload = json.loads(db_reqs[-1].body.decode("utf-8"))
                db_corpus = json.loads(db_payload["request"]["corpus"]["context"])
                db_words = [item["word"] for item in db_corpus["hotwords"]]
                self.assertEqual(len(db_words), 50)
                db_dyn_kept = [w for w in db_words if w in dynamic_20]
                db_per_kept = [w for w in db_words if w in personal_80]
                self.assertGreaterEqual(len(db_dyn_kept), 15, f"Doubao 30% dynamic reserve flattened: {db_words}")
                self.assertEqual(len(db_per_kept), 35)

                # 2. OpenAI gpt-transcribe keywords[] (50-term narrow window) through run_pipeline_once
                oai_reqs: list[HttpRequest] = []

                def oai_tx(req: HttpRequest) -> HttpResponse:
                    oai_reqs.append(req)
                    return HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"text": "ok"}).encode("utf-8"),
                    )

                cfg_oai = Config(asr=AsrConfig(provider="openai", model="gpt-transcribe"), refiner=RefinerConfig(provider="off"))
                oai_prov = create_asr_provider(cfg_oai, resolve_credentials(cfg_oai, env_base), env=env_base, transport=oai_tx)
                res_oai = run_pipeline_once(
                    _voiced_wav(),
                    cfg=cfg_oai,
                    tracker=tr_snap,
                    asr_provider=oai_prov,
                    refiner=NoopRefiner(),
                    origin_window=ForegroundWindow(10, "WindowsTerminal.exe", "codex"),
                    mode="agent",
                    dry_run=True,
                    env=env_base,
                )
                self.assertTrue(res_oai.ok)
                oai_body = oai_reqs[-1].body.decode("utf-8", errors="ignore")
                oai_kws = [
                    seg.split("\r\n--", 1)[0]
                    for seg in oai_body.split('name="keywords[]"\r\n\r\n')[1:]
                ]
                self.assertEqual(len(oai_kws), 50)
                oai_dyn_kept = [w for w in oai_kws if w in dynamic_20]
                self.assertGreaterEqual(len(oai_dyn_kept), 15, f"OpenAI keywords 30% dynamic reserve flattened: {oai_kws}")

                # 3. Sessionless workspace dynamic hotwords MUST land in dynamic_hotwords (NEVER personal_hotwords!)
                ws_dir = tmp / "my_project"
                ws_dir.mkdir()
                ws_only = ["WsDynAlpha", "WsDynBeta"]
                tr_ws = _DynamicStubTracker(None, ws_only)
                st_ws = _Stage1State(t_total0=time.monotonic())
                ws_ctx = _resolve_stage1_context(
                    st_ws,
                    cfg=cfg_oai,
                    env=env_base,
                    tracker=tr_ws,
                    platform=None,
                    origin_window=ForegroundWindow(11, "WindowsTerminal.exe", "bash", cwd=str(ws_dir)),
                    window_title_override=None,
                    audio_source="live",
                    explicit_mode="agent",
                    cancel_check=None,
                )
                self.assertTrue(ws_ctx.hotwords_bucketed)
                self.assertNotIn("WsDynAlpha", ws_ctx.personal_hotwords)
                self.assertNotIn("WsDynBeta", ws_ctx.personal_hotwords)
                self.assertIn("WsDynAlpha", ws_ctx.dynamic_hotwords)
                self.assertIn("WsDynBeta", ws_ctx.dynamic_hotwords)

                # 4. probe_route exposes personal_hotword_count (equals hotword_count in general mode)
                probe_gen = run_probe_route_request(
                    {"process": "Safari", "title": "Mail", "bundle_id": "com.apple.Safari"},
                    cfg=cfg_oai,
                    env=env_base,
                    probe_tracker=tr_ws,
                    platform=_FakePlatform(),
                    known_cwds_snap=(),
                    cancel_fn=lambda: False,
                )
                self.assertEqual(probe_gen["mode"], "general")
                self.assertEqual(probe_gen["personal_hotword_count"], 80)
                self.assertEqual(probe_gen["hotword_count"], 80)
            finally:
                clear_hotwords_cache()

    def test_daemon_status_hotwords_whitelist_never_leaks_terms_or_dropped_text(self) -> None:
        from agent_voice_input.control_ipc import build_daemon_status_response
        from agent_voice_input.hotwords import clear_hotwords_cache
        from agent_voice_input.hotwords_budget import summarize_stage2_hotwords_budget

        with tempfile.TemporaryDirectory() as td:
            clear_hotwords_cache()
            try:
                tmp = Path(td)
                app_home = tmp / "avi_home"
                hw_file = app_home / "hotwords" / "personal.txt"
                hw_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                # 355 short terms with unique secret markers + 1 ambiguous alias warning -> triggers dropped & warnings_count
                lines = [
                    "SecretAlpha001 <- 共享别名",
                    "SecretBeta002 <- 共享别名",
                    *[f"Sec{i:03d}" for i in range(3, 356)],
                ]
                hw_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

                env_st = {"HOME": str(tmp / "home"), "AGENT_VOICE_INPUT_HOME": str(app_home)}
                rt = tmp / "rt"
                rt.mkdir(mode=0o700)
                cfg = Config(refiner=RefinerConfig(provider="off"))
                daemon = VoiceInputDaemon(
                    cfg,
                    env=env_st,
                    runtime_dir=rt,
                    platform=_FakePlatform(),
                    asr_provider=_FakeAsr("ok"),
                    refiner=create_refiner(cfg),
                    tracker=_isolated_tracker(rt),
                )
                try:
                    st_resp = daemon.handle_control({"cmd": "status"})
                    self.assertTrue(st_resp["ok"])
                    hw_info = st_resp.get("hotwords")
                    self.assertIsInstance(hw_info, dict)
                    assert isinstance(hw_info, dict)
                    self.assertEqual(hw_info["total"], 355)
                    self.assertEqual(hw_info["kept"], 350)
                    self.assertEqual(hw_info["dropped_count"], 5)
                    self.assertNotIn("stage2_kept", hw_info)
                    self.assertNotIn("stage2_dropped", hw_info)
                    self.assertGreaterEqual(hw_info["warnings_count"], 1)
                    for k, v in hw_info.items():
                        self.assertIsInstance(v, int, f"non-int status hotwords value {k}={v!r}")
                        self.assertNotIsInstance(v, bool)
                    raw_json = json.dumps(st_resp, ensure_ascii=False)
                    self.assertNotIn("SecretAlpha001", raw_json)
                    self.assertNotIn("SecretBeta002", raw_json)
                    self.assertNotIn("Sec003", raw_json)
                    self.assertNotIn("共享别名", raw_json)
                    self.assertNotIn('"dropped":', raw_json)
                finally:
                    daemon.close()

                # Direct defense-in-depth check: even if someone passes summary.as_dict() (which contains dropped terms),
                # build_daemon_status_response strictly whitelists integer counters and strips all term strings!
                dirty_summary = summarize_stage2_hotwords_budget(hw_file, env=env_st).as_dict()
                self.assertTrue(dirty_summary["dropped"])
                safe_resp = build_daemon_status_response(
                    runtime_dir=rt,
                    req={},
                    build_id="test",
                    state="idle",
                    seq_id=0,
                    pending_count=0,
                    active_pipeline={"asr": {"provider": "dashscope"}},
                    resolved_refiner_provider="off",
                    shim_ok=True,
                    shim_error="",
                    last_result={},
                    remote_hosts=None,
                    mem_recent_results=(),
                    hotwords=dirty_summary,
                )
                safe_json = json.dumps(safe_resp, ensure_ascii=False)
                self.assertNotIn("Sec003", safe_json)
                self.assertNotIn("SecretAlpha", safe_json)
                self.assertNotIn('"dropped":', safe_json)
                self.assertEqual(safe_resp["hotwords"]["dropped_count"], 5)
                self.assertEqual(safe_resp["hotwords"]["total"], 355)
                self.assertEqual(safe_resp["hotwords"]["kept"], 350)
                self.assertNotIn("stage2_kept", safe_resp["hotwords"])
                self.assertNotIn("stage2_dropped", safe_resp["hotwords"])
            finally:
                clear_hotwords_cache()

    def test_multi_chunk_asr_child_token_fast_fail_and_bounded_convergence(self) -> None:
        from agent_voice_input.cancel import CancelToken

        two_chunk_wav = pack_pcm16_mono_wav([3500, -3500] * 12000 + [0] * 6400 + [3500, -3500] * 12000)

        # 1. Deterministic Barrier + Event race: chunk 1 fails -> batch child token abort hook
        # immediately wakes blocked chunk 0, raises chunk 1's error, and NEVER cancels parent_tok.
        parent_tok = CancelToken()
        both_started = threading.Barrier(2, timeout=2.0)
        chunk0_aborted = threading.Event()
        seen_batch_tokens: list[CancelToken] = []
        idx_lock = threading.Lock()
        call_counter = [0]

        class _SiblingHookAbortAsr(BaseAsrProvider):
            provider_name = "openai"

            def __init__(self) -> None:
                pass

            def transcribe(
                self,
                wav_bytes: bytes,
                context: AsrContext | None = None,
                *,
                is_cancelled: object = None,
                cancel_token: CancelToken | None = None,
                **_kw: object,
            ) -> AsrResult:
                del wav_bytes, context, is_cancelled
                assert cancel_token is not None
                with idx_lock:
                    my_idx = call_counter[0]
                    call_counter[0] += 1
                    seen_batch_tokens.append(cancel_token)
                if my_idx == 0:
                    with cancel_token.on_cancel(chunk0_aborted.set):
                        both_started.wait()
                        woke = chunk0_aborted.wait(timeout=10.0)
                    if woke:
                        raise AsrError("HTTP request cancelled")
                    return AsrResult("late", "openai", "whisper-1", 10, False)
                both_started.wait()
                raise AsrError("HTTP 401 (unauthorized)")

        t0 = time.monotonic()
        with self.assertRaises(AsrError) as cm_fail:
            _transcribe_wav_chunks(
                two_chunk_wav,
                eff_asr=_SiblingHookAbortAsr(),
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=2.1,
                cancel_token=parent_tok,
            )
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertIn("HTTP 401 (unauthorized)", str(cm_fail.exception))
        self.assertTrue(chunk0_aborted.is_set(), "chunk 0 must be woken immediately via batch child token hook")
        self.assertEqual(len(seen_batch_tokens), 2)
        self.assertIs(seen_batch_tokens[0], seen_batch_tokens[1])
        self.assertIsNot(seen_batch_tokens[0], parent_tok)
        self.assertEqual(seen_batch_tokens[0].reason, "sibling_failed")
        self.assertFalse(parent_tok.is_cancelled(), "sibling failure MUST NOT cancel parent token")
        self.assertEqual(parent_tok.reason, "")
        self.assertEqual(len(parent_tok._hooks), 0, "child token hook must unlink from parent on exit")

        # 2. Bounded convergence even when a stubborn sibling ignores cancellation (no wait=True hang).
        from agent_voice_input.daemon_pipeline import _Stage1State

        stuck_barrier = threading.Barrier(2, timeout=2.0)
        release_stuck = threading.Event()
        stuck_exited = threading.Event()
        idx_lock2 = threading.Lock()
        call_counter2 = [0]

        class _StubbornSiblingAsr(BaseAsrProvider):
            provider_name = "openai"

            def __init__(self) -> None:
                pass

            def transcribe(
                self,
                wav_bytes: bytes,
                context: AsrContext | None = None,
                **_kw: object,
            ) -> AsrResult:
                del wav_bytes, context
                with idx_lock2:
                    my_idx = call_counter2[0]
                    call_counter2[0] += 1
                if my_idx == 0:
                    stuck_barrier.wait()
                    try:
                        release_stuck.wait(timeout=10.0)
                    finally:
                        stuck_exited.set()
                    return AsrResult("ignored", "openai", "whisper-1", 10, False)
                stuck_barrier.wait()
                raise AsrError("HTTP 500 boom")

        st_stubborn = _Stage1State(t_total0=time.monotonic())
        try:
            t1 = time.monotonic()
            with self.assertRaises(AsrError) as cm_stubborn:
                _transcribe_wav_chunks(
                    two_chunk_wav,
                    eff_asr=_StubbornSiblingAsr(),
                    asr_ctx=None,
                    floor_dbfs=-50.0,
                    max_chunk_sec=2.1,
                    cancel_token=parent_tok,
                    state_out=st_stubborn,
                )
            self.assertLess(time.monotonic() - t1, 2.0)
            self.assertIn("HTTP 500 boom", str(cm_stubborn.exception))
            self.assertFalse(parent_tok.is_cancelled())
            self.assertEqual(len(st_stubborn.asr_chunk_ms), 2)
            self.assertEqual(getattr(cm_stubborn.exception, "_asr_chunk_ms", ()), st_stubborn.asr_chunk_ms)
        finally:
            release_stuck.set()
            self.assertTrue(stuck_exited.wait(timeout=2.0))

        # 3. Parent cancel cascades through batch child token to wake all blocked chunks cleanly.
        outer_tok = CancelToken()
        all_blocked = threading.Barrier(3, timeout=2.0)
        woken_reasons: list[str] = []
        woken_lock = threading.Lock()

        class _OuterCancelAsr(BaseAsrProvider):
            provider_name = "openai"

            def __init__(self) -> None:
                pass

            def transcribe(
                self,
                wav_bytes: bytes,
                context: AsrContext | None = None,
                *,
                cancel_token: CancelToken | None = None,
                **_kw: object,
            ) -> AsrResult:
                del wav_bytes, context
                assert cancel_token is not None
                ev = threading.Event()
                with cancel_token.on_cancel(ev.set):
                    all_blocked.wait()
                    ev.wait(timeout=10.0)
                with woken_lock:
                    woken_reasons.append(cancel_token.reason)
                raise AsrError("HTTP request cancelled")

        def _trigger_outer_cancel() -> None:
            all_blocked.wait()
            outer_tok.cancel("user_cancelled")

        from agent_voice_input.cancel import OperationCancelled

        cancel_th = threading.Thread(target=_trigger_outer_cancel, daemon=True)
        cancel_th.start()
        try:
            t2 = time.monotonic()
            with self.assertRaises(OperationCancelled) as cm_oc:
                _transcribe_wav_chunks(
                    two_chunk_wav,
                    eff_asr=_OuterCancelAsr(),
                    asr_ctx=None,
                    floor_dbfs=-50.0,
                    max_chunk_sec=2.1,
                    cancel_token=outer_tok,
                )
            self.assertLess(time.monotonic() - t2, 1.0)
            self.assertEqual(cm_oc.exception.reason, "user_cancelled")
            self.assertEqual(woken_reasons, ["user_cancelled", "user_cancelled"])
        finally:
            cancel_th.join(timeout=2.0)

    def test_failed_asr_diag_records_real_asr_chunks_and_retries_across_daemon_and_cli(self) -> None:
        import io
        import math
        from agent_voice_input import cli as cli_mod
        from agent_voice_input.asr_base import AsrError, BaseAsrProvider
        from agent_voice_input.audio_proc import save_failed_audio
        from agent_voice_input.control_ipc import read_diag_history
        from agent_voice_input.daemon_pipeline import (
            _Stage1State,
            _transcribe_wav_chunks,
            build_pipeline_summary,
        )
        from agent_voice_input.http_retry import reset_rate_limit_pacers

        sr = 16000
        # 440 Hz tone (low ZCR << 0.32) passes live steady-noise gating cleanly
        tone_1s = [int(6000 * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(sr)]
        seg = tone_1s * 2  # 2.0s voiced
        pause = [0] * int(0.5 * sr)  # 0.5s silence
        three_chunk_wav = pack_pcm16_mono_wav(seg + pause + seg + pause + seg)
        single_chunk_wav = pack_pcm16_mono_wav(seg)

        # 1. Multi-chunk failure via _transcribe_wav_chunks deterministically aggregates exact retries (2 + 5 = 7)
        class _ChunkFail429Asr(BaseAsrProvider):
            provider_name = "openrouter"
            max_chunk_sec = 2.6

            def __init__(self) -> None:
                self._lk = threading.Lock()
                self._n = 0
                self._chunk1_done = threading.Event()
                self._chunk2_entered = threading.Event()

            def transcribe(
                self,
                wav_bytes: bytes,
                context: AsrContext | None = None,
                *,
                cancel_token: CancelToken | None = None,
                **_kw: object,
            ) -> AsrResult:
                del wav_bytes, context
                with self._lk:
                    self._n += 1
                    idx = self._n
                if idx == 1:
                    self._chunk2_entered.wait(timeout=10.0)
                    self._chunk1_done.set()
                    return AsrResult("第一段", "openrouter", "microsoft/mai-transcribe-2.5", 10, False, retries=2)
                if idx == 2:
                    self._chunk2_entered.set()
                    self._chunk1_done.wait(timeout=10.0)
                    raise AsrError(
                        "openrouter audio/transcriptions HTTP 429 (rate_limited)",
                        retry_kind="rate_limit",
                        retries_used=5,
                    )
                ev = threading.Event()
                if cancel_token is not None:
                    with cancel_token.on_cancel(ev.set):
                        ev.wait(timeout=10.0)
                raise AsrError("ASR request cancelled", retry_kind="never")

        st_multi = _Stage1State(t_total0=time.monotonic())
        with self.assertRaises(AsrError) as cm_multi:
            _transcribe_wav_chunks(
                three_chunk_wav,
                eff_asr=_ChunkFail429Asr(),
                asr_ctx=None,
                floor_dbfs=-50.0,
                max_chunk_sec=None,
                state_out=st_multi,
            )
        self.assertEqual(st_multi.asr_chunks, 3)
        self.assertEqual(len(st_multi.asr_chunk_secs), 3)
        self.assertEqual(st_multi.asr_retries, 7)
        self.assertEqual(getattr(cm_multi.exception, "_asr_chunks", 0), 3)
        self.assertEqual(getattr(cm_multi.exception, "_asr_retries", 0), 7)

        # 2. Daemon multi-chunk ASR failure writes exact asr_chunks, asr_chunk_secs, and asr_retries=7 to diag.jsonl
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rt = base / "rt"
            rt.mkdir(mode=0o700)
            home = base / "home"
            home.mkdir(mode=0o700)
            env = {
                "HOME": str(home),
                "AGENT_VOICE_INPUT_HOME": str(home / ".agent-voice-input"),
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                "OPENROUTER_API_KEY": "sk-or-test-" + ("x" * 16),
                "DISPLAY": ":99",
            }
            cfg = Config(refiner=RefinerConfig(provider="off"))
            plat = _FakePlatform(wav_bytes=three_chunk_wav, source="avfoundation")
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=plat,
                asr_provider=_ChunkFail429Asr(),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(base),
                paste_settle_sec=0.0,
            )
            try:
                daemon.handle_trigger("toggle")
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if daemon.state == "idle" and daemon.last_result:
                        break
                    time.sleep(0.02)
                hist = read_diag_history(rt, limit=5)
                self.assertEqual(len(hist), 1)
                rec = hist[0]
                self.assertFalse(rec["ok"])
                self.assertEqual(rec["asr_chunks"], 3)
                self.assertEqual(len(rec["asr_chunk_secs"]), 3)
                self.assertEqual(rec["asr_retries"], 7)
            finally:
                daemon.close()

            # 3. Single-chunk ASR failure in daemon writes asr_retries=5 (and omits bogus asr_chunks>1)
            class _SingleFail429Asr(BaseAsrProvider):
                provider_name = "openrouter"
                max_chunk_sec = 300.0

                def __init__(self) -> None:
                    pass

                def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
                    del wav_bytes, context
                    raise AsrError(
                        "openrouter audio/transcriptions HTTP 429 (rate_limited)",
                        retry_kind="rate_limit",
                        retries_used=5,
                    )

            rt2 = base / "rt2"
            rt2.mkdir(mode=0o700)
            plat2 = _FakePlatform(wav_bytes=single_chunk_wav, source="avfoundation")
            daemon2 = VoiceInputDaemon(
                cfg,
                env={**env, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt2)},
                runtime_dir=rt2,
                platform=plat2,
                asr_provider=_SingleFail429Asr(),
                refiner=create_refiner(cfg),
                tracker=_isolated_tracker(base),
                paste_settle_sec=0.0,
            )
            try:
                daemon2.handle_trigger("toggle")
                daemon2._last_trigger_ts = -1e9
                daemon2.handle_trigger("toggle")
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if daemon2.state == "idle" and daemon2.last_result:
                        break
                    time.sleep(0.02)
                hist2 = read_diag_history(rt2, limit=5)
                self.assertEqual(len(hist2), 1)
                self.assertFalse(hist2[0]["ok"])
                self.assertEqual(hist2[0]["asr_retries"], 5)
                self.assertNotIn("asr_chunks", hist2[0])
            finally:
                daemon2.close()

            # 4. CLI `retry` multi-chunk failure also writes exact asr_chunks=3 & asr_retries=7 into diag.jsonl
            rt3 = base / "rt3"
            rt3.mkdir(mode=0o700)
            saved_3 = save_failed_audio(three_chunk_wav, rt3, label="multi-fail")
            assert saved_3 is not None
            env3 = {**env, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt3)}
            err_buf = io.StringIO()
            with (
                unittest.mock.patch.dict(os.environ, _win_isolated_os_env(env3), clear=True),
                unittest.mock.patch("agent_voice_input.daemon.create_platform", return_value=_FakePlatform()),
                unittest.mock.patch("agent_voice_input.daemon_pipeline.create_asr_provider", return_value=_ChunkFail429Asr()),
                unittest.mock.patch("sys.stderr", err_buf),
            ):
                rc_fail = cli_mod.main(["retry", "--refiner", "off"])
            self.assertEqual(rc_fail, 1)
            hist3 = read_diag_history(rt3, limit=5)
            self.assertEqual(len(hist3), 1)
            self.assertFalse(hist3[0]["ok"])
            self.assertEqual(hist3[0]["asr_chunks"], 3)
            self.assertEqual(len(hist3[0]["asr_chunk_secs"]), 3)
            self.assertEqual(hist3[0]["asr_retries"], 7)

            # 5. Multi-chunk user cancel preserves completed chunk retries + OperationCancelled retries (2 + 1 = 3)
            from agent_voice_input.cancel import CancelToken, OperationCancelled

            cancel_tok = CancelToken()
            chunk1_finished = threading.Event()
            chunk2_waiting = threading.Event()
            chunk2_armed = threading.Event()

            class _ChunkCancelRetriesAsr(BaseAsrProvider):
                provider_name = "doubao"
                max_chunk_sec = 2.6

                def __init__(self) -> None:
                    self._lk = threading.Lock()
                    self._n = 0

                def transcribe(
                    self,
                    wav_bytes: bytes,
                    context: AsrContext | None = None,
                    *,
                    cancel_token: CancelToken | None = None,
                    **_kw: object,
                ) -> AsrResult:
                    del wav_bytes, context
                    with self._lk:
                        self._n += 1
                        idx = self._n
                    if idx == 1:
                        chunk2_waiting.wait(timeout=10.0)
                        chunk1_finished.set()
                        return AsrResult("第一段", "doubao", "bigmodel", 10, False, retries=2)
                    if idx == 2:
                        chunk2_waiting.set()
                        chunk1_finished.wait(timeout=10.0)
                        ev = threading.Event()
                        assert cancel_token is not None
                        with cancel_token.on_cancel(ev.set):
                            chunk2_armed.set()
                            ev.wait(timeout=10.0)
                        raise OperationCancelled("cancelled", retries_used=1)
                    ev = threading.Event()
                    if cancel_token is not None:
                        with cancel_token.on_cancel(ev.set):
                            ev.wait(timeout=10.0)
                    raise OperationCancelled("cancelled")

            def _cancel_after_chunk1() -> None:
                chunk1_finished.wait(timeout=10.0)
                chunk2_armed.wait(timeout=10.0)
                cancel_tok.cancel("cancelled")

            cancel_th = threading.Thread(target=_cancel_after_chunk1, daemon=True)
            cancel_th.start()
            st_cancel = _Stage1State(t_total0=time.monotonic())
            try:
                with self.assertRaises(OperationCancelled) as cm_can:
                    _transcribe_wav_chunks(
                        three_chunk_wav,
                        eff_asr=_ChunkCancelRetriesAsr(),
                        asr_ctx=None,
                        floor_dbfs=-50.0,
                        max_chunk_sec=None,
                        cancel_token=cancel_tok,
                        state_out=st_cancel,
                    )
            finally:
                cancel_th.join(timeout=10.0)
            self.assertEqual(st_cancel.asr_chunks, 3)
            self.assertEqual(len(st_cancel.asr_chunk_secs), 3)
            self.assertEqual(st_cancel.asr_retries, 3)
            self.assertEqual(cm_can.exception.retries_used, 3)
            reset_rate_limit_pacers()

    def test_platform_deliver_text_clipboard_only_across_macos_win_and_linux(self) -> None:
        from agent_voice_input.platform_linux import LinuxPlatform
        from agent_voice_input.platform_macos import MacOSPlatform
        from agent_voice_input.platform_wsl import WslPlatform

        win = ForegroundWindow(hwnd=123, process="Ghostty", title="shell")

        # 1. MacOSPlatform: clipboard_only writes persistently without Cmd+V or focus beep
        mac = MacOSPlatform(Config(), env={})
        mac_copied: list[str] = []
        mac_beeps: list[str] = []
        with (
            unittest.mock.patch.object(mac, "_shim_supports_paste_clip", return_value=False),
            unittest.mock.patch.object(mac, "_copy_to_clipboard", side_effect=lambda t: (mac_copied.append(t), True)[1]),
            unittest.mock.patch.object(mac, "beep", side_effect=mac_beeps.append),
            unittest.mock.patch.object(mac, "_query_paste_foreground_window", side_effect=AssertionError("must not probe fg")),
        ):
            out_mac = mac.deliver_text("hello mac", seq_id=1, origin_window=win, clipboard_only=True)
        self.assertEqual((out_mac.pasted, out_mac.clipboard, out_mac.reason, out_mac.used_clipboard_paste), (False, True, "clipboard_only", False))
        self.assertEqual(mac_copied, ["hello mac"])
        self.assertEqual(mac_beeps, [])

        # 2. WinShimPlatformBase (WslPlatform / WindowsPlatform): sends force_clipboard_only + suppress_beep directly
        wsl = WslPlatform(Config(), env={})
        seen_rpcs: list[dict[str, Any]] = []

        def _fake_rpc(req: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            seen_rpcs.append(dict(req))
            return {"ok": True, "clipboard": True, "pasted": False, "reason": "clipboard_only", "fg_process": "WindowsTerminal"}

        with unittest.mock.patch.object(wsl, "_dispatch_paste_rpc", side_effect=_fake_rpc):
            out_win = wsl.deliver_text("hello win", seq_id=2, origin_window=win, clipboard_only=True)
        self.assertEqual((out_win.pasted, out_win.clipboard, out_win.reason, out_win.used_clipboard_paste), (False, True, "clipboard_only", False))
        self.assertEqual(len(seen_rpcs), 1)
        self.assertTrue(seen_rpcs[0].get("force_clipboard_only"))
        self.assertTrue(seen_rpcs[0].get("suppress_beep"))

        # 3. LinuxPlatform: writes persistent clipboard directly without tmux/xdotool or focus beep
        lin = LinuxPlatform(Config(), env={"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"})
        lin_copied: list[str] = []
        lin_beeps: list[str] = []
        with (
            unittest.mock.patch.object(lin, "_write_persistent_clipboard", side_effect=lambda t, **_kw: (lin_copied.append(t), True)[1]),
            unittest.mock.patch.object(lin, "beep", side_effect=lin_beeps.append),
        ):
            out_lin = lin.deliver_text(
                "hello linux",
                seq_id=3,
                origin_window=ForegroundWindow(hwnd=456, process="kitty", tmux_pane="%1"),
                clipboard_only=True,
            )
        self.assertEqual((out_lin.pasted, out_lin.clipboard, out_lin.reason, out_lin.used_clipboard_paste), (False, True, "clipboard_only", False))
        self.assertEqual(lin_copied, ["hello linux"])
        self.assertEqual(lin_beeps, [])

    def test_state_transition_to_idle_publishes_last_result_and_main_hud_first(self) -> None:
        observed_idle: list[tuple[int, dict[str, Any] | None, bool, str]] = []

        class _StateSpyDaemon(VoiceInputDaemon):
            def __setattr__(self, name: str, value: Any) -> None:
                prev = self.__dict__.get("state") if name == "state" else None
                super().__setattr__(name, value)
                if name == "state" and value == "idle" and prev not in (None, "idle"):
                    lr = self.__dict__.get("last_result")
                    hud = self.__dict__.get("_last_main_hud")
                    observed_idle.append(
                        (
                            int(self.__dict__.get("seq_id") or 0),
                            dict(lr) if isinstance(lr, dict) else None,
                            bool(getattr(hud, "visible", False)),
                            str(getattr(hud, "state", "")),
                        )
                    )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            rt = tmp / "rt"
            rt.mkdir(mode=0o700)
            cfg = Config()
            cfg.refiner.provider = "off"
            cfg.audio.min_duration_ms = 50
            cfg.audio.min_voiced_ms = 20
            cfg.audio.min_rms = 0.001
            cfg.hotkey.debounce_ms = 0
            plat = _FakePlatform(paste_outcome=PasteOutcome(True, True, "ok", "WindowsTerminal"))
            asr = _FakeAsr("测试状态发布顺序")
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=tmp / "empty_proc", env={})
            daemon = _StateSpyDaemon(
                cfg,
                env={},
                runtime_dir=rt,
                platform=plat,
                asr_provider=asr,
                refiner=create_refiner(cfg),
                tracker=tracker,
                paste_settle_sec=0.0,
            )
            try:
                # Turn 1: pasted
                daemon.handle_trigger("toggle", plat.fg)
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.005)
                self.assertEqual(daemon.state, "idle")

                # Turn 2: copied (verifies last_result is already updated rather than stale turn 1)
                plat.paste_outcome = PasteOutcome(False, True, "focus_changed", "OtherApp")
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle", plat.fg)
                daemon._last_trigger_ts = -1e9
                daemon.handle_trigger("toggle")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and daemon.state != "idle":
                    time.sleep(0.005)
                self.assertEqual(daemon.state, "idle")
            finally:
                daemon.close()

        self.assertEqual(len(observed_idle), 2, observed_idle)
        seq1, lr1, vis1, hst1 = observed_idle[0]
        self.assertEqual(seq1, 1)
        self.assertIsNotNone(lr1)
        assert lr1 is not None
        self.assertEqual(lr1.get("seq_id"), 1)
        self.assertEqual(lr1.get("delivery_status"), "pasted")
        self.assertFalse(vis1)
        self.assertEqual(hst1, "")

        seq2, lr2, vis2, hst2 = observed_idle[1]
        self.assertEqual(seq2, 2)
        self.assertIsNotNone(lr2)
        assert lr2 is not None
        self.assertEqual(lr2.get("seq_id"), 2)
        self.assertEqual(lr2.get("delivery_status"), "copied")
        self.assertFalse(vis2)
        self.assertEqual(hst2, "")


class TestCopyLastSafetyNetAndLongDictationHint(unittest.TestCase):
    """Comprehensive offline coverage for pure-memory 5-slot copy-last, IPC, mailbox dedupe, CLI, and one-shot >=60s HUD hint."""

    @staticmethod
    def _voiced_wav(duration_sec: float = 0.5) -> bytes:
        n_samples = max(1600, int(16000 * duration_sec))
        # Simple voiced square-wave pattern (fast to construct even for >60s tests? Wait: keep AudioGate mocked for >=60s!)
        sample_pair = (6000).to_bytes(2, "little", signed=True) + (-6000).to_bytes(2, "little", signed=True)
        pcm = sample_pair * (n_samples // 2)
        return pack_pcm16_mono_wav(pcm)

    def test_recent_delivery_buffer_ring_256kib_and_secret_tombstones(self) -> None:
        from agent_voice_input.daemon_pipeline import (
            RECENT_DELIVERY_MAX_BYTES,
            RECENT_DELIVERY_MAXLEN,
            RecentDeliveryBuffer,
        )

        buf = RecentDeliveryBuffer()
        self.assertEqual(buf.maxlen, RECENT_DELIVERY_MAXLEN)
        self.assertEqual(buf.max_bytes, RECENT_DELIVERY_MAX_BYTES)
        self.assertEqual(buf.count(), 0)
        self.assertEqual(buf.recoverable_count(), 0)
        self.assertIsNone(buf.get(0))
        self.assertIsNone(buf.get(1))
        self.assertIsNone(buf.get(True))  # type: ignore[arg-type]
        self.assertIsNone(buf.record("   \n\t  ", seq_id=1))
        self.assertEqual(buf.count(), 0)

        # 1) 5-slot ring rotation: push 6 entries -> newest is #1, oldest (#1 original) evicted
        for i in range(1, 7):
            ent = buf.record(
                f"utterance-{i}",
                seq_id=i,
                ts=f"2026-12-29T13:00:0{i}+08:00",
                mode="agent" if i % 2 else "general",
                target_app="Ghostty" if i % 2 else "Grok Bot",
                delivery_status="pasted",
            )
            self.assertIsNotNone(ent)
            assert ent is not None
            self.assertTrue(ent.recoverable)
        self.assertEqual(buf.count(), 5)
        self.assertEqual(buf.recoverable_count(), 5)
        self.assertEqual([buf.get(idx).text for idx in range(1, 6)], [f"utterance-{n}" for n in (6, 5, 4, 3, 2)])  # type: ignore[union-attr]
        self.assertIsNone(buf.get(6))
        meta_list = buf.list_metadata()
        self.assertEqual(len(meta_list), 5)
        for m in meta_list:
            self.assertNotIn("text", m)
            self.assertTrue(m["recoverable"])
            self.assertFalse(m["redacted"])
            self.assertFalse(m["oversized"])

        # 2) Exact 256 KiB UTF-8 boundary: 262,144 bytes admitted; 262,145 bytes -> oversized tombstone (text="")
        exact_256k = "a" * RECENT_DELIVERY_MAX_BYTES
        ent_ok = buf.record(exact_256k, seq_id=10, mode="general", target_app="Notes", delivery_status="pasted")
        self.assertIsNotNone(ent_ok)
        assert ent_ok is not None
        self.assertTrue(ent_ok.recoverable)
        self.assertFalse(ent_ok.oversized)
        self.assertEqual(len(ent_ok.text.encode("utf-8")), RECENT_DELIVERY_MAX_BYTES)

        # Multi-byte UTF-8 > 256 KiB (each Chinese char is 3 bytes: 87382 * 3 = 262146 > 262144)
        over_256k_utf8 = "中" * ((RECENT_DELIVERY_MAX_BYTES // 3) + 1)
        self.assertGreater(len(over_256k_utf8.encode("utf-8")), RECENT_DELIVERY_MAX_BYTES)
        ent_over = buf.record(over_256k_utf8, seq_id=11, mode="general", target_app="Notes", delivery_status="pasted")
        self.assertIsNotNone(ent_over)
        assert ent_over is not None
        self.assertTrue(ent_over.oversized)
        self.assertFalse(ent_over.redacted)
        self.assertFalse(ent_over.recoverable)
        self.assertEqual(ent_over.text, "")
        self.assertEqual(ent_over.chars, len(over_256k_utf8))
        # Slot #1 is the oversized tombstone (never silently falls back to slot #2!)
        self.assertTrue(buf.get(1).oversized)  # type: ignore[union-attr]
        self.assertEqual(buf.get(2).seq_id, 10)  # type: ignore[union-attr]

        # 3) Whole-entry secret redaction -> redacted tombstone (text=""), plus exception fail-closed
        secret_tok = "sk-oai-" + ("7" * 16)
        ent_sec = buf.record(
            f"use api key {secret_tok} now",
            seq_id=12,
            mode="agent",
            target_app=f"App {secret_tok}",
            delivery_status="pasted",
            redact_fn=lambda s: s.replace(secret_tok, "[REDACTED]"),
        )
        self.assertIsNotNone(ent_sec)
        assert ent_sec is not None
        self.assertTrue(ent_sec.redacted)
        self.assertFalse(ent_sec.oversized)
        self.assertFalse(ent_sec.recoverable)
        self.assertEqual(ent_sec.text, "")
        self.assertEqual(ent_sec.target_app, "")
        self.assertEqual(buf.get(1).seq_id, 12)  # type: ignore[union-attr]

        def _boom_redact(_s: str) -> str:
            raise RuntimeError("redactor exploded")

        ent_err = buf.record(
            "ordinary looking text",
            seq_id=13,
            mode="general",
            target_app="Notes",
            delivery_status="pasted",
            redact_fn=_boom_redact,
        )
        self.assertIsNotNone(ent_err)
        assert ent_err is not None
        self.assertTrue(ent_err.redacted)
        self.assertEqual(ent_err.text, "")
        self.assertEqual(ent_err.target_app, "")
        self.assertFalse(ent_err.recoverable)
        # Only 2 of the 5 slots are recoverable now (#5 seq=6, #4 seq=10; #3 seq=11 over, #2 seq=12 red, #1 seq=13 red)
        self.assertEqual(buf.recoverable_count(), 2)

    def test_daemon_admission_exclusions_privacy_and_zero_disk_writes(self) -> None:
        from agent_voice_input.daemon import _QueuedUtterance
        from agent_voice_input.inline_hotwords import InlineHotwordOp, InlineHotwordParseResult
        from agent_voice_input.refiner_core import BaseRefiner

        wav = self._voiced_wav(0.5)
        cfg = Config()
        cfg.refiner.provider = "off"
        cfg.refiner.general_history.enabled = False
        cfg.audio.min_duration_ms = 50
        cfg.audio.min_voiced_ms = 20
        cfg.audio.min_rms = 0.001
        cfg.hotkey.debounce_ms = 0

        class _StubAsr(BaseAsrProvider):
            provider_name = "stub"

            def __init__(self) -> None:
                self.next_text = ""

            def transcribe(
                self,
                wav_bytes: bytes,
                context: object = None,
                **_kw: object,
            ) -> AsrResult:
                del wav_bytes, context, _kw
                return AsrResult(text=self.next_text, provider="stub", model="stub-asr", latency_ms=5)

        class _StubRefiner(BaseRefiner):
            def __init__(self) -> None:
                self.next_res: RefinerResult | None = None

            def refine(self, asr_res: AsrResult, *args: object, **kwargs: object) -> RefinerResult:
                del args, kwargs
                if self.next_res is not None:
                    return self.next_res
                return RefinerResult(text=asr_res.text, provider="stub", model="stub-ref", latency_ms=1)

        class _StubPlat:
            clipboard_paste_settle_sec = 0.0

            def __init__(self) -> None:
                self.fg = ForegroundWindow(hwnd=11, process="Grok Bot", title="Chat")
                self.next_outcome = PasteOutcome(True, True, "ok", "Grok Bot", used_clipboard_paste=True)
                self.delivered: list[tuple[str, bool]] = []
                self.huds: list[tuple[str, str, int]] = []

            def get_foreground_window(self) -> ForegroundWindow:
                return self.fg

            def deliver_text(self, text: str, seq_id: int, **kw: object) -> PasteOutcome:
                del seq_id
                self.delivered.append((text, bool(kw.get("clipboard_only", False))))
                return self.next_outcome

            def hud(self, state: str, text: str = "", duration_ms: int = 0, **_kw: object) -> None:
                self.huds.append((state, text, duration_ms))

            def beep(self, _kind: str) -> None:
                pass

            def close(self, **_kw: object) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            rt = root / "rt"
            home.mkdir(mode=0o700)
            rt.mkdir(mode=0o700)
            env_secret = "sk-oai-" + ("8" * 16)
            env_iso = {"HOME": str(home), "AGENT_VOICE_INPUT_HOME": str(home), "OPENAI_API_KEY": env_secret}
            asr = _StubAsr()
            ref = _StubRefiner()
            plat = _StubPlat()
            tracker = SessionTracker(home_dir=home, runtime_dir=rt, proc_root=root / "no_proc", env=env_iso)
            daemon = VoiceInputDaemon(
                cfg,
                env=env_iso,
                runtime_dir=rt,
                platform=plat,  # type: ignore[arg-type]
                asr_provider=asr,
                refiner=ref,
                tracker=tracker,
                paste_settle_sec=0.0,
            )
            try:
                seq = [0]

                def _run_one(
                    text: str,
                    *,
                    audio_source: str = "live",
                    no_paste: bool = False,
                    outcome: PasteOutcome | None = None,
                    win: ForegroundWindow | None = None,
                    ref_res: RefinerResult | None = None,
                    cancel_before: bool = False,
                ) -> int:
                    seq[0] += 1
                    cur_seq = seq[0]
                    asr.next_text = text
                    ref.next_res = ref_res
                    cfg.refiner.provider = "openai" if ref_res is not None else "off"
                    if outcome is not None:
                        plat.next_outcome = outcome
                    t = _QueuedUtterance(
                        seq_id=cur_seq,
                        raw_wav=wav,
                        audio_source=audio_source,
                        origin_win=win or plat.fg,
                        no_paste=no_paste,
                    )
                    if cancel_before:
                        t.cancel_token.cancel("cancelled")
                    with daemon._commit_cv:
                        daemon._pipeline_tasks.append(t)
                    daemon.run_utterance(t)
                    return cur_seq

                # 1) Admitted: general pasted (simulated clipboard)
                _run_one("hello general pasted", outcome=PasteOutcome(True, True, "ok", "Grok Bot", used_clipboard_paste=True))
                # 2) Admitted: agent clipboard fallback (focus_changed)
                _run_one(
                    "hello agent copied",
                    outcome=PasteOutcome(False, True, "focus_changed", "OtherApp", used_clipboard_paste=False),
                    win=ForegroundWindow(hwnd=22, process="Ghostty", title="codex"),
                )
                # 3) Admitted: real live daemon two-stage refined direct tmux delivery (pasted=True, clipboard=False)
                _run_one(
                    "hello direct tmux draft",
                    outcome=PasteOutcome(True, False, "tmux", "Ghostty", used_clipboard_paste=False),
                    win=ForegroundWindow(hwnd=22, process="Ghostty", title="codex", tmux_pane="%1"),
                    ref_res=RefinerResult(
                        text="hello direct tmux refined",
                        provider="openai",
                        model="gpt-test",
                        latency_ms=5,
                    ),
                )
                # 4) Excluded: dry_run (no_paste=True)
                _run_one("dry run excluded", no_paste=True)
                # 5) Excluded: delivery failed
                _run_one(
                    "delivery failed excluded",
                    outcome=PasteOutcome(False, False, "clipboard_failed", "Grok Bot", used_clipboard_paste=False),
                )
                # 6) Excluded: cancelled utterance
                _run_one("cancelled excluded", cancel_before=True)
                # 7) Excluded: pure inline hotword command
                _run_one(
                    "add KestrelDB to hotwords",
                    ref_res=RefinerResult(
                        text="",
                        provider="openai",
                        model="gpt-test",
                        latency_ms=5,
                        inline_hotwords=InlineHotwordParseResult(
                            kind="pure_command",
                            clean_body="",
                            ops=(InlineHotwordOp(op="add_term", term="KestrelDB"),),
                            had_sentinel=True,
                        ),
                    ),
                )
                # 8) Excluded: selftest_wav & probe_route
                wav_path = root / "selftest.wav"
                wav_path.write_bytes(wav)
                asr.next_text = "selftest secret prose should not enter copy last"
                cfg.refiner.provider = "off"
                st_resp = daemon.handle_control(
                    {"cmd": "selftest_wav", "wav_path": str(wav_path), "deliver": False}
                )
                self.assertTrue(st_resp.get("ok"), st_resp)
                pr_resp = daemon.handle_control({"cmd": "probe_route", "title": "codex"})
                self.assertTrue(pr_resp.get("ok"), pr_resp)

                # 9) Deferred auto-paste callback MUST NOT re-add or reorder entries
                daemon._on_deferred_pasted_after(2, ForegroundWindow(hwnd=22, process="Ghostty", title="codex"))

                # 10) Admitted as redacted tombstone: contains env secret
                _run_one(
                    f"deploy with {env_secret} please",
                    outcome=PasteOutcome(True, True, "ok", "Grok Bot", used_clipboard_paste=True),
                )

                # Inspect buffer via copy_last --list
                list_resp = daemon.handle_control({"cmd": "copy_last", "list_only": True})
                self.assertTrue(list_resp["ok"])
                self.assertEqual(list_resp["count"], 4)
                self.assertEqual(list_resp["recoverable_count"], 3)
                items = list_resp["items"]
                # Slot #1 is the redacted tombstone (seq 10)
                self.assertTrue(items[0]["redacted"])
                self.assertFalse(items[0]["recoverable"])
                self.assertNotIn("text", items[0])
                # Slots #2..#4 are seq 3, 2, 1 in reverse chronological order
                self.assertEqual([it["seq_id"] for it in items[1:]], [3, 2, 1])
                self.assertEqual(items[2]["target_app"], "Ghostty")
                self.assertEqual(items[2]["delivery_status"], "copied")

                # copy_last #1 refuses redacted tombstone (never silently falls back to #2!)
                r1 = daemon.handle_control({"cmd": "copy_last", "index": 1})
                self.assertFalse(r1["ok"])
                self.assertEqual(r1["error_code"], "redacted")
                self.assertNotIn(env_secret, json.dumps(r1))

                # copy_last --print 2..4 match exact delivered texts
                self.assertEqual(
                    daemon.handle_control({"cmd": "copy_last", "index": 2, "print_text": True})["text"],
                    "hello direct tmux refined",
                )
                self.assertEqual(
                    daemon.handle_control({"cmd": "copy_last", "index": 3, "print_text": True})["text"],
                    "hello agent copied",
                )
                self.assertEqual(
                    daemon.handle_control({"cmd": "copy_last", "index": 4, "print_text": True})["text"],
                    "hello general pasted",
                )

                # Zero speech text in status, status --history, diag.jsonl, and zero extra files in home/rt
                status_resp = daemon.handle_control({"cmd": "status", "history": 20})
                self.assertEqual(status_resp["recent_deliveries_count"], 3)
                status_blob = json.dumps(status_resp, ensure_ascii=False)
                for needle in ("hello general pasted", "hello agent copied", "hello direct tmux refined", env_secret):
                    self.assertNotIn(needle, status_blob)
                diag_path = rt / "diag.jsonl"
                if diag_path.is_file():
                    diag_blob = diag_path.read_text(encoding="utf-8")
                    for needle in ("hello general pasted", "hello agent copied", "hello direct tmux refined", env_secret):
                        self.assertNotIn(needle, diag_blob)
                # Ensure no copy-last persistence file was written anywhere under home or rt
                for p in (*home.rglob("*"), *rt.rglob("*")):
                    self.assertNotIn("copy_last", p.name.lower())
                    self.assertNotIn("recent_deliver", p.name.lower())
            finally:
                daemon.close()

    def test_copy_last_async_ipc_nonblocking_cancel_disconnect_and_mailbox_coordination(self) -> None:
        from agent_voice_input.control_ipc import ControlServer

        cfg = Config()
        cfg.refiner.provider = "off"
        cfg.delivery.deferred_paste_timeout_sec = 120

        enter_deliver = threading.Event()
        release_deliver = threading.Event()
        deliver_calls: list[dict[str, object]] = []

        class _BlockingClipboardPlatform:
            _deferred_platform_kind = "windows"
            clipboard_paste_settle_sec = 1.2

            def __init__(self) -> None:
                self.block_next = False
                self.next_outcome = PasteOutcome(
                    False,
                    True,
                    "clipboard_only",
                    "",
                    used_clipboard_paste=False,
                    shim_instance_id=1,
                    consumed_fallback_ids=(777,),
                )

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                origin_window: ForegroundWindow | None = None,
                suppress_beep: object = False,
                is_cancelled: object = None,
                before_clipboard_write: object = None,
                before_commit: object = None,
                clipboard_only: bool = False,
                deadline: float | None = None,
            ) -> PasteOutcome:
                del target_hwnd, origin_window
                if callable(before_clipboard_write):
                    before_clipboard_write()
                if self.block_next:
                    enter_deliver.set()
                    release_deliver.wait(timeout=5.0)
                if callable(is_cancelled) and is_cancelled():
                    return PasteOutcome(False, False, "cancelled", "")
                if callable(before_commit) and not before_commit():
                    return PasteOutcome(False, False, "cancelled", "")
                deliver_calls.append(
                    {
                        "text": text,
                        "seq_id": seq_id,
                        "clipboard_only": clipboard_only,
                        "suppress_beep": suppress_beep() if callable(suppress_beep) else suppress_beep,
                        "deadline": deadline,
                    }
                )
                return self.next_outcome

            deliver_text._accepts_deadline = True  # type: ignore[attr-defined]

            def deferred_paste_probe(self, *_args: object, **_kw: object) -> object:
                from agent_voice_input.platform_common import DeferredProbeResult

                return DeferredProbeResult(
                    hwnd=9999,
                    process="other.exe",
                    title="Other",
                    app_pid=9999,
                    key_down_count=1,
                    key_count_available=True,
                )

            def deferred_paste_deliver(self, *_args: object, **_kw: object) -> tuple[str, bool]:
                return ("retry_later", False)

            def close(self, **_kw: object) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            plat = _BlockingClipboardPlatform()
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,  # type: ignore[arg-type]
                asr_provider=unittest.mock.MagicMock(),
                refiner=create_refiner(cfg),
            )
            srv = ControlServer(rt, use_tcp=True)
            srv.start()
            daemon._ctrl_server = srv
            stop_srv = threading.Event()

            def _serve_loop() -> None:
                while not stop_srv.is_set():
                    try:
                        conn, _ = srv.accept()
                    except (TimeoutError, _socket_mod.timeout):
                        continue
                    except OSError:
                        break
                    daemon._handle_control_client(conn)

            srv_th = threading.Thread(target=_serve_loop, daemon=True)
            srv_th.start()

            def _tcp_rpc(payload: dict[str, object], timeout_sec: float = 5.0) -> dict[str, object]:
                req = {**payload, "auth_token": srv._token}
                with _socket_mod.create_connection(("127.0.0.1", srv.port), timeout=timeout_sec) as s:
                    s.settimeout(timeout_sec)
                    s.sendall((json.dumps(req) + "\n").encode("utf-8"))
                    buf = b""
                    while b"\n" not in buf:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        buf += chunk
                return json.loads(buf.decode("utf-8").strip())

            try:
                with daemon._lock:
                    daemon._recent_deliveries.record(
                        "recoverable alpha",
                        seq_id=11,
                        ts="2026-12-29T13:01:00+08:00",
                        mode="agent",
                        target_app="WindowsTerminal",
                        delivery_status="copied",
                    )
                    daemon._recent_deliveries.record(
                        "recoverable beta",
                        seq_id=12,
                        ts="2026-12-29T13:02:00+08:00",
                        mode="general",
                        target_app="Notes",
                        delivery_status="pasted",
                    )

                # 1) While copy_last clipboard write is blocked in deliver_text, status/cancel/list/print stay responsive
                #    and a second concurrent copy_last write fails fast with copy_last busy!
                plat.block_next = True
                first_res: list[dict[str, object]] = []
                th1 = threading.Thread(
                    target=lambda: first_res.append(_tcp_rpc({"cmd": "copy_last", "index": 1}, timeout_sec=5.0)),
                    daemon=True,
                )
                th1.start()
                self.assertTrue(enter_deliver.wait(timeout=3.0))

                t0 = time.monotonic()
                st_live = _tcp_rpc({"cmd": "status"}, timeout_sec=3.0)
                list_live = _tcp_rpc({"cmd": "copy_last", "list_only": True}, timeout_sec=3.0)
                print_live = _tcp_rpc({"cmd": "copy_last", "index": 2, "print_text": True}, timeout_sec=3.0)
                busy_live = _tcp_rpc({"cmd": "copy_last", "index": 2}, timeout_sec=3.0)
                self.assertLess(time.monotonic() - t0, 2.0)
                self.assertTrue(st_live["ok"])
                self.assertTrue(list_live["ok"])
                self.assertEqual(print_live["text"], "recoverable alpha")
                self.assertFalse(busy_live["ok"])
                self.assertEqual(busy_live["error_code"], "busy")

                release_deliver.set()
                th1.join(timeout=3.0)
                self.assertEqual(len(first_res), 1)
                self.assertTrue(first_res[0]["ok"])
                self.assertNotIn("text", first_res[0])
                self.assertEqual(len(deliver_calls), 1)
                self.assertEqual(deliver_calls[0]["text"], "recoverable beta")
                self.assertTrue(deliver_calls[0]["clipboard_only"])
                self.assertTrue(deliver_calls[0]["suppress_beep"])
                self.assertIsInstance(deliver_calls[0]["deadline"], float)

                # 2) Client disconnect while waiting on clipboard settle MUST abort cleanly with ZERO late clipboard writes!
                plat.block_next = False
                deliver_calls.clear()
                with daemon._lock:
                    daemon._clipboard_busy_until = daemon.clock_fn() + 10.0

                s_disc = _socket_mod.create_connection(("127.0.0.1", srv.port), timeout=3.0)
                try:
                    s_disc.sendall(
                        (json.dumps({"cmd": "copy_last", "index": 1, "auth_token": srv._token}) + "\n").encode("utf-8")
                    )
                    # Wait briefly so server enters _dispatch_control_async & settle wait, then close peer socket
                    dl_acq = time.monotonic() + 2.0
                    while time.monotonic() < dl_acq and not daemon._copy_last_lock.locked():
                        time.sleep(0.005)
                finally:
                    s_disc.close()

                # Server worker detects disconnect within ~50ms slices and releases _copy_last_lock without writing!
                dl_rel = time.monotonic() + 3.0
                while time.monotonic() < dl_rel and daemon._copy_last_lock.locked():
                    time.sleep(0.01)
                self.assertFalse(daemon._copy_last_lock.locked())
                self.assertEqual(deliver_calls, [], "disconnected client must never leave a late clipboard write")

                # 3) Client timeout_sec while settling MUST also abort cleanly with ZERO late clipboard writes!
                to_resp = _tcp_rpc({"cmd": "copy_last", "index": 1, "timeout_sec": 0.08}, timeout_sec=3.0)
                self.assertFalse(to_resp["ok"])
                self.assertEqual(to_resp["error_code"], "client_timeout")
                self.assertEqual(deliver_calls, [])

                # Clear busy settle window for mailbox tests
                with daemon._lock:
                    daemon._clipboard_busy_until = -1e9

                # 4) PendingDeliveryMailbox coordination:
                #    - clipboard=True -> forwards consumed_fallback_ids + cancels matching seq_id only
                #    - shim_paste_unconfirmed -> STILL cancels matching seq_id (anti-double-paste)
                #    - clipboard_failed -> PRESERVES mailbox slot
                win_a = ForegroundWindow(hwnd=101, process="WindowsTerminal.exe", title="codex [codex:#11111111]", pid=5001)
                win_b = ForegroundWindow(hwnd=202, process="WindowsTerminal.exe", title="claude [claude:#22222222]", pid=5002)
                win_c = ForegroundWindow(hwnd=303, process="WindowsTerminal.exe", title="agy [agy:#33333333]", pid=5003)

                self.assertTrue(
                    daemon._deferred_paste.enqueue(
                        origin_win=win_a, text="recoverable alpha", seq_id=11, fallback_id=501, shim_instance_id=1, timeout_sec=120
                    )
                )
                self.assertTrue(
                    daemon._deferred_paste.enqueue(
                        origin_win=win_b, text="recoverable beta", seq_id=12, fallback_id=502, shim_instance_id=1, timeout_sec=120
                    )
                )
                self.assertTrue(
                    daemon._deferred_paste.enqueue(
                        origin_win=win_c, text="other window", seq_id=99, fallback_id=777, shim_instance_id=1, timeout_sec=120
                    )
                )
                self.assertEqual(daemon._deferred_paste.pending_count(), 3)

                # 4a) Confirmed clipboard_failed for seq 12 -> preserves seq 12 (and others)
                plat.next_outcome = PasteOutcome(False, False, "clipboard_failed", "", used_clipboard_paste=False)
                r_fail = daemon.handle_control({"cmd": "copy_last", "index": 1})
                self.assertFalse(r_fail["ok"])
                self.assertEqual(r_fail["error_code"], "clipboard_failed")
                self.assertEqual(daemon._deferred_paste.pending_count(), 3)

                # 4b) Unconfirmed shim_paste_unconfirmed for seq 12 -> cancels seq 12, preserves seq 11 & 99!
                plat.next_outcome = PasteOutcome(False, False, "shim_paste_unconfirmed", "", used_clipboard_paste=False)
                r_unconf = daemon.handle_control({"cmd": "copy_last", "index": 1})
                self.assertFalse(r_unconf["ok"])
                self.assertEqual(r_unconf["error_code"], "shim_paste_unconfirmed")
                self.assertEqual(daemon._deferred_paste.pending_count(), 2)
                self.assertFalse(daemon._deferred_paste.has_live_items(daemon._deferred_paste.resolve_target_key(win_b)))
                self.assertTrue(daemon._deferred_paste.has_live_items(daemon._deferred_paste.resolve_target_key(win_a)))

                # 4c) Confirmed clipboard=True for seq 11 with consumed_fallback_ids=(777,) ->
                #     cancels seq 11 (reason=copy_last) AND revokes seq 99 (fallback_id=777)!
                plat.next_outcome = PasteOutcome(
                    False,
                    True,
                    "clipboard_only",
                    "",
                    used_clipboard_paste=False,
                    shim_instance_id=1,
                    consumed_fallback_ids=(777,),
                )
                r_ok = daemon.handle_control({"cmd": "copy_last", "index": 2})
                self.assertTrue(r_ok["ok"])
                self.assertEqual(daemon._deferred_paste.pending_count(), 0)
            finally:
                stop_srv.set()
                srv.close()
                srv_th.join(timeout=3.0)
                daemon.close()

    def test_one_shot_long_dictation_copy_last_hud_hint(self) -> None:
        from agent_voice_input.audio_proc import AudioGateResult
        from agent_voice_input.daemon import _QueuedUtterance
        from agent_voice_input.daemon_pipeline import _Stage1State
        from agent_voice_input.hud import (
            DONE_COPY_LAST_HINT_COPY,
            LONG_DICTATION_COPY_LAST_HINT_DURATION_MS,
        )
        from agent_voice_input.inline_hotwords import InlineHotwordApplyResult

        class _HudSpyPlat:
            clipboard_paste_settle_sec = 0.0

            def __init__(self) -> None:
                self.huds: list[tuple[str, str, int]] = []

            def hud(self, state: str, text: str = "", duration_ms: int = 0, **_kw: object) -> None:
                self.huds.append((state, text, duration_ms))

            def beep(self, _kind: str) -> None:
                pass

            def close(self, **_kw: object) -> None:
                pass

        for lang_code, expected_hint in (("zh", DONE_COPY_LAST_HINT_COPY[0]), ("en", DONE_COPY_LAST_HINT_COPY[1])):
            with self.subTest(lang=lang_code), tempfile.TemporaryDirectory() as td:
                cfg = Config()
                cfg.refiner.provider = "off"
                cfg.ui.language = lang_code
                plat = _HudSpyPlat()
                now = [100.0]
                daemon = VoiceInputDaemon(
                    cfg,
                    env={"HOME": td},
                    runtime_dir=Path(td) / "rt",
                    platform=plat,  # type: ignore[arg-type]
                    asr_provider=unittest.mock.MagicMock(),
                    refiner=create_refiner(cfg),
                    clock_fn=lambda: now[0],
                    sleep_fn=lambda _: None,
                )
                try:
                    seq = [0]

                    def _publish(
                        *,
                        dur_sec: float,
                        hud_st: str = "done",
                        used_clip: bool = True,
                        recoverable: bool = True,
                        inline_apply: InlineHotwordApplyResult | None = None,
                        rec_active: bool = False,
                        center_protected: bool = False,
                    ) -> list[tuple[str, str, int]]:
                        seq[0] += 1
                        plat.huds.clear()
                        daemon._recording_active = rec_active
                        daemon._active_center_toast_until = (now[0] + 10.0) if center_protected else 0.0
                        t = _QueuedUtterance(seq_id=seq[0], raw_wav=b"", audio_source="live", origin_win=ForegroundWindow())
                        st = _Stage1State(
                            t_total0=now[0],
                            gate=AudioGateResult(
                                passed=True,
                                reason="ok",
                                wav_bytes=b"",
                                duration_sec=dur_sec,
                                voiced_sec=min(dur_sec, 10.0),
                                rms_dbfs=-20.0,
                                gain_db=0.0,
                            ),
                            inline_hotwords_apply=inline_apply,
                            used_clipboard_paste=used_clip,
                            recent_delivery_recoverable=recoverable,
                        )
                        summary = {"seq_id": seq[0], "ok": True, "raw_audio_sec": dur_sec, "pasted": hud_st == "done"}
                        daemon._publish_utterance_outcome(t, st, (summary, hud_st, 0, ""))
                        daemon._recording_active = False
                        daemon._active_center_toast_until = 0.0
                        return list(plat.huds)

                    # Negative cases MUST NOT fire and MUST NOT consume the one-shot flag:
                    # 1) < 60s
                    self.assertEqual(_publish(dur_sec=59.9), [("done", "", 0)])
                    self.assertFalse(daemon._long_dictation_copy_last_hint_shown)
                    # 2) Direct paste (used_clipboard_paste=False)
                    self.assertEqual(_publish(dur_sec=75.0, used_clip=False), [("done", "", 0)])
                    self.assertFalse(daemon._long_dictation_copy_last_hint_shown)
                    # 3) Tombstone (redacted or oversized -> recoverable=False)
                    self.assertEqual(_publish(dur_sec=75.0, recoverable=False), [("done", "", 0)])
                    self.assertFalse(daemon._long_dictation_copy_last_hint_shown)
                    # 4) Higher-priority HUD states (copied, refiner_fallback, partial_asr)
                    _publish(dur_sec=75.0, hud_st="copied")
                    _publish(dur_sec=75.0, hud_st="refiner_fallback")
                    _publish(dur_sec=75.0, hud_st="partial_asr")
                    self.assertFalse(daemon._long_dictation_copy_last_hint_shown)
                    # 5) Active recording or center alert or inline hotword toast
                    _publish(dur_sec=75.0, rec_active=True)
                    _publish(dur_sec=75.0, center_protected=True)
                    _publish(
                        dur_sec=75.0,
                        inline_apply=InlineHotwordApplyResult(
                            applied=True,
                            changed=True,
                            dry_run=False,
                            toast_text="✓ 已加入热词",
                        ),
                    )
                    self.assertFalse(daemon._long_dictation_copy_last_hint_shown)

                    # First qualifying >=60s recoverable simulated paste fires ONCE with 4000ms bilingual copy!
                    first_huds = _publish(dur_sec=60.0, used_clip=True, recoverable=True)
                    self.assertEqual(first_huds, [("done", expected_hint, LONG_DICTATION_COPY_LAST_HINT_DURATION_MS)])
                    self.assertTrue(daemon._long_dictation_copy_last_hint_shown)

                    # Second >=60s qualifying utterance reverts to standard default "done" (never repeats in same run)
                    second_huds = _publish(dur_sec=120.0, used_clip=True, recoverable=True)
                    self.assertEqual(second_huds, [("done", "", 0)])
                finally:
                    daemon.close()

    def test_cli_copy_last_retry_empty_guidance_status_count_and_help_adjacency(self) -> None:
        import io
        from agent_voice_input import cli as cli_mod

        # 1) --help places copy-last right next to retry
        help_text = cli_mod._build_parser().format_help()
        self.assertIn("retry", help_text)
        self.assertIn("copy-last", help_text)
        self.assertLess(help_text.index("retry"), help_text.index("copy-last"))

        # 2) Argument validation (exit 2) & CLI modes — strictly isolated from real host HOME/.env
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            env_patch = _win_isolated_os_env(
                {
                    "HOME": td,
                    "AGENT_VOICE_INPUT_HOME": td,
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                }
            )

            for bad_argv in (
                ["copy-last", "0"],
                ["copy-last", "-2"],
                ["copy-last", "2", "-n", "2"],
                ["copy-last", "2", "--list"],
            ):
                buf_err = io.StringIO()
                with (
                    unittest.mock.patch.dict(os.environ, env_patch, clear=True),
                    contextlib.redirect_stderr(buf_err),
                ):
                    rc = cli_mod.main(bad_argv)
                self.assertEqual(rc, 2, f"argv={bad_argv} stderr={buf_err.getvalue()!r}")

            def _run_cli(argv: list[str], mock_side_effect: object) -> tuple[int, str, str]:
                out_s, err_s = io.StringIO(), io.StringIO()
                with (
                    unittest.mock.patch.dict(os.environ, env_patch, clear=True),
                    unittest.mock.patch(
                        "agent_voice_input.control_ipc.send_control_command",
                        side_effect=mock_side_effect if isinstance(mock_side_effect, Exception) else None,
                        return_value=None if isinstance(mock_side_effect, Exception) else mock_side_effect,
                    ) as m_send,
                    contextlib.redirect_stdout(out_s),
                    contextlib.redirect_stderr(err_s),
                ):
                    rc = cli_mod.main(argv)
                self._last_cli_mock = m_send
                return rc, out_s.getvalue(), err_s.getvalue()

            # 3a) Default clipboard copy: never prints prose, prints metadata
            rc, out, err = _run_cli(
                ["copy-last"],
                {
                    "ok": True,
                    "mode": "clipboard",
                    "clipboard": True,
                    "entry": {
                        "index": 1,
                        "seq_id": 7,
                        "ts": "2026-12-29T13:05:12+08:00",
                        "chars": 281,
                        "mode": "general",
                        "target_app": "Grok Bot",
                        "delivery_status": "pasted",
                        "redacted": False,
                        "oversized": False,
                        "recoverable": True,
                    },
                    "count": 2,
                },
            )
            self.assertEqual(rc, 0, err)
            self.assertIn("Copied #1 to clipboard", out)
            self.assertIn("281 chars", out)
            self.assertIn("Grok Bot", out)
            self.assertEqual(self._last_cli_mock.call_args.args[1], {"cmd": "copy_last", "index": 1})

            # 3b) Positional N and -n N
            rc, out, _ = _run_cli(
                ["copy-last", "2"],
                {"ok": True, "mode": "clipboard", "clipboard": True, "entry": {"index": 2, "chars": 42, "ts": ""}, "count": 2},
            )
            self.assertEqual(rc, 0)
            self.assertEqual(self._last_cli_mock.call_args.args[1], {"cmd": "copy_last", "index": 2})

            rc, out, _ = _run_cli(
                ["copy-last", "-n", "3"],
                {"ok": True, "mode": "clipboard", "clipboard": True, "entry": {"index": 3, "chars": 15, "ts": ""}, "count": 3},
            )
            self.assertEqual(rc, 0)
            self.assertEqual(self._last_cli_mock.call_args.args[1], {"cmd": "copy_last", "index": 3})

            # 3c) --list (populated and empty)
            rc, out, _ = _run_cli(
                ["copy-last", "--list"],
                {
                    "ok": True,
                    "mode": "list",
                    "count": 3,
                    "recoverable_count": 1,
                    "items": [
                        {"index": 1, "ts": "2026-12-29T13:05:12+08:00", "chars": 120, "mode": "general", "target_app": "Grok Bot", "delivery_status": "pasted", "redacted": False, "oversized": False},
                        {"index": 2, "ts": "2026-12-29T13:04:00+08:00", "chars": 40, "mode": "agent", "target_app": "Ghostty", "delivery_status": "pasted", "redacted": True, "oversized": False},
                        {"index": 3, "ts": "2026-12-29T13:03:00+08:00", "chars": 300000, "mode": "general", "target_app": "Notes", "delivery_status": "copied", "redacted": False, "oversized": True},
                    ],
                },
            )
            self.assertEqual(rc, 0)
            self.assertIn("1. [2026-12-29 13:05:12] 120 chars | general | Grok Bot | pasted", out)
            self.assertIn("[redacted]", out)
            self.assertIn("[oversized >256 KiB]", out)

            rc, out, _ = _run_cli(["copy-last", "--list"], {"ok": True, "mode": "list", "count": 0, "items": []})
            self.assertEqual(rc, 0)
            self.assertIn("[archive]", out)

            # 3d) --print outputs raw text cleanly to stdout
            rc, out, _ = _run_cli(
                ["copy-last", "--print", "2"],
                {"ok": True, "mode": "print", "text": "exact rescued text", "entry": {"index": 2}, "count": 2},
            )
            self.assertEqual(rc, 0)
            self.assertEqual(out, "exact rescued text\n")
            self.assertEqual(
                self._last_cli_mock.call_args.args[1],
                {"cmd": "copy_last", "index": 2, "print_text": True},
            )

            # 3e) Error codes + timeout + daemon stopped
            for code, expect_sub in (
                ("empty", "[archive]"),
                ("out_of_range", "copy-last --list"),
                ("redacted", "secrets"),
                ("oversized", "256 KiB"),
                ("busy", "in progress"),
                ("shim_paste_unconfirmed", "copy-last --print"),
                ("clipboard_failed", "clipboard write failed"),
            ):
                rc, _, err = _run_cli(
                    ["copy-last", "2"],
                    {"ok": False, "error_code": code, "error": f"clipboard write failed ({code})", "count": 1},
                )
                self.assertEqual(rc, 1, code)
                self.assertIn(expect_sub, err, code)

            rc, _, err = _run_cli(["copy-last"], TimeoutError("timed out"))
            self.assertEqual(rc, 1)
            self.assertIn("timed out", err)

            rc, _, err = _run_cli(["copy-last"], RuntimeError("daemon socket not found"))
            self.assertEqual(rc, 1)
            self.assertIn("not running", err)
            self.assertIn("[archive]", err)

            # 4) retry --list and bare retry when failed/ is empty point to copy-last
            out_rlist, err_rlist = io.StringIO(), io.StringIO()
            with (
                unittest.mock.patch.dict(os.environ, env_patch, clear=True),
                contextlib.redirect_stdout(out_rlist),
                contextlib.redirect_stderr(err_rlist),
            ):
                rc_rl = cli_mod.main(["retry", "--list"])
            self.assertEqual(rc_rl, 0)
            self.assertIn("copy-last", out_rlist.getvalue())

            out_rbare, err_rbare = io.StringIO(), io.StringIO()
            with (
                unittest.mock.patch.dict(os.environ, env_patch, clear=True),
                contextlib.redirect_stdout(out_rbare),
                contextlib.redirect_stderr(err_rbare),
            ):
                rc_rb = cli_mod.main(["retry"])
            self.assertEqual(rc_rb, 1)
            self.assertIn("copy-last", err_rbare.getvalue())

            # 5) Human-readable status shows pure count Recovery row (zero text) and hides when 0
            lines_with = cli_mod._format_status_human(
                {
                    "ok": True,
                    "pid": 1234,
                    "state": "idle",
                    "version": __version__,
                    "recent_deliveries_count": 3,
                }
            )
            joined_with = "\n".join(lines_with)
            self.assertIn("Recovery", joined_with)
            self.assertIn("3 recent delivery(s) in memory", joined_with)
            self.assertIn("agent-voice-input copy-last", joined_with)

            lines_zero = cli_mod._format_status_human(
                {
                    "ok": True,
                    "pid": 1234,
                    "state": "idle",
                    "version": __version__,
                    "recent_deliveries_count": 0,
                }
            )
            self.assertNotIn("Recovery", "\n".join(lines_zero))

    def test_recent_delivery_buffer_lone_utf16_surrogate_normalizes_without_dropping_slot(self) -> None:
        from agent_voice_input.daemon_pipeline import RecentDeliveryBuffer

        buf = RecentDeliveryBuffer(maxlen=5, max_bytes=64)
        e1 = buf.record("earlier clean", seq_id=1, mode="general", target_app="Notes", delivery_status="pasted")
        self.assertIsNotNone(e1)

        # Lone UTF-16 surrogate in body and target_app MUST NOT raise UnicodeEncodeError or lose slot #1.
        e2 = buf.record(
            "hi\ud800world",
            seq_id=2,
            mode="general",
            target_app="App\ud800Name",
            delivery_status="pasted",
        )
        self.assertIsNotNone(e2)
        assert e2 is not None
        self.assertTrue(e2.recoverable)
        self.assertEqual(e2.text, "hi?world")
        self.assertEqual(e2.chars, len("hi?world"))
        self.assertEqual(e2.target_app, "App?Name")
        self.assertEqual(buf.count(), 2)
        self.assertEqual(buf.get(1).seq_id, 2)  # type: ignore[union-attr]
        self.assertEqual(buf.get(2).seq_id, 1)  # type: ignore[union-attr]
        # Encodes cleanly to UTF-8 for IPC serialization.
        self.assertEqual(e2.text.encode("utf-8"), b"hi?world")

        # Oversized check uses replaced UTF-8 byte count (1 byte per '?' -> 65 > 64).
        e3 = buf.record("\ud800" * 65, seq_id=3, mode="general", target_app="Notes", delivery_status="pasted")
        self.assertIsNotNone(e3)
        assert e3 is not None
        self.assertTrue(e3.oversized)
        self.assertFalse(e3.recoverable)
        self.assertEqual(e3.text, "")
        self.assertEqual(buf.get(1).seq_id, 3)  # type: ignore[union-attr]

        # Surrogate mixed with secret still redacts whole entry.
        secret_tok = "sk-oai-" + ("9" * 16)
        e4 = buf.record(
            f"tok \ud800 {secret_tok}",
            seq_id=4,
            mode="agent",
            target_app="Ghostty",
            delivery_status="pasted",
            redact_fn=lambda s: s.replace(secret_tok, "[REDACTED]"),
        )
        self.assertIsNotNone(e4)
        assert e4 is not None
        self.assertTrue(e4.redacted)
        self.assertEqual(e4.text, "")
        self.assertEqual(buf.get(1).seq_id, 4)  # type: ignore[union-attr]

    def test_copy_last_deadline_propagation_and_three_platform_clipboard_only_clamping(self) -> None:
        import subprocess
        from agent_voice_input import platform_linux
        from agent_voice_input.platform_macos import MacOSPlatform
        from agent_voice_input.platform_wsl import WslPlatform

        # 1) Daemon deducts 0.25s safety margin and forwards deadline=eff_deadline to deliver_text
        seen_deadlines: list[float | None] = []

        class _DeadlineSpyPlat:
            clipboard_paste_settle_sec = 0.0

            def deliver_text(
                self,
                text: str,
                seq_id: int,
                target_hwnd: int = 0,
                *,
                origin_window: ForegroundWindow | None = None,
                suppress_beep: object = False,
                is_cancelled: object = None,
                before_clipboard_write: object = None,
                before_commit: object = None,
                clipboard_only: bool = False,
                deadline: float | None = None,
            ) -> PasteOutcome:
                del text, seq_id, target_hwnd, origin_window, suppress_beep, is_cancelled, before_clipboard_write
                self.assert_true = clipboard_only
                seen_deadlines.append(deadline)
                if callable(before_commit) and not before_commit():
                    return PasteOutcome(False, False, "cancelled", "")
                return PasteOutcome(False, True, "clipboard_only", "", used_clipboard_paste=False)

            deliver_text._accepts_deadline = True  # type: ignore[attr-defined]

            def close(self, **_kw: object) -> None:
                pass

        cfg = Config()
        cfg.refiner.provider = "off"
        with tempfile.TemporaryDirectory() as td:
            plat_spy = _DeadlineSpyPlat()
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=Path(td) / "rt",
                platform=plat_spy,  # type: ignore[arg-type]
                asr_provider=unittest.mock.MagicMock(),
                refiner=create_refiner(cfg),
            )
            try:
                with daemon._lock:
                    daemon._recent_deliveries.record(
                        "deadline check text",
                        seq_id=1,
                        mode="general",
                        target_app="Notes",
                        delivery_status="pasted",
                    )
                t_before = time.monotonic()
                resp = daemon.handle_control({"cmd": "copy_last", "index": 1, "timeout_sec": 4.0})
                self.assertTrue(resp["ok"], resp)
                self.assertEqual(len(seen_deadlines), 1)
                dl = seen_deadlines[0]
                assert dl is not None
                # Server deducted ~0.25s margin from 4.0s client budget -> ~3.75s remaining (strictly < 3.95s)
                rem_passed = dl - t_before
                self.assertGreater(rem_passed, 3.0)
                self.assertLess(rem_passed, 3.95)

                # Already-expired deadline passed directly into _execute_copy_last aborts without writing
                seen_deadlines.clear()
                resp_exp = daemon._execute_copy_last(
                    {"cmd": "copy_last", "index": 1},
                    deadline=time.monotonic() - 0.5,
                )
                self.assertFalse(resp_exp["ok"])
                self.assertEqual(resp_exp["error_code"], "client_timeout")
                self.assertEqual(seen_deadlines, [])
            finally:
                daemon.close()

        # 2) macOS deliver_text(clipboard_only=True, deadline=...) clamps shim deadline_ms/timeout,
        #    short-circuits <=0.4s budget, blocks expired deadlines, and clamps pbcopy fallback.
        mac = MacOSPlatform(Config(), env={})
        mac_rpcs: list[tuple[dict[str, Any], float, float | None]] = []

        def _fake_mac_rpc(
            payload: dict[str, Any],
            *,
            timeout_sec: float = 5.0,
            allow_retry: bool = False,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ) -> dict[str, Any]:
            del allow_retry, raise_not_sent
            mac_rpcs.append((dict(payload), float(timeout_sec), deadline))
            return {"ok": True, "pasted": False, "clipboard": True, "reason": "clipboard_only"}

        with (
            unittest.mock.patch.object(mac, "_shim_supports_paste_clip", return_value=True),
            unittest.mock.patch.object(mac, "_shim_rpc", side_effect=_fake_mac_rpc),
        ):
            # 2a) 1.5s budget clamps deadline_ms well below default 2800ms and timeout_sec <= 1.5s
            dl_mac = time.monotonic() + 1.5
            out_mac_ok = mac.deliver_text("mac clamped", seq_id=1, clipboard_only=True, deadline=dl_mac)
            self.assertTrue(out_mac_ok.clipboard)
            self.assertEqual(out_mac_ok.reason, "clipboard_only")
            self.assertEqual(len(mac_rpcs), 1)
            req_mac, to_mac, passed_dl = mac_rpcs[0]
            self.assertEqual(passed_dl, dl_mac)
            self.assertLessEqual(to_mac, 1.55)
            self.assertLessEqual(int(req_mac["deadline_ms"]), 1200)
            self.assertGreaterEqual(int(req_mac["deadline_ms"]), 200)

            # 2b) <= 0.4s remaining budget short-circuits in _copy_via_shim_clip without sending RPC
            mac_rpcs.clear()
            out_mac_tight = mac.deliver_text(
                "mac tight", seq_id=2, clipboard_only=True, deadline=time.monotonic() + 0.25
            )
            self.assertFalse(out_mac_tight.clipboard)
            self.assertEqual(out_mac_tight.reason, "paste_not_sent")
            self.assertEqual(mac_rpcs, [])

            # 2c) Expired deadline refuses write BEFORE commit and sends zero RPC
            commit_called = [False]
            out_mac_exp = mac.deliver_text(
                "mac expired",
                seq_id=3,
                clipboard_only=True,
                deadline=time.monotonic() - 0.1,
                before_commit=lambda: (commit_called.__setitem__(0, True) or True),
            )
            self.assertFalse(out_mac_exp.clipboard)
            self.assertEqual(out_mac_exp.reason, "paste_deadline_exceeded")
            self.assertFalse(commit_called[0])
            self.assertEqual(mac_rpcs, [])

        # 2d) macOS non-shim pbcopy fallback clamps subprocess timeout and refuses expired deadline
        pb_timeouts: list[float] = []

        def _fake_pbcopy_run(_cmd: object, **kw: Any) -> subprocess.CompletedProcess[str]:
            pb_timeouts.append(float(kw["timeout"]))
            return subprocess.CompletedProcess(["pbcopy"], 0, "", "")

        with (
            unittest.mock.patch.object(mac, "_shim_supports_paste_clip", return_value=False),
            unittest.mock.patch.object(mac, "_which", return_value="/usr/bin/pbcopy"),
            unittest.mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_pbcopy_run),
        ):
            out_pb_ok = mac.deliver_text(
                "pb clamped", seq_id=4, clipboard_only=True, deadline=time.monotonic() + 0.6
            )
            self.assertTrue(out_pb_ok.clipboard)
            self.assertEqual(len(pb_timeouts), 1)
            self.assertLessEqual(pb_timeouts[0], 0.65)
            pb_timeouts.clear()
            # Deadline expires during settle wait -> pbcopy never spawned
            dl_pb_exp = [time.monotonic() + 0.05]

            def _slow_settle() -> None:
                time.sleep(0.08)

            out_pb_exp = mac.deliver_text(
                "pb expired",
                seq_id=5,
                clipboard_only=True,
                deadline=dl_pb_exp[0],
                before_clipboard_write=_slow_settle,
            )
            self.assertFalse(out_pb_exp.clipboard)
            self.assertEqual(out_pb_exp.reason, "paste_deadline_exceeded")
            self.assertEqual(pb_timeouts, [])

        # 3) Windows/WSL2 deliver_text(clipboard_only=True, deadline=...) pre-runs _ensure_shim
        #    before _confirm_commit(), recomputes deadline_ms & timeout_sec from remaining budget,
        #    and refuses to commit/dispatch when budget is exhausted or _ensure_shim fails.
        wsl = WslPlatform(Config(), env={})
        wsl_rpcs: list[tuple[dict[str, Any], float, float | None, bool]] = []

        def _fake_wsl_rpc(
            req: dict[str, Any],
            timeout_sec: float = 5.0,
            *,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ) -> dict[str, Any]:
            wsl_rpcs.append((dict(req), float(timeout_sec), deadline, bool(raise_not_sent)))
            return {"ok": True, "pasted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "WT"}

        with (
            unittest.mock.patch.object(wsl, "_ensure_shim", return_value=True) as m_ensure_ok,
            unittest.mock.patch.object(wsl, "_dispatch_paste_rpc", side_effect=_fake_wsl_rpc),
        ):
            dl_win = time.monotonic() + 1.5
            out_win_ok = wsl.deliver_text("win clamped", seq_id=10, clipboard_only=True, deadline=dl_win)
            self.assertTrue(out_win_ok.clipboard)
            self.assertEqual(m_ensure_ok.call_count, 1)
            self.assertEqual(m_ensure_ok.call_args.kwargs.get("deadline"), dl_win)
            self.assertEqual(len(wsl_rpcs), 1)
            req_w, to_w, dl_w, rns_w = wsl_rpcs[0]
            self.assertEqual(dl_w, dl_win)
            self.assertTrue(rns_w)
            self.assertLessEqual(to_w, 1.55)
            self.assertLessEqual(int(req_w["deadline_ms"]), 1250)
            self.assertGreaterEqual(int(req_w["deadline_ms"]), 200)

            # Tight budget (< 0.50s -> native_deadline_ms < 200) refuses BEFORE _ensure_shim & commit
            wsl_rpcs.clear()
            m_ensure_ok.reset_mock()
            tight_committed = [False]
            out_win_tight = wsl.deliver_text(
                "win tight",
                seq_id=11,
                clipboard_only=True,
                deadline=time.monotonic() + 0.35,
                before_commit=lambda: (tight_committed.__setitem__(0, True) or True),
            )
            self.assertFalse(out_win_tight.clipboard)
            self.assertEqual(out_win_tight.reason, "paste_deadline_exceeded")
            self.assertFalse(tight_committed[0])
            self.assertEqual(m_ensure_ok.call_count, 0)
            self.assertEqual(wsl_rpcs, [])

            # Already-expired deadline refuses BEFORE _ensure_shim & commit and sends zero RPC
            win_committed = [False]
            out_win_exp = wsl.deliver_text(
                "win expired",
                seq_id=12,
                clipboard_only=True,
                deadline=time.monotonic() - 0.1,
                before_commit=lambda: (win_committed.__setitem__(0, True) or True),
            )
            self.assertFalse(out_win_exp.clipboard)
            self.assertEqual(out_win_exp.reason, "paste_deadline_exceeded")
            self.assertFalse(win_committed[0])
            self.assertEqual(m_ensure_ok.call_count, 0)
            self.assertEqual(wsl_rpcs, [])

        # 3b) _ensure_shim blocks and consumes remaining budget -> _confirm_commit NOT called,
        #     _dispatch_paste_rpc NOT called, returns paste_deadline_exceeded.
        fake_mono = [1000.0]

        def _fake_monotonic() -> float:
            return fake_mono[0]

        with (
            unittest.mock.patch("agent_voice_input.platform_win_shim.time.monotonic", side_effect=_fake_monotonic),
            unittest.mock.patch.object(wsl, "_dispatch_paste_rpc", side_effect=_fake_wsl_rpc),
        ):
            # Case i: _ensure_shim returns True after leaving < 200ms native budget (0.35s total left)
            wsl_rpcs.clear()
            commit_called_i = [False]

            def _ensure_drains_to_tight(*, deadline: float | None = None, **_kw: Any) -> bool:
                self.assertEqual(deadline, 1002.0)
                fake_mono[0] = 1001.65  # 0.35s remaining -> 50ms native < 200ms
                return True

            with unittest.mock.patch.object(wsl, "_ensure_shim", side_effect=_ensure_drains_to_tight):
                out_drain_ok = wsl.deliver_text(
                    "win ensure tight",
                    seq_id=13,
                    clipboard_only=True,
                    deadline=1002.0,
                    before_commit=lambda: (commit_called_i.__setitem__(0, True) or True),
                )
            self.assertFalse(out_drain_ok.clipboard)
            self.assertEqual(out_drain_ok.reason, "paste_deadline_exceeded")
            self.assertFalse(commit_called_i[0])
            self.assertEqual(wsl_rpcs, [])

            # Case ii: _ensure_shim stalls until deadline and returns False -> paste_deadline_exceeded
            fake_mono[0] = 1010.0
            commit_called_ii = [False]

            def _ensure_times_out(*, deadline: float | None = None, **_kw: Any) -> bool:
                fake_mono[0] = float(deadline or 0.0)
                return False

            with unittest.mock.patch.object(wsl, "_ensure_shim", side_effect=_ensure_times_out):
                out_drain_to = wsl.deliver_text(
                    "win ensure timeout",
                    seq_id=14,
                    clipboard_only=True,
                    deadline=1012.0,
                    before_commit=lambda: (commit_called_ii.__setitem__(0, True) or True),
                )
            self.assertFalse(out_drain_to.clipboard)
            self.assertEqual(out_drain_to.reason, "paste_deadline_exceeded")
            self.assertFalse(commit_called_ii[0])
            self.assertEqual(wsl_rpcs, [])

            # Case iii: _ensure_shim fails before deadline (None / RuntimeError) -> clipboard_failed;
            #           or cancelled during _ensure_shim -> cancelled (both False & True return paths).
            for fail_side_effect in (lambda **_kw: None, RuntimeError("shim closed")):
                fake_mono[0] = 1020.0
                commit_called_f = [False]
                with unittest.mock.patch.object(wsl, "_ensure_shim", side_effect=fail_side_effect):
                    out_fail = wsl.deliver_text(
                        "win ensure fail",
                        seq_id=15,
                        clipboard_only=True,
                        deadline=1022.0,
                        before_commit=lambda: (commit_called_f.__setitem__(0, True) or True),
                    )
                self.assertFalse(out_fail.clipboard)
                self.assertEqual(out_fail.reason, "clipboard_failed")
                self.assertFalse(commit_called_f[0])
                self.assertEqual(wsl_rpcs, [])

            for ensure_ret in (False, True):
                fake_mono[0] = 1030.0
                cancel_flag = [False]
                commit_called_c = [False]

                def _ensure_then_cancel(*, deadline: float | None = None, _ret: bool = ensure_ret, **_kw: Any) -> bool:
                    del deadline
                    fake_mono[0] += 0.2
                    cancel_flag[0] = True
                    return _ret

                with unittest.mock.patch.object(wsl, "_ensure_shim", side_effect=_ensure_then_cancel):
                    out_canc = wsl.deliver_text(
                        "win ensure cancelled",
                        seq_id=16,
                        clipboard_only=True,
                        deadline=1032.0,
                        is_cancelled=lambda: cancel_flag[0],
                        before_commit=lambda: (commit_called_c.__setitem__(0, True) or True),
                    )
                self.assertFalse(out_canc.clipboard)
                self.assertEqual(out_canc.reason, "cancelled")
                self.assertFalse(commit_called_c[0])
                self.assertEqual(wsl_rpcs, [])

            # 3c) _ensure_shim takes 1.0s out of 2.5s budget -> ordering is ensure -> commit -> rpc,
            #     and native_deadline_ms / timeout_sec are recomputed from post-ensure remaining 1.5s!
            fake_mono[0] = 1040.0
            win_events: list[str] = []
            wsl_rpcs.clear()

            def _ensure_takes_1s(*, deadline: float | None = None, **_kw: Any) -> bool:
                win_events.append(f"ensure:{deadline}")
                fake_mono[0] += 1.0  # 2.5s -> 1.5s left -> native_deadline_ms = (1.5 - 0.3) * 1000 = 1200
                return True

            def _win_spy_commit() -> bool:
                win_events.append("commit")
                return True

            def _win_spy_rpc(
                req: dict[str, Any],
                timeout_sec: float = 5.0,
                *,
                deadline: float | None = None,
                raise_not_sent: bool = False,
            ) -> dict[str, Any]:
                win_events.append("rpc")
                return _fake_wsl_rpc(req, timeout_sec=timeout_sec, deadline=deadline, raise_not_sent=raise_not_sent)

            with (
                unittest.mock.patch.object(wsl, "_ensure_shim", side_effect=_ensure_takes_1s),
                unittest.mock.patch.object(wsl, "_dispatch_paste_rpc", side_effect=_win_spy_rpc),
            ):
                out_recalc = wsl.deliver_text(
                    "win recalc after 1s ensure",
                    seq_id=17,
                    clipboard_only=True,
                    deadline=1042.5,
                    before_commit=_win_spy_commit,
                )
            self.assertTrue(out_recalc.clipboard)
            self.assertEqual(out_recalc.reason, "clipboard_only")
            self.assertEqual(win_events, ["ensure:1042.5", "commit", "rpc"])
            self.assertEqual(len(wsl_rpcs), 1)
            req_rc, to_rc, dl_rc, rns_rc = wsl_rpcs[0]
            self.assertEqual(dl_rc, 1042.5)
            self.assertTrue(rns_rc)
            self.assertAlmostEqual(to_rc, 1.5, places=6)
            self.assertEqual(int(req_rc["deadline_ms"]), 1200)

            # 3d) If before_commit itself consumes remaining budget below 200ms native, refuse RPC
            fake_mono[0] = 1050.0
            wsl_rpcs.clear()

            def _slow_commit_consumes_budget() -> bool:
                fake_mono[0] = 1051.7  # 0.3s remaining -> 0ms native < 200ms
                return True

            with unittest.mock.patch.object(wsl, "_ensure_shim", return_value=True):
                out_post_commit_to = wsl.deliver_text(
                    "win slow commit",
                    seq_id=18,
                    clipboard_only=True,
                    deadline=1052.0,
                    before_commit=_slow_commit_consumes_budget,
                )
            self.assertFalse(out_post_commit_to.clipboard)
            self.assertEqual(out_post_commit_to.reason, "paste_deadline_exceeded")
            self.assertEqual(wsl_rpcs, [])

        # 4) Linux X11: _wait_x11_restore_inflight runs strictly BEFORE _confirm_commit() without
        #    destroying pending timer/gen/backup; _cancel_pending_x11_restore runs only AFTER
        #    _confirm_commit() returns True; unsettled/expired/cancelled waits abort safely and
        #    preserve armed restore state; xclip/wl-copy timeouts are clamped by deadline.
        lin_x11 = platform_linux.LinuxPlatform(
            Config(), env={"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}
        )
        try:
            # 4a) Ordering + clamped xclip timeout
            events_x11: list[str] = []
            xclip_timeouts: list[float] = []

            def _spy_wait_inflight(*, deadline: float | None = None, **_kw: Any) -> bool:
                events_x11.append(f"wait_inflight:{deadline is not None}")
                return True

            def _spy_cancel_restore(*, deadline: float | None = None, **_kw: Any) -> tuple[bool, bool]:
                events_x11.append(f"cancel_restore:{deadline is not None}")
                return True, False

            def _spy_commit() -> bool:
                events_x11.append("commit")
                return True

            def _spy_fork_safe(cmd: object, payload: bytes, *, env: object, timeout_sec: float) -> bool:
                del cmd, payload, env
                events_x11.append("write_proc")
                xclip_timeouts.append(float(timeout_sec))
                return True

            with (
                unittest.mock.patch.object(lin_x11, "_wait_x11_restore_inflight", side_effect=_spy_wait_inflight),
                unittest.mock.patch.object(lin_x11, "_cancel_pending_x11_restore", side_effect=_spy_cancel_restore),
                unittest.mock.patch.object(lin_x11, "_which", return_value="/usr/bin/xclip"),
                unittest.mock.patch(
                    "agent_voice_input.platform_linux._write_clipboard_fork_safe",
                    side_effect=_spy_fork_safe,
                ),
            ):
                out_lx_ok = lin_x11.deliver_text(
                    "linux x11 clamped",
                    seq_id=20,
                    clipboard_only=True,
                    deadline=time.monotonic() + 0.45,
                    before_commit=_spy_commit,
                )
            self.assertTrue(out_lx_ok.clipboard)
            self.assertEqual(out_lx_ok.reason, "clipboard_only")
            self.assertEqual(
                events_x11,
                ["wait_inflight:True", "commit", "cancel_restore:True", "write_proc"],
            )
            self.assertEqual(len(xclip_timeouts), 1)
            self.assertLessEqual(xclip_timeouts[0], 0.5)

            # 4b) Armed X11 restore timer is preserved intact when _confirm_commit() returns False,
            #     and the preserved timer/generation still restores the user's clipboard!
            restored_writes: list[tuple[bytes, str]] = []

            def _track_restore_write(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
                del deadline, cap_sec
                restored_writes.append((data, target))
                return True

            with (
                unittest.mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 5.0),
                unittest.mock.patch.object(lin_x11, "_write_x11_clipboard_bytes", side_effect=_track_restore_write),
                unittest.mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    return_value=b"prev speech",
                ),
                unittest.mock.patch(
                    "agent_voice_input.platform_linux._write_clipboard_fork_safe",
                    side_effect=AssertionError("xclip must NOT write when before_commit returns False"),
                ),
            ):
                lin_x11._arm_x11_clipboard_restore(
                    xclip_bin="/usr/bin/xclip",
                    text_bytes=b"prev speech",
                    backup=("UTF8_STRING", b"original user clip"),
                )
                try:
                    gen_before = lin_x11._clip_restore_gen
                    tmr_before = lin_x11._clip_restore_timer
                    backup_before = lin_x11._clip_restore_backup
                    self.assertIsNotNone(tmr_before)
                    out_lx_abort = lin_x11.deliver_text(
                        "linux x11 commit rejected",
                        seq_id=201,
                        clipboard_only=True,
                        deadline=time.monotonic() + 1.0,
                        before_commit=lambda: False,
                    )
                    self.assertFalse(out_lx_abort.clipboard)
                    self.assertEqual(out_lx_abort.reason, "cancelled")
                    self.assertEqual(lin_x11._clip_restore_gen, gen_before)
                    self.assertIs(lin_x11._clip_restore_timer, tmr_before)
                    assert tmr_before is not None
                    self.assertFalse(tmr_before.finished.is_set())
                    self.assertTrue(lin_x11._clip_restore_pending)
                    self.assertEqual(lin_x11._clip_restore_backup, backup_before)
                    # Invoke the armed timer callback directly to verify preserved state restores cleanly.
                    lin_x11._run_x11_restore_timer(gen_before)
                    self.assertEqual(restored_writes, [(b"original user clip", "UTF8_STRING")])
                finally:
                    lin_x11._cancel_pending_x11_restore()

            # 4c) In-flight X11 restore stalls past deadline OR is cancelled during wait ->
            #     _wait_x11_restore_inflight returns False WITHOUT bumping _clip_restore_gen or
            #     clearing _clip_restore_backup, before_commit is NEVER called, xclip NEVER runs!
            for mode in ("timeout", "cancelled"):
                x11_commit_called = [False]
                cancel_x11 = [False]
                orig_cv_wait = lin_x11._clip_restore_cv.wait

                def _cancel_on_wait(timeout: float | None = None) -> bool:
                    del timeout
                    cancel_x11[0] = True
                    return False

                wait_cm = (
                    unittest.mock.patch.object(lin_x11._clip_restore_cv, "wait", side_effect=_cancel_on_wait)
                    if mode == "cancelled"
                    else contextlib.nullcontext()
                )
                with (
                    wait_cm,
                    unittest.mock.patch.object(lin_x11, "_which", return_value="/usr/bin/xclip"),
                    unittest.mock.patch(
                        "agent_voice_input.platform_linux._write_clipboard_fork_safe",
                        side_effect=AssertionError("xclip must NOT run when X11 restore wait aborts"),
                    ),
                ):
                    with lin_x11._clip_restore_cv:
                        lin_x11._clip_restore_inflight = True
                        lin_x11._clip_restore_backup = ("UTF8_STRING", b"kept backup")
                        gen_snap = lin_x11._clip_restore_gen
                    try:
                        out_lx_stall = lin_x11.deliver_text(
                            f"linux x11 {mode}",
                            seq_id=21,
                            clipboard_only=True,
                            deadline=time.monotonic() + (0.06 if mode == "timeout" else 5.0),
                            is_cancelled=lambda: cancel_x11[0],
                            before_commit=lambda: (x11_commit_called.__setitem__(0, True) or True),
                        )
                        self.assertEqual(lin_x11._clip_restore_gen, gen_snap)
                        self.assertEqual(lin_x11._clip_restore_backup, ("UTF8_STRING", b"kept backup"))
                    finally:
                        del orig_cv_wait
                        with lin_x11._clip_restore_cv:
                            lin_x11._clip_restore_inflight = False
                            lin_x11._clip_restore_backup = None
                            lin_x11._clip_restore_cv.notify_all()
                self.assertFalse(out_lx_stall.clipboard)
                self.assertEqual(
                    out_lx_stall.reason,
                    "paste_deadline_exceeded" if mode == "timeout" else "cancelled",
                )
                self.assertFalse(x11_commit_called[0])

            # 4d) Already-expired deadline on Linux returns paste_deadline_exceeded with zero writes
            with unittest.mock.patch(
                "agent_voice_input.platform_linux._write_clipboard_fork_safe",
                side_effect=AssertionError("expired Linux clipboard_only must never write"),
            ):
                out_lx_exp = lin_x11.deliver_text(
                    "linux expired",
                    seq_id=22,
                    clipboard_only=True,
                    deadline=time.monotonic() - 0.1,
                )
            self.assertFalse(out_lx_exp.clipboard)
            self.assertEqual(out_lx_exp.reason, "paste_deadline_exceeded")
        finally:
            lin_x11.close()

        # 5) Linux Wayland: wl-copy timeout clamped by passed deadline
        from agent_voice_input.linux_env import LinuxSession

        lin_wl = platform_linux.LinuxPlatform(
            Config(),
            env={"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"},
            session=LinuxSession(kind="wayland", desktop="gnome", reason="ok", wayland_display="wayland-0"),
        )
        try:
            wl_timeouts: list[float] = []
            with (
                unittest.mock.patch.object(lin_wl, "_which", side_effect=lambda b: "/usr/bin/wl-copy" if b == "wl-copy" else None),
                unittest.mock.patch(
                    "agent_voice_input.platform_linux._write_clipboard_fork_safe",
                    side_effect=lambda _cmd, _payload, *, env, timeout_sec: (wl_timeouts.append(float(timeout_sec)), True)[1],
                ),
            ):
                out_wl = lin_wl.deliver_text(
                    "wayland clamped",
                    seq_id=23,
                    clipboard_only=True,
                    deadline=time.monotonic() + 0.35,
                )
            self.assertTrue(out_wl.clipboard)
            self.assertEqual(len(wl_timeouts), 1)
            self.assertLessEqual(wl_timeouts[0], 0.4)
        finally:
            lin_wl.close()

    def test_win_shim_fallback_clipboard_not_sent_preserves_mailbox_slot(self) -> None:
        from agent_voice_input.platform_common import DeferredProbeResult, _ShimWriteTimeout
        from agent_voice_input.platform_wsl import WslPlatform

        wsl = WslPlatform(Config(), env={})
        # 1) Direct platform check: not_sent & BrokenPipeError -> paste_not_sent; partial -> shim_paste_unconfirmed
        for exc_obj, expected_reason in (
            (_ShimWriteTimeout("stdin busy", write_status="not_sent"), "paste_not_sent"),
            (BrokenPipeError("broken pipe"), "paste_not_sent"),
            (_ShimWriteTimeout("partial write", write_status="partial"), "shim_paste_unconfirmed"),
        ):
            with unittest.mock.patch.object(wsl, "_dispatch_paste_rpc", side_effect=exc_obj) as m_rpc:
                out = wsl.deliver_text("recover me", seq_id=31, clipboard_only=True)
            self.assertFalse(out.clipboard)
            self.assertEqual(out.reason, expected_reason)
            self.assertTrue(m_rpc.call_args.kwargs.get("raise_not_sent"))

        # 2) End-to-end with VoiceInputDaemon + PendingDeliveryMailbox:
        #    paste_not_sent preserves the pending mailbox slot; shim_paste_unconfirmed disarms it.
        #    Patch deferred_paste_probe deterministically so slow/instrumented runs crossing
        #    POLL_INTERVAL_SEC (0.40s) never disarm the slot via probe_failed (no live shim).
        cfg = Config()
        cfg.refiner.provider = "off"
        cfg.delivery.deferred_paste_timeout_sec = 120
        with (
            tempfile.TemporaryDirectory() as td,
            unittest.mock.patch.object(wsl, "_ensure_shim", return_value=True),
            unittest.mock.patch.object(
                wsl,
                "deferred_paste_probe",
                return_value=DeferredProbeResult(transient_busy=True),
            ),
        ):
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            daemon = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=wsl,
                asr_provider=unittest.mock.MagicMock(),
                refiner=create_refiner(cfg),
            )
            try:
                win_a = ForegroundWindow(
                    hwnd=101, process="WindowsTerminal.exe", title="codex [codex:#11111111]", pid=5001
                )
                with daemon._lock:
                    daemon._recent_deliveries.record(
                        "queued for windows terminal",
                        seq_id=41,
                        mode="agent",
                        target_app="WindowsTerminal",
                        delivery_status="copied",
                    )
                self.assertTrue(
                    daemon._deferred_paste.enqueue(
                        origin_win=win_a,
                        text="queued for windows terminal",
                        seq_id=41,
                        fallback_id=901,
                        shim_instance_id=1,
                        timeout_sec=120,
                    )
                )
                self.assertEqual(daemon._deferred_paste.pending_count(), 1)

                # not_sent -> error_code="paste_not_sent" and mailbox slot stays intact!
                with unittest.mock.patch.object(
                    wsl,
                    "_dispatch_paste_rpc",
                    side_effect=_ShimWriteTimeout("stdin busy", write_status="not_sent"),
                ):
                    r_ns = daemon.handle_control({"cmd": "copy_last", "index": 1})
                self.assertFalse(r_ns["ok"])
                self.assertEqual(r_ns["error_code"], "paste_not_sent")
                self.assertEqual(daemon._deferred_paste.pending_count(), 1)

                # BrokenPipeError -> also error_code="paste_not_sent" and mailbox slot stays intact!
                with unittest.mock.patch.object(
                    wsl, "_dispatch_paste_rpc", side_effect=BrokenPipeError("shim closed")
                ):
                    r_bp = daemon.handle_control({"cmd": "copy_last", "index": 1})
                self.assertFalse(r_bp["ok"])
                self.assertEqual(r_bp["error_code"], "paste_not_sent")
                self.assertEqual(daemon._deferred_paste.pending_count(), 1)

                # partial -> error_code="shim_paste_unconfirmed" and disarms matching slot (anti-double-paste)
                with unittest.mock.patch.object(
                    wsl,
                    "_dispatch_paste_rpc",
                    side_effect=_ShimWriteTimeout("partial", write_status="partial"),
                ):
                    r_part = daemon.handle_control({"cmd": "copy_last", "index": 1})
                self.assertFalse(r_part["ok"])
                self.assertEqual(r_part["error_code"], "shim_paste_unconfirmed")
                self.assertEqual(daemon._deferred_paste.pending_count(), 0)
            finally:
                daemon.close()

    def test_cli_copy_last_non_utf8_stdout_print_lossless_and_safe_metadata_exit_zero(self) -> None:
        import io
        from agent_voice_input import cli as cli_mod

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            env_patch = _win_isolated_os_env(
                {
                    "HOME": td,
                    "AGENT_VOICE_INPUT_HOME": td,
                    "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt),
                }
            )

            for enc in ("cp1252", "ascii"):
                with self.subTest(encoding=enc):
                    # 1) --print writes lossless UTF-8 bytes directly to stdout.buffer even under cp1252/ascii
                    raw_out = io.BytesIO()
                    raw_err = io.BytesIO()
                    wrap_out = io.TextIOWrapper(raw_out, encoding=enc, errors="strict")
                    wrap_err = io.TextIOWrapper(raw_err, encoding=enc, errors="strict")
                    chinese_text = "你好，世界 — copy-last 恢复正文"
                    with (
                        unittest.mock.patch.dict(os.environ, env_patch, clear=True),
                        unittest.mock.patch(
                            "agent_voice_input.control_ipc.send_control_command",
                            return_value={
                                "ok": True,
                                "mode": "print",
                                "text": chinese_text,
                                "entry": {"index": 1},
                                "count": 1,
                            },
                        ),
                        contextlib.redirect_stdout(wrap_out),
                        contextlib.redirect_stderr(wrap_err),
                    ):
                        rc_print = cli_mod.main(["copy-last", "--print"])
                    wrap_out.flush()
                    wrap_err.flush()
                    self.assertEqual(rc_print, 0)
                    self.assertEqual(raw_out.getvalue().decode("utf-8"), f"{chinese_text}\n")
                    self.assertEqual(raw_err.getvalue(), b"")
                    wrap_out.detach()
                    wrap_err.detach()

                    # 2) Default clipboard copy with non-ASCII target_app MUST NOT flip exit code to 1
                    raw_out2 = io.BytesIO()
                    raw_err2 = io.BytesIO()
                    wrap_out2 = io.TextIOWrapper(raw_out2, encoding=enc, errors="strict")
                    wrap_err2 = io.TextIOWrapper(raw_err2, encoding=enc, errors="strict")
                    with (
                        unittest.mock.patch.dict(os.environ, env_patch, clear=True),
                        unittest.mock.patch(
                            "agent_voice_input.control_ipc.send_control_command",
                            return_value={
                                "ok": True,
                                "mode": "clipboard",
                                "clipboard": True,
                                "entry": {
                                    "index": 1,
                                    "chars": 18,
                                    "ts": "2026-12-29T13:05:12+08:00",
                                    "mode": "general",
                                    "target_app": "微信",
                                },
                                "count": 1,
                            },
                        ),
                        contextlib.redirect_stdout(wrap_out2),
                        contextlib.redirect_stderr(wrap_err2),
                    ):
                        rc_clip = cli_mod.main(["copy-last"])
                    wrap_out2.flush()
                    wrap_err2.flush()
                    self.assertEqual(rc_clip, 0)
                    out2_str = raw_out2.getvalue().decode(enc)
                    self.assertIn("Copied #1 to clipboard", out2_str)
                    self.assertIn("18 chars", out2_str)
                    self.assertEqual(raw_err2.getvalue(), b"")
                    wrap_out2.detach()
                    wrap_err2.detach()

                    # 3) --list with non-ASCII target_app safely replaces unencodable chars and exits 0
                    raw_out3 = io.BytesIO()
                    raw_err3 = io.BytesIO()
                    wrap_out3 = io.TextIOWrapper(raw_out3, encoding=enc, errors="strict")
                    wrap_err3 = io.TextIOWrapper(raw_err3, encoding=enc, errors="strict")
                    with (
                        unittest.mock.patch.dict(os.environ, env_patch, clear=True),
                        unittest.mock.patch(
                            "agent_voice_input.control_ipc.send_control_command",
                            return_value={
                                "ok": True,
                                "mode": "list",
                                "count": 1,
                                "items": [
                                    {
                                        "index": 1,
                                        "ts": "2026-12-29T13:05:12+08:00",
                                        "chars": 18,
                                        "mode": "general",
                                        "target_app": "微信",
                                        "delivery_status": "pasted",
                                        "redacted": False,
                                        "oversized": False,
                                    }
                                ],
                            },
                        ),
                        contextlib.redirect_stdout(wrap_out3),
                        contextlib.redirect_stderr(wrap_err3),
                    ):
                        rc_list = cli_mod.main(["copy-last", "--list"])
                    wrap_out3.flush()
                    wrap_err3.flush()
                    self.assertEqual(rc_list, 0)
                    out3_str = raw_out3.getvalue().decode(enc)
                    self.assertIn("1. [2026-12-29 13:05:12] 18 chars | general |", out3_str)
                    self.assertEqual(raw_err3.getvalue(), b"")
                    wrap_out3.detach()
                    wrap_err3.detach()

                    # 4) Error message with non-ASCII on cp1252/ascii stderr does not crash
                    raw_out4 = io.BytesIO()
                    raw_err4 = io.BytesIO()
                    wrap_out4 = io.TextIOWrapper(raw_out4, encoding=enc, errors="strict")
                    wrap_err4 = io.TextIOWrapper(raw_err4, encoding=enc, errors="strict")
                    with (
                        unittest.mock.patch.dict(os.environ, env_patch, clear=True),
                        unittest.mock.patch(
                            "agent_voice_input.control_ipc.send_control_command",
                            return_value={
                                "ok": False,
                                "error_code": "clipboard_failed",
                                "error": "剪贴板写入失败",
                                "count": 1,
                            },
                        ),
                        contextlib.redirect_stdout(wrap_out4),
                        contextlib.redirect_stderr(wrap_err4),
                    ):
                        rc_err = cli_mod.main(["copy-last"])
                    wrap_out4.flush()
                    wrap_err4.flush()
                    self.assertEqual(rc_err, 1)
                    self.assertIn("error:", raw_err4.getvalue().decode(enc))
                    wrap_out4.detach()
                    wrap_err4.detach()


class PolicyBlockHardeningTests(unittest.TestCase):
    def test_http_retry_policy_detection_classification_and_negative_controls(self) -> None:
        from agent_voice_input.http_retry import (
            classify_http_error_category,
            classify_http_failure,
            detect_policy_block_reason,
            is_policy_block_http_error,
        )

        # Positive is_policy_block_http_error tokens
        for msg, code, etype in (
            ("content_policy_violation", "", ""),
            ("", "policy_violation", ""),
            ("", "", "content_policy"),
            ("triggered content_filter", "", ""),
            ("moderation_blocked by upstream", "", ""),
            ("", "invalid_prompt", ""),
            ("", "DataInspectionFailed", ""),
            ("ContentInspectionFailed", "", ""),
            ("PROHIBITED_CONTENT", "", ""),
            ("blocked by MODEL_ARMOR", "", ""),
            ("", "MODEL_ARMOR", ""),
            ("", "", "MODEL_ARMOR"),
            ("detected JAILBREAK attempt", "", ""),
            ("Your request was rejected as a result of our safety system.", "", ""),
            ("This request violates our usage policies.", "", ""),
            ("safety_violation", "", ""),
        ):
            self.assertTrue(
                is_policy_block_http_error(msg, error_code=code, error_type=etype),
                (msg, code, etype),
            )

        # Negative controls for is_policy_block_http_error (including false-positive traps)
        for msg, code, etype in (
            ("Invalid API key provided", "invalid_api_key", "authentication_error"),
            ("HTTP 403 permission denied", "forbidden", "permission_error"),
            ("Rate limit reached for requests", "rate_limit_exceeded", "rate_limit_error"),
            ("You exceeded your current quota", "insufficient_quota", ""),
            ("Internal server error", "server_error", "server_error"),
            ("Request timed out", "timeout", ""),
            ("Unknown parameter: foo", "invalid_request_error", "invalid_request_error"),
            ("Content filter service unavailable", "service_unavailable", "server_error"),
            ("Unknown parameter: content_filter", "invalid_request_error", "invalid_request_error"),
            ("Unknown parameter: invalid_prompt", "invalid_request_error", "invalid_request_error"),
            ("Rate limit exceeded for content filter", "rate_limit_exceeded", "rate_limit_error"),
            ("Connection refused by moderation service", "service_unavailable", "server_error"),
            ("moderation service: connection refused", "service_unavailable", "server_error"),
            ("Unknown parameter: model_armor_config", "invalid_request_error", "invalid_request_error"),
            ("Permission denied for MODEL_ARMOR", "PERMISSION_DENIED", "permission_error"),
            ("Quota exceeded for MODEL_ARMOR", "RESOURCE_EXHAUSTED", "rate_limit_error"),
            ("refusing forbidden chatgpt.com URL", "", ""),
            ("codex-cli refused non-openai model_provider (custom)", "", ""),
        ):
            self.assertFalse(
                is_policy_block_http_error(msg, error_code=code, error_type=etype),
                (msg, code, etype),
            )

        # extract_http_error_fields propagates metadata.error_type consistently with classify_http_failure
        from agent_voice_input.http_retry import extract_http_error_fields

        ec_meta, et_meta, em_meta = extract_http_error_fields(
            "",
            {
                "error": {
                    "type": "permission_error",
                    "message": "Request denied",
                    "metadata": {"error_type": "moderation_blocked"},
                }
            },
        )
        self.assertEqual(ec_meta, "")
        self.assertEqual(et_meta, "permission_error moderation_blocked")
        self.assertEqual(em_meta, "Request denied")
        self.assertEqual(
            classify_http_error_category(403, error_code=ec_meta, error_type=et_meta, error_message=em_meta),
            "content_policy",
        )

        # Gemini 403 PERMISSION_DENIED + MODEL_ARMOR -> content_policy (not forbidden)
        ec_g, et_g, em_g = extract_http_error_fields(
            "",
            {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "Request blocked by MODEL_ARMOR"}},
        )
        self.assertEqual(ec_g, "PERMISSION_DENIED")
        self.assertEqual(
            classify_http_error_category(403, error_code=ec_g, error_type=et_g, error_message=em_g),
            "content_policy",
        )
        # Regular 403 PERMISSION_DENIED / permission_error stays forbidden
        self.assertEqual(
            classify_http_error_category(
                403, error_code="PERMISSION_DENIED", error_type="permission_error", error_message="API key lacks access"
            ),
            "forbidden",
        )

        # False-positive regression: 503/400 unknown parameter/429 rate limit mentioning "content filter" MUST NOT trip policy
        self.assertEqual(
            classify_http_failure(
                "openai", 503, {}, {"error": {"type": "server_error", "message": "Content filter service unavailable"}}
            )[0],
            "transient",
        )
        self.assertEqual(
            classify_http_error_category(
                503, error_type="server_error", error_message="Content filter service unavailable"
            ),
            "server_error",
        )
        self.assertEqual(
            classify_http_error_category(
                400, error_type="invalid_request_error", error_message="Unknown parameter: content_filter"
            ),
            "bad_request",
        )
        self.assertEqual(
            classify_http_failure(
                "openai",
                429,
                {},
                {"error": {"type": "rate_limit_error", "message": "Rate limit exceeded for content filter"}},
            )[0],
            "rate_limit",
        )
        self.assertEqual(
            classify_http_error_category(
                429, error_type="rate_limit_error", error_message="Rate limit exceeded for content filter"
            ),
            "rate_limited",
        )
        # False-positive regression: connection refused / model_armor config / permission / quota MUST NOT trip policy
        self.assertEqual(
            classify_http_failure(
                "openai",
                503,
                {},
                {"error": {"type": "server_error", "message": "Connection refused by moderation service"}},
            )[0],
            "transient",
        )
        self.assertEqual(
            classify_http_error_category(
                503, error_type="server_error", error_message="Connection refused by moderation service"
            ),
            "server_error",
        )
        self.assertEqual(
            classify_http_error_category(
                400, error_type="invalid_request_error", error_message="Unknown parameter: model_armor_config"
            ),
            "bad_request",
        )
        self.assertEqual(
            classify_http_error_category(
                403, error_code="PERMISSION_DENIED", error_message="Permission denied for MODEL_ARMOR"
            ),
            "forbidden",
        )
        self.assertEqual(
            classify_http_failure(
                "gemini",
                429,
                {},
                {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded for MODEL_ARMOR"}},
            )[0],
            "rate_limit",
        )
        self.assertEqual(
            classify_http_error_category(
                429, error_code="RESOURCE_EXHAUSTED", error_message="Quota exceeded for MODEL_ARMOR"
            ),
            "rate_limited",
        )
        for fp_probe_txt in (
            "HTTP 503: Connection refused by moderation service",
            "HTTP 400: Unknown parameter: model_armor_config",
            "HTTP 403 unauthorized: Permission denied for MODEL_ARMOR",
            "HTTP 429: Quota exceeded for MODEL_ARMOR",
        ):
            self.assertEqual(detect_policy_block_reason(fp_probe_txt), "", fp_probe_txt)

        # classify_http_failure: zero retry across ALL provider branches & non_json=True
        self.assertEqual(
            classify_http_failure("openai", 500, {}, None, non_json=True, api_msg="content_policy_violation"),
            ("never", None, False),
        )
        self.assertEqual(
            classify_http_failure("doubao", 429, {}, {}, api_code="400", api_msg="content_filter triggered"),
            ("never", None, False),
        )
        self.assertEqual(
            classify_http_failure(
                "dashscope",
                400,
                {},
                {"error": {"code": "DataInspectionFailed", "message": "inappropriate content"}},
            ),
            ("never", None, False),
        )
        self.assertEqual(
            classify_http_failure(
                "gemini",
                400,
                {},
                {"error": {"status": "INVALID_ARGUMENT", "message": "PROHIBITED_CONTENT"}},
            ),
            ("never", None, False),
        )
        self.assertEqual(
            classify_http_failure(
                "openai",
                400,
                {},
                {"error": {"code": "invalid_prompt", "message": "rejected as a result of our safety system"}},
            ),
            ("never", None, False),
        )
        self.assertEqual(
            classify_http_failure(
                "openrouter",
                403,
                {},
                {"error": {"code": "moderation_blocked", "message": "flagged"}},
            ),
            ("never", None, False),
        )

        # classify_http_error_category: content_policy without hijacking auth/billing/quota/rate_limited/model_not_found
        self.assertEqual(
            classify_http_error_category(400, non_json=True, error_message="content_policy_violation"),
            "content_policy",
        )
        self.assertEqual(
            classify_http_error_category(403, non_json=True, error_message="moderation_blocked"),
            "content_policy",
        )
        self.assertEqual(
            classify_http_error_category(403, non_json=True, error_message="access denied"),
            "forbidden",
        )
        self.assertEqual(
            classify_http_error_category(
                400, error_code="content_policy_violation", error_type="invalid_request_error", error_message="blocked"
            ),
            "content_policy",
        )
        self.assertEqual(
            classify_http_error_category(
                403, error_code="moderation_blocked", error_message="content flagged"
            ),
            "content_policy",
        )
        self.assertEqual(
            classify_http_error_category(
                401, error_code="invalid_api_key", error_message="content_policy_violation"
            ),
            "unauthorized",
        )
        self.assertEqual(
            classify_http_error_category(
                402, error_message="content_policy_violation"
            ),
            "insufficient_balance",
        )
        self.assertEqual(
            classify_http_error_category(
                429, error_code="rate_limit_exceeded", error_message="content_policy_violation"
            ),
            "rate_limited",
        )
        self.assertEqual(
            classify_http_error_category(
                404, error_code="model_not_found", error_message="model not found"
            ),
            "model_not_found",
        )
        self.assertEqual(
            classify_http_error_category(403, error_code="forbidden", error_message="denied"),
            "forbidden",
        )
        self.assertEqual(
            classify_http_error_category(400, error_code="invalid_request_error", error_message="bad param"),
            "bad_request",
        )

        # detect_policy_block_reason positive matrix
        pos_cases = (
            ("HTTP 400 (content_policy)", "content_policy"),
            ("response.failed (content_policy)", "content_policy"),
            ("Gemini generateContent blocked (SAFETY)", "gemini_blocked:safety"),
            ("Gemini generateContent blocked (MODEL_ARMOR)", "gemini_blocked:model_armor"),
            ("Gemini generateContent blocked ()", "gemini_blocked"),
            ("Gemini safety filter blocked the agy reply", "gemini_safety_filter"),
            ("refiner output blocked (content_filter)", "output_blocked:content_filter"),
            ("dashscope chat/completions blocked (safety)", "output_blocked:safety"),
            ("responses stream incomplete (content_filter)", "responses_incomplete:content_filter"),
            ("responses stream incomplete (safety)", "responses_incomplete:safety"),
            ("refiner output blocked by refusal", "model_refusal"),
            ("openai chat/completions blocked by refusal", "model_refusal"),
            ("agy refused the refinement turn", "agy_refusal"),
            ("stopReason=refusal", "agy_refusal"),
            ("codex-cli blocked by policy (HTTP 400)", "codex_policy_block"),
            ("codex-cli refused the turn", "codex_refusal"),
            ("DataInspectionFailed", "content_policy"),
        )
        for text, expected in pos_cases:
            self.assertEqual(detect_policy_block_reason(text), expected, text)

        # detect_policy_block_reason negative matrix (never false-positive on normal/tool/guardrail errors)
        neg_cases = (
            "",
            "HTTP 401 (unauthorized)",
            "HTTP 403 (forbidden)",
            "HTTP 429 (rate_limited)",
            "HTTP 503 (server_error)",
            "HTTP 503 service unavailable",
            "timeout after 30s",
            "Gemini generateContent finishReason MAX_TOKENS",
            "responses stream incomplete (max_output_tokens)",
            "refiner echoed protocol block",
            "refusing forbidden chatgpt.com URL",
            "codex-cli refused non-openai model_provider (custom)",
            "codex-cli refused non-empty openai_base_url",
            "codex-cli refused cross-account reuse",
            "codex-cli blocked disallowed tool item (commandExecution)",
            "agy ACP blocked tool call",
            "agy ACP permission denied",
        )
        for text in neg_cases:
            self.assertEqual(detect_policy_block_reason(text), "", text)

    def test_llm_common_extract_chat_message_refusal_and_gemini_blocked_reasons(self) -> None:
        from agent_voice_input.llm_common import (
            _GEMINI_BLOCKED_FINISH_REASONS,
            extract_chat_choice_policy_block,
            extract_chat_message_refusal,
        )

        self.assertIn("IMAGE_SAFETY", _GEMINI_BLOCKED_FINISH_REASONS)
        self.assertIn("MODEL_ARMOR", _GEMINI_BLOCKED_FINISH_REASONS)
        self.assertIn("JAILBREAK", _GEMINI_BLOCKED_FINISH_REASONS)
        self.assertNotIn("MAX_TOKENS", _GEMINI_BLOCKED_FINISH_REASONS)

        # Every branch of extract_chat_choice_policy_block
        self.assertEqual(extract_chat_choice_policy_block({}), "")
        self.assertEqual(extract_chat_choice_policy_block({"choices": []}), "")
        self.assertEqual(extract_chat_choice_policy_block({"choices": ["bad"]}), "")
        self.assertEqual(
            extract_chat_choice_policy_block({"choices": [{"finish_reason": "content_filter"}]}),
            "content_filter",
        )
        self.assertEqual(
            extract_chat_choice_policy_block({"choices": [{"finish_reason": "safety"}]}),
            "safety",
        )
        self.assertEqual(
            extract_chat_choice_policy_block(
                {"choices": [{"finish_reason": "error", "message": {"refusal": "policy block"}}]}
            ),
            "refusal",
        )
        self.assertEqual(
            extract_chat_choice_policy_block(
                {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]}
            ),
            "",
        )

        # Every branch of extract_chat_message_refusal
        self.assertEqual(extract_chat_message_refusal({}), "")
        self.assertEqual(extract_chat_message_refusal({"choices": []}), "")
        self.assertEqual(extract_chat_message_refusal({"choices": ["bad"]}), "")
        self.assertEqual(extract_chat_message_refusal({"choices": [{"message": "bad"}]}), "")
        self.assertEqual(
            extract_chat_message_refusal({"choices": [{"message": {"content": "normal text"}}]}),
            "",
        )
        self.assertEqual(
            extract_chat_message_refusal(
                {"choices": [{"message": {"refusal": "  cannot   comply  ", "content": None}}]}
            ),
            "cannot comply",
        )
        # >160 char clamping
        long_ref = "x" * 200
        self.assertEqual(
            len(extract_chat_message_refusal({"choices": [{"message": {"refusal": long_ref}}]})),
            160,
        )
        # Blank refusal falls through to content list
        self.assertEqual(
            extract_chat_message_refusal(
                {
                    "choices": [
                        {
                            "message": {
                                "refusal": "   ",
                                "content": [
                                    "non-mapping",
                                    {"type": "text", "text": "hi"},
                                    {"type": "refusal", "refusal": "blocked part"},
                                ],
                            }
                        }
                    ]
                }
            ),
            "blocked part",
        )
        # Refusal part with empty refusal falls back to text
        self.assertEqual(
            extract_chat_message_refusal(
                {
                    "choices": [
                        {
                            "message": {
                                "content": [{"type": "refusal", "refusal": "  ", "text": "safety refusal text"}]
                            }
                        }
                    ]
                }
            ),
            "safety refusal text",
        )
        # Refusal part with neither refusal nor text returns canonical "refusal"
        self.assertEqual(
            extract_chat_message_refusal(
                {"choices": [{"message": {"content": [{"type": "refusal", "refusal": "", "text": None}]}}]}
            ),
            "refusal",
        )
        # Content list with no refusal part returns ""
        self.assertEqual(
            extract_chat_message_refusal(
                {"choices": [{"message": {"content": [{"type": "text", "text": "ok"}]}}]}
            ),
            "",
        )

    def test_openai_compatible_and_responses_refiners_policy_zero_retry(self) -> None:
        from agent_voice_input.refiner import (
            OpenAICompatibleRefiner,
            probe_api_key_refiner_inference,
        )
        from agent_voice_input.refiner_responses import OpenAIResponsesRefiner

        env = {"OPENAI_API_KEY": "sk-test-policy-oai"}

        # 1) OpenAICompatibleRefiner refusal string, refusal content part, finish_reason=error+refusal, and HTTP 400
        compat_cases = (
            (
                "refusal_field",
                200,
                {"choices": [{"finish_reason": "stop", "message": {"content": None, "refusal": "cannot comply"}}]},
                "refiner output blocked by refusal",
            ),
            (
                "refusal_with_finish_error",
                200,
                {"choices": [{"finish_reason": "error", "message": {"content": None, "refusal": "cannot comply"}}]},
                "refiner output blocked by refusal",
            ),
            (
                "refusal_part",
                200,
                {"choices": [{"finish_reason": "stop", "message": {"content": [{"type": "refusal", "refusal": "no"}]}}]},
                "refiner output blocked by refusal",
            ),
            (
                "http_400_policy",
                400,
                {"error": {"code": "content_policy_violation", "message": "blocked"}},
                "HTTP 400 (content_policy)",
            ),
            (
                "http_403_meta_moderation",
                403,
                {
                    "error": {
                        "type": "permission_error",
                        "message": "Request denied",
                        "metadata": {"error_type": "moderation_blocked"},
                    }
                },
                "HTTP 403 (content_policy)",
            ),
        )
        for case_name, status, body_obj, expected_warn in compat_cases:
            with self.subTest(compat_case=case_name):
                calls = [0]

                def _tx(_req: HttpRequest) -> HttpResponse:
                    calls[0] += 1
                    return HttpResponse(status, {"content-type": "application/json"}, json.dumps(body_obj).encode("utf-8"))

                cfg = Config(refiner=RefinerConfig(provider="openai", model="gpt-5-mini", max_retries=2))
                creds = resolve_credentials(cfg, env)
                ref = OpenAICompatibleRefiner(
                    cfg,
                    creds,
                    provider_name="openai",
                    env=env,
                    transport=_tx,
                    sleep_fn=lambda _s: None,
                )
                res = ref.refine("test draft")
                self.assertEqual(calls[0], 1)
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertIn(expected_warn, res.warning)

        # 2) probe_api_key_refiner_inference catches message.refusal immediately
        probe_calls = [0]

        def _tx_probe(_req: HttpRequest) -> HttpResponse:
            probe_calls[0] += 1
            return HttpResponse(
                200,
                {"content-type": "application/json"},
                json.dumps(
                    {"choices": [{"finish_reason": "stop", "message": {"content": None, "refusal": "no"}}]}
                ).encode("utf-8"),
            )

        cfg_p = Config(refiner=RefinerConfig(provider="openai", api="chat-completions", model="gpt-5-mini", max_retries=2))
        creds_p = resolve_credentials(cfg_p, env)
        st_p, _ms_p, detail_p = probe_api_key_refiner_inference(
            provider="openai",
            cfg=cfg_p,
            creds=creds_p,
            env=env,
            base_url="https://api.openai.com/v1",
            api_key="sk-test-policy-oai",
            target_model="gpt-5-mini",
            transport=_tx_probe,
        )
        self.assertEqual(st_p, "FAIL")
        self.assertIn("refiner output blocked by refusal", detail_p)
        self.assertEqual(probe_calls[0], 1)

        # 3) OpenAIResponsesRefiner response.failed (invalid_prompt, safety prose, and metadata.error_type) -> 0 retries
        from agent_voice_input.http_retry import detect_policy_block_reason

        resp_cases = (
            (
                "invalid_prompt_code",
                {"code": "invalid_prompt", "message": "flagged"},
            ),
            (
                "empty_code_safety_prose",
                {"code": "", "type": "", "message": "Your request was rejected as a result of our safety system."},
            ),
            (
                "metadata_moderation_blocked_empty_code_type",
                {"message": "Request denied", "metadata": {"error_type": "moderation_blocked"}},
            ),
            (
                "metadata_content_policy_with_perm_type",
                {
                    "type": "permission_error",
                    "message": "Request denied",
                    "metadata": {"error_type": "content_policy_violation"},
                },
            ),
        )
        for case_name, err_obj in resp_cases:
            with self.subTest(responses_case=case_name):
                calls = [0]
                sse_body = (
                    "event: response.failed\n"
                    f"data: {json.dumps({'type': 'response.failed', 'response': {'error': err_obj}})}\n\n"
                ).encode("utf-8")

                def _tx_sse(_req: HttpRequest) -> HttpResponse:
                    calls[0] += 1
                    return HttpResponse(200, {"content-type": "text/event-stream"}, sse_body)

                cfg_r = Config(refiner=RefinerConfig(provider="openai", api="responses", model="gpt-5-mini", max_retries=2))
                creds_r = resolve_credentials(cfg_r, env)
                ref_r = OpenAIResponsesRefiner(
                    cfg_r,
                    creds_r,
                    provider_name="openai",
                    env=env,
                    transport=_tx_sse,
                    sleep_fn=lambda _s: None,
                )
                res_r = ref_r.refine("test draft")
                self.assertEqual(calls[0], 1)
                self.assertEqual(res_r.used_fallback, "asr_draft")
                self.assertIn("response.failed (content_policy)", res_r.warning)
                self.assertEqual(detect_policy_block_reason(res_r.warning), "content_policy")

        # 3b) OpenAIResponsesRefiner non-200 HTTP 403/400 with metadata.error_type -> 0 retries + (content_policy)
        for case_name, status_c, body_obj in (
            (
                "http_403_metadata_moderation",
                403,
                {
                    "error": {
                        "type": "permission_error",
                        "message": "Request denied",
                        "metadata": {"error_type": "moderation_blocked"},
                    }
                },
            ),
            (
                "http_400_metadata_policy",
                400,
                {
                    "error": {
                        "message": "Request denied",
                        "metadata": {"error_type": "content_policy_violation"},
                    }
                },
            ),
            (
                "http_400_top_level_content_filter",
                400,
                {"code": "content_filter", "message": "Request denied"},
            ),
            (
                "http_400_top_level_content_filter_with_detail",
                400,
                {"code": "content_filter", "detail": "Request denied"},
            ),
        ):
            with self.subTest(responses_non200=case_name):
                calls = [0]

                def _tx_non200(_req: HttpRequest, _sc=status_c, _bo=body_obj) -> HttpResponse:
                    calls[0] += 1
                    return HttpResponse(
                        _sc,
                        {"content-type": "application/json"},
                        json.dumps(_bo).encode("utf-8"),
                    )

                cfg_r = Config(refiner=RefinerConfig(provider="openai", api="responses", model="gpt-5-mini", max_retries=2))
                creds_r = resolve_credentials(cfg_r, env)
                ref_r = OpenAIResponsesRefiner(
                    cfg_r,
                    creds_r,
                    provider_name="openai",
                    env=env,
                    transport=_tx_non200,
                    sleep_fn=lambda _s: None,
                )
                res_r = ref_r.refine("test draft")
                self.assertEqual(calls[0], 1)
                self.assertEqual(res_r.used_fallback, "asr_draft")
                self.assertIn(f"HTTP {status_c} (content_policy)", res_r.warning)
                self.assertEqual(detect_policy_block_reason(res_r.warning), "content_policy")

        # Contrast: top-level non-policy parameter error stays bad_request (never false-positive content_policy)
        neg_top_calls = [0]

        def _tx_top_neg(_req: HttpRequest) -> HttpResponse:
            neg_top_calls[0] += 1
            return HttpResponse(
                400,
                {"content-type": "application/json"},
                json.dumps({"code": "invalid_request_error", "message": "Unknown parameter: content_filter"}).encode(
                    "utf-8"
                ),
            )

        cfg_tn = Config(refiner=RefinerConfig(provider="openai", api="responses", model="gpt-5-mini", max_retries=2))
        ref_tn = OpenAIResponsesRefiner(
            cfg_tn,
            resolve_credentials(cfg_tn, env),
            provider_name="openai",
            env=env,
            transport=_tx_top_neg,
            sleep_fn=lambda _s: None,
        )
        res_tn = ref_tn.refine("test draft")
        self.assertEqual(neg_top_calls[0], 1)
        self.assertIn("HTTP 400 (bad_request)", res_tn.warning)
        self.assertEqual(detect_policy_block_reason(res_tn.warning), "")

        # 4) Responses SSE refusal.delta / refusal.done / content_part.added / content_part.done / output_item.done + incomplete -> 0 retries
        sse_refusal_cases = (
            (
                "refusal_delta_eof",
                "event: response.refusal.delta\n"
                'data: {"type":"response.refusal.delta","delta":"I cannot"}\n\n',
            ),
            (
                "refusal_done_eof",
                "event: response.refusal.done\n"
                'data: {"type":"response.refusal.done","refusal":"I cannot comply."}\n\n',
            ),
            (
                "content_part_added_refusal_eof",
                "event: response.content_part.added\n"
                'data: {"type":"response.content_part.added","part":{"type":"refusal","refusal":""}}\n\n',
            ),
            (
                "content_part_done_refusal_eof",
                "event: response.content_part.done\n"
                'data: {"type":"response.content_part.done","part":{"type":"refusal","refusal":"I cannot comply."}}\n\n',
            ),
            (
                "output_item_done_refusal_then_incomplete_max_tokens",
                "event: response.output_item.done\n"
                'data: {"type":"response.output_item.done","item":{"type":"message","content":[{"type":"refusal","refusal":"blocked"}]}}\n\n'
                "event: response.incomplete\n"
                'data: {"type":"response.incomplete","response":{"status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"output":[]}}\n\n',
            ),
            (
                "incomplete_max_tokens_with_refusal_output",
                "event: response.incomplete\n"
                'data: {"type":"response.incomplete","response":{"status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"output":['
                '{"type":"message","content":[{"type":"refusal","refusal":"blocked"}]}'
                "]}}\n\n",
            ),
            (
                "mixed_text_and_refusal_completed",
                "event: response.output_text.delta\n"
                'data: {"type":"response.output_text.delta","delta":"partial text"}\n\n'
                "event: response.completed\n"
                'data: {"type":"response.completed","response":{"status":"completed","output":['
                '{"type":"message","content":[{"type":"output_text","text":"partial text"},{"type":"refusal","refusal":"blocked"}]}'
                "]}}\n\n",
            ),
        )
        for case_name, sse_str in sse_refusal_cases:
            with self.subTest(sse_refusal_case=case_name):
                calls = [0]

                def _tx_refusal_sse(_req: HttpRequest, _body=sse_str.encode("utf-8")) -> HttpResponse:
                    calls[0] += 1
                    return HttpResponse(200, {"content-type": "text/event-stream"}, _body)

                cfg_r = Config(refiner=RefinerConfig(provider="openai", api="responses", model="gpt-5-mini", max_retries=2))
                creds_r = resolve_credentials(cfg_r, env)
                ref_r = OpenAIResponsesRefiner(
                    cfg_r,
                    creds_r,
                    provider_name="openai",
                    env=env,
                    transport=_tx_refusal_sse,
                    sleep_fn=lambda _s: None,
                )
                res_r = ref_r.refine("test draft")
                self.assertEqual(calls[0], 1)
                self.assertEqual(res_r.used_fallback, "asr_draft")
                self.assertIn("blocked by refusal", res_r.warning)
                self.assertEqual(detect_policy_block_reason(res_r.warning), "model_refusal")

        # Contrast: non-refusal response.content_part.added / .done (output_text) completes normally
        ok_part_sse = (
            "event: response.content_part.added\n"
            'data: {"type":"response.content_part.added","part":{"type":"output_text","text":""}}\n\n'
            "event: response.content_part.done\n"
            'data: {"type":"response.content_part.done","part":{"type":"output_text","text":"Clean text."}}\n\n'
            "event: response.completed\n"
            'data: {"type":"response.completed","response":{"status":"completed","output":['
            '{"type":"message","content":[{"type":"output_text","text":"Clean text."}]}'
            "]}}\n\n"
        ).encode("utf-8")
        cfg_ok = Config(refiner=RefinerConfig(provider="openai", api="responses", model="gpt-5-mini", max_retries=2))
        ref_ok = OpenAIResponsesRefiner(
            cfg_ok,
            resolve_credentials(cfg_ok, env),
            provider_name="openai",
            env=env,
            transport=lambda _r: HttpResponse(200, {"content-type": "text/event-stream"}, ok_part_sse),
            sleep_fn=lambda _s: None,
        )
        res_ok = ref_ok.refine("test draft")
        self.assertEqual(res_ok.used_fallback, "")
        self.assertEqual(res_ok.text, "Clean text.")

        # 5) Live probe_api_key_refiner_inference propagates policy block tags across Responses / Gemini / Chat

        probe_matrix = (
            (
                "responses_refusal",
                "openai",
                "responses",
                "https://api.openai.com/v1",
                "gpt-5-mini",
                200,
                {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}]},
                "model_refusal",
            ),
            (
                "responses_incomplete_max_tokens_with_refusal",
                "openai",
                "responses",
                "https://api.openai.com/v1",
                "gpt-5-mini",
                200,
                {
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                    "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}],
                },
                "model_refusal",
            ),
            (
                "responses_incomplete_content_filter",
                "openai",
                "responses",
                "https://api.openai.com/v1",
                "gpt-5-mini",
                200,
                {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}, "output": []},
                "responses_incomplete:content_filter",
            ),
            (
                "responses_403_moderation",
                "openai",
                "responses",
                "https://api.openai.com/v1",
                "gpt-5-mini",
                403,
                {"error": {"type": "permission_error", "message": "denied", "metadata": {"error_type": "moderation_blocked"}}},
                "content_policy",
            ),
            (
                "responses_400_data_inspection",
                "openai",
                "responses",
                "https://api.openai.com/v1",
                "gpt-5-mini",
                400,
                {"error": {"code": "DataInspectionFailed", "message": "blocked input"}},
                "content_policy",
            ),
            (
                "gemini_403_model_armor",
                "gemini",
                "auto",
                "https://generativelanguage.googleapis.com/v1beta",
                "gemini-2.5-flash",
                403,
                {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "Request blocked by MODEL_ARMOR"}},
                "content_policy",
            ),
            (
                "gemini_400_policy",
                "gemini",
                "auto",
                "https://generativelanguage.googleapis.com/v1beta",
                "gemini-2.5-flash",
                400,
                {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "PROHIBITED_CONTENT"}},
                "content_policy",
            ),
            (
                "chat_403_moderation",
                "openrouter",
                "chat-completions",
                "https://openrouter.ai/api/v1",
                "openai/gpt-5-mini",
                403,
                {"error": {"type": "permission_error", "message": "denied", "metadata": {"error_type": "moderation_blocked"}}},
                "content_policy",
            ),
            (
                "chat_400_dashscope_data_inspection",
                "dashscope",
                "chat-completions",
                "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "qwen-plus",
                400,
                {"code": "DataInspectionFailed", "message": "Input data may contain inappropriate content."},
                "content_policy",
            ),
            (
                "chat_finish_error_with_refusal",
                "openai",
                "chat-completions",
                "https://api.openai.com/v1",
                "gpt-5-mini",
                200,
                {"choices": [{"finish_reason": "error", "message": {"content": None, "refusal": "nope"}}]},
                "model_refusal",
            ),
        )
        for label, prov_n, api_n, base_u, mod_n, st_code, payload_obj, exp_reason in probe_matrix:
            with self.subTest(probe_policy=label):
                cfg_m = Config(refiner=RefinerConfig(provider=prov_n, api=api_n, model=mod_n))
                creds_m = resolve_credentials(cfg_m, env)

                def _tx_m(_req: HttpRequest, _sc=st_code, _po=payload_obj) -> HttpResponse:
                    return HttpResponse(_sc, {"content-type": "application/json"}, json.dumps(_po).encode("utf-8"))

                st_m, _ms_m, det_m = probe_api_key_refiner_inference(
                    provider=prov_n,
                    cfg=cfg_m,
                    creds=creds_m,
                    env=env,
                    base_url=base_u,
                    api_key="sk-test-policy-oai",
                    target_model=mod_n,
                    transport=_tx_m,
                )
                self.assertEqual(st_m, "FAIL", det_m)
                self.assertEqual(detect_policy_block_reason(det_m), exp_reason, det_m)

        # Negative probe control: plain 403 unauthorized stays unauthorized (NOT policy block)
        for prov_n, api_n, base_u, mod_n in (
            ("openai", "responses", "https://api.openai.com/v1", "gpt-5-mini"),
            ("gemini", "auto", "https://generativelanguage.googleapis.com/v1beta", "gemini-2.5-flash"),
            ("openai", "chat-completions", "https://api.openai.com/v1", "gpt-5-mini"),
        ):
            with self.subTest(probe_403_auth=f"{prov_n}:{api_n}"):
                cfg_a = Config(refiner=RefinerConfig(provider=prov_n, api=api_n, model=mod_n))
                creds_a = resolve_credentials(cfg_a, env)

                def _tx_a(_req: HttpRequest) -> HttpResponse:
                    return HttpResponse(
                        403,
                        {"content-type": "application/json"},
                        json.dumps({"error": {"status": "PERMISSION_DENIED", "message": "API key invalid"}}).encode("utf-8"),
                    )

                st_a, _ms_a, det_a = probe_api_key_refiner_inference(
                    provider=prov_n,
                    cfg=cfg_a,
                    creds=creds_a,
                    env=env,
                    base_url=base_u,
                    api_key="sk-test-policy-oai",
                    target_model=mod_n,
                    transport=_tx_a,
                )
                self.assertEqual(st_a, "FAIL")
                self.assertIn("HTTP 403 unauthorized", det_a)
                self.assertEqual(detect_policy_block_reason(det_a), "")


if __name__ == "__main__":
    unittest.main()
