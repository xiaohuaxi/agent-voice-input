"""Integration and contract tests for official OpenAI OAuth ('chatgpt') refiner switching."""

from __future__ import annotations

import errno
import io
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_voice_input import cli_doctor as cli_doctor_mod
from agent_voice_input import cli_ping as cli_ping_mod
from agent_voice_input import cli_setup as cli_setup_mod
from agent_voice_input.asr_providers import AsrContext, AsrResult, BaseAsrProvider
from agent_voice_input.audio_proc import pack_pcm16_mono_wav
from agent_voice_input.config import (
    Config,
    ConfigError,
    OPENAI_DEFAULT_BASE_URL,
    RefinerConfig,
    explain_pipeline_selection,
    inspect_chatgpt_oauth_status,
    load_config,
    resolve_credentials,
    select_refiner_provider,
)
from agent_voice_input.daemon import VoiceInputDaemon
from agent_voice_input.http_transport import HttpRequest, HttpResponse
from agent_voice_input.openai_oauth import (
    REQUIRED_SCOPE,
    STORE_FILENAME,
    STORE_VERSION,
)
from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome
from agent_voice_input.refiner import create_refiner
from agent_voice_input.refiner_core import BaseRefiner, RefinerResult
from agent_voice_input.refiner_responses import OpenAIResponsesRefiner
from agent_voice_input.session_ctx import SessionTracker


def _write_oauth_store(
    home_dir: Path,
    *,
    status: str = "connected",
    profile: str = "default",
    access_token: str = "oauth-tok-initial",
    refresh_token: str = "rt-tok-initial",
    account_sub: str = "sub-alpha-001",
    email: str = "alice@example.com",
    scope: str | None = None,
    expires_at: int | None = None,
    earliest_refresh_at: int | None = None,
    last_error: str = "",
    dir_mode: int = 0o700,
    file_mode: int = 0o600,
    extra_profiles: dict[str, dict[str, object]] | None = None,
) -> Path:
    auth_dir = home_dir / ".agent-voice-input" / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(auth_dir, 0o700)
    now = int(time.time())
    exp = (now + 3600) if expires_at is None else expires_at
    er = (now + 1800) if earliest_refresh_at is None else earliest_refresh_at
    eff_scope = f"openid profile email offline_access {REQUIRED_SCOPE}" if scope is None else scope
    prof_data: dict[str, object] = {
        "client_id": "oaiapp_integ_12345678",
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
    if last_error:
        prof_data["last_error"] = last_error
    profiles: dict[str, dict[str, object]] = {profile: prof_data}
    if extra_profiles:
        profiles.update(extra_profiles)
    store_file = auth_dir / STORE_FILENAME
    store_file.write_text(
        json.dumps(
            {
                "version": STORE_VERSION,
                "active_profile": profile,
                "profiles": profiles,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    os.chmod(store_file, file_mode)
    os.chmod(auth_dir, dir_mode)
    if os.name == "nt" and file_mode == 0o600 and dir_mode == 0o700:
        from agent_voice_input.openai_oauth import _win32_harden_private_dacl

        _win32_harden_private_dacl(auth_dir, is_dir=True)
        _win32_harden_private_dacl(store_file, is_dir=False)
    return store_file


def _sse_bytes(deltas: list[str], *, failed_payload: dict[str, object] | None = None) -> bytes:
    frames: list[str] = []
    for d in deltas:
        frames.append(f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': d}, ensure_ascii=False)}\n\n")
    if failed_payload is not None:
        frames.append(f"data: {json.dumps(failed_payload, ensure_ascii=False)}\n\n")
    else:
        frames.append(
            f"data: {json.dumps({'type': 'response.completed', 'response': {'id': 'resp_ok'}}, ensure_ascii=False)}\n\n"
        )
    return "".join(frames).encode("utf-8")


class _StubAsr(BaseAsrProvider):
    provider_name = "dashscope"

    def __init__(self) -> None:
        pass

    def transcribe(self, wav_bytes: bytes, context: AsrContext | None = None, **_kw: object) -> AsrResult:
        return AsrResult(text="测试语音", provider="dashscope", model="qwen3-asr-flash", latency_ms=5)


class _StubPlatform:
    def __init__(self) -> None:
        self.huds: list[tuple[str, str]] = []
        self.wav = pack_pcm16_mono_wav([2000, -2000] * 4000)

    def get_foreground_window(self) -> ForegroundWindow:
        return ForegroundWindow(hwnd=1, process="Terminal", title="zsh")

    def start_recording(self, **_kw: object) -> None:
        pass

    def stop_recording(self) -> tuple[bytes, str]:
        return self.wav, "stub"

    def paste_text(self, text: str, **_kw: object) -> PasteOutcome:
        return PasteOutcome(pasted=True, clipboard_written=True, mode="paste")

    def show_hud(self, state: str, text: str = "", **_kw: object) -> None:
        self.huds.append((state, text))

    def hide_hud(self) -> None:
        pass

    def beep(self, *_a: object, **_kw: object) -> None:
        pass

    def close(self, **_kw: object) -> None:
        pass


class ChatGptOAuthAutoRoutingTests(unittest.TestCase):
    """Safe auto-routing matrix: never silently fall back to paid API keys when OAuth exists."""

    @unittest.skipIf(os.name == "nt", "POSIX-only: chmod 0644/0755 OAuth permission rejection assertions")
    def test_auto_routing_safety_matrix(self) -> None:
        paid_keys = {
            "OPENAI_API_KEY": "sk-paid-openai-1234567890",
            "DEEPSEEK_API_KEY": "sk-unit-dummy-000002",
            "DASHSCOPE_API_KEY": "sk-dash-asr-1234567890",
        }
        cfg = Config(refiner=RefinerConfig(provider="auto"))

        # 1. Never logged in (no auth/chatgpt.json) -> falls through to paid API key (deepseek before openai)
        with tempfile.TemporaryDirectory() as td:
            env = {"HOME": td, **paid_keys}
            creds = resolve_credentials(cfg, env)
            self.assertEqual(select_refiner_provider(cfg, creds, env), "deepseek")
            pipe = explain_pipeline_selection(cfg, creds, env)
            self.assertEqual(pipe["refiner"]["provider"], "deepseek")
            self.assertTrue(pipe["refiner"]["ready"])

        # 2. Explicitly logged_out -> falls through to paid API key
        with tempfile.TemporaryDirectory() as td:
            _write_oauth_store(Path(td), status="logged_out")
            env = {"HOME": td, **paid_keys}
            creds = resolve_credentials(cfg, env)
            self.assertEqual(select_refiner_provider(cfg, creds, env), "deepseek")
            pipe = explain_pipeline_selection(cfg, creds, env)
            self.assertEqual(pipe["refiner"]["provider"], "deepseek")
            self.assertTrue(pipe["refiner"]["ready"])

        # 3. Connected with required scope -> picks chatgpt (ready=True)
        with tempfile.TemporaryDirectory() as td:
            _write_oauth_store(Path(td), status="connected")
            env = {"HOME": td, **paid_keys}
            creds = resolve_credentials(cfg, env)
            self.assertEqual(select_refiner_provider(cfg, creds, env), "chatgpt")
            pipe = explain_pipeline_selection(cfg, creds, env)
            self.assertEqual(pipe["refiner"]["provider"], "chatgpt")
            self.assertTrue(pipe["refiner"]["ready"])

        # 4. reauth_required -> LOCKS chatgpt (ready=False), MUST NOT fall through to paid API keys
        with tempfile.TemporaryDirectory() as td:
            _write_oauth_store(Path(td), status="reauth_required", last_error="invalid_grant")
            env = {"HOME": td, **paid_keys}
            creds = resolve_credentials(cfg, env)
            self.assertEqual(select_refiner_provider(cfg, creds, env), "chatgpt")
            pipe = explain_pipeline_selection(cfg, creds, env)
            self.assertEqual(pipe["refiner"]["provider"], "chatgpt")
            self.assertFalse(pipe["refiner"]["ready"])
            self.assertIn("re-login required", pipe["refiner"]["reason"])

        # 5. Missing chatgpt.tokens.use.direct scope -> LOCKS chatgpt (ready=False)
        with tempfile.TemporaryDirectory() as td:
            _write_oauth_store(Path(td), status="connected", scope="openid profile email offline_access")
            env = {"HOME": td, **paid_keys}
            creds = resolve_credentials(cfg, env)
            self.assertEqual(select_refiner_provider(cfg, creds, env), "chatgpt")
            pipe = explain_pipeline_selection(cfg, creds, env)
            self.assertEqual(pipe["refiner"]["provider"], "chatgpt")
            self.assertFalse(pipe["refiner"]["ready"])
            self.assertIn("missing direct scope", pipe["refiner"]["reason"])
            self.assertIn("not falling back to paid API key", pipe["refiner"]["reason"])

        # 6. Overly open file permissions (0o644) -> LOCKS chatgpt (ready=False)
        with tempfile.TemporaryDirectory() as td:
            _write_oauth_store(Path(td), status="connected", file_mode=0o644)
            env = {"HOME": td, **paid_keys}
            creds = resolve_credentials(cfg, env)
            self.assertEqual(select_refiner_provider(cfg, creds, env), "chatgpt")
            pipe = explain_pipeline_selection(cfg, creds, env)
            self.assertEqual(pipe["refiner"]["provider"], "chatgpt")
            self.assertFalse(pipe["refiner"]["ready"])
            self.assertIn("permissions", pipe["refiner"]["reason"].lower())

        # 7. Overly open directory permissions (0o755) -> LOCKS chatgpt (ready=False)
        with tempfile.TemporaryDirectory() as td:
            _write_oauth_store(Path(td), status="connected", dir_mode=0o755)
            env = {"HOME": td, **paid_keys}
            creds = resolve_credentials(cfg, env)
            self.assertEqual(select_refiner_provider(cfg, creds, env), "chatgpt")
            pipe = explain_pipeline_selection(cfg, creds, env)
            self.assertEqual(pipe["refiner"]["provider"], "chatgpt")
            self.assertFalse(pipe["refiner"]["ready"])

        # 8. Corrupt JSON store -> LOCKS chatgpt (ready=False)
        with tempfile.TemporaryDirectory() as td:
            auth_dir = Path(td) / ".agent-voice-input" / "auth"
            auth_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(auth_dir, 0o700)
            bad_file = auth_dir / STORE_FILENAME
            bad_file.write_text("{corrupt-json", encoding="utf-8")
            os.chmod(bad_file, 0o600)
            env = {"HOME": td, **paid_keys}
            creds = resolve_credentials(cfg, env)
            self.assertEqual(select_refiner_provider(cfg, creds, env), "chatgpt")
            pipe = explain_pipeline_selection(cfg, creds, env)
            self.assertEqual(pipe["refiner"]["provider"], "chatgpt")
            self.assertFalse(pipe["refiner"]["ready"])
            self.assertIn("auth store error", pipe["refiner"]["reason"])

    def test_auto_explicit_api_key_env_and_base_url_precedence_over_oauth(self) -> None:
        paid_keys = {
            "OPENAI_API_KEY": "sk-paid-openai-1234567890",
            "DEEPSEEK_API_KEY": "sk-unit-dummy-000002",
        }
        cfg_key_env = Config(refiner=RefinerConfig(provider="auto", api_key_env="OPENAI_API_KEY"))
        cfg_base_url = Config(refiner=RefinerConfig(provider="auto", base_url=OPENAI_DEFAULT_BASE_URL))

        for oauth_status in ("connected", "reauth_required"):
            with tempfile.TemporaryDirectory() as td:
                _write_oauth_store(
                    Path(td),
                    status=oauth_status,
                    last_error="invalid_grant" if oauth_status == "reauth_required" else "",
                )
                env = {"HOME": td, **paid_keys}
                for cfg in (cfg_key_env, cfg_base_url):
                    creds = resolve_credentials(cfg, env)
                    self.assertEqual(select_refiner_provider(cfg, creds, env), "openai")
                    pipe = explain_pipeline_selection(cfg, creds, env)
                    self.assertEqual(pipe["refiner"]["provider"], "openai")
                    self.assertTrue(pipe["refiner"]["ready"])
                    self.assertIn("inferred from explicit refiner config", pipe["refiner"]["reason"])


class ChatGptOAuthConfigContractTests(unittest.TestCase):
    """config.py contract for chatgpt canonical name, codex alias, forbidden fields, and effort defaults."""

    def test_chatgpt_canonical_codex_alias_and_effort_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg_dir = home / ".agent-voice-input"
            cfg_dir.mkdir(parents=True)

            # Canonical provider = "chatgpt"
            cfg_path = cfg_dir / "config.toml"
            cfg_path.write_text('[refiner]\nprovider = "chatgpt"\n', encoding="utf-8")
            cfg_cg, _ = load_config(config_path=cfg_path, env={"HOME": td})
            self.assertEqual(cfg_cg.refiner.provider, "chatgpt")
            self.assertFalse(cfg_cg.refiner._configured_as_codex)
            self.assertEqual(cfg_cg.refiner.effective_model("chatgpt"), "gpt-6.1-terra")
            self.assertEqual(cfg_cg.refiner.effective_effort("chatgpt"), "low")
            self.assertEqual(cfg_cg.refiner.effective_api("chatgpt"), "responses")
            self.assertEqual(cfg_cg.refiner.effective_base_url("chatgpt"), OPENAI_DEFAULT_BASE_URL)

            # Backward-compatible alias provider = "codex"
            cfg_path.write_text('[refiner]\nprovider = "codex"\n', encoding="utf-8")
            cfg_alias, _ = load_config(config_path=cfg_path, env={"HOME": td})
            self.assertEqual(cfg_alias.refiner.provider, "chatgpt")
            self.assertTrue(cfg_alias.refiner._configured_as_codex)
            self.assertEqual(cfg_alias.refiner.effective_model("chatgpt"), "gpt-6.1-terra")
            self.assertEqual(cfg_alias.refiner.effective_effort("chatgpt"), "low")

            # Explicit gpt-6-luna keeps default effort = "none", while default gpt-6.1-terra & other models use "low"
            cfg_path.write_text('[refiner]\nprovider = "chatgpt"\nmodel = "gpt-6-luna"\n', encoding="utf-8")
            cfg_cg_luna, _ = load_config(config_path=cfg_path, env={"HOME": td})
            self.assertEqual(cfg_cg_luna.refiner.effective_effort("chatgpt"), "none")

            cfg_path.write_text('[refiner]\nprovider = "chatgpt"\nmodel = "gpt-5.4-mini"\n', encoding="utf-8")
            cfg_other, _ = load_config(config_path=cfg_path, env={"HOME": td})
            self.assertEqual(cfg_other.refiner.effective_effort("chatgpt"), "low")

            # Official OpenAI API key defaults to gpt-6.1-terra / effort="low"; explicit gpt-6-luna defaults to effort="none"
            cfg_path.write_text('[refiner]\nprovider = "openai"\n', encoding="utf-8")
            cfg_oai_def, _ = load_config(config_path=cfg_path, env={"HOME": td})
            self.assertEqual(cfg_oai_def.refiner.effective_model("openai"), "gpt-6.1-terra")
            self.assertEqual(cfg_oai_def.refiner.effective_effort("openai"), "low")

            cfg_path.write_text('[refiner]\nprovider = "openai"\nmodel = "gpt-6-luna"\n', encoding="utf-8")
            cfg_oai_luna, _ = load_config(config_path=cfg_path, env={"HOME": td})
            self.assertEqual(cfg_oai_luna.refiner.effective_effort("openai"), "none")

            cfg_path.write_text('[refiner]\nprovider = "openai"\nmodel = "gpt-5.4-mini"\n', encoding="utf-8")
            cfg_oai_mini, _ = load_config(config_path=cfg_path, env={"HOME": td})
            self.assertEqual(cfg_oai_mini.refiner.effective_effort("openai"), "low")

    def test_chatgpt_forbids_base_url_api_key_env_chat_completions_and_backend_api_urls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.toml"

            for prov in ("chatgpt", "codex"):
                # Forbid base_url
                cfg_path.write_text(
                    f'[refiner]\nprovider = "{prov}"\nbase_url = "https://gateway.example.com/v1"\n',
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError) as ctx_bu:
                    load_config(config_path=cfg_path, env={"HOME": td})
                self.assertIn("base_url", str(ctx_bu.exception))

                # Forbid api_key_env
                cfg_path.write_text(
                    f'[refiner]\nprovider = "{prov}"\napi_key_env = "CUSTOM_OAI_KEY"\n',
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError) as ctx_ak:
                    load_config(config_path=cfg_path, env={"HOME": td})
                self.assertIn("api_key_env", str(ctx_ak.exception))

                # Forbid chat-completions
                cfg_path.write_text(
                    f'[refiner]\nprovider = "{prov}"\napi = "chat-completions"\n',
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError) as ctx_api:
                    load_config(config_path=cfg_path, env={"HOME": td})
                self.assertIn("responses", str(ctx_api.exception))

            # Forbid ANY chatgpt.com/backend-api/* across all providers (both refiner and asr)
            for forbidden in (
                "https://chatgpt.com/backend-api/codex",
                "https://chatgpt.com/backend-api/transcribe",
                "https://www.chatgpt.com/backend-api/codex/responses",
            ):
                cfg_path.write_text(
                    f'[refiner]\nprovider = "openai-compatible"\nmodel = "test-model"\nbase_url = "{forbidden}"\n',
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError) as ctx_ref_fb:
                    load_config(config_path=cfg_path, env={"HOME": td})
                self.assertIn("backend-api", str(ctx_ref_fb.exception))

                cfg_path.write_text(
                    f'[asr]\nprovider = "openai-compatible"\nmodel = "test-asr"\nbase_url = "{forbidden}"\n',
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError) as ctx_asr_fb:
                    load_config(config_path=cfg_path, env={"HOME": td})
                self.assertIn("backend-api", str(ctx_asr_fb.exception))


class ChatGptOAuthRefinerProtocolTests(unittest.TestCase):
    """OpenAIResponsesRefiner contract in chatgpt OAuth vs official openai vs custom gateway modes."""

    def test_headers_prompt_cache_key_and_session_id_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _write_oauth_store(home, access_token="oauth-hdr-tok-1", account_sub="sub-hdr-001")

            # 1. chatgpt OAuth mode: official /v1/responses, NO spoofed Codex headers, HAS session-id & prompt_cache_key
            cg_reqs: list[HttpRequest] = []

            def _cg_tx(req: HttpRequest) -> HttpResponse:
                cg_reqs.append(req)
                return HttpResponse(200, {"content-type": "text/event-stream"}, _sse_bytes(["清理完成"]))

            cfg_cg = Config(refiner=RefinerConfig(provider="chatgpt", timeout_sec=6.0))
            ref_cg = OpenAIResponsesRefiner(cfg_cg, provider_name="chatgpt", env={"HOME": str(home)}, transport=_cg_tx)
            try:
                res_cg = ref_cg.refine("测试文本")
                self.assertEqual(res_cg.used_fallback, "")
                self.assertEqual(res_cg.text, "清理完成")
            finally:
                ref_cg.close()

            self.assertEqual(len(cg_reqs), 1)
            req_cg = cg_reqs[0]
            self.assertEqual(req_cg.url, "https://api.openai.com/v1/responses")
            hdrs_cg = {k.lower(): v for k, v in req_cg.headers.items()}
            self.assertEqual(hdrs_cg.get("authorization"), "Bearer oauth-hdr-tok-1")
            self.assertIn("session-id", hdrs_cg)
            self.assertTrue(hdrs_cg["session-id"].strip())
            self.assertNotIn("codex_cli_rs", hdrs_cg.get("user-agent", "").lower())
            for forbidden_hdr in ("originator", "chatgpt-account-id", "x-codex-routing-hint", "thread-id", "cookie"):
                self.assertNotIn(forbidden_hdr, hdrs_cg)
            body_cg = json.loads(req_cg.body.decode("utf-8"))
            self.assertIn("prompt_cache_key", body_cg)
            self.assertNotIn("service_tier", body_cg)

            # 2. Official OpenAI API key mode: HAS prompt_cache_key, NO session-id
            oai_reqs: list[HttpRequest] = []

            def _oai_tx(req: HttpRequest) -> HttpResponse:
                oai_reqs.append(req)
                return HttpResponse(200, {"content-type": "text/event-stream"}, _sse_bytes(["官方密钥完成"]))

            cfg_oai = Config(refiner=RefinerConfig(provider="openai", api="responses", timeout_sec=6.0))
            oai_env = {"HOME": str(home), "OPENAI_API_KEY": "sk-official-key-123456"}
            ref_oai = OpenAIResponsesRefiner(
                cfg_oai,
                resolve_credentials(cfg_oai, oai_env),
                provider_name="openai",
                env=oai_env,
                transport=_oai_tx,
            )
            try:
                res_oai = ref_oai.refine("测试文本")
                self.assertEqual(res_oai.used_fallback, "")
            finally:
                ref_oai.close()
            hdrs_oai = {k.lower(): v for k, v in oai_reqs[0].headers.items()}
            body_oai = json.loads(oai_reqs[0].body.decode("utf-8"))
            self.assertNotIn("session-id", hdrs_oai)
            self.assertIn("prompt_cache_key", body_oai)

            # 3. Custom gateway (openai with custom base_url): MUST NOT leak prompt_cache_key or session-id
            gw_reqs: list[HttpRequest] = []

            def _gw_tx(req: HttpRequest) -> HttpResponse:
                gw_reqs.append(req)
                return HttpResponse(200, {"content-type": "text/event-stream"}, _sse_bytes(["自定义网关完成"]))

            cfg_gw = Config(
                refiner=RefinerConfig(
                    provider="openai",
                    api="responses",
                    base_url="https://gateway.example.com/v1",
                    timeout_sec=6.0,
                )
            )
            ref_gw = OpenAIResponsesRefiner(
                cfg_gw,
                resolve_credentials(cfg_gw, oai_env),
                provider_name="openai",
                env=oai_env,
                transport=_gw_tx,
            )
            try:
                res_gw = ref_gw.refine("测试文本")
                self.assertEqual(res_gw.used_fallback, "")
            finally:
                ref_gw.close()
            hdrs_gw = {k.lower(): v for k, v in gw_reqs[0].headers.items()}
            body_gw = json.loads(gw_reqs[0].body.decode("utf-8"))
            self.assertNotIn("session-id", hdrs_gw)
            self.assertNotIn("prompt_cache_key", body_gw)

    def test_401_single_refresh_passes_rejected_token_and_profile_and_stops_on_second_401(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _write_oauth_store(
                home,
                profile="work",
                access_token="oauth-stale-401-a",
                refresh_token="rt-work-401-a",
                account_sub="sub-work-401",
            )

            # Case A: First 401 refreshes once with exact rejected_access_token & profile, retry succeeds
            seen_get_calls: list[dict[str, object]] = []
            from agent_voice_input import refiner_responses as rr_mod

            orig_get_access_token = rr_mod.get_access_token

            def _spy_get_access_token(*args, **kwargs):
                seen_get_calls.append({"args": args, "kwargs": dict(kwargs)})
                return orig_get_access_token(*args, **kwargs)

            def _oauth_refresh_ok(_m, _u, _h, _b, _t):
                return (
                    200,
                    json.dumps(
                        {
                            "access_token": "oauth-fresh-401-b",
                            "refresh_token": "rt-work-401-b",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": f"openid profile email offline_access {REQUIRED_SCOPE}",
                        }
                    ).encode("utf-8"),
                )

            http_attempts: list[str] = []

            def _tx_401_then_200(req: HttpRequest) -> HttpResponse:
                auth = req.headers.get("Authorization", "")
                http_attempts.append(auth)
                if len(http_attempts) == 1:
                    return HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}')
                return HttpResponse(200, {"content-type": "text/event-stream"}, _sse_bytes(["刷新后成功"]))

            cfg = Config(refiner=RefinerConfig(provider="chatgpt", timeout_sec=6.0))
            with mock.patch.object(rr_mod, "get_access_token", side_effect=_spy_get_access_token):
                ref = OpenAIResponsesRefiner(
                    cfg,
                    provider_name="chatgpt",
                    env={"HOME": str(home)},
                    oauth_http_request_fn=_oauth_refresh_ok,
                    transport=_tx_401_then_200,
                )
                try:
                    res = ref.refine("原句")
                finally:
                    ref.close()

            self.assertEqual(res.used_fallback, "")
            self.assertEqual(res.text, "刷新后成功")
            self.assertEqual(http_attempts, ["Bearer oauth-stale-401-a", "Bearer oauth-fresh-401-b"])
            self.assertEqual(len(seen_get_calls), 2)
            refresh_kw = seen_get_calls[1]["kwargs"]
            self.assertTrue(refresh_kw["force_refresh"])
            self.assertEqual(refresh_kw["rejected_access_token"], "oauth-stale-401-a")
            self.assertEqual(refresh_kw["profile"], "work")

            # Case B: Second 401 MUST stop retrying immediately (no infinite refresh loop)
            refresh_count = [0]

            def _oauth_refresh_2(_m, _u, _h, _b, _t):
                refresh_count[0] += 1
                return (
                    200,
                    json.dumps(
                        {
                            "access_token": f"oauth-still-bad-{refresh_count[0]}",
                            "refresh_token": f"rt-still-bad-{refresh_count[0]}",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": f"openid profile email offline_access {REQUIRED_SCOPE}",
                        }
                    ).encode("utf-8"),
                )

            always_401_calls = [0]

            def _tx_always_401(_req: HttpRequest) -> HttpResponse:
                always_401_calls[0] += 1
                return HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"invalid token"}}')

            ref2 = OpenAIResponsesRefiner(
                cfg,
                provider_name="chatgpt",
                env={"HOME": str(home)},
                oauth_http_request_fn=_oauth_refresh_2,
                transport=_tx_always_401,
            )
            try:
                res2 = ref2.refine("原句二")
            finally:
                ref2.close()

            self.assertEqual(res2.used_fallback, "asr_draft")
            self.assertEqual(res2.text, "原句二")
            self.assertEqual(refresh_count[0], 1)
            self.assertEqual(always_401_calls[0], 2)

    def test_subscription_sharing_errors_fast_fallback_never_retry_http_and_sse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _write_oauth_store(home, access_token="oauth-sub-err-tok", account_sub="sub-err-001")
            cfg = Config(refiner=RefinerConfig(provider="chatgpt", timeout_sec=6.0))

            # 1. HTTP 429 subscription_sharing_usage_limit_exceeded -> 1 attempt only, usage URL hint
            http_calls = [0]

            def _tx_http_429(_req: HttpRequest) -> HttpResponse:
                http_calls[0] += 1
                return HttpResponse(
                    429,
                    {"content-type": "application/json"},
                    json.dumps(
                        {
                            "error": {
                                "code": "subscription_sharing_usage_limit_exceeded",
                                "message": "ChatGPT subscription sharing quota exceeded",
                            }
                        }
                    ).encode("utf-8"),
                )

            ref_429 = OpenAIResponsesRefiner(cfg, provider_name="chatgpt", env={"HOME": str(home)}, transport=_tx_http_429)
            try:
                r_429 = ref_429.refine("草稿四二九")
            finally:
                ref_429.close()
            self.assertEqual(http_calls[0], 1)
            self.assertEqual(r_429.used_fallback, "asr_draft")
            self.assertEqual(r_429.retries, 0)
            self.assertIn("https://chatgpt.com/settings/usage", r_429.warning)

            # 2. SSE response.failed with subscription_sharing_usage_limit_exceeded -> 1 attempt only
            sse_calls = [0]

            def _tx_sse_quota(_req: HttpRequest) -> HttpResponse:
                sse_calls[0] += 1
                return HttpResponse(
                    200,
                    {"content-type": "text/event-stream"},
                    _sse_bytes(
                        [],
                        failed_payload={
                            "type": "response.failed",
                            "response": {
                                "error": {
                                    "code": "subscription_sharing_usage_limit_exceeded",
                                    "message": "quota exhausted mid-stream",
                                }
                            },
                        },
                    ),
                )

            ref_sse = OpenAIResponsesRefiner(cfg, provider_name="chatgpt", env={"HOME": str(home)}, transport=_tx_sse_quota)
            try:
                r_sse = ref_sse.refine("草稿流式配额")
            finally:
                ref_sse.close()
            self.assertEqual(sse_calls[0], 1)
            self.assertEqual(r_sse.used_fallback, "asr_draft")
            self.assertEqual(r_sse.retries, 0)
            self.assertIn("https://chatgpt.com/settings/usage", r_sse.warning)

            # 3. Other subscription_sharing_* codes (HTTP 403/400/500 & SSE) -> retry_kind="never" (1 attempt)
            for err_code in (
                "subscription_sharing_user_not_eligible",
                "subscription_sharing_route_not_supported",
                "subscription_sharing_unsupported_capability",
            ):
                calls_n = [0]

                def _tx_sub_code(_req: HttpRequest, _code: str = err_code, _c: list[int] = calls_n) -> HttpResponse:
                    _c[0] += 1
                    return HttpResponse(
                        403,
                        {"content-type": "application/json"},
                        json.dumps({"error": {"code": _code, "message": "not eligible"}}).encode("utf-8"),
                    )

                ref_c = OpenAIResponsesRefiner(cfg, provider_name="chatgpt", env={"HOME": str(home)}, transport=_tx_sub_code)
                try:
                    r_c = ref_c.refine("草稿权限")
                finally:
                    ref_c.close()
                self.assertEqual(calls_n[0], 1, f"expected 1 attempt for {err_code}")
                self.assertEqual(r_c.used_fallback, "asr_draft")
                self.assertEqual(r_c.retries, 0)


class ChatGptOAuthDaemonLifecycleTests(unittest.TestCase):
    """Daemon OAuth stat_signature hot-reload, refcount deferred close, and 14-day idle keepalive."""

    def test_hot_reload_preserves_pool_on_token_rotation_and_swaps_safely_with_deferred_close(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            env = {
                "HOME": str(home),
                "DASHSCOPE_API_KEY": "sk-dash-hotreload-1234",
                "DEEPSEEK_API_KEY": "sk-ds-hotreload-1234",
            }
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_StubPlatform(),
                asr_provider=_StubAsr(),
                tracker=tracker,
            )
            try:
                # Initially no OAuth -> auto picked deepseek
                self.assertEqual(daemon.resolved_refiner_provider, "deepseek")
                ref_ds = daemon.refiner

                # 1. First login -> hot-reload switches to chatgpt
                store_path = _write_oauth_store(
                    home,
                    status="connected",
                    access_token="oauth-v1",
                    account_sub="sub-user-a",
                )
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertIsNot(daemon.refiner, ref_ds)
                self.assertIsInstance(daemon.refiner, OpenAIResponsesRefiner)
                ref_cg_a = daemon.refiner

                # 2. Normal token rotation on same connected (profile, account_sub) -> preserves refiner & pool!
                orig_mtime_ns = store_path.stat().st_mtime_ns
                _write_oauth_store(
                    home,
                    status="connected",
                    access_token="oauth-v2-rotated-longer-token",
                    account_sub="sub-user-a",
                )
                # Ensure stat_signature definitely changes even on coarse filesystems
                os.utime(store_path, ns=(orig_mtime_ns + 2_000_000_000, orig_mtime_ns + 2_000_000_000))
                self.assertFalse(daemon._maybe_hot_reload_oauth_refiner())
                self.assertIs(daemon.refiner, ref_cg_a)

                # 3. Account switch while old refiner is pinned by an in-flight utterance -> deferred close!
                closed_flag = [False]
                orig_close = ref_cg_a.close

                def _tracked_close() -> None:
                    closed_flag[0] = True
                    orig_close()

                ref_cg_a.close = _tracked_close  # type: ignore[method-assign]
                pinned = daemon._acquire_pinned_refiner()
                self.assertIs(pinned, ref_cg_a)

                cur_mtime_ns = store_path.stat().st_mtime_ns
                _write_oauth_store(
                    home,
                    status="connected",
                    access_token="oauth-v3-user-b",
                    account_sub="sub-user-b",
                )
                os.utime(store_path, ns=(cur_mtime_ns + 2_000_000_000, cur_mtime_ns + 2_000_000_000))
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertIsNot(daemon.refiner, ref_cg_a)
                # Must NOT close old refiner yet while pinned in-flight
                self.assertFalse(closed_flag[0])
                self.assertIn(id(ref_cg_a), daemon._retiring_refiners)

                # Releasing the in-flight utterance closes the retired refiner cleanly
                daemon._release_pinned_refiner(pinned)
                self.assertTrue(closed_flag[0])
                self.assertNotIn(id(ref_cg_a), daemon._retiring_refiners)

                # 4. Transition to reauth_required -> swaps refiner, stays locked on chatgpt (ready=False)
                cur_mtime_ns = store_path.stat().st_mtime_ns
                _write_oauth_store(
                    home,
                    status="reauth_required",
                    account_sub="sub-user-b",
                    last_error="invalid_grant",
                )
                os.utime(store_path, ns=(cur_mtime_ns + 2_000_000_000, cur_mtime_ns + 2_000_000_000))
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertFalse(daemon.active_pipeline["refiner"]["ready"])

                # 5. Logout -> auto safely switches back to deepseek
                cur_mtime_ns = store_path.stat().st_mtime_ns
                _write_oauth_store(home, status="logged_out", account_sub="sub-user-b")
                os.utime(store_path, ns=(cur_mtime_ns + 2_000_000_000, cur_mtime_ns + 2_000_000_000))
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())
                self.assertEqual(daemon.resolved_refiner_provider, "deepseek")
                self.assertTrue(daemon.active_pipeline["refiner"]["ready"])
            finally:
                daemon.close()

    def test_14_day_idle_keepalive_trigger_and_clean_close(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            _write_oauth_store(home, status="connected", access_token="oauth-ka-1", account_sub="sub-ka-1")
            env = {"HOME": str(home), "DASHSCOPE_API_KEY": "sk-dash-ka-1234"}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt"))
            now_clock = [100_000.0]

            entered_evt = threading.Event()
            release_evt = threading.Event()
            cancel_observed = threading.Event()
            keepalive_calls: list[dict[str, object]] = []

            def _fake_keepalive(
                auth_dir: Path,
                *,
                timeout_sec: float = 15.0,
                cancel_check=None,
                http_request_fn=None,
            ) -> bool:
                from agent_voice_input.openai_oauth import OAuthCancelledError

                keepalive_calls.append(
                    {
                        "auth_dir": auth_dir,
                        "timeout_sec": timeout_sec,
                        "has_http_fn": callable(http_request_fn),
                    }
                )
                entered_evt.set()
                deadline_w = time.monotonic() + 3.0
                while time.monotonic() < deadline_w:
                    if cancel_check is not None and cancel_check():
                        cancel_observed.set()
                        raise OAuthCancelledError("daemon stopping")
                    if release_evt.wait(timeout=0.02):
                        return True
                return False

            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_StubPlatform(),
                asr_provider=_StubAsr(),
                tracker=tracker,
                clock_fn=lambda: now_clock[0],
            )
            try:
                with mock.patch("agent_voice_input.daemon.maybe_keepalive_refresh", side_effect=_fake_keepalive):
                    # Not triggered while recording
                    daemon._recording_active = True
                    self.assertFalse(daemon._maybe_oauth_keepalive(force=True))
                    daemon._recording_active = False

                    # Triggered in idle state
                    self.assertTrue(daemon._maybe_oauth_keepalive())
                    self.assertTrue(entered_evt.wait(timeout=2.0))
                    # Second call while thread still active is skipped (deduped)
                    self.assertFalse(daemon._maybe_oauth_keepalive(force=True))
                    release_evt.set()
                    th = daemon._keepalive_thread
                    if th is not None:
                        th.join(timeout=2.0)

                    # Within 6h interval -> skipped without force
                    now_clock[0] += 3600.0
                    self.assertFalse(daemon._maybe_oauth_keepalive())

                    # After 6h interval -> triggers again and is cancelled cleanly during daemon.close()
                    entered_evt.clear()
                    release_evt.clear()
                    cancel_observed.clear()
                    now_clock[0] += 6 * 3600.0
                    self.assertTrue(daemon._maybe_oauth_keepalive())
                    self.assertTrue(entered_evt.wait(timeout=2.0))
                    daemon.close()
                    self.assertTrue(cancel_observed.is_set())
                    self.assertIsNone(daemon._keepalive_thread)
                    # After stop, _maybe_oauth_keepalive refuses to start any thread
                    self.assertFalse(daemon._maybe_oauth_keepalive(force=True))
                    self.assertEqual(len(keepalive_calls), 2)
                    self.assertEqual(keepalive_calls[0]["auth_dir"], home / ".agent-voice-input" / "auth")
                    self.assertGreater(float(keepalive_calls[0]["timeout_sec"]), 0.0)
                    self.assertTrue(keepalive_calls[0]["has_http_fn"])
            finally:
                release_evt.set()
                daemon.close()


class ChatGptOAuthDoctorPingAndSetupTests(unittest.TestCase):
    """doctor / doctor --ping (--no-infer & streaming) / setup: auth zero touch of ~/.codex/auth.json + codex alias hints."""

    def test_zero_touch_of_legacy_codex_auth_json_and_codex_alias_migration_hint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # Plant a legacy ~/.codex/auth.json that MUST be completely ignored by the auth path
            # (independent from Codex CLI terminal-title integration reading ~/.codex/config.toml).
            legacy_codex = home / ".codex"
            legacy_codex.mkdir(parents=True)
            (legacy_codex / "auth.json").write_text(
                json.dumps(
                    {
                        "auth_mode": "chatgpt",
                        "tokens": {"access_token": "legacy-codex-tok", "account_id": "acct-legacy"},
                    }
                ),
                encoding="utf-8",
            )
            cfg_dir = home / ".agent-voice-input"
            cfg_dir.mkdir(parents=True)
            cfg_path = cfg_dir / "config.toml"
            cfg_path.write_text('[refiner]\nprovider = "codex"\n', encoding="utf-8")

            env = {"HOME": str(home), "DASHSCOPE_API_KEY": "sk-dash-doc-1234"}
            cfg, _ = load_config(config_path=cfg_path, env=env)
            self.assertEqual(cfg.refiner.provider, "chatgpt")
            self.assertTrue(cfg.refiner._configured_as_codex)

            # Inspecting OAuth status MUST ignore ~/.codex/auth.json
            st = inspect_chatgpt_oauth_status(env)
            self.assertEqual(st["status"], "not_configured")
            self.assertFalse(st["connected"])

            # Offline doctor reports FAIL with codex->openai migration hint
            buf = io.StringIO()
            with (
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value={"session_kind": "x11", "desktop": "gnome", "is_desktop": True}),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.platform", "linux"),
                mock.patch("sys.stdout", buf),
            ):
                rc = cli_doctor_mod._cmd_doctor(cfg, env)
            out = buf.getvalue()
            self.assertEqual(rc, 1)
            self.assertIn("[refiner]   FAIL chatgpt", out)
            self.assertIn("not logged in", out)
            self.assertIn("agent-voice-input auth login", out)
            self.assertIn('refiner.provider = "openai"', out)

            # Canonical provider = "chatgpt" does NOT include the codex migration hint
            cfg_canon = Config(refiner=RefinerConfig(provider="chatgpt"))
            buf2 = io.StringIO()
            with (
                mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value={"session_kind": "x11", "desktop": "gnome", "is_desktop": True}),
                mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                mock.patch("sys.platform", "linux"),
                mock.patch("sys.stdout", buf2),
            ):
                rc2 = cli_doctor_mod._cmd_doctor(cfg_canon, env)
            out2 = buf2.getvalue()
            self.assertEqual(rc2, 1)
            self.assertIn("agent-voice-input auth login", out2)
            self.assertNotIn('refiner.provider = "openai"', out2)

    @unittest.skipIf(os.name == "nt", "POSIX-only: chmod 0644 OAuth doctor permission assertions")
    def test_doctor_covers_all_oauth_error_states_and_setup_init_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = {"HOME": str(home), "DASHSCOPE_API_KEY": "sk-dash-states-1234"}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt"))

            def _run_doc() -> tuple[int, str]:
                buf = io.StringIO()
                with (
                    mock.patch("agent_voice_input.platform_linux.probe_linux_host", return_value={"session_kind": "x11", "desktop": "gnome", "is_desktop": True}),
                    mock.patch("agent_voice_input.audio_proc.resolve_ffmpeg_bin", return_value="/usr/bin/ffmpeg"),
                    mock.patch("sys.platform", "linux"),
                    mock.patch("sys.stdout", buf),
                ):
                    rc = cli_doctor_mod._cmd_doctor(cfg, env)
                return rc, buf.getvalue()

            # 1. Missing scope
            _write_oauth_store(home, status="connected", scope="openid profile email")
            rc, out = _run_doc()
            self.assertEqual(rc, 1)
            self.assertIn("missing required scope 'chatgpt.tokens.use.direct'", out)

            # 2. Overly open permissions
            _write_oauth_store(home, status="connected", file_mode=0o644)
            rc, out = _run_doc()
            self.assertEqual(rc, 1)
            self.assertIn("chmod 700", out)
            self.assertIn("chmod 600", out)

            # 3. Logged out
            _write_oauth_store(home, status="logged_out")
            rc, out = _run_doc()
            self.assertEqual(rc, 1)
            self.assertIn("-> logged out", out)

            # 4. Connected (non-default profile + masked email)
            _write_oauth_store(home, status="connected", profile="work", email="dev@example.com")
            rc, out = _run_doc()
            self.assertIn("[refiner]   OK chatgpt", out)
            self.assertIn("auth=oauth/connected", out)
            self.assertIn("profile=work", out)

            # 5. Setup unready-refiner row formatting (connected vs not logged in)
            env_no_asr = {"HOME": str(home)}
            pipe_ready = explain_pipeline_selection(cfg, resolve_credentials(cfg, env_no_asr), env_no_asr)
            row_ready = cli_setup_mod._format_init_unready_refiner_row(
                pipe_ready, cfg=cfg, creds=resolve_credentials(cfg, env_no_asr)
            )
            self.assertIsNotNone(row_ready)
            self.assertIn("ChatGPT OAuth signed in", row_ready or "")

            _write_oauth_store(home, status="logged_out")
            pipe_unready = explain_pipeline_selection(cfg, resolve_credentials(cfg, env_no_asr), env_no_asr)
            row_unready = cli_setup_mod._format_init_unready_refiner_row(
                pipe_unready, cfg=cfg, creds=resolve_credentials(cfg, env_no_asr)
            )
            self.assertIsNotNone(row_unready)
            self.assertIn("agent-voice-input auth login", row_unready or "")

    def test_doctor_ping_streaming_and_no_infer_models_probe_with_401_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _write_oauth_store(
                home,
                status="connected",
                profile="personal",
                access_token="oauth-ping-tok-1",
                refresh_token="rt-ping-1",
                account_sub="sub-ping-1",
            )
            env = {"HOME": str(home)}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt"))
            creds = resolve_credentials(cfg, env)

            # 1. Streaming live probe (allow_inference=True)
            seen_live: list[HttpRequest] = []

            def _live_tx(req: HttpRequest) -> HttpResponse:
                seen_live.append(req)
                return HttpResponse(200, {"content-type": "text/event-stream"}, _sse_bytes(["ok"]))

            st_live, _ms_live, msg_live = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg,
                creds=creds,
                env=env,
                base_url="",
                transport=_live_tx,
                cache={},
                target_model="gpt-6-luna",
                allow_inference=True,
                timeout_sec=5.0,
            )
            self.assertEqual(st_live, "OK", msg_live)
            self.assertEqual(len(seen_live), 1)
            self.assertEqual(seen_live[0].url, "https://api.openai.com/v1/responses")
            self.assertEqual(seen_live[0].headers.get("Authorization"), "Bearer oauth-ping-tok-1")

            # 2. --no-infer probe (allow_inference=False): GET /v1/models with 401 -> single refresh -> 200 OK
            seen_models: list[HttpRequest] = []

            def _models_tx(req: HttpRequest) -> HttpResponse:
                seen_models.append(req)
                if len(seen_models) == 1:
                    return HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}')
                return HttpResponse(
                    200,
                    {"content-type": "application/json"},
                    json.dumps({"object": "list", "data": [{"id": "gpt-6-luna"}]}).encode("utf-8"),
                )

            refreshed_tok = mock.MagicMock(access_token="oauth-ping-tok-2", profile="personal", account_sub="sub-ping-1")
            from agent_voice_input import openai_oauth as oauth_mod

            orig_get = oauth_mod.get_access_token
            refresh_kwargs_seen: list[dict[str, object]] = []

            def _mock_get_access_token(*args, **kwargs):
                if kwargs.get("force_refresh"):
                    refresh_kwargs_seen.append(dict(kwargs))
                    return refreshed_tok
                return orig_get(*args, **kwargs)

            with mock.patch("agent_voice_input.openai_oauth.get_access_token", side_effect=_mock_get_access_token):
                st_ni, _ms_ni, msg_ni = cli_ping_mod._probe_stage_ping(
                    stage="refiner",
                    provider="chatgpt",
                    cfg=cfg,
                    creds=creds,
                    env=env,
                    base_url="",
                    transport=_models_tx,
                    cache={},
                    target_model="gpt-6-luna",
                    allow_inference=False,
                    timeout_sec=5.0,
                )
            self.assertEqual(st_ni, "OK", msg_ni)
            self.assertEqual(len(seen_models), 2)
            self.assertEqual(seen_models[0].method, "GET")
            self.assertEqual(seen_models[0].url, "https://api.openai.com/v1/models")
            self.assertEqual(seen_models[0].headers.get("Authorization"), "Bearer oauth-ping-tok-1")
            self.assertEqual(seen_models[1].headers.get("Authorization"), "Bearer oauth-ping-tok-2")
            self.assertEqual(len(refresh_kwargs_seen), 1)
            self.assertEqual(refresh_kwargs_seen[0]["rejected_access_token"], "oauth-ping-tok-1")
            self.assertEqual(refresh_kwargs_seen[0]["profile"], "personal")

            # 3. --no-infer probe with 403 unauthorized -> codex alias hint when configured as codex
            cfg_alias = Config(refiner=RefinerConfig(provider="codex"))
            self.assertTrue(cfg_alias.refiner._configured_as_codex)
            st_403, _ms_403, msg_403 = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg_alias,
                creds=creds,
                env=env,
                base_url="",
                transport=lambda _r: HttpResponse(403, {"content-type": "application/json"}, b'{"error":{"message":"denied"}}'),
                cache={},
                target_model="gpt-6-luna",
                allow_inference=False,
                timeout_sec=5.0,
            )
            self.assertEqual(st_403, "FAIL")
            self.assertIn("HTTP 403", msg_403)
            self.assertIn('provider = "openai"', msg_403)


class ChatGptOAuthR1HardeningTests(unittest.TestCase):
    """Regression suite covering all 12 Step 3 R1 dual-cold-review findings."""

    def test_r1_2_corrupted_and_malformed_oauth_locks_auto_to_chatgpt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            auth_dir = home / ".agent-voice-input" / "auth"
            auth_dir.mkdir(parents=True)
            os.chmod(auth_dir, 0o700)
            store = auth_dir / "chatgpt.json"
            env = {"HOME": str(home), "DEEPSEEK_API_KEY": "sk-unit-dummy-000001"}
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            creds = resolve_credentials(cfg, env)

            # File absent -> falls through to paid API key
            self.assertEqual(select_refiner_provider(cfg, creds, env), "deepseek")

            # Intact logged_out -> falls through to paid API key
            _write_oauth_store(home, status="logged_out")
            self.assertEqual(select_refiner_provider(cfg, creds, env), "deepseek")

            # Unhashable list status, unknown status, non-dict profile, missing active_profile -> ALL lock chatgpt
            malformed_payloads = [
                {"version": 1, "active_profile": "default", "profiles": {"default": {"status": []}}},
                {"version": 1, "active_profile": "default", "profiles": {"default": {"status": "weird"}}},
                {"version": 1, "active_profile": "default", "profiles": {"default": "not-a-dict"}},
                {"version": 1, "active_profile": "missing", "profiles": {"default": {"status": "logged_out"}}},
            ]
            for payload in malformed_payloads:
                store.write_text(json.dumps(payload), encoding="utf-8")
                os.chmod(store, 0o600)
                if os.name == "nt":
                    from agent_voice_input.openai_oauth import _win32_harden_private_dacl

                    _win32_harden_private_dacl(auth_dir, is_dir=True)
                    _win32_harden_private_dacl(store, is_dir=False)
                st = inspect_chatgpt_oauth_status(env)
                self.assertEqual(st["status"], "corrupted")
                self.assertTrue(st["corrupted"])
                self.assertEqual(select_refiner_provider(cfg, creds, env), "chatgpt")

    def test_r1_2_hot_reload_config_conflict_disables_old_paid_refiner_and_worker_survives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            env = {
                "HOME": str(home),
                "DASHSCOPE_API_KEY": "sk-dash-r1-1234",
                "DEEPSEEK_API_KEY": "sk-ds-r1-paid-1234",
            }
            # api="chat-completions" is valid for deepseek, incompatible with chatgpt
            cfg = Config(refiner=RefinerConfig(provider="auto", api="chat-completions"))
            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_StubPlatform(),
                asr_provider=_StubAsr(),
                tracker=tracker,
            )
            try:
                self.assertEqual(daemon.resolved_refiner_provider, "deepseek")
                old_paid_refiner = daemon.refiner

                # User logs into ChatGPT -> auto locks chatgpt -> ConfigError conflict on api="chat-completions"
                # MUST immediately replace old paid deepseek refiner with fail-closed placeholder!
                _write_oauth_store(home, status="connected", access_token="oauth-r1-tok", account_sub="sub-r1")
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertIsNot(daemon.refiner, old_paid_refiner)
                self.assertFalse(daemon.active_pipeline["refiner"]["ready"])
                self.assertIn("chat-completions", daemon.active_pipeline["refiner"].get("reason", ""))

                res = daemon.refiner.refine("原始语音草稿")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(res.text, "原始语音草稿")
                self.assertEqual(res.provider, "chatgpt")

                # Worker run_utterance survives even if _maybe_hot_reload_oauth_refiner raises unexpectedly
                from agent_voice_input.cancel import CancelToken
                from agent_voice_input.daemon import _QueuedUtterance
                from agent_voice_input.platform_common import ForegroundWindow

                q_task = _QueuedUtterance(
                    seq_id=99,
                    raw_wav=b"",
                    audio_source="live",
                    origin_win=ForegroundWindow(hwnd=1, title="term", process="Terminal"),
                    enqueued_ts=time.monotonic(),
                    cancel_token=CancelToken(),
                    no_paste=True,
                )
                with mock.patch.object(
                    daemon, "_maybe_hot_reload_oauth_refiner", side_effect=RuntimeError("boom")
                ):
                    daemon.run_utterance(q_task)
                self.assertTrue(q_task.commit_done)
            finally:
                daemon.close()

    @unittest.skipIf(os.name == "nt", "POSIX-only: chmod 0644->0600 OAuth hot-reload detection")
    def test_r1_10_daemon_hot_reload_detects_chmod_permission_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            store_path = _write_oauth_store(
                home, status="connected", access_token="oauth-chmod-1", account_sub="sub-chmod"
            )
            os.chmod(store_path, 0o644)  # Too open initially
            env = {"HOME": str(home), "DASHSCOPE_API_KEY": "sk-dash-chmod-1234"}
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_StubPlatform(),
                asr_provider=_StubAsr(),
                tracker=tracker,
            )
            try:
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
                self.assertFalse(daemon.active_pipeline["refiner"]["ready"])

                # chmod 600 fixes permissions without changing mtime/size/inode -> hot reload detects it
                os.chmod(store_path, 0o600)
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())
                self.assertTrue(daemon.active_pipeline["refiner"]["ready"])
            finally:
                daemon.close()

    def test_r1_11_idle_daemon_auto_off_picks_up_login_and_runs_keepalive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            env = {"HOME": str(home)}
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            now_clock = [100_000.0]
            ka_called = threading.Event()

            def _fake_ka(*_args, **_kwargs) -> bool:
                ka_called.set()
                return True

            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)
            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=_StubPlatform(),
                asr_provider=_StubAsr(),
                tracker=tracker,
                clock_fn=lambda: now_clock[0],
            )
            try:
                self.assertEqual(daemon.resolved_refiner_provider, "off")
                # User logs in while daemon stays completely idle
                _write_oauth_store(home, status="connected", access_token="oauth-idle-1", account_sub="sub-idle")
                now_clock[0] += 6 * 3600.0
                with mock.patch("agent_voice_input.daemon.maybe_keepalive_refresh", side_effect=_fake_ka):
                    self.assertTrue(daemon._maybe_oauth_keepalive())
                    self.assertTrue(ka_called.wait(timeout=2.0))
                self.assertEqual(daemon.resolved_refiner_provider, "chatgpt")
            finally:
                daemon.close()

    def test_r1_3_and_4_401_account_switch_and_same_token_refuse_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            auth_dir = _write_oauth_store(
                home, status="connected", access_token="tok-acct-a", account_sub="sub-acct-a"
            ).parent
            cfg = Config(refiner=RefinerConfig(provider="chatgpt", max_retries=0))
            creds = resolve_credentials(cfg, {"HOME": str(home)})

            # Case 1: 401 refresh returns a different account_sub under the SAME profile name -> refuse retry
            calls_sw: list[HttpRequest] = []
            sw_tok = mock.MagicMock(access_token="tok-acct-b", profile="default", account_sub="sub-acct-b")
            from agent_voice_input import openai_oauth as oauth_mod

            orig_get = oauth_mod.get_access_token

            def _mock_sw(*args, **kwargs):
                if kwargs.get("force_refresh"):
                    return sw_tok
                return orig_get(*args, **kwargs)

            ref = OpenAIResponsesRefiner(
                cfg,
                creds,
                provider_name="chatgpt",
                auth_dir=auth_dir,
                env={"HOME": str(home)},
                transport=lambda r: (calls_sw.append(r) or HttpResponse(401, {}, b'{"error":{"message":"expired"}}')),
            )
            try:
                with mock.patch("agent_voice_input.refiner_responses.get_access_token", side_effect=_mock_sw):
                    res = ref.refine("测试切号拦截")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(len(calls_sw), 1)
                self.assertIn("account changed", res.warning.lower())

                # Case 2: 401 refresh returns identical rejected_access_token -> refuse retry (1 request only)
                calls_same: list[HttpRequest] = []
                same_tok = mock.MagicMock(access_token="tok-acct-a", profile="default", account_sub="sub-acct-a")

                def _mock_same(*args, **kwargs):
                    if kwargs.get("force_refresh"):
                        return same_tok
                    return orig_get(*args, **kwargs)

                ref.transport = lambda r: (
                    calls_same.append(r) or HttpResponse(401, {}, b'{"error":{"message":"expired"}}')
                )
                with mock.patch("agent_voice_input.refiner_responses.get_access_token", side_effect=_mock_same):
                    res_same = ref.refine("测试旧令牌拦截")
                self.assertEqual(res_same.used_fallback, "asr_draft")
                self.assertEqual(len(calls_same), 1)

                # Case 3: cli_ping --no-infer also stops on same rejected token and account switch
                calls_ping: list[HttpRequest] = []
                with mock.patch("agent_voice_input.openai_oauth.get_access_token", side_effect=_mock_same):
                    st_p, _ms_p, _msg_p = cli_ping_mod._probe_stage_ping(
                        stage="refiner",
                        provider="chatgpt",
                        cfg=cfg,
                        creds=creds,
                        env={"HOME": str(home)},
                        base_url="",
                        transport=lambda r: (calls_ping.append(r) or HttpResponse(401, {}, b"{}")),
                        cache={},
                        allow_inference=False,
                    )
                self.assertEqual(st_p, "FAIL")
                self.assertEqual(len(calls_ping), 1)
            finally:
                ref.close()

    def test_r1_4_proactive_refresh_transient_cooldown_avoids_triple_hit(self) -> None:
        from agent_voice_input.openai_oauth import OAuthTransientError

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # Token is NOT expired (+60s) but inside 120s proactive refresh leeway
            store_path = _write_oauth_store(
                home,
                status="connected",
                access_token="tok-unexpired-1",
                account_sub="sub-cd",
                expires_at=int(time.time()) + 60,
                earliest_refresh_at=int(time.time()) - 10,
            )
            now_mono = [500.0]
            oauth_calls: list[str] = []

            def _failing_oauth_http(method, url, headers, body, timeout_sec):
                oauth_calls.append(url)
                raise OAuthTransientError("temporary 503")

            cfg = Config(refiner=RefinerConfig(provider="chatgpt", max_retries=0))
            creds = resolve_credentials(cfg, {"HOME": str(home)})
            ref = OpenAIResponsesRefiner(
                cfg,
                creds,
                provider_name="chatgpt",
                auth_dir=store_path.parent,
                oauth_http_request_fn=_failing_oauth_http,
                env={"HOME": str(home)},
                transport=lambda _r: HttpResponse(200, {"content-type": "text/event-stream"}, _sse_bytes(["精修成功"])),
                clock_fn=lambda: now_mono[0],
            )
            try:
                # 1st call hits proactive refresh -> transient failure -> records 30s cooldown & reuses unexpired token
                r1 = ref.refine("第一次口述")
                self.assertEqual(r1.text, "精修成功")
                self.assertEqual(len(oauth_calls), 1)

                # 2nd & 3rd calls within 30s cooldown reuse unexpired token WITHOUT hitting refresh endpoint again
                now_mono[0] += 5.0
                r2 = ref.refine("第二次口述")
                self.assertEqual(r2.text, "精修成功")
                now_mono[0] += 5.0
                r3 = ref.refine("第三次口述")
                self.assertEqual(r3.text, "精修成功")
                self.assertEqual(len(oauth_calls), 1)

                # Changing file stat_signature immediately skips cooldown
                cur_mtime = store_path.stat().st_mtime_ns
                os.utime(store_path, ns=(cur_mtime + 1_000_000_000, cur_mtime + 1_000_000_000))
                r4 = ref.refine("第四次口述")
                self.assertEqual(r4.text, "精修成功")
                self.assertEqual(len(oauth_calls), 2)
            finally:
                ref.close()

    def test_r1_1_short_deadline_truncates_prewarm_wait_and_skips_401_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            auth_dir = _write_oauth_store(
                home, status="connected", access_token="tok-dl-1", account_sub="sub-dl"
            ).parent
            cfg = Config(refiner=RefinerConfig(provider="chatgpt", timeout_sec=0.12, max_retries=0))
            creds = resolve_credentials(cfg, {"HOME": str(home)})
            ref = OpenAIResponsesRefiner(
                cfg,
                creds,
                provider_name="chatgpt",
                auth_dir=auth_dir,
                env={"HOME": str(home)},
                transport=lambda _r: HttpResponse(200, {"content-type": "text/event-stream"}, _sse_bytes(["ok"])),
            )
            try:
                # Hold _prewarm_lock to simulate slow prewarm -> refine() times out cleanly within budget
                ref._prewarm_active = 1
                ref._prewarm_lock.acquire()
                try:
                    t0 = time.monotonic()
                    res_pw = ref.refine("短超时测试")
                    elapsed = time.monotonic() - t0
                finally:
                    ref._prewarm_lock.release()
                    ref._prewarm_active = 0
                self.assertEqual(res_pw.used_fallback, "asr_draft")
                self.assertIn("prewarm", res_pw.warning.lower())
                self.assertLess(elapsed, 1.0)

                # 401 when remaining budget <= 0.02s skips on_401_refresh entirely
                refresh_called = []
                fake_clock = [100.0]

                def _slow_401(_r):
                    fake_clock[0] += 0.12  # Exhausts full budget
                    return HttpResponse(401, {}, b'{"error":{"message":"expired"}}')

                ref.clock_fn = lambda: fake_clock[0]
                ref.transport = _slow_401
                with mock.patch(
                    "agent_voice_input.refiner_responses.get_access_token",
                    side_effect=lambda *a, **kw: (
                        refresh_called.append(kw)
                        or mock.MagicMock(access_token="tok-dl-2", profile="default", account_sub="sub-dl")
                    )
                    if kw.get("force_refresh")
                    else mock.MagicMock(access_token="tok-dl-1", profile="default", account_sub="sub-dl"),
                ):
                    res_401 = ref.refine("预算耗尽401")
                self.assertEqual(res_401.used_fallback, "asr_draft")
                self.assertEqual(refresh_called, [])
            finally:
                ref.close()

    def test_r1_5_forbidden_backend_api_idna_normpath_and_redirect_blocking(self) -> None:
        from agent_voice_input.asr_base import BaseAsrProvider
        from agent_voice_input.config import is_forbidden_chatgpt_backend_api_url
        from agent_voice_input.http_transport import (
            HttpTransportError,
            _KEEPALIVE_POOL,
            urllib_http_transport,
        )

        # 1. IDNA full-width dot, percent-encoding, dot-segments all blocked
        for bad_url in (
            "https://chatgpt\u3002com/backend-api/codex/responses",
            "https://chatgpt.com/%62ackend-api/codex/responses",
            "https://chatgpt.com/./backend-api/codex/responses",
            "https://chatgpt.com/v1/../backend-api/transcribe",
            "https://sub.chatgpt.com/backend-api",
        ):
            self.assertTrue(is_forbidden_chatgpt_backend_api_url(bad_url), bad_url)
            with self.assertRaises(HttpTransportError):
                urllib_http_transport(HttpRequest(url=bad_url, method="GET", headers={}, body=b"", timeout_sec=1.0))

        # 2. Same-origin redirect to /./backend-api/codex is blocked on live urllib_http_transport
        class _FakeRedirResp:
            status = 302
            headers = {"Location": "/./backend-api/codex"}
            length = 0
            chunked = False
            will_close = True
            fp = None

            def getcode(self) -> int:
                return self.status

            def read(self, _amt: int = -1) -> bytes:
                return b""

            def read1(self, _amt: int = -1) -> bytes:
                return b""

            def isclosed(self) -> bool:
                return True

            def close(self) -> None:
                pass

        acquire_calls = 0

        class _FakeRedirConn:
            sock = None
            _aborted = False

            def connect(self) -> None:
                pass

            def request(self, *_a: object, **_kw: object) -> None:
                pass

            def getresponse(self) -> _FakeRedirResp:
                return _FakeRedirResp()

            def close(self) -> None:
                pass

        def _fake_acquire(*_a: object, **_kw: object) -> tuple[_FakeRedirConn, bool]:
            nonlocal acquire_calls
            acquire_calls += 1
            return _FakeRedirConn(), False

        with mock.patch.object(_KEEPALIVE_POOL, "acquire", side_effect=_fake_acquire):
            with self.assertRaises(HttpTransportError) as redir_ctx:
                urllib_http_transport(
                    HttpRequest(
                        url="https://chatgpt.com/public/info",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=1.0,
                    ),
                    env={},
                )
        self.assertEqual(redir_ctx.exception.retry_kind, "never")
        self.assertIn("forbidden chatgpt.com/backend-api", str(redir_ctx.exception).lower())
        self.assertEqual(acquire_calls, 1)

        # 3. ASR BaseAsrProvider._send blocks forbidden URL directly
        cfg_asr = Config()
        asr_env = {"OPENAI_API_KEY": "sk-oai-test-1234"}
        asr = BaseAsrProvider(
            cfg_asr,
            resolve_credentials(cfg_asr, asr_env),
            env=asr_env,
            transport=lambda _r: (_ for _ in ()).throw(AssertionError("must not send")),
        )
        with self.assertRaises(Exception) as asr_ctx:
            asr._send(
                HttpRequest(
                    url="https://chatgpt\u3002com/./backend-api/transcribe",
                    method="POST",
                    headers={},
                    body=b"",
                    timeout_sec=1.0,
                )
            )
        self.assertIn("forbidden chatgpt.com/backend-api", str(asr_ctx.exception).lower())

    def test_r1_6_strict_official_openai_url_for_luna_effort_and_cache_key(self) -> None:
        from agent_voice_input.config import is_openai_official_url

        self.assertTrue(is_openai_official_url(""))
        self.assertTrue(is_openai_official_url("https://api.openai.com/v1"))
        self.assertTrue(is_openai_official_url("https://api.openai.com:443/v1"))
        self.assertFalse(is_openai_official_url("https://api.openai.com:8443/v1"))
        self.assertFalse(is_openai_official_url("https://foo.api.openai.com/v1"))
        self.assertFalse(is_openai_official_url("https://api.openai.com/custom/v1"))

        # gpt-6-luna default effort="none" only on strict official OpenAI endpoint
        self.assertEqual(
            RefinerConfig(provider="openai", model="gpt-6-luna", base_url="https://api.openai.com/v1").effective_effort("openai"),
            "none",
        )
        self.assertEqual(
            RefinerConfig(provider="openai", model="gpt-6-luna", base_url="https://api.openai.com:8443/v1").effective_effort("openai"),
            "low",
        )
        self.assertEqual(
            RefinerConfig(provider="openai", model="gpt-6-luna", base_url="https://foo.api.openai.com/v1").effective_effort("openai"),
            "low",
        )

    def test_r1_7_subscription_sharing_prefix_error_type_and_no_infer_403(self) -> None:
        from agent_voice_input.http_retry import classify_http_error_category, classify_http_failure

        # Unknown subscription_sharing_* in error.type on HTTP 429 -> NEVER rate_limit, retry_kind="never"
        rkind, _ra, _conc = classify_http_failure(
            "chatgpt",
            429,
            {},
            {"error": {"type": "subscription_sharing_custom_cap", "message": "cap reached"}},
        )
        self.assertEqual(rkind, "never")
        self.assertNotEqual(
            classify_http_error_category(
                429, error_type="subscription_sharing_custom_cap", error_message="cap reached", retry_kind="never"
            ),
            "rate_limited",
        )

        # cli_ping --no-infer HTTP 403 parses subscription_sharing_* code/type instead of generic unauthorized
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _write_oauth_store(home, status="connected", access_token="tok-403-1", account_sub="sub-403")
            env = {"HOME": str(home)}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt"))
            creds = resolve_credentials(cfg, env)

            st_u, _ms_u, msg_u = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg,
                creds=creds,
                env=env,
                base_url="",
                transport=lambda _r: HttpResponse(
                    403,
                    {"content-type": "application/json"},
                    b'{"error":{"code":"subscription_sharing_user_not_eligible","message":"not eligible"}}',
                ),
                cache={},
                allow_inference=False,
            )
            self.assertEqual(st_u, "FAIL")
            self.assertIn("subscription_sharing_user_not_eligible", msg_u)
            self.assertNotIn("unauthorized", msg_u.lower())

            st_lim, _ms_lim, msg_lim = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg,
                creds=creds,
                env=env,
                base_url="",
                transport=lambda _r: HttpResponse(
                    403,
                    {"content-type": "application/json"},
                    b'{"error":{"type":"subscription_sharing_usage_limit_exceeded","message":"limit hit"}}',
                ),
                cache={},
                allow_inference=False,
            )
            self.assertEqual(st_lim, "FAIL")
            self.assertIn("subscription_sharing_usage_limit_exceeded", msg_lim)
            self.assertIn("https://chatgpt.com/settings/usage", msg_lim)

    def test_r1_8_refiner_provider_false_in_toml_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            toml_p = Path(td) / "config.toml"
            toml_p.write_text("[refiner]\nprovider = false\n", encoding="utf-8")
            cfg_t, _ = load_config(config_path=toml_p, env={"HOME": td})
            self.assertEqual(cfg_t.refiner.provider, "off")
            self.assertFalse(cfg_t.refiner._configured_as_codex)

            json_p = Path(td) / "config.json"
            json_p.write_text(json.dumps({"refiner": {"provider": False}}), encoding="utf-8")
            cfg_j, _ = load_config(config_path=json_p, env={"HOME": td})
            self.assertEqual(cfg_j.refiner.provider, "off")
            self.assertFalse(cfg_j.refiner._configured_as_codex)

    def test_r1_12_probe_live_inference_preserves_codex_alias_migration_hint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _write_oauth_store(home, status="connected", access_token="tok-alias-1", account_sub="sub-alias")
            env = {"HOME": str(home)}
            cfg_alias = Config(refiner=RefinerConfig(provider="codex"))
            creds = resolve_credentials(cfg_alias, env)

            # Live streaming probe with 401 + refresh returning same token -> includes codex migration hint
            same_tok = mock.MagicMock(access_token="tok-alias-1", profile="default", account_sub="sub-alias")
            with mock.patch("agent_voice_input.refiner_responses.get_access_token", return_value=same_tok):
                st_live, _ms_live, msg_live = cli_ping_mod._probe_stage_ping(
                    stage="refiner",
                    provider="chatgpt",
                    cfg=cfg_alias,
                    creds=creds,
                    env=env,
                    base_url="",
                    transport=lambda _r: HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"bad"}}'),
                    cache={},
                    target_model="gpt-6-luna",
                    allow_inference=True,
                    timeout_sec=5.0,
                )
            self.assertEqual(st_live, "FAIL")
            self.assertIn("HTTP 401", msg_live)
            self.assertIn('provider = "openai"', msg_live)


def _read_raw_http_request(conn: socket.socket) -> tuple[bytes, bytes] | None:
    """Read HTTP/1.x headers and full Content-Length body to avoid TCP RST on close."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return None
        buf += chunk
    header_block, body = buf.split(b"\r\n\r\n", 1)
    content_length = 0
    for line in header_block.split(b"\r\n")[1:]:
        if b":" not in line:
            continue
        name, val = line.split(b":", 1)
        if name.strip().lower() == b"content-length":
            content_length = max(0, int(val.strip()))
            break
    while len(body) < content_length:
        chunk = conn.recv(min(4096, content_length - len(body)))
        if not chunk:
            break
        body += chunk
    return header_block, body[:content_length]


class TestChatGPTOAuthStep3R2Fixes(unittest.TestCase):
    """Deterministic regression tests for Step 3 R2 (P1-1..P1-4, P2-1..P2-3)."""

    def test_p1_1_http_200_rotation_preserved_on_post_read_cancel_and_invalidated_on_mid_body_cancel(self) -> None:
        """Real http_transport + make_oauth_http_request_fn + get_access_token on cancel after/during HTTP 200."""
        import socketserver
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from agent_voice_input import http_transport as ht_mod
        from agent_voice_input.cancel import CancelToken, OperationCancelled
        from agent_voice_input.openai_oauth import (
            DEFAULT_SCOPES,
            OAuthAuthRequiredError,
            OAuthEndpoints,
            get_access_token,
            read_status,
        )
        from agent_voice_input.refiner_core import make_oauth_http_request_fn

        # Path 1: Complete HTTP 200 body read, then cancel fires before transport returns -> rotated tokens persisted.
        class _CompleteTokenHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                _ = (format, args)

            def do_POST(self) -> None:
                clen = int(self.headers.get("Content-Length", "0") or "0")
                if clen > 0:
                    _ = self.rfile.read(clen)
                body = json.dumps(
                    {
                        "access_token": "tok-rot-new-p1-1",
                        "refresh_token": "rt-rot-new-p1-1",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": DEFAULT_SCOPES,
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            store_path = _write_oauth_store(
                home,
                status="connected",
                access_token="tok-old-1",
                refresh_token="rt-old-1",
                account_sub="sub-p1-1",
            )
            auth_dir = store_path.parent
            srv = ThreadingHTTPServer(("127.0.0.1", 0), _CompleteTokenHandler)
            srv.daemon_threads = True
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                tok_cancel = CancelToken()
                orig_read = ht_mod._read_stream_with_deadline

                def _read_then_cancel(stream, deadline, *, max_bytes=None, **kwargs):
                    data = orig_read(stream, deadline, max_bytes=max_bytes, **kwargs)
                    tok_cancel.cancel("user_cancelled")
                    return data

                endpoints = OAuthEndpoints(token_url=f"http://127.0.0.1:{port}/oauth/token")
                oauth_http = make_oauth_http_request_fn(
                    {"HOME": str(home)},
                    cancel_token=tok_cancel,
                    transport=ht_mod.urllib_http_transport,
                )
                with mock.patch.object(ht_mod, "_read_stream_with_deadline", side_effect=_read_then_cancel):
                    res = get_access_token(
                        auth_dir,
                        force_refresh=True,
                        endpoints=endpoints,
                        http_request_fn=oauth_http,
                    )
                self.assertEqual(res.access_token, "tok-rot-new-p1-1")
                self.assertTrue(res.refreshed)
                persisted = json.loads(store_path.read_text(encoding="utf-8"))
                entry = persisted["profiles"]["default"]
                self.assertEqual(entry["status"], "connected")
                self.assertEqual(entry["access_token"], "tok-rot-new-p1-1")
                self.assertEqual(entry["refresh_token"], "rt-rot-new-p1-1")
                # Caller still sees cancel before issuing any downstream inference request.
                with self.assertRaises(OperationCancelled):
                    tok_cancel.checkpoint()
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2.0)

        # Path 2: Cancel interrupts mid-body after HTTP 200 -> status_code=200 preserved, old refresh_token invalidated.
        entered_body_read = threading.Event()
        release_server = threading.Event()
        server_handler_done = threading.Event()

        class _Partial200TcpHandler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                try:
                    self.request.settimeout(2.0)
                    if _read_raw_http_request(self.request) is None:
                        return
                    header_bytes = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Content-Length: 200\r\n"
                        b"Connection: close\r\n\r\n"
                        b'{"access_token":"partial-rot'
                    )
                    self.request.sendall(header_bytes)
                    release_server.wait(timeout=10.0)
                    self.request.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                finally:
                    server_handler_done.set()

        class _ReuseTcpServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            store_path = _write_oauth_store(
                home,
                status="connected",
                access_token="tok-old-2",
                refresh_token="rt-old-2-must-not-reuse",
                account_sub="sub-p1-1b",
            )
            auth_dir = store_path.parent
            tcp_srv = _ReuseTcpServer(("127.0.0.1", 0), _Partial200TcpHandler)
            port2 = tcp_srv.server_address[1]
            th2 = threading.Thread(target=tcp_srv.serve_forever, daemon=True)
            th2.start()
            try:
                tok_cancel2 = CancelToken()
                orig_read2 = ht_mod._read_stream_with_deadline

                def _signal_on_first_body_read(stream, deadline, *, max_bytes=None, **kwargs):
                    orig_read1 = stream.read1

                    def _wrapped_read1(n=-1):
                        chunk = orig_read1(n)
                        if chunk and not entered_body_read.is_set():
                            entered_body_read.set()
                        return chunk

                    stream.read1 = _wrapped_read1
                    return orig_read2(stream, deadline, max_bytes=max_bytes, **kwargs)

                cancel_at: list[float] = []

                def _trigger_mid_body_cancel() -> None:
                    if entered_body_read.wait(timeout=3.0):
                        cancel_at.append(time.monotonic())
                        tok_cancel2.cancel("user_cancelled")

                canceller = threading.Thread(target=_trigger_mid_body_cancel, daemon=True)
                canceller.start()
                endpoints2 = OAuthEndpoints(token_url=f"http://127.0.0.1:{port2}/oauth/token")
                oauth_http2 = make_oauth_http_request_fn(
                    {"HOME": str(home)},
                    cancel_token=tok_cancel2,
                    transport=ht_mod.urllib_http_transport,
                )
                with mock.patch.object(
                    ht_mod, "_read_stream_with_deadline", side_effect=_signal_on_first_body_read
                ):
                    with self.assertRaises(OAuthAuthRequiredError) as ctx2:
                        get_access_token(
                            auth_dir,
                            force_refresh=True,
                            endpoints=endpoints2,
                            http_request_fn=oauth_http2,
                            timeout_sec=5.0,
                        )
                finished_at = time.monotonic()
                self.assertEqual(ctx2.exception.code, "invalid_refresh_response")
                self.assertTrue(entered_body_read.is_set())
                canceller.join(timeout=2.0)
                self.assertTrue(cancel_at)
                self.assertLess(finished_at - cancel_at[0], 2.0)
                self.assertFalse(server_handler_done.is_set())

                st_after = read_status(auth_dir)
                self.assertEqual(st_after["status"], "reauth_required")
                self.assertFalse(st_after["has_refresh_token"])
                self.assertFalse(st_after["has_access_token"])
                persisted2 = json.loads(store_path.read_text(encoding="utf-8"))
                self.assertEqual(persisted2["profiles"]["default"]["refresh_token"], "")
            finally:
                release_server.set()
                tcp_srv.shutdown()
                tcp_srv.server_close()
                th2.join(timeout=2.0)

    def test_p2_1_r3_connection_close_no_content_length_eof_and_mid_body_cancel(self) -> None:
        """No Content-Length + Connection: close: post-EOF cancel persists rotated tokens; mid-body cancel invalidates."""
        import socketserver

        from agent_voice_input import http_transport as ht_mod
        from agent_voice_input.cancel import CancelToken, OperationCancelled
        from agent_voice_input.openai_oauth import (
            DEFAULT_SCOPES,
            OAuthAuthRequiredError,
            OAuthEndpoints,
            get_access_token,
            read_status,
        )
        from agent_voice_input.refiner_core import make_oauth_http_request_fn

        class _ReuseTcpServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        # Case 1: Complete Connection: close (no Content-Length) body reaches normal EOF, THEN cancel fires.
        class _CloseEofCompleteHandler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                try:
                    self.request.settimeout(2.0)
                    if _read_raw_http_request(self.request) is None:
                        return
                    body = json.dumps(
                        {
                            "access_token": "tok-close-eof-new",
                            "refresh_token": "rt-close-eof-new",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": DEFAULT_SCOPES,
                        }
                    ).encode("utf-8")
                    self.request.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Connection: close\r\n\r\n"
                        + body
                    )
                    self.request.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            store_path = _write_oauth_store(
                home,
                status="connected",
                access_token="tok-close-old-1",
                refresh_token="rt-close-old-1",
                account_sub="sub-close-eof-1",
            )
            auth_dir = store_path.parent
            srv1 = _ReuseTcpServer(("127.0.0.1", 0), _CloseEofCompleteHandler)
            port1 = srv1.server_address[1]
            th1 = threading.Thread(target=srv1.serve_forever, daemon=True)
            th1.start()
            try:
                tok_cancel1 = CancelToken()
                orig_read = ht_mod._read_stream_with_deadline

                def _read_eof_then_cancel(stream, deadline, *, max_bytes=None, **kwargs):
                    self.assertFalse(bool(getattr(stream, "chunked", False)))
                    self.assertIsNone(getattr(stream, "length", None))
                    data = orig_read(stream, deadline, max_bytes=max_bytes, **kwargs)
                    tok_cancel1.cancel("user_cancelled")
                    return data

                endpoints1 = OAuthEndpoints(token_url=f"http://127.0.0.1:{port1}/oauth/token")
                oauth_http1 = make_oauth_http_request_fn(
                    {"HOME": str(home)},
                    cancel_token=tok_cancel1,
                    transport=ht_mod.urllib_http_transport,
                )
                with mock.patch.object(
                    ht_mod, "_read_stream_with_deadline", side_effect=_read_eof_then_cancel
                ):
                    res1 = get_access_token(
                        auth_dir,
                        force_refresh=True,
                        endpoints=endpoints1,
                        http_request_fn=oauth_http1,
                        timeout_sec=5.0,
                    )
                self.assertEqual(res1.access_token, "tok-close-eof-new")
                self.assertTrue(res1.refreshed)
                persisted1 = json.loads(store_path.read_text(encoding="utf-8"))
                entry1 = persisted1["profiles"]["default"]
                self.assertEqual(entry1["status"], "connected")
                self.assertEqual(entry1["access_token"], "tok-close-eof-new")
                self.assertEqual(entry1["refresh_token"], "rt-close-eof-new")
                with self.assertRaises(OperationCancelled):
                    tok_cancel1.checkpoint()
            finally:
                srv1.shutdown()
                srv1.server_close()
                th1.join(timeout=2.0)

        # Case 2: Connection: close (no Content-Length) cancelled mid-body -> status_code=200 invalidates old token.
        entered_close_read = threading.Event()
        release_close_srv = threading.Event()
        close_srv_done = threading.Event()

        class _CloseMidBodyHandler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                try:
                    self.request.settimeout(2.0)
                    if _read_raw_http_request(self.request) is None:
                        return
                    self.request.sendall(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Connection: close\r\n\r\n"
                        b'{"access_token":"partial-close-eof'
                    )
                    release_close_srv.wait(timeout=10.0)
                    self.request.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                finally:
                    close_srv_done.set()

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            store_path2 = _write_oauth_store(
                home,
                status="connected",
                access_token="tok-close-old-2",
                refresh_token="rt-close-old-2-must-invalidate",
                account_sub="sub-close-eof-2",
            )
            auth_dir2 = store_path2.parent
            srv2 = _ReuseTcpServer(("127.0.0.1", 0), _CloseMidBodyHandler)
            port2 = srv2.server_address[1]
            th2 = threading.Thread(target=srv2.serve_forever, daemon=True)
            th2.start()
            try:
                tok_cancel2 = CancelToken()
                orig_read2 = ht_mod._read_stream_with_deadline

                def _signal_close_body_read(stream, deadline, *, max_bytes=None, **kwargs):
                    self.assertFalse(bool(getattr(stream, "chunked", False)))
                    self.assertIsNone(getattr(stream, "length", None))
                    orig_read1 = stream.read1

                    def _wrapped_read1(n=-1):
                        chunk = orig_read1(n)
                        if chunk and not entered_close_read.is_set():
                            entered_close_read.set()
                        return chunk

                    stream.read1 = _wrapped_read1
                    return orig_read2(stream, deadline, max_bytes=max_bytes, **kwargs)

                cancel_at: list[float] = []

                def _cancel_close_mid_body() -> None:
                    if entered_close_read.wait(timeout=3.0):
                        cancel_at.append(time.monotonic())
                        tok_cancel2.cancel("user_cancelled")

                canceller2 = threading.Thread(target=_cancel_close_mid_body, daemon=True)
                canceller2.start()
                endpoints2 = OAuthEndpoints(token_url=f"http://127.0.0.1:{port2}/oauth/token")
                oauth_http2 = make_oauth_http_request_fn(
                    {"HOME": str(home)},
                    cancel_token=tok_cancel2,
                    transport=ht_mod.urllib_http_transport,
                )
                with mock.patch.object(
                    ht_mod, "_read_stream_with_deadline", side_effect=_signal_close_body_read
                ):
                    with self.assertRaises(OAuthAuthRequiredError) as ctx_close:
                        get_access_token(
                            auth_dir2,
                            force_refresh=True,
                            endpoints=endpoints2,
                            http_request_fn=oauth_http2,
                            timeout_sec=5.0,
                        )
                finished_at = time.monotonic()
                self.assertEqual(ctx_close.exception.code, "invalid_refresh_response")
                self.assertTrue(entered_close_read.is_set())
                canceller2.join(timeout=2.0)
                self.assertTrue(cancel_at)
                self.assertLess(finished_at - cancel_at[0], 2.0)
                self.assertFalse(close_srv_done.is_set())

                st_close = read_status(auth_dir2)
                self.assertEqual(st_close["status"], "reauth_required")
                self.assertFalse(st_close["has_refresh_token"])
                self.assertFalse(st_close["has_access_token"])
                persisted_close = json.loads(store_path2.read_text(encoding="utf-8"))
                self.assertEqual(persisted_close["profiles"]["default"]["refresh_token"], "")
            finally:
                release_close_srv.set()
                srv2.shutdown()
                srv2.server_close()
                th2.join(timeout=2.0)

    def test_p1_2_oauth_post_never_auto_replays_on_remote_disconnected(self) -> None:
        """Real http_transport + make_oauth_http_request_fn sends at most 1 POST on RemoteDisconnected."""
        import socketserver

        from agent_voice_input import http_transport as ht_mod
        from agent_voice_input.openai_oauth import (
            OAuthEndpoints,
            OAuthTransientError,
            get_access_token,
        )
        from agent_voice_input.refiner_core import make_oauth_http_request_fn

        post_count = 0
        count_lock = threading.Lock()

        class _DropOnPostHandler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                nonlocal post_count
                try:
                    self.request.settimeout(2.0)
                    req = _read_raw_http_request(self.request)
                    if req is None:
                        return
                    header_block, _ = req
                    req_line = header_block.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
                    if req_line.startswith("GET /warm"):
                        body = b'{"ok":true}'
                        self.request.sendall(
                            f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n".encode("ascii")
                            + body
                        )
                        # Keep socket open momentarily so pool caches it as an idle keep-alive conn.
                        try:
                            second = _read_raw_http_request(self.request)
                            if second is not None:
                                second_line = second[0].split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
                                if second_line.startswith("POST "):
                                    with count_lock:
                                        post_count += 1
                                    self.request.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        return
                    if req_line.startswith("POST "):
                        with count_lock:
                            post_count += 1
                        # Close immediately without writing any response headers -> RemoteDisconnected.
                        self.request.shutdown(socket.SHUT_WR)
                        return
                except OSError:
                    pass

        class _ReuseTcpServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        ht_mod.evict_all_keepalive_connections()
        srv = _ReuseTcpServer(("127.0.0.1", 0), _DropOnPostHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                home = Path(td)
                auth_dir = _write_oauth_store(
                    home,
                    status="connected",
                    access_token="tok-p1-2",
                    refresh_token="rt-one-shot-p1-2",
                    account_sub="sub-p1-2",
                ).parent
                # Seed a pooled keep-alive connection for the same origin first.
                warm_resp = ht_mod.urllib_http_transport(
                    HttpRequest(
                        url=f"http://127.0.0.1:{port}/warm",
                        method="GET",
                        headers={},
                        body=b"",
                        timeout_sec=3.0,
                    )
                )
                self.assertEqual(warm_resp.status, 200)

                endpoints = OAuthEndpoints(token_url=f"http://127.0.0.1:{port}/oauth/token")
                oauth_http = make_oauth_http_request_fn(
                    {"HOME": str(home)},
                    transport=ht_mod.urllib_http_transport,
                )
                with self.assertRaises(OAuthTransientError):
                    get_access_token(
                        auth_dir,
                        force_refresh=True,
                        endpoints=endpoints,
                        http_request_fn=oauth_http,
                        timeout_sec=3.0,
                    )
                self.assertEqual(post_count, 1)
        finally:
            ht_mod.evict_all_keepalive_connections()
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)

    def test_p1_3_missing_active_profile_and_residual_logged_out_tokens_lock_chatgpt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            auth_dir = home / ".agent-voice-input" / "auth"
            auth_dir.mkdir(parents=True)
            os.chmod(auth_dir, 0o700)
            store = auth_dir / STORE_FILENAME
            env = {"HOME": str(home), "DEEPSEEK_API_KEY": "sk-ds-paid-p1-3-123456"}
            cfg = Config(refiner=RefinerConfig(provider="auto"))
            creds = resolve_credentials(cfg, env)

            # 1. Multi-profile store missing top-level "active_profile" field -> fail-closed chatgpt (ready=False)
            missing_active = {
                "version": STORE_VERSION,
                "profiles": {
                    "default": {"status": "logged_out"},
                    "work": {
                        "status": "connected",
                        "access_token": "tok-work",
                        "refresh_token": "rt-work",
                        "scope": f"openid {REQUIRED_SCOPE}",
                        "expires_at": int(time.time()) + 3600,
                    },
                },
            }
            store.write_text(json.dumps(missing_active), encoding="utf-8")
            os.chmod(store, 0o600)
            if os.name == "nt":
                from agent_voice_input.openai_oauth import _win32_harden_private_dacl

                _win32_harden_private_dacl(auth_dir, is_dir=True)
                _win32_harden_private_dacl(store, is_dir=False)
            self.assertEqual(select_refiner_provider(cfg, creds, env), "chatgpt")
            pipe_missing = explain_pipeline_selection(cfg, creds, env)
            self.assertEqual(pipe_missing["refiner"]["provider"], "chatgpt")
            self.assertFalse(pipe_missing["refiner"]["ready"])
            self.assertEqual(pipe_missing["refiner"]["status_category"], "corrupted")

            # 2. status="logged_out" with residual refresh_token / access_token / id_token -> fail-closed chatgpt
            for field_name, field_val in (
                ("refresh_token", "rt-unit-000001"),
                ("access_token", "tok-unit-000001"),
                ("id_token", "id-unit-000001"),
            ):
                contradictory = {
                    "version": STORE_VERSION,
                    "active_profile": "default",
                    "profiles": {
                        "default": {
                            "status": "logged_out",
                            field_name: field_val,
                        }
                    },
                }
                store.write_text(json.dumps(contradictory), encoding="utf-8")
                os.chmod(store, 0o600)
                if os.name == "nt":
                    from agent_voice_input.openai_oauth import _win32_harden_private_dacl

                    _win32_harden_private_dacl(store, is_dir=False)
                self.assertEqual(select_refiner_provider(cfg, creds, env), "chatgpt", field_name)
                pipe_contra = explain_pipeline_selection(cfg, creds, env)
                self.assertEqual(pipe_contra["refiner"]["provider"], "chatgpt", field_name)
                self.assertFalse(pipe_contra["refiner"]["ready"], field_name)
                self.assertEqual(pipe_contra["refiner"]["status_category"], "corrupted", field_name)

    def test_p1_4_subscription_sharing_display_whitelist_blocks_free_text_and_control_chars(self) -> None:
        evil_type = "subscription_sharing_custom\nSECRET_LEAK\x1b[31m"
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            auth_dir = _write_oauth_store(
                home, status="connected", access_token="tok-p1-4", account_sub="sub-p1-4"
            ).parent
            env = {"HOME": str(home)}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt", max_retries=2))
            creds = resolve_credentials(cfg, env)

            # 1. HTTP 429 with injected evil error.type -> 1 attempt only, safe fallback code only
            calls_429: list[HttpRequest] = []
            ref = OpenAIResponsesRefiner(
                cfg,
                creds,
                provider_name="chatgpt",
                auth_dir=auth_dir,
                env=env,
                transport=lambda r: (
                    calls_429.append(r)
                    or HttpResponse(
                        429,
                        {"content-type": "application/json"},
                        json.dumps({"error": {"type": evil_type, "message": "raw secret msg"}}).encode("utf-8"),
                    )
                ),
            )
            try:
                res_429 = ref.refine("订阅错误注入测试")
                self.assertEqual(len(calls_429), 1)
                self.assertEqual(res_429.used_fallback, "asr_draft")
                self.assertIn("subscription_sharing_error", res_429.warning)
                for forbidden in ("SECRET_LEAK", "\n", "\x1b", "subscription_sharing_custom", "raw secret"):
                    self.assertNotIn(forbidden, res_429.warning)

                # 2. SSE response.failed with injected evil error.type -> 1 attempt only, safe fallback code only
                calls_sse: list[HttpRequest] = []
                ref.transport = lambda r: (
                    calls_sse.append(r)
                    or HttpResponse(
                        200,
                        {"content-type": "text/event-stream"},
                        _sse_bytes(
                            [],
                            failed_payload={
                                "type": "response.failed",
                                "response": {
                                    "error": {
                                        "type": evil_type,
                                        "message": "sse secret msg",
                                    }
                                },
                            },
                        ),
                    )
                )
                res_sse = ref.refine("SSE订阅错误注入测试")
                self.assertEqual(len(calls_sse), 1)
                self.assertEqual(res_sse.used_fallback, "asr_draft")
                self.assertIn("subscription_sharing_error", res_sse.warning)
                for forbidden in ("SECRET_LEAK", "\n", "\x1b", "subscription_sharing_custom", "sse secret"):
                    self.assertNotIn(forbidden, res_sse.warning)
            finally:
                ref.close()

            # 3. cli_ping --no-infer HTTP 403 with injected evil error.type -> safe fallback code only
            st_403, _ms_403, msg_403 = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg,
                creds=creds,
                env=env,
                base_url="",
                transport=lambda _r: HttpResponse(
                    403,
                    {"content-type": "application/json"},
                    json.dumps({"error": {"type": evil_type, "message": "403 free text leak"}}).encode("utf-8"),
                ),
                cache={},
                allow_inference=False,
            )
            self.assertEqual(st_403, "FAIL")
            self.assertIn("subscription_sharing_error", msg_403)
            for forbidden in ("SECRET_LEAK", "\n", "\x1b", "subscription_sharing_custom", "403 free text"):
                self.assertNotIn(forbidden, msg_403)

            # 4. Nit-1: Whitelisted code with trailing control char (\n) rejected before strip -> subscription_sharing_error,
            # while retry classification still maps to retry_kind="never" (1 attempt only).
            from agent_voice_input.http_retry import classify_http_failure

            ctrl_code = "subscription_sharing_usage_limit_exceeded\n"
            rkind_ctrl, rafter_ctrl, conc_ctrl = classify_http_failure(
                "chatgpt", 429, {}, {"error": {"code": ctrl_code, "message": "limit hit"}}
            )
            self.assertEqual((rkind_ctrl, rafter_ctrl, conc_ctrl), ("never", None, False))

            calls_ctrl_http: list[HttpRequest] = []
            calls_ctrl_sse: list[HttpRequest] = []
            ref_ctrl = OpenAIResponsesRefiner(
                cfg,
                creds,
                provider_name="chatgpt",
                auth_dir=auth_dir,
                env=env,
                transport=lambda r: (
                    calls_ctrl_http.append(r)
                    or HttpResponse(
                        429,
                        {"content-type": "application/json"},
                        json.dumps({"error": {"code": ctrl_code, "message": "limit hit"}}).encode("utf-8"),
                    )
                ),
            )
            try:
                res_ctrl_http = ref_ctrl.refine("尾部换行控制字符拒绝测试")
                self.assertEqual(len(calls_ctrl_http), 1)
                self.assertIn("subscription_sharing_error", res_ctrl_http.warning)
                self.assertNotIn("subscription_sharing_usage_limit_exceeded", res_ctrl_http.warning)
                self.assertNotIn("\n", res_ctrl_http.warning)

                ref_ctrl.transport = lambda r: (
                    calls_ctrl_sse.append(r)
                    or HttpResponse(
                        200,
                        {"content-type": "text/event-stream"},
                        _sse_bytes(
                            [],
                            failed_payload={
                                "type": "response.failed",
                                "response": {"error": {"code": ctrl_code, "message": "limit hit"}},
                            },
                        ),
                    )
                )
                res_ctrl_sse = ref_ctrl.refine("SSE尾部换行控制字符拒绝测试")
                self.assertEqual(len(calls_ctrl_sse), 1)
                self.assertIn("subscription_sharing_error", res_ctrl_sse.warning)
                self.assertNotIn("subscription_sharing_usage_limit_exceeded", res_ctrl_sse.warning)
                self.assertNotIn("\n", res_ctrl_sse.warning)
            finally:
                ref_ctrl.close()

            st_ctrl_ping, _ms_ctrl_ping, msg_ctrl_ping = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg,
                creds=creds,
                env=env,
                base_url="",
                transport=lambda _r: HttpResponse(
                    429,
                    {"content-type": "application/json"},
                    json.dumps({"error": {"code": ctrl_code, "message": "limit hit"}}).encode("utf-8"),
                ),
                cache={},
                allow_inference=False,
            )
            self.assertEqual(st_ctrl_ping, "FAIL")
            self.assertIn("subscription_sharing_error", msg_ctrl_ping)
            self.assertNotIn("subscription_sharing_usage_limit_exceeded", msg_ctrl_ping)
            self.assertNotIn("\n", msg_ctrl_ping)

    def test_p2_1_pending_id_token_skips_cooldown_and_recomputes_budget_without_doubling(self) -> None:
        from agent_voice_input import openai_oauth as oauth_mod

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            store_path = _write_oauth_store(
                home,
                status="connected",
                access_token="tok-pending-p2-1",
                account_sub="sub-p2-1",
                expires_at=int(time.time()) + 60,
                earliest_refresh_at=int(time.time()) - 10,
            )
            # Mark id_token_verify_pending=True on disk.
            raw = json.loads(store_path.read_text(encoding="utf-8"))
            raw["profiles"]["default"]["id_token_verify_pending"] = True
            raw["profiles"]["default"]["id_token"] = "a.b.c"
            store_path.write_text(json.dumps(raw), encoding="utf-8")
            os.chmod(store_path, 0o600)

            auth_dir = store_path.parent
            cfg = Config(refiner=RefinerConfig(provider="chatgpt", timeout_sec=0.18, max_retries=0))
            creds = resolve_credentials(cfg, {"HOME": str(home)})
            ref = OpenAIResponsesRefiner(
                cfg,
                creds,
                provider_name="chatgpt",
                auth_dir=auth_dir,
                env={"HOME": str(home)},
                transport=lambda _r: HttpResponse(200, {"content-type": "text/event-stream"}, _sse_bytes(["ok"])),
            )
            try:
                call_timeouts: list[float] = []
                orig_get = oauth_mod.get_access_token

                def _spy_get(*args, **kwargs):
                    call_timeouts.append(float(kwargs.get("timeout_sec", -1.0)))
                    return orig_get(*args, **kwargs)

                # Hold chatgpt.lock externally so get_access_token blocks until budget expires.
                with oauth_mod._acquire_lock(auth_dir, oauth_mod.STORE_LOCK_FILENAME, blocking=True):
                    with mock.patch("agent_voice_input.refiner_responses.get_access_token", side_effect=_spy_get):
                        t0 = time.monotonic()
                        res = ref.refine("待验凭据锁占用短预算")
                        elapsed = time.monotonic() - t0

                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(len(call_timeouts), 1)
                self.assertLess(elapsed, 1.0)

                # Even when id_token_verify_pending=False, exhausting budget on lock wait must NOT double-wait.
                raw["profiles"]["default"]["id_token_verify_pending"] = False
                raw["profiles"]["default"]["id_token"] = ""
                store_path.write_text(json.dumps(raw), encoding="utf-8")
                os.chmod(store_path, 0o600)
                call_timeouts_2: list[float] = []

                def _spy_get_2(*args, **kwargs):
                    call_timeouts_2.append(float(kwargs.get("timeout_sec", -1.0)))
                    return orig_get(*args, **kwargs)

                with oauth_mod._acquire_lock(auth_dir, oauth_mod.STORE_LOCK_FILENAME, blocking=True):
                    with mock.patch("agent_voice_input.refiner_responses.get_access_token", side_effect=_spy_get_2):
                        t1 = time.monotonic()
                        res2 = ref.refine("未待验凭据锁占用短预算")
                        elapsed2 = time.monotonic() - t1

                self.assertEqual(res2.used_fallback, "asr_draft")
                self.assertEqual(len(call_timeouts_2), 1)
                self.assertLess(elapsed2, 1.0)
            finally:
                ref.close()

            # Nit-3: Independent check with ample budget (5s) and fast transient failure:
            # id_token_verify_pending=True must NOT enter proactive cooldown or invoke a second get_access_token().
            raw["profiles"]["default"]["id_token_verify_pending"] = True
            raw["profiles"]["default"]["id_token"] = "a.b.c"
            store_path.write_text(json.dumps(raw), encoding="utf-8")
            os.chmod(store_path, 0o600)

            cfg_ample = Config(refiner=RefinerConfig(provider="chatgpt", timeout_sec=5.0, max_retries=0))
            ref_ample = OpenAIResponsesRefiner(
                cfg_ample,
                creds,
                provider_name="chatgpt",
                auth_dir=auth_dir,
                env={"HOME": str(home)},
                transport=lambda _r: HttpResponse(200, {"content-type": "text/event-stream"}, _sse_bytes(["ok"])),
            )
            try:
                pending_calls: list[dict[str, object]] = []

                def _fast_transient_get(*args, **kwargs):
                    _ = args
                    pending_calls.append(dict(kwargs))
                    if kwargs.get("refresh_leeway_sec") == 0:
                        return oauth_mod.AccessTokenResult(
                            access_token="tok-pending-p2-1",
                            profile="default",
                            account_sub="sub-p2-1",
                            expires_at=int(time.time()) + 60,
                            token_type="Bearer",
                            refreshed=False,
                        )
                    raise oauth_mod.OAuthTransientError("fast transient refresh 503")

                with mock.patch("agent_voice_input.refiner_responses.get_access_token", side_effect=_fast_transient_get):
                    res_pending = ref_ample.refine("待验凭据充足预算不进冷却")

                self.assertEqual(res_pending.used_fallback, "asr_draft")
                self.assertEqual(len(pending_calls), 1)
                self.assertNotIn("refresh_leeway_sec", pending_calls[0])
                self.assertEqual(ref_ample._proactive_refresh_cooldown, {})

                # Positive control: with id_token_verify_pending=False and identical 5s budget,
                # fast transient failure DOES record cooldown and reuses unexpired token via 2nd call (leeway=0).
                raw["profiles"]["default"]["id_token_verify_pending"] = False
                raw["profiles"]["default"]["id_token"] = ""
                store_path.write_text(json.dumps(raw), encoding="utf-8")
                os.chmod(store_path, 0o600)

                verified_calls: list[dict[str, object]] = []

                def _fast_transient_get_verified(*args, **kwargs):
                    _ = args
                    verified_calls.append(dict(kwargs))
                    if kwargs.get("refresh_leeway_sec") == 0:
                        return oauth_mod.AccessTokenResult(
                            access_token="tok-pending-p2-1",
                            profile="default",
                            account_sub="sub-p2-1",
                            expires_at=int(time.time()) + 60,
                            token_type="Bearer",
                            refreshed=False,
                        )
                    raise oauth_mod.OAuthTransientError("fast transient refresh 503")

                with mock.patch(
                    "agent_voice_input.refiner_responses.get_access_token",
                    side_effect=_fast_transient_get_verified,
                ):
                    res_verified = ref_ample.refine("已验凭据充足预算冷却复用")

                self.assertEqual(res_verified.used_fallback, "")
                self.assertEqual(res_verified.text, "ok")
                self.assertEqual(len(verified_calls), 2)
                self.assertEqual(verified_calls[1].get("refresh_leeway_sec"), 0)
                self.assertIn(("default", "sub-p2-1"), ref_ample._proactive_refresh_cooldown)
            finally:
                ref_ample.close()

    def test_p2_2_missing_account_sub_refuses_401_cross_account_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            store_path = _write_oauth_store(
                home,
                status="connected",
                access_token="tok-nosub-old",
                account_sub="",  # Missing account_sub
            )
            auth_dir = store_path.parent
            env = {"HOME": str(home)}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt", max_retries=0))
            creds = resolve_credentials(cfg, env)

            def _switch_to_new_account_on_disk() -> None:
                _write_oauth_store(
                    home,
                    status="connected",
                    access_token="tok-new-account-xyz",
                    account_sub="sub-different-account",
                )

            # 1. OpenAIResponsesRefiner.refine()
            calls_ref: list[HttpRequest] = []

            def _tx_ref(req: HttpRequest) -> HttpResponse:
                calls_ref.append(req)
                _switch_to_new_account_on_disk()
                return HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}')

            ref = OpenAIResponsesRefiner(
                cfg, creds, provider_name="chatgpt", auth_dir=auth_dir, env=env, transport=_tx_ref
            )
            try:
                res = ref.refine("缺失account_sub禁止401重发")
                self.assertEqual(res.used_fallback, "asr_draft")
                self.assertEqual(len(calls_ref), 1)
                self.assertIn("auth login", res.warning.lower())

                # 2. OpenAIResponsesRefiner.probe_live_inference()
                _write_oauth_store(home, status="connected", access_token="tok-nosub-old", account_sub="")
                calls_probe: list[HttpRequest] = []

                def _tx_probe(req: HttpRequest) -> HttpResponse:
                    calls_probe.append(req)
                    _switch_to_new_account_on_disk()
                    return HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}')

                ref.transport = _tx_probe
                st_p, _ms_p, msg_p = ref.probe_live_inference(timeout_sec=5.0)
                self.assertEqual(st_p, "FAIL")
                self.assertEqual(len(calls_probe), 1)
                self.assertIn("auth login", msg_p.lower())
            finally:
                ref.close()

            # 3. cli_ping --no-infer (/models)
            _write_oauth_store(home, status="connected", access_token="tok-nosub-old", account_sub="")
            calls_models: list[HttpRequest] = []

            def _tx_models(req: HttpRequest) -> HttpResponse:
                calls_models.append(req)
                _switch_to_new_account_on_disk()
                return HttpResponse(401, {"content-type": "application/json"}, b"{}")

            st_m, _ms_m, msg_m = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg,
                creds=creds,
                env=env,
                base_url="",
                transport=_tx_models,
                cache={},
                allow_inference=False,
            )
            self.assertEqual(st_m, "FAIL")
            self.assertEqual(len(calls_models), 1)
            self.assertIn("auth login", msg_m.lower())

    @unittest.skipIf(os.name == "nt", "POSIX-only: chmod 0644 OAuth status permission classification")
    def test_p2_3_human_readable_status_distinguishes_conflict_corrupted_perms_reauth_not_logged_in(self) -> None:
        from agent_voice_input.cli import _format_status_human

        def _render_refiner_row(pipe: dict[str, object], cfg: Config, env: dict[str, str]) -> str:
            lines = _format_status_human(
                {"ok": True, "pid": 4321, "state": "idle", "pipeline": pipe},
                cfg=cfg,
                creds=resolve_credentials(cfg, env),
            )
            ref_lines = [ln for ln in lines if ln.startswith("Refiner")]
            self.assertEqual(len(ref_lines), 1, lines)
            return ref_lines[0]

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            env = {
                "HOME": str(home),
                "DASHSCOPE_API_KEY": "sk-dash-p2-3-1234",
                "DEEPSEEK_API_KEY": "sk-ds-p2-3-1234",
            }

            # 1. Config conflict via daemon hot-reload (_UnavailableRefiner + active_pipeline)
            cfg_conflict = Config(refiner=RefinerConfig(provider="auto", api="chat-completions"))
            tracker = SessionTracker(env=env, runtime_dir=rt, cold_start_fallback=False)
            daemon = VoiceInputDaemon(
                cfg_conflict,
                env=env,
                runtime_dir=rt,
                platform=_StubPlatform(),
                asr_provider=_StubAsr(),
                tracker=tracker,
            )
            try:
                _write_oauth_store(home, status="connected", access_token="tok-conf-1", account_sub="sub-conf")
                self.assertTrue(daemon._maybe_hot_reload_oauth_refiner())
                self.assertEqual(getattr(daemon.refiner, "status_category", ""), "config_conflict")
                self.assertEqual(daemon.active_pipeline["refiner"]["status_category"], "config_conflict")
                row_conflict = _render_refiner_row(daemon.active_pipeline, cfg_conflict, env)
                self.assertIn("chatgpt (config conflict)", row_conflict)
                self.assertNotIn("not logged in", row_conflict)
            finally:
                daemon.close()

            cfg_cgpt = Config(refiner=RefinerConfig(provider="chatgpt"))

            # 2. Corrupted auth file -> "auth file corrupted" (NOT "auth permissions too open")
            store_path = home / ".agent-voice-input" / "auth" / STORE_FILENAME
            store_path.write_text("{corrupt-json", encoding="utf-8")
            os.chmod(store_path, 0o600)
            pipe_corrupt = explain_pipeline_selection(cfg_cgpt, resolve_credentials(cfg_cgpt, env), env)
            self.assertEqual(pipe_corrupt["refiner"]["status_category"], "corrupted")
            row_corrupt = _render_refiner_row(pipe_corrupt, cfg_cgpt, env)
            self.assertIn("auth file corrupted", row_corrupt)
            self.assertNotIn("auth permissions too open", row_corrupt)

            # 3. Permissions too open (0644) -> "auth permissions too open" (NOT "auth file corrupted")
            _write_oauth_store(home, status="connected", access_token="tok-perm", file_mode=0o644)
            pipe_perm = explain_pipeline_selection(cfg_cgpt, resolve_credentials(cfg_cgpt, env), env)
            self.assertEqual(pipe_perm["refiner"]["status_category"], "permissions_error")
            row_perm = _render_refiner_row(pipe_perm, cfg_cgpt, env)
            self.assertIn("auth permissions too open", row_perm)
            self.assertNotIn("auth file corrupted", row_perm)

            # 4. Re-login required -> "re-login required"
            _write_oauth_store(home, status="reauth_required", file_mode=0o600)
            pipe_reauth = explain_pipeline_selection(cfg_cgpt, resolve_credentials(cfg_cgpt, env), env)
            self.assertEqual(pipe_reauth["refiner"]["status_category"], "reauth_required")
            row_reauth = _render_refiner_row(pipe_reauth, cfg_cgpt, env)
            self.assertIn("re-login required", row_reauth)

            # 5. Not logged in (no chatgpt.json) -> "not logged in"
            store_path.unlink()
            pipe_none = explain_pipeline_selection(cfg_cgpt, resolve_credentials(cfg_cgpt, env), env)
            self.assertEqual(pipe_none["refiner"]["status_category"], "not_logged_in")
            row_none = _render_refiner_row(pipe_none, cfg_cgpt, env)
            self.assertIn("not logged in", row_none)

    def test_preflight_ping_subscription_sharing_usage_limit_not_misclassified_as_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            _write_oauth_store(home, status="connected", access_token="tok-quota-1", account_sub="sub-quota")
            env = {"HOME": str(home), "DASHSCOPE_API_KEY": "sk-dash-preflight-1"}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt"))
            creds = resolve_credentials(cfg, env)
            pipe = explain_pipeline_selection(cfg, creds, env)
            pipe["asr"]["ready"] = False  # isolate refiner preflight check

            def _tx_quota(req: HttpRequest) -> HttpResponse:
                return HttpResponse(
                    429,
                    {"content-type": "application/json"},
                    json.dumps(
                        {
                            "error": {
                                "code": "subscription_sharing_usage_limit_exceeded",
                                "message": "Usage limit exceeded",
                            }
                        }
                    ).encode("utf-8"),
                )

            rows = cli_ping_mod._run_startup_preflight_ping(
                cfg=cfg,
                creds=creds,
                env=env,
                pipe_info=pipe,
                transport=_tx_quota,
                timeout_sec=5.0,
            )
            joined = "\n".join(f"{lbl} {txt}" for lbl, txt in rows)
            self.assertIn("subscription_sharing_usage_limit_exceeded", joined)
            self.assertIn("https://chatgpt.com/settings/usage", joined)
            self.assertNotIn("network preflight timed out", joined)
            self.assertNotIn("auth login", joined)

            # HTTP 403 subscription_sharing_usage_limit_exceeded MUST prioritize quota/usage over generic 403 re-login
            def _tx_quota_403(req: HttpRequest) -> HttpResponse:
                return HttpResponse(
                    403,
                    {"content-type": "application/json"},
                    json.dumps(
                        {
                            "error": {
                                "code": "subscription_sharing_usage_limit_exceeded",
                                "message": "Usage limit exceeded",
                            }
                        }
                    ).encode("utf-8"),
                )

            rows_403_quota = cli_ping_mod._run_startup_preflight_ping(
                cfg=cfg,
                creds=creds,
                env=env,
                pipe_info=pipe,
                transport=_tx_quota_403,
                timeout_sec=5.0,
            )
            joined_403_quota = "\n".join(f"{lbl} {txt}" for lbl, txt in rows_403_quota)
            self.assertIn("subscription_sharing_usage_limit_exceeded", joined_403_quota)
            self.assertIn("https://chatgpt.com/settings/usage", joined_403_quota)
            self.assertNotIn("auth login", joined_403_quota)

            # Non-quota HTTP 403 still advises re-login
            rows_403_auth = cli_ping_mod._run_startup_preflight_ping(
                cfg=cfg,
                creds=creds,
                env=env,
                pipe_info=pipe,
                transport=lambda _r: HttpResponse(
                    403,
                    {"content-type": "application/json"},
                    b'{"error":{"message":"forbidden"}}',
                ),
                timeout_sec=5.0,
            )
            joined_403_auth = "\n".join(f"{lbl} {txt}" for lbl, txt in rows_403_auth)
            self.assertIn("auth login", joined_403_auth)

            # Genuine timeout / deadline exceeded still classifies as network preflight timed out
            def _tx_timeout(req: HttpRequest) -> HttpResponse:
                raise TimeoutError("request timed out waiting for response")

            rows_to = cli_ping_mod._run_startup_preflight_ping(
                cfg=cfg,
                creds=creds,
                env=env,
                pipe_info=pipe,
                transport=_tx_timeout,
                timeout_sec=5.0,
            )
            joined_to = "\n".join(f"{lbl} {txt}" for lbl, txt in rows_to)
            self.assertIn("network preflight timed out", joined_to)

    def test_no_infer_403_plain_quota_or_rate_limit_avoids_auth_login_hint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            _write_oauth_store(home, status="connected", access_token="tok-403-quota", account_sub="sub-q403")
            env = {"HOME": str(home), "DASHSCOPE_API_KEY": "sk-dash-403-quota"}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt"))
            creds = resolve_credentials(cfg, env)
            pipe = explain_pipeline_selection(cfg, creds, env)
            pipe["asr"]["ready"] = False

            cases = (
                ("json_quota_exceeded", b'{"error":{"message":"quota exceeded for this plan"}}'),
                ("plain_rate_limit_exceeded", b"rate limit exceeded, please slow down"),
                ("code_insufficient_quota_empty_msg", b'{"error":{"code":"insufficient_quota","message":""}}'),
            )
            for label, body in cases:
                st, _ms, probe_msg = cli_ping_mod._probe_stage_ping(
                    stage="refiner",
                    provider="chatgpt",
                    cfg=cfg,
                    creds=creds,
                    env=env,
                    base_url="",
                    transport=lambda _r, b=body: HttpResponse(403, {"content-type": "application/json"}, b),
                    cache={},
                    allow_inference=False,
                    timeout_sec=5.0,
                )
                self.assertEqual(st, "FAIL", label)
                self.assertIn("https://chatgpt.com/settings/usage", probe_msg, label)
                self.assertNotIn("auth login", probe_msg.lower(), label)

                rows = cli_ping_mod._run_startup_preflight_ping(
                    cfg=cfg,
                    creds=creds,
                    env=env,
                    pipe_info=pipe,
                    transport=lambda _r, b=body: HttpResponse(403, {"content-type": "application/json"}, b),
                    timeout_sec=5.0,
                )
                warn_rows = [txt for lbl, txt in rows if lbl == "WARN"]
                fix_rows = [txt for lbl, txt in rows if lbl == "Fix:"]
                self.assertEqual(len(warn_rows), 1, (label, rows))
                self.assertEqual(len(fix_rows), 1, (label, rows))
                self.assertNotIn("auth login", warn_rows[0].lower(), (label, warn_rows))
                self.assertNotIn("auth login", fix_rows[0].lower(), (label, fix_rows))
                self.assertIn("https://chatgpt.com/settings/usage", warn_rows[0], (label, warn_rows))
                self.assertIn("https://chatgpt.com/settings/usage", fix_rows[0], (label, fix_rows))

    def test_no_infer_chatgpt_ping_forwards_transport_to_oauth_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            _write_oauth_store(
                home,
                status="connected",
                access_token="tok-expired-old",
                refresh_token="rt-valid-1",
                account_sub="sub-tx-001",
            )
            env = {"HOME": str(home)}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt"))
            creds = resolve_credentials(cfg, env)

            seen_urls: list[str] = []
            models_calls = 0

            def _tx(req: HttpRequest) -> HttpResponse:
                nonlocal models_calls
                seen_urls.append(req.url)
                if req.url.endswith("/oauth/token"):
                    return HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps(
                            {
                                "access_token": "tok-refreshed-new",
                                "refresh_token": "rt-valid-2",
                                "expires_in": 3600,
                                "token_type": "Bearer",
                                "scope": f"openid profile email offline_access {REQUIRED_SCOPE}",
                            }
                        ).encode("utf-8"),
                    )
                if req.url.endswith("/models"):
                    models_calls += 1
                    if models_calls == 1:
                        return HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}')
                    self.assertEqual(req.headers.get("Authorization"), "Bearer tok-refreshed-new")
                    return HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"data": [{"id": "gpt-6.1-terra"}]}).encode("utf-8"),
                    )
                raise AssertionError(f"unexpected URL: {req.url}")

            st, _ms, msg = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg,
                creds=creds,
                env=env,
                base_url="",
                transport=_tx,
                cache={},
                allow_inference=False,
            )
            self.assertEqual(st, "OK", msg)
            self.assertEqual(models_calls, 2)
            self.assertTrue(any(u.endswith("/oauth/token") for u in seen_urls), seen_urls)

    @unittest.skipIf(os.name == "nt", "POSIX-only: chmod 0644/0755 OAuth error HUD classification")
    def test_hud_classify_upstream_error_chatgpt_oauth_keywords(self) -> None:
        from agent_voice_input import openai_oauth as oauth_mod
        from agent_voice_input.hud import _classify_upstream_error, format_refiner_fallback_hud_text

        real_auth_errors: list[tuple[str, str]] = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Not signed in (missing auth_dir)
            with self.assertRaises(oauth_mod.OAuthAuthRequiredError) as ctx_empty:
                oauth_mod.get_access_token(root / "missing_auth")
            real_auth_errors.append(("not_signed_in", str(ctx_empty.exception)))

            # 2. Unconfigured profile
            h_unconf = root / "unconf"
            _write_oauth_store(h_unconf, status="connected", profile="default")
            with self.assertRaises(oauth_mod.OAuthAuthRequiredError) as ctx_unconf:
                oauth_mod.get_access_token(h_unconf / ".agent-voice-input" / "auth", profile="work")
            real_auth_errors.append(("profile_not_configured", str(ctx_unconf.exception)))

            # 3. Signed out / logged_out
            h_out = root / "logged_out"
            _write_oauth_store(h_out, status="logged_out")
            with self.assertRaises(oauth_mod.OAuthAuthRequiredError) as ctx_out:
                oauth_mod.get_access_token(h_out / ".agent-voice-input" / "auth")
            real_auth_errors.append(("logged_out", str(ctx_out.exception)))

            # 4. Missing required scope chatgpt.tokens.use.direct
            h_scope = root / "missing_scope"
            _write_oauth_store(h_scope, status="connected", scope="openid profile email")
            with self.assertRaises(oauth_mod.OAuthAuthRequiredError) as ctx_scope:
                oauth_mod.get_access_token(h_scope / ".agent-voice-input" / "auth")
            real_auth_errors.append(("missing_scope", str(ctx_scope.exception)))

            # 5. Connected entry missing both access_token and refresh_token
            h_both = root / "missing_both"
            store_both = _write_oauth_store(h_both, status="connected", access_token="", refresh_token="")
            with self.assertRaises(oauth_mod.OAuthStorageError) as ctx_both:
                oauth_mod.get_access_token(store_both.parent)
            real_auth_errors.append(("missing_both_tokens", str(ctx_both.exception)))

            # 6. Corrupt JSON store
            h_corrupt = root / "corrupt"
            store_corrupt = _write_oauth_store(h_corrupt, status="connected")
            store_corrupt.write_text("{broken-json", encoding="utf-8")
            os.chmod(store_corrupt, 0o600)
            with self.assertRaises(oauth_mod.OAuthStorageError) as ctx_corrupt:
                oauth_mod.get_access_token(store_corrupt.parent)
            real_auth_errors.append(("corrupt_json", str(ctx_corrupt.exception)))

            # 7. Re-authentication required
            h_reauth = root / "reauth"
            _write_oauth_store(h_reauth, status="reauth_required", last_error="invalid_grant")
            with self.assertRaises(oauth_mod.OAuthAuthRequiredError) as ctx_reauth:
                oauth_mod.get_access_token(h_reauth / ".agent-voice-input" / "auth")
            real_auth_errors.append(("reauth_required", str(ctx_reauth.exception)))

            # 8. Overly open file permissions (0o644) & directory permissions (0o755)
            h_fperm = root / "fperm"
            _write_oauth_store(h_fperm, status="connected", file_mode=0o644)
            with self.assertRaises(oauth_mod.OAuthStorageError) as ctx_fperm:
                oauth_mod.get_access_token(h_fperm / ".agent-voice-input" / "auth")
            real_auth_errors.append(("file_perms_open", str(ctx_fperm.exception)))

            h_dperm = root / "dperm"
            _write_oauth_store(h_dperm, status="connected", dir_mode=0o755)
            try:
                with self.assertRaises(oauth_mod.OAuthStorageError) as ctx_dperm:
                    oauth_mod.get_access_token(h_dperm / ".agent-voice-input" / "auth")
                real_auth_errors.append(("dir_perms_open", str(ctx_dperm.exception)))
            finally:
                os.chmod(h_dperm / ".agent-voice-input" / "auth", 0o700)

            # 9. Account switched
            h_sw = root / "switched"
            _write_oauth_store(h_sw, status="connected", account_sub="sub-a")
            with self.assertRaises(oauth_mod.OAuthAuthRequiredError) as ctx_sw:
                oauth_mod.get_access_token(
                    h_sw / ".agent-voice-input" / "auth", expected_account_sub="sub-b"
                )
            real_auth_errors.append(("account_switched", str(ctx_sw.exception)))

        for label, sample in real_auth_errors:
            self.assertEqual(_classify_upstream_error(sample), "auth", f"{label}: {sample!r}")
            self.assertIn("精修鉴权失败", format_refiner_fallback_hud_text(sample, lang="zh"), label)
            self.assertIn("refiner auth error", format_refiner_fallback_hud_text(sample, lang="en"), label)

        # HTTP 403 subscription_sharing_usage_limit_exceeded classifies as quota, not auth
        quota_403 = "FAIL (HTTP 403 subscription_sharing_usage_limit_exceeded, 15ms; check https://chatgpt.com/settings/usage)"
        self.assertEqual(_classify_upstream_error(quota_403), "quota")

    def test_init_unready_refiner_row_chatgpt_status_categories_and_profile(self) -> None:
        cfg = Config(refiner=RefinerConfig(provider="chatgpt"))
        creds = resolve_credentials(cfg, {})
        cases = (
            ("config_conflict", "config conflict", None),
            (
                "corrupted",
                "auth store error; check chatgpt.json storage permissions and integrity before running 'agent-voice-input auth login --profile work'",
                "agent-voice-input auth login --profile work",
            ),
            ("permissions_error", "auth permissions too open", "agent-voice-input auth login --profile work"),
            ("missing_scope", "missing direct scope", "agent-voice-input auth login --profile work"),
            ("reauth_required", "re-login required", "agent-voice-input auth login --profile work"),
            ("logged_out", "logged out", "agent-voice-input auth login --profile work"),
            ("not_logged_in", "not logged in", "agent-voice-input auth login --profile work"),
        )
        for cat, expected_label, expected_cmd in cases:
            pipe = {
                "refiner": {
                    "configured_provider": "chatgpt",
                    "provider": "chatgpt",
                    "model": "gpt-6-luna",
                    "ready": False,
                    "bypassed": False,
                    "status_category": cat,
                    "auth_status": cat,
                    "auth_profile": "work",
                    "corrupted": cat == "corrupted",
                    "permissions_ok": cat != "permissions_error",
                    "has_required_scope": cat != "missing_scope",
                }
            }
            row = cli_setup_mod._format_init_unready_refiner_row(pipe, cfg=cfg, creds=creds)
            self.assertIsNotNone(row)
            assert row is not None
            self.assertIn(expected_label, row, cat)
            if cat == "corrupted":
                self.assertNotIn("auth file corrupted; run '", row)
                self.assertNotIn("remove", row.lower())
                self.assertNotIn("delete", row.lower())
            if expected_cmd is not None:
                self.assertIn(expected_cmd, row, cat)

    def test_init_unready_refiner_row_permission_error_avoids_remove_hint(self) -> None:
        from agent_voice_input import openai_oauth as oauth_mod

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            store_path = _write_oauth_store(
                home,
                profile="work",
                status="connected",
                access_token="tok-perm-err",
                account_sub="sub-perm-err",
            )
            env = {"HOME": str(home)}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt"))
            real_open = oauth_mod.os.open

            def _open_with_eperm(path_arg: object, flags: int, *args: object, **kwargs: object) -> int:
                if Path(os.fspath(path_arg)) == store_path:
                    raise PermissionError(errno.EACCES, "Permission denied", str(store_path))
                return real_open(path_arg, flags, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(oauth_mod.os, "open", side_effect=_open_with_eperm):
                creds = resolve_credentials(cfg, env)
                pipe = explain_pipeline_selection(cfg, creds, env)

            self.assertEqual(pipe["refiner"]["status_category"], "corrupted")
            row = cli_setup_mod._format_init_unready_refiner_row(pipe, cfg=cfg, creds=creds)
            self.assertIsNotNone(row)
            assert row is not None
            low = row.lower()
            self.assertNotIn("remove", low)
            self.assertNotIn("delete", low)
            self.assertIn("chatgpt.json", row)
            self.assertIn("permissions", low)
            self.assertIn("integrity", low)
            self.assertIn("agent-voice-input auth login", row)

    @unittest.skipIf(os.name == "nt", "POSIX-only: chmod 0644 OAuth profile recovery hint test")
    def test_non_default_profile_recovery_hints_in_doctor_and_ping(self) -> None:
        from agent_voice_input.cli_common import _format_auth_login_cmd

        self.assertEqual(_format_auth_login_cmd(None), "agent-voice-input auth login")
        self.assertEqual(_format_auth_login_cmd("default"), "agent-voice-input auth login")
        self.assertEqual(_format_auth_login_cmd("work"), "agent-voice-input auth login --profile work")
        self.assertEqual(_format_auth_login_cmd("-work"), "agent-voice-input auth login --profile=-work")
        self.assertEqual(
            _format_auth_login_cmd("bad name"),
            "agent-voice-input auth login --profile 'bad name'",
        )

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            env = {"HOME": str(home), "DASHSCOPE_API_KEY": "sk-dash-prof-1234"}
            cfg = Config(refiner=RefinerConfig(provider="chatgpt"))

            # 1. doctor Fix: preserves --profile work for reauth_required, logged_out, missing_scope, bad perms
            for store_kw in (
                {"status": "reauth_required", "last_error": "invalid_grant"},
                {"status": "logged_out"},
                {"status": "connected", "scope": "openid profile email"},
                {"status": "connected", "file_mode": 0o644},
            ):
                _write_oauth_store(home, profile="work", **store_kw)
                creds = resolve_credentials(cfg, env)
                pipe = explain_pipeline_selection(cfg, creds, env)
                st = cli_doctor_mod._DoctorState(
                    cfg=cfg,
                    env=env,
                    creds=creds,
                    rt_dir=Path(td) / "rt",
                    as_json=True,
                    all_secrets=tuple(creds.all_secret_values()),
                    pipeline=pipe,
                )
                cli_doctor_mod._doctor_check_refiner(st)
                self.assertTrue(
                    any("agent-voice-input auth login --profile work" in f for f in st.fixes),
                    (store_kw, st.fixes),
                )

            # 2. _provider_auth_fix_hint & startup preflight Fix: preserve --profile work
            _write_oauth_store(home, profile="work", status="connected", file_mode=0o600)
            hint = cli_ping_mod._provider_auth_fix_hint("chatgpt", stage="refiner", cfg=cfg, env=env)
            self.assertIn("agent-voice-input auth login --profile work", hint)

            creds_ok = resolve_credentials(cfg, env)
            pipe_ok = explain_pipeline_selection(cfg, creds_ok, env)
            pipe_ok["asr"]["ready"] = False
            rows_401 = cli_ping_mod._run_startup_preflight_ping(
                cfg=cfg,
                creds=creds_ok,
                env=env,
                pipe_info=pipe_ok,
                transport=lambda r: (
                    HttpResponse(400, {"content-type": "application/json"}, b'{"error":"invalid_grant"}')
                    if r.url.endswith("/oauth/token")
                    else HttpResponse(401, {"content-type": "application/json"}, b"{}")
                ),
                timeout_sec=5.0,
            )
            joined_401 = "\n".join(f"{lbl} {txt}" for lbl, txt in rows_401)
            self.assertIn("agent-voice-input auth login --profile work", joined_401)

            # 3. Missing account_sub on non-default profile 'work': refine() & probe_live_inference()
            #    emit exactly ONE accurate `--profile work` command (never duplicate bare `auth login`).
            store_nosub = _write_oauth_store(
                home, profile="work", status="connected", access_token="tok-work-nosub", account_sub=""
            )
            cfg_no_retry = Config(refiner=RefinerConfig(provider="chatgpt", max_retries=0))
            ref_work = OpenAIResponsesRefiner(
                cfg_no_retry,
                creds_ok,
                provider_name="chatgpt",
                auth_dir=store_nosub.parent,
                env=env,
                transport=lambda _r: HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}'),
            )
            try:
                res_refine = ref_work.refine("work profile 缺失 account_sub")
                self.assertEqual(res_refine.used_fallback, "asr_draft")
                self.assertEqual(res_refine.warning.count("agent-voice-input auth login"), 1, res_refine.warning)
                self.assertIn("agent-voice-input auth login --profile work", res_refine.warning)

                st_direct, _ms_d, msg_direct = ref_work.probe_live_inference(timeout_sec=5.0)
                self.assertEqual(st_direct, "FAIL")
                self.assertEqual(msg_direct.count("agent-voice-input auth login"), 1, msg_direct)
                self.assertIn("agent-voice-input auth login --profile work", msg_direct)

                st_hinted, _ms_h, msg_hinted = ref_work.probe_live_inference(
                    timeout_sec=5.0,
                    auth_hint=hint,
                )
                self.assertEqual(st_hinted, "FAIL")
                self.assertEqual(msg_hinted.count("agent-voice-input auth login"), 1, msg_hinted)
                self.assertIn("agent-voice-input auth login --profile work", msg_hinted)
            finally:
                ref_work.close()

            st_ping_live, _ms_pl, msg_ping_live = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg_no_retry,
                creds=creds_ok,
                env=env,
                base_url="",
                transport=lambda _r: HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}'),
                cache={},
                allow_inference=True,
                timeout_sec=5.0,
            )
            self.assertEqual(st_ping_live, "FAIL")
            self.assertEqual(msg_ping_live.count("agent-voice-input auth login"), 1, msg_ping_live)
            self.assertIn("agent-voice-input auth login --profile work", msg_ping_live)

    def test_chatgpt_status_category_new_and_legacy_snapshots(self) -> None:
        from agent_voice_input.cli_common import _chatgpt_status_category, _format_pipeline_rows

        # 1. New snapshots with explicit status_category take precedence (normalized)
        for raw_cat, expected in (
            ("config_conflict", "config_conflict"),
            (" CORRUPTED ", "corrupted"),
            ("permissions_error", "permissions_error"),
            ("missing_scope", "missing_scope"),
            ("reauth_required", "reauth_required"),
            ("logged_out", "logged_out"),
            ("connected", "connected"),
            ("not_logged_in", "not_logged_in"),
            ("unavailable", "unavailable"),
        ):
            self.assertEqual(
                _chatgpt_status_category(
                    {
                        "status_category": raw_cat,
                        "auth_status": "not_configured",
                        "corrupted": False,
                        "permissions_ok": True,
                        "has_required_scope": False,
                        "ready": False,
                    }
                ),
                expected,
            )

        # 2. Legacy snapshots missing status_category (or blank/None): missing booleans MUST NOT
        #    trigger permissions_error or missing_scope (strict `is False` semantics)
        self.assertEqual(_chatgpt_status_category({"ready": False}), "not_logged_in")
        self.assertEqual(
            _chatgpt_status_category({"status_category": "", "ready": False, "auth_status": "not_configured"}),
            "not_logged_in",
        )
        self.assertEqual(
            _chatgpt_status_category({"status_category": None, "ready": False, "auth_status": "connected"}),
            "not_logged_in",
        )
        self.assertEqual(
            _chatgpt_status_category({"ready": True, "auth_status": "connected"}),
            "connected",
        )

        # 3. Legacy snapshots with explicit False booleans & priority ordering
        self.assertEqual(
            _chatgpt_status_category(
                {"ready": False, "auth_status": "config_conflict", "corrupted": True, "permissions_ok": False}
            ),
            "config_conflict",
        )
        self.assertEqual(
            _chatgpt_status_category({"ready": False, "corrupted": True, "permissions_ok": False}),
            "corrupted",
        )
        self.assertEqual(
            _chatgpt_status_category({"ready": False, "auth_status": "corrupted", "permissions_ok": False}),
            "corrupted",
        )
        self.assertEqual(
            _chatgpt_status_category(
                {"ready": False, "auth_status": "connected", "permissions_ok": False, "has_required_scope": False}
            ),
            "permissions_error",
        )
        self.assertEqual(
            _chatgpt_status_category(
                {"ready": False, "auth_status": "connected", "has_required_scope": False}
            ),
            "missing_scope",
        )
        self.assertEqual(
            _chatgpt_status_category(
                {"ready": False, "auth_status": "reauth_required", "has_required_scope": False}
            ),
            "reauth_required",
        )
        self.assertEqual(
            _chatgpt_status_category(
                {"ready": False, "auth_status": "logged_out", "has_required_scope": False}
            ),
            "logged_out",
        )

        # 4. End-to-end CLI formatting with legacy snapshots (no status_category, missing optional bools)
        cfg = Config(refiner=RefinerConfig(provider="chatgpt"))
        creds = resolve_credentials(cfg, {})
        legacy_cases = (
            ({"ready": False, "auth_status": "not_configured"}, "not logged in"),
            ({"ready": False, "auth_status": "connected"}, "not logged in"),
            ({"ready": False, "permissions_ok": False}, "auth permissions too open"),
            ({"ready": False, "auth_status": "connected", "has_required_scope": False}, "missing direct scope"),
            ({"ready": False, "auth_status": "logged_out", "has_required_scope": False}, "logged out"),
        )
        for extra_fields, expected_note in legacy_cases:
            pipe = {
                "refiner": {
                    "configured_provider": "chatgpt",
                    "provider": "chatgpt",
                    "model": "gpt-6-luna",
                    "bypassed": False,
                    **extra_fields,
                }
            }
            rows = _format_pipeline_rows(pipe, cfg=cfg, creds=creds)
            self.assertEqual(len(rows), 1)
            self.assertIn(expected_note, rows[0], extra_fields)
            setup_row = cli_setup_mod._format_init_unready_refiner_row(pipe, cfg=cfg, creds=creds)
            self.assertIsNotNone(setup_row)
            assert setup_row is not None
            self.assertIn(expected_note, setup_row, extra_fields)

        # 5. Mixed snapshots (e.g. daemon pending snapshot carrying status_category='not_logged_in'
        #    alongside higher-priority failure flags) preserve legacy precedence while still
        #    passing through explicit runtime categories like 'unavailable'.
        mixed_cases = (
            (
                {
                    "status_category": "not_logged_in",
                    "auth_status": "not_configured",
                    "permissions_ok": False,
                    "has_required_scope": False,
                    "corrupted": False,
                    "ready": False,
                },
                "permissions_error",
                "auth permissions too open",
            ),
            (
                {
                    "status_category": "not_logged_in",
                    "auth_status": "not_configured",
                    "permissions_ok": False,
                    "corrupted": True,
                    "ready": False,
                },
                "corrupted",
                "auth file corrupted",
            ),
            (
                {
                    "status_category": "not_logged_in",
                    "auth_status": "config_conflict",
                    "corrupted": True,
                    "permissions_ok": False,
                    "ready": False,
                },
                "config_conflict",
                "config conflict",
            ),
            (
                {
                    "status_category": "not_logged_in",
                    "auth_status": "connected",
                    "permissions_ok": True,
                    "has_required_scope": False,
                    "corrupted": False,
                    "ready": False,
                },
                "missing_scope",
                "missing direct scope",
            ),
            (
                {
                    "status_category": "logged_out",
                    "auth_status": "reauth_required",
                    "permissions_ok": True,
                    "corrupted": False,
                    "ready": False,
                },
                "reauth_required",
                "re-login required",
            ),
            (
                {
                    "status_category": "unavailable",
                    "auth_status": "not_configured",
                    "permissions_ok": True,
                    "has_required_scope": False,
                    "corrupted": False,
                    "ready": False,
                },
                "unavailable",
                "not logged in",
            ),
        )
        for snap, expected_cat, expected_pipeline_note in mixed_cases:
            self.assertEqual(_chatgpt_status_category(snap), expected_cat, snap)
            pipe_mix = {
                "refiner": {
                    "configured_provider": "chatgpt",
                    "provider": "chatgpt",
                    "model": "gpt-6-luna",
                    "bypassed": False,
                    **snap,
                }
            }
            rows_mix = _format_pipeline_rows(pipe_mix, cfg=cfg, creds=creds)
            self.assertEqual(len(rows_mix), 1)
            self.assertIn(expected_pipeline_note, rows_mix[0], snap)

    def test_ping_auth_fix_hint_pins_probed_profile_when_active_profile_switches(self) -> None:
        now = int(time.time())
        beta_prof: dict[str, object] = {
            "client_id": "oaiapp_integ_12345678",
            "ext_agent_host_id": "22222222-2222-3333-4444-555555555555",
            "status": "connected",
            "access_token": "tok-beta-1",
            "refresh_token": "rt-beta-1",
            "token_type": "Bearer",
            "scope": f"openid profile email offline_access {REQUIRED_SCOPE}",
            "expires_at": now + 3600,
            "earliest_refresh_at": now + 1800,
            "obtained_at": now,
            "refreshed_at": now,
            "account_sub": "sub-beta-002",
            "account_email": "beta@example.com",
        }

        def _switch_active_profile(store_file: Path, new_active: str) -> None:
            doc = json.loads(store_file.read_text(encoding="utf-8"))
            doc["active_profile"] = new_active
            store_file.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            os.chmod(store_file, 0o600)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = {"HOME": str(home)}
            cfg_chatgpt = Config(refiner=RefinerConfig(provider="chatgpt", max_retries=0))
            cfg_codex = Config(refiner=RefinerConfig(provider="codex", max_retries=0))
            creds = resolve_credentials(cfg_chatgpt, env)

            def _reset_store() -> Path:
                return _write_oauth_store(
                    home,
                    profile="alpha",
                    status="connected",
                    access_token="tok-alpha-1",
                    refresh_token="rt-alpha-1",
                    account_sub="sub-alpha-001",
                    email="alpha@example.com",
                    extra_profiles={"beta": dict(beta_prof)},
                )

            # 1. Non-inference GET /models: 401 -> active_profile switches to beta -> stale refresh token
            store_f = _reset_store()

            def _tx_stale(req: HttpRequest) -> HttpResponse:
                if req.url.endswith("/oauth/token"):
                    return HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"access_token": "tok-alpha-1", "expires_in": 3600}).encode("utf-8"),
                    )
                _switch_active_profile(store_f, "beta")
                return HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}')

            st1, _ms1, msg1 = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg_chatgpt,
                creds=creds,
                env=env,
                base_url="",
                transport=_tx_stale,
                cache={},
                allow_inference=False,
                timeout_sec=5.0,
            )
            self.assertEqual(st1, "FAIL")
            self.assertIn("--profile alpha", msg1)
            self.assertNotIn("--profile beta", msg1)

            # 2. Non-inference GET /models: 401 -> active_profile switches to beta -> fresh token still 401
            store_f = _reset_store()

            def _tx_double_401(req: HttpRequest) -> HttpResponse:
                if req.url.endswith("/oauth/token"):
                    return HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"access_token": "tok-alpha-2", "expires_in": 3600}).encode("utf-8"),
                    )
                _switch_active_profile(store_f, "beta")
                return HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}')

            st2, _ms2, msg2 = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg_chatgpt,
                creds=creds,
                env=env,
                base_url="",
                transport=_tx_double_401,
                cache={},
                allow_inference=False,
                timeout_sec=5.0,
            )
            self.assertEqual(st2, "FAIL")
            self.assertIn("--profile alpha", msg2)
            self.assertNotIn("--profile beta", msg2)

            # 3. Non-inference GET /models: 401 -> active_profile switches to beta -> refresh invalid_grant (OAuthAuthRequiredError)
            store_f = _reset_store()

            def _tx_invalid_grant(req: HttpRequest) -> HttpResponse:
                if req.url.endswith("/oauth/token"):
                    return HttpResponse(400, {"content-type": "application/json"}, b'{"error":"invalid_grant"}')
                _switch_active_profile(store_f, "beta")
                return HttpResponse(401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}')

            st3, _ms3, msg3 = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg_chatgpt,
                creds=creds,
                env=env,
                base_url="",
                transport=_tx_invalid_grant,
                cache={},
                allow_inference=False,
                timeout_sec=5.0,
            )
            self.assertEqual(st3, "FAIL")
            self.assertIn("--profile alpha", msg3)
            self.assertNotIn("--profile beta", msg3)

            # 4. Non-inference GET /models: 403 forbidden after active_profile switches to beta
            store_f = _reset_store()

            def _tx_403(req: HttpRequest) -> HttpResponse:
                _switch_active_profile(store_f, "beta")
                return HttpResponse(403, {"content-type": "application/json"}, b'{"error":{"message":"forbidden"}}')

            st4, _ms4, msg4 = cli_ping_mod._probe_stage_ping(
                stage="refiner",
                provider="chatgpt",
                cfg=cfg_chatgpt,
                creds=creds,
                env=env,
                base_url="",
                transport=_tx_403,
                cache={},
                allow_inference=False,
                timeout_sec=5.0,
            )
            self.assertEqual(st4, "FAIL")
            self.assertIn("--profile alpha", msg4)
            self.assertNotIn("--profile beta", msg4)

            # 5. Live inference (allow_inference=True) via OpenAIResponsesRefiner.probe_live_inference:
            #    stale refresh token, double-401, and invalid_grant all stay pinned to --profile alpha,
            #    including preserving codex alias migration hint when configured as 'codex'.
            for case_label, use_cfg, oauth_resp_fn in (
                (
                    "live_stale_refresh",
                    cfg_codex,
                    lambda _r: HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"access_token": "tok-alpha-1", "expires_in": 3600}).encode("utf-8"),
                    ),
                ),
                (
                    "live_double_401",
                    cfg_chatgpt,
                    lambda _r: HttpResponse(
                        200,
                        {"content-type": "application/json"},
                        json.dumps({"access_token": "tok-alpha-2", "expires_in": 3600}).encode("utf-8"),
                    ),
                ),
                (
                    "live_invalid_grant",
                    cfg_chatgpt,
                    lambda _r: HttpResponse(
                        400, {"content-type": "application/json"}, b'{"error":"invalid_grant"}'
                    ),
                ),
            ):
                with self.subTest(case=case_label):
                    store_f = _reset_store()

                    def _tx_live(req: HttpRequest) -> HttpResponse:
                        if req.url.endswith("/oauth/token"):
                            return oauth_resp_fn(req)
                        _switch_active_profile(store_f, "beta")
                        return HttpResponse(
                            401, {"content-type": "application/json"}, b'{"error":{"message":"expired"}}'
                        )

                    from agent_voice_input.refiner_core import make_oauth_http_request_fn

                    with mock.patch(
                        "agent_voice_input.refiner_responses.make_oauth_http_request_fn",
                        side_effect=lambda env_arg, **kw: make_oauth_http_request_fn(
                            env_arg, transport=_tx_live, **kw
                        ),
                    ):
                        st_l, _ms_l, msg_l = cli_ping_mod._probe_stage_ping(
                            stage="refiner",
                            provider="chatgpt",
                            cfg=use_cfg,
                            creds=creds,
                            env=env,
                            base_url="",
                            transport=_tx_live,
                            cache={},
                            target_model="gpt-6-luna",
                            allow_inference=True,
                            timeout_sec=5.0,
                        )
                    self.assertEqual(st_l, "FAIL")
                    self.assertIn("--profile alpha", msg_l)
                    self.assertNotIn("--profile beta", msg_l)
                    if use_cfg is cfg_codex:
                        self.assertIn('provider = "openai"', msg_l)


if __name__ == "__main__":
    unittest.main()
