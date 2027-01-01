"""CLI online endpoint probing and startup preflight ping helpers."""
from __future__ import annotations

import dataclasses, json, re, threading, time, urllib.parse
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .cli_common import (
    _display_config_file_path,
    _display_env_file_path,
    _format_auth_login_cmd,
    _format_codex_cli_fast_tip,
)

if TYPE_CHECKING:
    from .config import Config, ProviderCredentials
    from .http_transport import HttpTransport


DOCTOR_PING_TIMEOUT_SEC: float = 30.0


STARTUP_PREFLIGHT_TIMEOUT_SEC: float = 8.0

_CODEX_PLAN_TYPE_MSG_RE = re.compile(r"\bChatGPT plan=([A-Za-z0-9_-]{1,32})(?=[;\s]|$)")


def _build_ping_http_spec(
    provider: str,
    base_url: str,
    key: str,
) -> tuple[str, dict[str, str]]:
    from .config import (
        DASHSCOPE_COMPAT_BASE_URL,
        GEMINI_DEFAULT_BASE_URL,
        OPENAI_DEFAULT_BASE_URL,
        OPENROUTER_DEFAULT_BASE_URL,
        _host_matches_domain,
        is_gemini_native_url,
        resolve_deepseek_endpoint_url,
    )

    prov = provider.strip().lower()
    if prov == "deepseek":
        return (
            resolve_deepseek_endpoint_url(base_url, "/models"),
            ({"Authorization": f"Bearer {key}"} if key else {}),
        )
    b = base_url.strip().rstrip("/")
    for sfx in ("/chat/completions", "/audio/transcriptions", "/responses"):
        if b.endswith(sfx):
            b = b[: -len(sfx)]
            break
    if prov == "gemini" and is_gemini_native_url(b):
        root = b or GEMINI_DEFAULT_BASE_URL.rstrip("/")
        return f"{root}/models?pageSize=1000", {"x-goog-api-key": key}
    if prov == "openrouter":
        if not b or _host_matches_domain(b, "openrouter.ai"):
            root = b or OPENROUTER_DEFAULT_BASE_URL
            return f"{root}/key", {"Authorization": f"Bearer {key}"}
        return f"{b}/models", {"Authorization": f"Bearer {key}"}
    if prov == "dashscope":
        if not b:
            url = f"{DASHSCOPE_COMPAT_BASE_URL}/models"
        elif "/compatible-mode" in b:
            host_root = b.split("/compatible-mode", 1)[0]
            url = f"{host_root}/compatible-mode/v1/models"
        elif b.endswith("/api/v1") or "/multimodal-generation" in b:
            host_root = b.split("/api/v1", 1)[0]
            url = f"{host_root}/compatible-mode/v1/models"
        elif b.endswith("/models"):
            url = b
        else:
            url = f"{b}/models"
        return url, {"Authorization": f"Bearer {key}"}
    root = b or OPENAI_DEFAULT_BASE_URL
    url = root if root.endswith("/models") else f"{root}/models"
    return url, ({"Authorization": f"Bearer {key}"} if key else {})


def _provider_auth_fix_hint(
    provider: str,
    *,
    stage: str,
    cfg: Config,
    env: Mapping[str, str] | None = None,
    profile: str | None = None,
) -> str:
    from .config import CREDENTIAL_ENV_ORDER, inspect_chatgpt_oauth_status

    prov = provider.strip().lower()
    env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
    explicit_env = (cfg.asr.api_key_env if stage == "asr" else cfg.refiner.api_key_env).strip()
    if explicit_env:
        return f"check {explicit_env} in {env_path}"
    if prov == "chatgpt":
        prof = (profile or "").strip()
        if not prof and env is not None:
            prof = str(inspect_chatgpt_oauth_status(env).get("active_profile") or "").strip()
        login_cmd = _format_auth_login_cmd(prof)
        if cfg.refiner._configured_as_codex:
            return (
                f"run '{login_cmd}' "
                '(or set refiner.provider = "openai" if using OPENAI_API_KEY)'
            )
        return f"run '{login_cmd}'"
    if prov == "codex-cli":
        if stage == "asr":
            return "run 'codex login' (with a ChatGPT subscription)"
        return "run 'codex login' (with a ChatGPT subscription) or 'agent-voice-input auth login'"
    if prov == "agy":
        return "run 'agy login'"
    cred_key = "doubao_key" if prov == "doubao" else prov
    envs = CREDENTIAL_ENV_ORDER.get(cred_key)
    if envs:
        return f"check {envs[0]} in {env_path}"
    return f"check OPENAI_API_KEY (or {stage}.api_key_env) in {env_path}"


def _parse_ping_model_list(
    body: bytes, *, is_gemini_native: bool
) -> tuple[frozenset[str] | None, bool]:
    """Parse GET /models response into ``(model_ids, is_complete)``; returns ``(None, False)`` if empty/unparseable."""
    if not body:
        return None, False
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None, False
    if not isinstance(data, Mapping):
        return None, False

    if is_gemini_native:
        items = data.get("models")
        if not isinstance(items, list) or not items:
            return None, False
        has_next = bool(str(data.get("nextPageToken") or data.get("next_page_token") or "").strip())
        ids: set[str] = set()
        for item in items:
            if not isinstance(item, Mapping):
                continue
            raw_name = str(item.get("name") or "").strip()
            if raw_name:
                ids.add(raw_name[7:] if raw_name.startswith("models/") else raw_name)
        return (frozenset(ids), not has_next) if ids else (None, False)

    items = data.get("data")
    if not isinstance(items, list) or not items:
        return None, False
    has_more = data.get("has_more") is True
    next_tok = (
        data.get("next_page")
        or data.get("nextPageToken")
        or data.get("next_page_token")
        or data.get("next_cursor")
        or data.get("next")
    )
    has_next = has_more or (
        bool(next_tok) if isinstance(next_tok, bool) else bool(str(next_tok or "").strip())
    )
    ids = set()
    for item in items:
        if not isinstance(item, Mapping):
            continue
        mid = str(item.get("id") or "").strip()
        if mid:
            ids.add(mid)
    return (frozenset(ids), not has_next) if ids else (None, False)


def _should_verify_ping_model_list(
    *,
    stage: str,
    provider: str,
    url: str,
    cfg: Config,
    target_model: str,
    base_url: str,
) -> bool:
    """Return True only when ``url`` is a /models catalog covering ``stage`` without dedicated-STT false positives."""
    from .config import is_dashscope_omni_chat_model, resolve_asr_api

    path = urllib.parse.urlsplit(url).path.rstrip("/").lower()
    if not path.endswith("/models"):
        return False
    prov = provider.strip().lower()
    if stage == "refiner":
        return True
    if prov in ("openai", "gemini"):
        return True
    # Dedicated STT endpoints (e.g. DeepSeek /tools/asr, DashScope qwen3-asr-flash, Groq/SiliconFlow STT)
    # are often omitted from chat /models catalogs; only verify Stage 1 when using explicit chat-completions single-hop.
    try:
        eff_api = resolve_asr_api(prov, target_model, cfg.asr.api, base_url)
    except Exception:
        return False
    return eff_api == "chat-completions" and (
        prov != "dashscope" or is_dashscope_omni_chat_model(target_model, base_url)
    )


def _ping_unverified_model_suffix(stage: str) -> str:
    if stage == "refiner":
        return "connectivity/auth only; model access not verified — omit --no-infer to run live inference check"
    return "connectivity/auth only; model access not verified"


def _verify_ping_model_membership(
    *,
    model_ids: frozenset[str] | None,
    is_complete: bool,
    target_model: str,
    ms: int,
    shared: bool,
    is_gemini_native: bool,
    stage: str = "refiner",
) -> tuple[str, int, str]:
    raw_target = target_model.strip()
    norm_target = raw_target[7:] if (is_gemini_native and raw_target.startswith("models/")) else raw_target
    sfx = ", shared endpoint" if shared else ""
    if norm_target and model_ids and is_complete:
        if norm_target not in model_ids:
            return (
                "FAIL",
                ms,
                f"FAIL (HTTP 200, {ms}ms: model '{raw_target}' not enabled or not found for this account; "
                "enable it in console or update config.toml)",
            )
        return "OK", ms, f"OK ({ms}ms{sfx})"
    return "OK", ms, f"OK ({ms}ms{sfx}, {_ping_unverified_model_suffix(stage)})"


def _resolve_stage_http_key(
    stage: str, provider: str, cfg: Config, creds: ProviderCredentials
) -> str:
    custom_item = creds.asr_custom if stage == "asr" else creds.refiner_custom
    explicit_env_name = (cfg.asr.api_key_env if stage == "asr" else cfg.refiner.api_key_env).strip()
    if explicit_env_name:
        return custom_item.value if custom_item is not None else ""
    v_item = creds.for_provider(provider)
    return v_item.value if v_item is not None else ""


def _http_ping_cache_key(
    stage: str, provider: str, cfg: Config, creds: ProviderCredentials, base_url: str
) -> tuple[str, str, str] | None:
    prov = provider.strip().lower()
    if prov in ("doubao", "chatgpt", "codex-cli", "agy"):
        return None
    try:
        key_val = _resolve_stage_http_key(stage, prov, cfg, creds)
        url, _ = _build_ping_http_spec(prov, base_url, key_val)
        return ("http", url, key_val)
    except Exception:
        return None


def _is_quota_or_rate_limit_text(text: str) -> bool:
    low = (text or "").lower()
    return any(
        tok in low
        for tok in (
            "subscription_sharing_usage_limit_exceeded",
            "quota",
            "rate limit",
            "rate_limit",
            "too many requests",
            "billing",
            "http 429",
        )
    )


_PROBE_HTTP_CATEGORY_PREFIXES: frozenset[str] = frozenset(
    {"insufficient_balance", "insufficient_quota", "rate_limited", "quota_exceeded"}
)


def _format_probe_http_failure_msg(
    status: int,
    raw_body: str,
    ms: int,
    *,
    env: Mapping[str, str],
    cfg: Config | None = None,
    extra_secrets: tuple[str, ...] = (),
    fallback_label: str = "unexpected status",
) -> str:
    """Classify full HTTP probe failure body before truncating excerpt to 140 chars."""
    from .http_retry import classify_http_error_category, extract_http_error_fields
    from .refiner_core import _sanitize_probe_excerpt

    stripped = (raw_body or "").strip()
    parsed: Any = None
    if stripped:
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
    data = parsed if isinstance(parsed, Mapping) else None
    non_json = data is None
    err_code, err_type, err_msg = extract_http_error_fields(stripped, data)
    cat = classify_http_error_category(
        status,
        non_json=non_json,
        error_code=err_code,
        error_type=err_type,
        error_message=err_msg,
    )
    excerpt = _sanitize_probe_excerpt(stripped, env, cfg=cfg, extra_secrets=extra_secrets)
    cat_sfx = f" {cat}" if cat in _PROBE_HTTP_CATEGORY_PREFIXES else ""
    return f"FAIL (HTTP {status}{cat_sfx}, {ms}ms: {excerpt or fallback_label})"


def _probe_stage_ping(
    *,
    stage: str,
    provider: str,
    cfg: Config,
    creds: ProviderCredentials,
    env: dict[str, str],
    base_url: str,
    transport: HttpTransport | None,
    cache: dict[tuple[str, str, str], Any],
    timeout_sec: float = DOCTOR_PING_TIMEOUT_SEC,
    target_model: str = "",
    cancel_token: Any = None,
    allow_inference: bool = False,
) -> tuple[str, int, str]:
    from .config import (
        OPENAI_DEFAULT_BASE_URL,
        is_gemini_native_url,
        redact_secrets,
        resolve_oauth_auth_dir,
    )
    from .http_transport import (
        DEFAULT_USER_AGENT,
        HttpRequest,
        make_urllib_http_transport,
    )
    from .openai_oauth import (
        OAuthAuthRequiredError,
        OAuthCancelledError,
        get_access_token,
        is_fresh_401_token,
        require_401_account_sub,
    )
    from .refiner import probe_api_key_refiner_inference
    from .refiner_core import (
        _is_forbidden_chatgpt_backend_api_url,
        _sanitize_probe_excerpt,
        make_oauth_http_request_fn,
    )
    from .refiner_responses import (
        OpenAIResponsesRefiner,
        _extract_responses_http_error,
        _extract_subscription_sharing_code,
    )

    prov = provider.strip().lower()
    if prov == "codex":
        prov = "chatgpt"
    budget = max(0.2, float(timeout_sec))
    eff_model = (target_model or "").strip() or (
        cfg.asr.effective_model(prov) if stage == "asr" else cfg.refiner.effective_model(prov)
    )
    eff_tx = transport or make_urllib_http_transport(env)
    if prov == "doubao":
        from .asr_doubao import DoubaoAsrProvider

        db_prov = DoubaoAsrProvider(cfg, creds, env=env, transport=eff_tx)
        return db_prov.probe_ping(timeout_sec=budget)
    if prov == "chatgpt":
        t0 = time.monotonic()
        chatgpt_budget = max(0.05, float(timeout_sec))
        deadline = t0 + chatgpt_budget
        if cfg.refiner.base_url.strip() or (
            base_url.strip() and _is_forbidden_chatgpt_backend_api_url(base_url)
        ):
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            return (
                "FAIL",
                ms,
                "FAIL (refiner.base_url is not allowed when refiner.provider is 'chatgpt' "
                "(ChatGPT OAuth tokens are locked to official https://api.openai.com/v1))",
            )
        if cfg.refiner.api_key_env.strip():
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            return (
                "FAIL",
                ms,
                "FAIL (refiner.api_key_env is not allowed when refiner.provider is 'chatgpt' "
                "(uses OAuth via 'agent-voice-input auth login'))",
            )
        auth_dir = resolve_oauth_auth_dir(env)
        if auth_dir is None:
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            return (
                "FAIL",
                ms,
                "FAIL (ChatGPT OAuth not configured: HOME/AGENT_VOICE_INPUT_HOME unset; "
                "run 'agent-voice-input auth login')",
            )
        if allow_inference and stage == "refiner":
            ping_cfg = dataclasses.replace(
                cfg,
                refiner=dataclasses.replace(
                    cfg.refiner,
                    provider="chatgpt",
                    timeout_sec=min(float(cfg.refiner.timeout_sec), chatgpt_budget),
                ),
            )
            ref = OpenAIResponsesRefiner(
                ping_cfg, creds, provider_name="chatgpt", auth_dir=auth_dir, env=env, transport=transport
            )
            try:
                return ref.probe_live_inference(
                    target_model=eff_model,
                    timeout_sec=chatgpt_budget,
                    auth_hint_fn=lambda prof: _provider_auth_fix_hint(
                        "chatgpt", stage="refiner", cfg=cfg, env=env, profile=prof
                    ),
                    cancel_token=cancel_token,
                )
            finally:
                ref.close()

        is_cancelled = lambda: (
            (cancel_token is not None and cancel_token.is_cancelled())
            or time.monotonic() >= deadline
        )
        oauth_http_fn = make_oauth_http_request_fn(
            env, transport=transport, cancel_token=cancel_token, deadline=deadline
        )
        tok_secret = ""
        bound_profile = ""
        try:
            rem_init = deadline - time.monotonic()
            if rem_init <= 0.05:
                ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                return "FAIL", ms, f"FAIL ({ms}ms: chatgpt ping exceeded {chatgpt_budget:.1f}s deadline)"
            tok = get_access_token(
                auth_dir,
                timeout_sec=rem_init,
                cancel_check=is_cancelled,
                http_request_fn=oauth_http_fn,
            )
            tok_secret = tok.access_token
            bound_profile = tok.profile
            extra = tuple(s for s in (*creds.all_secret_values(), tok_secret) if s)
            models_url = f"{OPENAI_DEFAULT_BASE_URL.rstrip('/')}/models"
            refreshed = False
            while True:
                rem_sec = deadline - time.monotonic()
                if rem_sec <= 0.05:
                    ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                    return "FAIL", ms, f"FAIL ({ms}ms: chatgpt ping exceeded {chatgpt_budget:.1f}s deadline)"
                resp = eff_tx(
                    HttpRequest(
                        url=models_url,
                        method="GET",
                        headers={
                            "Authorization": f"Bearer {tok.access_token}",
                            "User-Agent": DEFAULT_USER_AGENT,
                        },
                        body=b"",
                        timeout_sec=rem_sec,
                        connect_timeout_sec=rem_sec,
                        deadline=deadline,
                        cancel_token=cancel_token,
                    )
                )
                ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                if resp.status == 401 and not refreshed:
                    refreshed = True
                    prev_tok = tok
                    prev_sub = require_401_account_sub(
                        profile=prev_tok.profile,
                        account_sub=prev_tok.account_sub,
                        login_cmd=_format_auth_login_cmd(prev_tok.profile),
                    )
                    rem_ref = deadline - time.monotonic()
                    if rem_ref <= 0.05:
                        return "FAIL", ms, f"FAIL ({ms}ms: chatgpt ping exceeded {chatgpt_budget:.1f}s deadline)"
                    new_tok = get_access_token(
                        auth_dir,
                        profile=prev_tok.profile,
                        expected_account_sub=prev_sub,
                        force_refresh=True,
                        rejected_access_token=prev_tok.access_token,
                        timeout_sec=rem_ref,
                        cancel_check=is_cancelled,
                        http_request_fn=oauth_http_fn,
                    )
                    if not is_fresh_401_token(
                        profile=prev_tok.profile,
                        expected_sub=prev_sub,
                        actual_sub=new_tok.account_sub,
                        rejected_token=prev_tok.access_token,
                        access_token=new_tok.access_token,
                    ):
                        hint = _provider_auth_fix_hint(
                            "chatgpt",
                            stage="refiner",
                            cfg=cfg,
                            env=env,
                            profile=prev_tok.profile or new_tok.profile,
                        )
                        return "FAIL", ms, f"FAIL (HTTP 401 unauthorized, {ms}ms; {hint})"
                    tok = new_tok
                    tok_secret = tok.access_token
                    extra = tuple(s for s in (*creds.all_secret_values(), tok_secret) if s)
                    continue
                if resp.status == 200:
                    m_ids, m_complete = _parse_ping_model_list(resp.body, is_gemini_native=False)
                    return _verify_ping_model_membership(
                        model_ids=m_ids,
                        is_complete=m_complete,
                        target_model=eff_model,
                        ms=ms,
                        shared=False,
                        is_gemini_native=False,
                        stage="refiner",
                    )
                if resp.status in (403, 429):
                    raw_err = resp.text().strip()
                    raw_code_e, raw_type_e, err_msg_e = "", "", raw_err
                    try:
                        parsed_e = resp.json() if resp.body else {}
                        if isinstance(parsed_e, Mapping):
                            err_dict_e, err_msg_e = _extract_responses_http_error(parsed_e, raw_err)
                            raw_code_e = str(err_dict_e.get("code") or "")
                            raw_type_e = str(err_dict_e.get("type") or "")
                    except ValueError:
                        pass
                    sub_code = _extract_subscription_sharing_code(raw_code_e, raw_type_e)
                    if sub_code:
                        usage_sfx = (
                            "; check https://chatgpt.com/settings/usage"
                            if sub_code == "subscription_sharing_usage_limit_exceeded"
                            else ""
                        )
                        return "FAIL", ms, f"FAIL (HTTP {resp.status} {sub_code}, {ms}ms{usage_sfx})"
                    if resp.status == 403:
                        excerpt_403 = _sanitize_probe_excerpt(
                            err_msg_e, env, cfg=cfg, extra_secrets=extra
                        )
                        if _is_quota_or_rate_limit_text(f"{raw_code_e} {raw_type_e} {err_msg_e}"):
                            if excerpt_403:
                                return (
                                    "FAIL",
                                    ms,
                                    f"FAIL (HTTP 403 quota/rate limit, {ms}ms: {excerpt_403}; check https://chatgpt.com/settings/usage)",
                                )
                            return (
                                "FAIL",
                                ms,
                                f"FAIL (HTTP 403 quota/rate limit, {ms}ms; check https://chatgpt.com/settings/usage)",
                            )
                        hint = _provider_auth_fix_hint(
                            "chatgpt",
                            stage="refiner",
                            cfg=cfg,
                            env=env,
                            profile=tok.profile or bound_profile,
                        )
                        if excerpt_403:
                            return "FAIL", ms, f"FAIL (HTTP 403 forbidden, {ms}ms: {excerpt_403}; {hint})"
                        return "FAIL", ms, f"FAIL (HTTP 403 unauthorized, {ms}ms; {hint})"
                if resp.status == 401:
                    hint = _provider_auth_fix_hint(
                        "chatgpt",
                        stage="refiner",
                        cfg=cfg,
                        env=env,
                        profile=tok.profile or bound_profile,
                    )
                    return "FAIL", ms, f"FAIL (HTTP 401 unauthorized, {ms}ms; {hint})"
                return (
                    "FAIL",
                    ms,
                    _format_probe_http_failure_msg(
                        resp.status,
                        resp.text(),
                        ms,
                        env=env,
                        cfg=cfg,
                        extra_secrets=extra,
                        fallback_label="unexpected HTTP status",
                    ),
                )
        except OAuthAuthRequiredError as exc:
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            safe = redact_secrets(str(exc), env, cfg=cfg, extra_secrets=tuple(s for s in (*creds.all_secret_values(), tok_secret) if s))[:220]
            hint = _provider_auth_fix_hint(
                "chatgpt",
                stage="refiner",
                cfg=cfg,
                env=env,
                profile=bound_profile or getattr(exc, "profile", ""),
            )
            if hint and hint not in safe and "agent-voice-input auth login" not in safe:
                return "FAIL", ms, f"FAIL ({ms}ms: {safe}; {hint})"
            return "FAIL", ms, f"FAIL ({ms}ms: {safe})"
        except OAuthCancelledError:
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            if cancel_token is not None and cancel_token.is_cancelled() and cancel_token.reason == "timeout":
                return "FAIL", ms, f"FAIL ({ms}ms: chatgpt ping timed out after {chatgpt_budget:.1f}s)"
            return "FAIL", ms, f"FAIL ({ms}ms: chatgpt ping cancelled)"
        except Exception as exc:
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            if cancel_token is not None and cancel_token.is_cancelled() and cancel_token.reason == "timeout":
                return "FAIL", ms, f"FAIL ({ms}ms: chatgpt ping timed out after {chatgpt_budget:.1f}s)"
            safe = redact_secrets(str(exc), env, cfg=cfg, extra_secrets=tuple(s for s in (*creds.all_secret_values(), tok_secret) if s))[:160]
            return "FAIL", ms, f"FAIL ({ms}ms: {safe})"
    if prov == "codex-cli":
        codex_budget = max(0.05, float(timeout_sec))
        raw_target = (target_model or "").strip()
        if stage == "asr":
            from .asr_providers import CodexCliAudioProvider

            model_for_ping = (
                raw_target
                if (
                    raw_target
                    and (
                        cfg.asr.has_explicit_model("codex-cli")
                        or raw_target != cfg.asr.effective_model("codex-cli")
                    )
                )
                else ""
            )
            effort_for_ping = (
                cfg.asr.effort if cfg.asr.has_explicit_effort("codex-cli") else ""
            )
            ping_cfg = dataclasses.replace(
                cfg,
                asr=dataclasses.replace(
                    cfg.asr,
                    provider="codex-cli",
                    model=model_for_ping,
                    effort=effort_for_ping,
                    timeout_sec=min(float(cfg.asr.timeout_sec), codex_budget),
                ),
                refiner=dataclasses.replace(cfg.refiner, fast=False),
            )
            asr_codex = CodexCliAudioProvider(ping_cfg, creds, env=env)
            try:
                return asr_codex.probe_ping(
                    timeout_sec=codex_budget,
                    cancel_token=cancel_token,
                )
            finally:
                asr_codex.close()

        from .refiner_codex_cli import CodexCliRefiner

        model_for_ping = (
            raw_target
            if (
                raw_target
                and (
                    cfg.refiner.has_explicit_model("codex-cli")
                    or raw_target != cfg.refiner.effective_model("codex-cli")
                )
            )
            else ""
        )
        effort_for_ping = (
            cfg.refiner.effort if cfg.refiner.has_explicit_effort("codex-cli") else ""
        )
        ping_cfg = dataclasses.replace(
            cfg,
            refiner=dataclasses.replace(
                cfg.refiner,
                provider="codex-cli",
                model=model_for_ping,
                effort=effort_for_ping,
                timeout_sec=min(float(cfg.refiner.timeout_sec), codex_budget),
            ),
        )
        ref_codex = CodexCliRefiner(ping_cfg, creds, env=env)
        try:
            return ref_codex.probe_ping(
                timeout_sec=codex_budget,
                cancel_token=cancel_token,
                allow_inference=bool(allow_inference and stage == "refiner"),
            )
        finally:
            ref_codex.close()
    if prov == "agy":
        agy_budget = max(0.05, float(timeout_sec))
        raw_target = (target_model or "").strip()
        if stage == "asr":
            from .asr_providers import AgyAudioProvider
            from .config import ConfigError

            model_for_ping = (
                raw_target
                if (
                    raw_target
                    and (
                        cfg.asr.has_explicit_model("agy")
                        or raw_target != cfg.asr.effective_model("agy")
                    )
                )
                else ""
            )
            effort_for_ping = (
                cfg.asr.effort if cfg.asr.has_explicit_effort("agy") else ""
            )
            ping_cfg = dataclasses.replace(
                cfg,
                asr=dataclasses.replace(
                    cfg.asr,
                    provider="agy",
                    model=model_for_ping,
                    effort=effort_for_ping,
                    timeout_sec=min(float(cfg.asr.timeout_sec), agy_budget),
                ),
                refiner=dataclasses.replace(cfg.refiner, fast=False),
            )
            try:
                asr_agy = AgyAudioProvider(ping_cfg, creds, env=env)
            except ConfigError as exc:
                safe = redact_secrets(str(exc), env, cfg=cfg)
                return "FAIL", 0, f"FAIL ({safe})"
            try:
                return asr_agy.probe_ping(
                    timeout_sec=agy_budget,
                    cancel_token=cancel_token,
                )
            finally:
                asr_agy.close()

        from .refiner_agy import AgyRefiner

        model_for_ping = (
            eff_model
            if (
                cfg.refiner.has_explicit_model("agy")
                or (raw_target and raw_target != cfg.refiner.effective_model("agy"))
            )
            else ""
        )
        effort_for_ping = (
            cfg.refiner.effort if cfg.refiner.has_explicit_effort("agy") else ""
        )
        ping_cfg = dataclasses.replace(
            cfg,
            refiner=dataclasses.replace(
                cfg.refiner,
                provider="agy",
                model=model_for_ping,
                effort=effort_for_ping,
                fast=False,
                timeout_sec=min(float(cfg.refiner.timeout_sec), agy_budget),
            ),
        )
        ref_agy = AgyRefiner(ping_cfg, creds, env=env)
        try:
            return ref_agy.probe_ping(
                timeout_sec=agy_budget,
                cancel_token=cancel_token,
                allow_inference=bool(allow_inference and stage == "refiner"),
            )
        finally:
            ref_agy.close()

    key_val = _resolve_stage_http_key(stage, prov, cfg, creds)
    if allow_inference and stage == "refiner":
        return probe_api_key_refiner_inference(
            provider=prov,
            cfg=cfg,
            creds=creds,
            env=env,
            base_url=base_url,
            api_key=key_val,
            target_model=eff_model,
            transport=eff_tx,
            timeout_sec=budget,
            auth_hint=_provider_auth_fix_hint(prov, stage=stage, cfg=cfg, env=env),
            cancel_token=cancel_token,
        )
    extra_sec = tuple(s for s in (*creds.all_secret_values(), key_val) if s)
    t0 = time.monotonic()
    cache_key: tuple[str, str, str] | None = None
    try:
        url, hdrs = _build_ping_http_spec(prov, base_url, key_val)
        if _is_forbidden_chatgpt_backend_api_url(url):
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            field_lbl = f"{stage}.base_url" if stage in ("asr", "refiner") else "base_url"
            return (
                "FAIL",
                ms,
                f"FAIL (invalid {field_lbl}: chatgpt.com/backend-api/* is not supported; "
                f"clear {field_lbl} or use refiner.provider = 'chatgpt' with 'agent-voice-input auth login')",
            )
        is_gemini_native = prov == "gemini" and is_gemini_native_url(base_url)
        verify_models = _should_verify_ping_model_list(
            stage=stage,
            provider=prov,
            url=url,
            cfg=cfg,
            target_model=eff_model,
            base_url=base_url,
        )
        cache_key = ("http", url, key_val)
        if cache_key in cache:
            cached = cache[cache_key]
            if len(cached) >= 5:
                prev_st, prev_ms, prev_msg, cached_ids, cached_complete = cached[:5]
            else:
                prev_st, prev_ms, prev_msg = cached[:3]
                cached_ids, cached_complete = None, False
            if prev_st == "OK":
                if verify_models:
                    return _verify_ping_model_membership(
                        model_ids=cached_ids,
                        is_complete=cached_complete,
                        target_model=eff_model,
                        ms=prev_ms,
                        shared=True,
                        is_gemini_native=is_gemini_native,
                        stage=stage,
                    )
                return "OK", prev_ms, f"OK ({prev_ms}ms, shared endpoint, {_ping_unverified_model_suffix(stage)})"
            return prev_st, prev_ms, prev_msg
        resp = eff_tx(
            HttpRequest(
                url=url,
                method="GET",
                headers=hdrs,
                body=b"",
                timeout_sec=budget,
                connect_timeout_sec=budget,
            )
        )
        ms = max(0, int(round((time.monotonic() - t0) * 1000)))
        if resp.status == 200:
            m_ids, m_complete = _parse_ping_model_list(resp.body, is_gemini_native=is_gemini_native)
            cache[cache_key] = ("OK", ms, f"OK ({ms}ms)", m_ids, m_complete)
            if verify_models:
                return _verify_ping_model_membership(
                    model_ids=m_ids,
                    is_complete=m_complete,
                    target_model=eff_model,
                    ms=ms,
                    shared=False,
                    is_gemini_native=is_gemini_native,
                    stage=stage,
                )
            return "OK", ms, f"OK ({ms}ms, {_ping_unverified_model_suffix(stage)})"
        if resp.status in (401, 403):
            auth_hint = _provider_auth_fix_hint(prov, stage=stage, cfg=cfg, env=env)
            out = ("FAIL", ms, f"FAIL (HTTP {resp.status} unauthorized, {ms}ms; {auth_hint})")
        else:
            out = (
                "FAIL",
                ms,
                _format_probe_http_failure_msg(
                    resp.status,
                    resp.text(),
                    ms,
                    env=env,
                    cfg=cfg,
                    extra_secrets=extra_sec,
                    fallback_label="unexpected status",
                ),
            )
    except Exception as exc:
        ms = max(0, int(round((time.monotonic() - t0) * 1000)))
        safe = redact_secrets(str(exc), env, cfg=cfg, extra_secrets=extra_sec)[:160]
        out = ("FAIL", ms, f"FAIL ({ms}ms: {safe})")
    if cache_key is not None:
        cache[cache_key] = (*out, None, False)
    return out


def _run_startup_preflight_ping(
    *,
    cfg: Config,
    creds: ProviderCredentials,
    env: dict[str, str],
    pipe_info: Mapping[str, Any],
    transport: HttpTransport | None = None,
    timeout_sec: float = STARTUP_PREFLIGHT_TIMEOUT_SEC,
) -> list[tuple[str, str]]:
    """Run bounded non-blocking cold-start preflight checks and return ``(label, text)`` warning rows."""
    from .config import redact_secrets

    asr_info = pipe_info.get("asr") if isinstance(pipe_info.get("asr"), Mapping) else {}
    ref_info = pipe_info.get("refiner") if isinstance(pipe_info.get("refiner"), Mapping) else {}
    asr_prov = str(asr_info.get("provider") or "").strip().lower()
    asr_model = str(asr_info.get("model") or "").strip()
    asr_ready = bool(asr_info.get("ready"))
    ref_prov = str(ref_info.get("provider") or "").strip().lower()
    ref_model = str(ref_info.get("model") or "").strip()
    ref_ready = (
        bool(ref_info.get("ready"))
        and not bool(ref_info.get("bypassed"))
        and ref_prov not in ("", "off")
    )

    tasks: list[tuple[str, str, str, str]] = []
    if asr_ready and asr_prov:
        tasks.append(("asr", asr_prov, cfg.asr.effective_base_url(asr_prov), asr_model))
    if ref_ready and ref_prov:
        tasks.append(("refiner", ref_prov, cfg.refiner.effective_base_url(ref_prov), ref_model))
    if not tasks:
        return []

    from .cancel import CancelToken

    budget = max(0.05, float(timeout_sec))
    t_start = time.monotonic()
    deadline = t_start + budget
    # Reserve explicit teardown/reap headroom inside the overall preflight wall-clock budget
    # for local subprocess probes (agy acp / codex app-server run in their own process group).
    subproc_provs = ("agy", "codex-cli")
    subproc_reap_reserve = min(1.5, max(0.35, budget * 0.20)) if budget >= 0.5 else (budget * 0.45)
    subproc_budget = max(0.05, budget - subproc_reap_reserve)
    subproc_soft_deadline = t_start + subproc_budget
    shared_http = False
    if len(tasks) == 2:
        k0 = _http_ping_cache_key(tasks[0][0], tasks[0][1], cfg, creds, tasks[0][2])
        k1 = _http_ping_cache_key(tasks[1][0], tasks[1][1], cfg, creds, tasks[1][2])
        shared_http = k0 is not None and k0 == k1

    slots: list[tuple[str, str, str, int, str] | None] = [None] * len(tasks)
    done_evts = [threading.Event() for _ in tasks]
    cancel_tokens = [CancelToken() for _ in tasks]

    def _run_probe_into_slot(
        idx: int,
        task: tuple[str, str, str, str],
        cache_dict: dict[tuple[str, str, str], Any],
    ) -> None:
        st_name, prov, burl, mdl = task
        try:
            if prov in subproc_provs:
                rem_probe = min(subproc_budget, max(0.05, subproc_soft_deadline - time.monotonic()))
            else:
                rem_probe = min(budget, max(0.05, deadline - time.monotonic()))
            probe_kw: dict[str, Any] = {
                "stage": st_name,
                "provider": prov,
                "cfg": cfg,
                "creds": creds,
                "env": env,
                "base_url": burl,
                "transport": transport,
                "cache": cache_dict,
                "timeout_sec": rem_probe,
                "target_model": mdl,
                "allow_inference": False,
            }
            if prov in subproc_provs:
                probe_kw["cancel_token"] = cancel_tokens[idx]
            st, ms, msg = _probe_stage_ping(**probe_kw)
            slots[idx] = (st_name, prov, st, ms, msg)
        except Exception as exc:
            ms = max(0, int(round((time.monotonic() - t_start) * 1000)))
            slots[idx] = (st_name, prov, "FAIL", ms, f"FAIL ({ms}ms: {exc})")
        finally:
            done_evts[idx].set()

    if len(tasks) == 2 and not shared_http:
        for idx, task in enumerate(tasks):
            th = threading.Thread(
                target=_run_probe_into_slot,
                args=(idx, task, {}),
                name=f"avi-preflight-{task[0]}",
                daemon=True,
            )
            th.start()
    else:
        shared_cache: dict[tuple[str, str, str], Any] = {}

        def _run_serial() -> None:
            try:
                for idx, task in enumerate(tasks):
                    if time.monotonic() >= deadline:
                        break
                    _run_probe_into_slot(idx, task, shared_cache)
            finally:
                for evt in done_evts:
                    evt.set()

        th = threading.Thread(
            target=_run_serial,
            name="avi-preflight",
            daemon=True,
        )
        th.start()

    subproc_indices = [idx for idx, (_st, prov, _burl, _mdl) in enumerate(tasks) if prov in subproc_provs]
    for idx in subproc_indices:
        soft_rem = subproc_soft_deadline - time.monotonic()
        if soft_rem > 0.0:
            done_evts[idx].wait(timeout=soft_rem)
        if not done_evts[idx].is_set():
            cancel_tokens[idx].cancel("timeout")

    results: list[tuple[str, str, str, int, str]] = []
    for idx, (st_name, prov, _burl, _mdl) in enumerate(tasks):
        rem = deadline - time.monotonic()
        if rem > 0.0:
            done_evts[idx].wait(timeout=rem)
        res = slots[idx]
        if res is None:
            elapsed_ms = max(0, int(round((time.monotonic() - t_start) * 1000)))
            results.append(
                (
                    st_name,
                    prov,
                    "FAIL",
                    elapsed_ms,
                    f"FAIL ({elapsed_ms}ms: preflight timed out after {budget:.1f}s)",
                )
            )
        else:
            results.append(res)

    from .hud import _classify_upstream_error

    all_secrets = tuple(creds.all_secret_values())
    rows: list[tuple[str, str]] = []
    for st_name, prov, st, ms, raw_msg in results:
        if st != "FAIL":
            if st == "OK" and st_name == "refiner" and prov == "codex-cli":
                if m_plan := _CODEX_PLAN_TYPE_MSG_RE.search(raw_msg):
                    if fast_tip := _format_codex_cli_fast_tip(
                        pipe_info, cfg=cfg, env=env, plan_type=m_plan.group(1)
                    ):
                        rows.append(("Tip", fast_tip))
            continue
        clean_msg = redact_secrets(raw_msg, env, cfg=cfg, extra_secrets=all_secrets)
        low = clean_msg.lower()
        err_kind = _classify_upstream_error(clean_msg)
        if "subscription_sharing_" not in low and (
            any(tok in low for tok in ("timed out", "timeout", "deadline exceeded"))
            or ("deadline" in low and "exceeded" in low)
        ):
            rows.append(
                (
                    "WARN",
                    f"{st_name}({prov}): network preflight timed out ({ms}ms); daemon started normally",
                )
            )
            rows.append(
                (
                    "Fix:",
                    "check network/proxy or run 'agent-voice-input doctor --ping' later",
                )
            )
        elif err_kind == "billing":
            rows.append(("WARN", f"{st_name}({prov}): {clean_msg} (daemon started normally)"))
            if prov in ("chatgpt", "codex", "codex-cli"):
                rows.append(
                    (
                        "Fix:",
                        "check ChatGPT subscription usage at https://chatgpt.com/settings/usage or switch [refiner].provider",
                    )
                )
            else:
                rows.append(
                    (
                        "Fix:",
                        f"account balance/credits exhausted for '{prov}'; top up or check billing in provider console, then run 'agent-voice-input doctor --ping'",
                    )
                )
        elif err_kind == "quota" or _is_quota_or_rate_limit_text(low):
            rows.append(("WARN", f"{st_name}({prov}): {clean_msg} (daemon started normally)"))
            if prov in ("chatgpt", "codex", "codex-cli"):
                rows.append(
                    (
                        "Fix:",
                        "check ChatGPT subscription usage at https://chatgpt.com/settings/usage or switch [refiner].provider",
                    )
                )
            else:
                rows.append(
                    (
                        "Fix:",
                        f"check quota/rate limits for '{prov}' or run 'agent-voice-input doctor --ping' later",
                    )
                )
        elif (
            "http 401" in low
            or "http 403" in low
            or "unauthorized" in low
            or "re-login" in low
            or "re-auth" in low
            or "reauth" in low
            or "not signed in" in low
            or "auth login" in low
        ):
            rows.append(("WARN", f"{st_name}({prov}): {clean_msg}"))
            if prov in ("chatgpt", "codex"):
                login_cmd = _format_auth_login_cmd(str(ref_info.get("auth_profile") or ""))
                rows.append(("Fix:", f"run '{login_cmd}' then 'agent-voice-input doctor --ping'"))
            else:
                hint = _provider_auth_fix_hint(prov, stage=st_name, cfg=cfg, env=env)
                rows.append(("Fix:", f"{hint}; then run 'agent-voice-input doctor --ping'"))
        elif "not enabled or not found" in low:
            rows.append(("WARN", f"{st_name}({prov}): {clean_msg}"))
            cfg_disp = _display_config_file_path(cfg, env)
            rows.append(
                (
                    "Fix:",
                    f"enable the model in console or update {cfg_disp}, then run 'agent-voice-input restart'",
                )
            )
        else:
            rows.append(("WARN", f"{st_name}({prov}): {clean_msg} (daemon started normally)"))
            rows.append(("Fix:", "run 'agent-voice-input doctor --ping' to troubleshoot"))
    return rows
