"""OpenAI Responses API and Codex subscription Stage 2 refiner implementations."""

from __future__ import annotations

import base64
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import http.client
import json
import os
from pathlib import Path
import random
import selectors
import signal
import socket
import ssl
import stat
import subprocess
import threading
import time
from typing import Any, Callable, Collection, Mapping, Sequence
import urllib.parse
import urllib.request
import uuid

from . import __version__
from .cancel import CancelToken, combine_cancel_check as _combine_cancel_check
from .config import (
    CODEX_PUBLIC_FALLBACK_MODELS,
    CODEX_SUBSCRIPTION_BASE_URL,
    Config,
    ConfigError,
    OPENAI_DEFAULT_BASE_URL,
    ProviderCredentials,
    _CODEX_KEYRING_STORE_RE,
    _is_codex_lightweight_model_slug,
    _read_codex_models_cache_slugs,
    classify_codex_auth_json,
    find_codex_bin,
    redact_secrets,
    resolve_codex_default_model,
    resolve_codex_home_dir,
    resolve_credentials,
    resolve_deepseek_endpoint_url,
    validate_effort_value,
)
from .http_retry import (
    classify_http_error_category,
    classify_http_failure,
    format_http_error_summary,
    make_rate_pacer_key,
)
from .http_transport import (
    DEFAULT_CONNECT_TIMEOUT_SEC,
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_MAX_SSE_LINE_BYTES,
    DEFAULT_USER_AGENT,
    HttpRequest,
    HttpTransport,
    HttpTransportError,
    _HttpProxyRoute,
    _KeepAlivePool,
    _can_reuse_pooled_conn,
    _close_quietly,
    _get_proxies_from_env,
    _is_idle_socket_stale,
    _proxy_bypass_no_dns,
    _redact_proxy_error_text,
    _register_conn_abort,
    _resolve_http_proxy_route,
    _select_system_proxy_url,
    _unregister_conn_abort,
    _validate_request_url,
    classify_transport_error,
    make_urllib_http_transport,
)
from .llm_common import (
    AsrResult,
    _EMPTY_USAGE,
    _TokenUsageTuple,
    _extract_token_usage,
    _opt_int,
    _resolve_openai_reasoning_effort,
    _resolve_openrouter_reasoning_effort,
    extract_openai_compat_error,
)
from .refiner_core import (
    BaseRefiner,
    NoopRefiner,
    RefinerResult,
    _RefinerAttemptError,
    _agy_group_alive,
    _cancel_fallback_kind,
    _derive_session_uuid,
    _fallback_result,
    _is_codex_model_unsupported_error,
    _is_codex_model_unsupported_text,
    _is_forbidden_chatgpt_backend_api_url,
    _measure_session_context_blocks,
    _ms,
    _resolve_refiner_api_key,
    _run_refiner_retry_loop,
    _sanitize_probe_excerpt,
    _unpack,
    build_refiner_request_blocks,
    effective_refiner_timeout_sec,
    resolve_refiner_prompt,
)
from .session_ctx import SessionTracker

CODEX_ORIGINATOR = "codex_cli_rs"
CODEX_USER_AGENT = "codex_cli_rs/0.169.0"
CODEX_REFRESH_WINDOW_SEC: float = 1800.0
CODEX_HARD_EXPIRY_SKEW_SEC: float = 60.0
CODEX_REFRESH_FAILURE_COOLDOWN_SEC: float = 300.0
CODEX_AUTH_RPC_TIMEOUT_SEC: float = 10.0
ALLOWED_AFFINITY_COOKIES: frozenset[str] = frozenset(
    {"__cf_bm", "__cflb", "__cfruid", "_cfuvid", "cf_clearance", "__oailb"}
)
_CONCRETE_RESPONSES_EFFORTS: frozenset[str] = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
)
_PURE_CHAT_CONFIG_OVERRIDES = (
    "mcp_servers={}",
    "hooks={}",
    'web_search="disabled"',
    "project_doc_max_bytes=0",
    "project_root_markers=[]",
    "allow_login_shell=false",
    "skills.include_instructions=false",
    "include_environment_context=false",
    "include_permissions_instructions=false",
    "include_collaboration_mode_instructions=false",
    "include_apps_instructions=false",
    "agents.enabled=false",
)
_DISABLE = (
    "code_mode_host",
    "shell_tool",
    "shell_snapshot",
    "unified_exec",
    "multi_agent",
    "multi_agent_v2",
    "image_generation",
    "apps",
    "plugins",
    "computer_use",
    "browser_use",
    "goals",
    "skill_search",
    "tool_suggest",
    "memories",
    "hooks",
    "view_image",
    "guardian_approval",
)
_RESPONSES_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.CannotSendRequest,
    http.client.BadStatusLine,
    ConnectionError,
    BrokenPipeError,
    ConnectionResetError,
    EOFError,
    ssl.SSLError,
)


def _clean_env(env: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if k not in ("BASH_ENV", "ENV", "PROMPT_COMMAND", "PYTHONSTARTUP")}


def _decode_jwt_claims_unverified(token: str) -> dict[str, Any]:
    """Best-effort decode of JWT payload claims without signature check."""
    parts = token.strip().split(".")
    if len(parts) != 3 or not all(parts):
        return {}
    payload_b64 = parts[1]
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4))
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _extract_jwt_metadata(token: str) -> tuple[int | None, str, bool]:
    """Return ``(exp_epoch_sec, chatgpt_account_id, is_fedramp)`` from a JWT string."""
    claims = _decode_jwt_claims_unverified(token)
    if not claims:
        return None, "", False
    exp = _opt_int(claims.get("exp"))
    auth_ns = claims.get("https://api.openai.com/auth")
    if isinstance(auth_ns, Mapping):
        return exp, str(auth_ns.get("chatgpt_account_id") or "").strip(), bool(auth_ns.get("chatgpt_account_is_fedramp"))
    return exp, "", False


def _build_responses_url(base_url: str, *, default_base_url: str, provider_name: str = "") -> str:
    if provider_name.strip().lower() == "deepseek":
        return resolve_deepseek_endpoint_url(base_url, "/responses")
    base = (base_url.strip() or default_base_url).rstrip("/")
    return base if base.endswith("/responses") else f"{base}/responses"


_CODEX_SUBSCRIPTION_PATH = "/backend-api/codex/responses"


def _validate_codex_subscription_url(url: str) -> None:
    """Lock Codex ChatGPT subscription bearer tokens & account IDs to official ``https://chatgpt.com``."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(
            "Codex ChatGPT subscription auth only permits official "
            "https://chatgpt.com/backend-api/codex/responses "
            "(clear refiner.base_url or switch to API key auth)"
        ) from exc
    if (
        scheme != "https"
        or host != "chatgpt.com"
        or port not in (None, 443)
        or "@" in parsed.netloc
        or parsed.path != _CODEX_SUBSCRIPTION_PATH
        or parsed.query
        or parsed.fragment
    ):
        raise ConfigError(
            "Codex ChatGPT subscription auth only permits official "
            "https://chatgpt.com/backend-api/codex/responses "
            "(clear refiner.base_url or switch to API key auth)"
        )


def _extract_responses_http_error(data: Mapping[str, Any], raw_text: str) -> tuple[dict[str, Any], str]:
    if (compat := extract_openai_compat_error(data)) is not None:
        raw_err, msg = compat
        return (dict(raw_err) if isinstance(raw_err, Mapping) else {"message": msg}), msg
    if (detail := data.get("detail")) is not None:
        if isinstance(detail, str):
            return {"message": detail}, detail
        if isinstance(detail, Mapping):
            msg = str(detail.get("message") or detail.get("detail") or json.dumps(dict(detail), ensure_ascii=False))
            return dict(detail), msg
        msg = json.dumps(detail, ensure_ascii=False)
        return {"message": msg}, msg
    return {}, raw_text


def _extract_message_items_text(items: Any) -> tuple[list[str], bool]:
    texts: list[str] = []
    saw_refusal = False
    if not isinstance(items, list):
        return texts, False
    for it in items:
        if not isinstance(it, Mapping) or it.get("type") != "message":
            continue
        content = it.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, Mapping):
                continue
            ptype = str(part.get("type") or "").strip()
            if ptype == "refusal":
                saw_refusal = True
            elif ptype in ("output_text", "text", "") and isinstance(txt := part.get("text"), str) and txt:
                texts.append(txt)
    return texts, saw_refusal


_RESPONSES_PERM_ERROR_TOKENS = (
    "context_length_exceeded",
    "usage_not_included",
    "quota_exceeded",
    "invalid_prompt",
    "content_filter",
    "content_policy",
    "policy_violation",
    "model_not_found",
)
_RESPONSES_TRANSIENT_TOKENS = ("server_is_overloaded", "overloaded", "try again")
_RESPONSES_INCOMPLETE_REASONS: frozenset[str] = frozenset(
    {
        "max_output_tokens",
        "content_filter",
        "safety",
        "pause_turn",
        "cancelled",
        "canceled",
        "length",
    }
)


def _classify_stream_error_event(
    provider_name: str,
    ev: Mapping[str, Any],
    ev_type: str,
    resp_headers: Mapping[str, str],
) -> _RefinerAttemptError:
    if ev_type == "response.incomplete":
        resp_obj = ev.get("response")
        inc = resp_obj.get("incomplete_details") if isinstance(resp_obj, Mapping) else None
        raw_reason = str(inc.get("reason") or "").strip().lower() if isinstance(inc, Mapping) else ""
        reason = raw_reason if raw_reason in _RESPONSES_INCOMPLETE_REASONS else "unknown"
        return _RefinerAttemptError(
            f"Responses stream incomplete ({reason})",
            retry_kind="never" if reason in ("content_filter", "safety") else "transient",
        )

    resp_obj = ev.get("response") if ev_type == "response.failed" else None
    if isinstance(resp_obj, Mapping) and isinstance(resp_obj.get("error"), Mapping):
        err_obj: Mapping[str, Any] = resp_obj["error"]
    elif isinstance(ev.get("error"), Mapping):
        err_obj = ev["error"]
    else:
        err_obj = ev

    code = str(err_obj.get("code") or "").strip()
    etype = str(err_obj.get("type") or "").strip()
    msg = str(err_obj.get("message") or code or etype or ev_type).strip()
    norm_err = dict(err_obj)
    if code and not etype:
        norm_err["type"] = code

    rkind, rafter, conc = classify_http_failure(
        provider_name, 200, resp_headers, {"error": norm_err}
    )
    low = f"{code} {etype} {msg}".lower()
    if rkind == "never":
        if any(t in low for t in _RESPONSES_PERM_ERROR_TOKENS):
            rkind = "never"
        elif any(rl in low for rl in ("rate_limit", "ratelimit", "too_many_requests", "too many requests")):
            rkind = "rate_limit"
            conc = "concurrency" in low or "concurrent" in low
        elif any(tr in low for tr in _RESPONSES_TRANSIENT_TOKENS) or (
            ev_type == "response.failed" and not code and not etype
        ):
            rkind = "transient"
    cat = classify_http_error_category(
        200,
        error_code=code,
        error_type=etype,
        error_message=msg,
        retry_kind=rkind,
    )
    model_unsup = _is_codex_model_unsupported_text(None, code, f"{code} {etype} {msg}")
    return _RefinerAttemptError(
        f"{ev_type} ({cat})",
        retry_kind=rkind,
        retry_after_sec=rafter,
        is_concurrency_limit=conc,
        error_code=code,
        model_unsupported=model_unsup,
    )


def _parse_responses_sse_lines(
    line_iter: Any,
    *,
    provider_name: str,
    resp_headers: Mapping[str, str],
    is_cancelled: Callable[[], bool] | None = None,
    allow_empty_output: bool = False,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    max_line_bytes: int = DEFAULT_MAX_SSE_LINE_BYTES,
    supports_limit: bool | None = None,
) -> tuple[str, _TokenUsageTuple, bool]:
    """Consume an SSE line iterator to EOF and return ``(text, usage, saw_eof)``."""
    deltas: list[str] = []
    fallback_texts: list[str] = []
    usage: _TokenUsageTuple = _EMPTY_USAGE
    saw_completed = False
    saw_refusal = False
    stream_err: _RefinerAttemptError | None = None
    cur_event_name = ""
    cur_data_lines: list[str] = []
    eff_max_bytes = max(0, int(max_bytes))
    eff_max_line = max(0, int(max_line_bytes))
    if supports_limit is None:
        use_limit_arg = getattr(line_iter, "__name__", "") == "readline"
    else:
        use_limit_arg = bool(supports_limit)
    total_bytes = 0

    def _flush_event() -> None:
        nonlocal cur_event_name, cur_data_lines, usage, saw_completed, saw_refusal, stream_err
        if not cur_data_lines:
            cur_event_name = ""
            return
        data_str = "\n".join(cur_data_lines).strip()
        ev_hint = cur_event_name
        cur_data_lines = []
        cur_event_name = ""
        if not data_str:
            return
        if data_str == "[DONE]":
            saw_completed = True
            return
        try:
            ev = json.loads(data_str)
        except ValueError:
            return
        if not isinstance(ev, Mapping):
            return
        ev_type = str(ev.get("type") or ev_hint or "").strip()
        if ev_type == "response.output_text.delta":
            if isinstance(d := ev.get("delta"), str):
                deltas.append(d)
        elif ev_type == "response.output_text.done":
            # Do NOT mark stream completed here: http.client returns b"" silently on truncated chunked EOF.
            if not fallback_texts and isinstance(t := ev.get("text"), str) and t:
                fallback_texts.append(t)
        elif ev_type == "response.output_item.done":
            if isinstance(it := ev.get("item"), Mapping):
                txts, ref = _extract_message_items_text([it])
                if not fallback_texts and txts:
                    fallback_texts.extend(txts)
                saw_refusal = saw_refusal or ref
        elif ev_type == "response.completed":
            saw_completed = True
            if isinstance(resp_obj := ev.get("response"), Mapping):
                if (parsed_u := _extract_token_usage(resp_obj, default_zero_details=True)) != _EMPTY_USAGE:
                    usage = parsed_u
                txts, ref = _extract_message_items_text(resp_obj.get("output"))
                if not fallback_texts and txts:
                    fallback_texts.extend(txts)
                saw_refusal = saw_refusal or ref
        elif ev_type in ("error", "response.failed", "response.incomplete") and stream_err is None:
            stream_err = _classify_stream_error_event(provider_name, ev, ev_type, resp_headers)

    saw_eof = False
    while True:
        if is_cancelled is not None and is_cancelled():
            return "", _EMPTY_USAGE, False
        if use_limit_arg and (eff_max_bytes > 0 or eff_max_line > 0):
            caps: list[int] = []
            if eff_max_bytes > 0:
                caps.append(max(1, eff_max_bytes - total_bytes + 1))
            if eff_max_line > 0:
                caps.append(eff_max_line + 1)
            raw_line = line_iter(min(caps))
        else:
            raw_line = line_iter()
        if not raw_line:
            saw_eof = True
            _flush_event()
            break
        line_nbytes = (
            len(raw_line)
            if isinstance(raw_line, (bytes, bytearray, memoryview))
            else len(str(raw_line).encode("utf-8", errors="replace"))
        )
        total_bytes += line_nbytes
        if eff_max_bytes > 0 and total_bytes > eff_max_bytes:
            raise _RefinerAttemptError(
                f"Responses SSE stream exceeded limit of {eff_max_bytes} bytes",
                retry_kind="never",
            )
        if eff_max_line > 0 and line_nbytes > eff_max_line:
            raise _RefinerAttemptError(
                f"Responses SSE line exceeded limit of {eff_max_line} bytes",
                retry_kind="never",
            )
        line = (
            raw_line.decode("utf-8", errors="replace")
            if isinstance(raw_line, (bytes, bytearray))
            else str(raw_line)
        ).rstrip("\r\n")
        if not line:
            _flush_event()
            if stream_err is not None:
                break
        elif line.startswith("event:"):
            cur_event_name = line[6:].lstrip(" ")
        elif line.startswith("data:"):
            cur_data_lines.append(line[6:] if line.startswith("data: ") else line[5:])

    if stream_err is not None:
        raise stream_err

    out_txt = "".join(deltas).strip() or "\n".join(fallback_texts).strip()
    if not out_txt and saw_refusal:
        raise _RefinerAttemptError("Responses output blocked by refusal", retry_kind="never")
    if not saw_completed:
        raise _RefinerAttemptError(
            "Responses SSE stream closed before response.completed",
            retry_kind="transient",
        )
    if not out_txt and not allow_empty_output:
        raise _RefinerAttemptError("empty Responses output_text", retry_kind="transient")
    return out_txt, usage, saw_eof


@dataclass(frozen=True)
class _ResponsesAuthTarget:
    url: str
    bearer_token: str
    identity_key: str
    account_id: str = ""
    is_codex_subscription: bool = False
    is_fedramp: bool = False
    can_refresh_on_401: bool = False


class _InstanceKeepAlivePool(_KeepAlivePool):
    """Per-refiner Keep-Alive pool reusing the unified HTTP proxy routing engine."""

    def __init__(self, env: Mapping[str, str], *, explicit_env: bool = False) -> None:
        super().__init__(max_per_origin=4, idle_timeout_sec=55.0)
        self._env = env
        self._explicit_env = explicit_env

    def _resolve_proxy_route(
        self, scheme: str, host: str, port: int
    ) -> tuple[_HttpProxyRoute | None, str]:
        if scheme != "https" or host in ("127.0.0.1", "localhost", "::1"):
            return None, ""
        src = self._env if self._explicit_env else os.environ
        if _proxy_bypass_no_dns(host, port, env=src):
            return None, ""
        proxies = _get_proxies_from_env(src) if self._explicit_env else urllib.request.getproxies()
        raw_proxy = _select_system_proxy_url(proxies, scheme)
        if not raw_proxy:
            return None, ""
        route, err = _resolve_http_proxy_route(raw_proxy, target_scheme=scheme)
        if route is None:
            safe_msg = _redact_proxy_error_text(
                f"HTTP proxy configuration error for {scheme}://{host}:{port}: {err}",
                raw_proxy,
                None,
            )
            raise HttpTransportError(safe_msg, retry_kind="never")
        return route, raw_proxy

    def _resolve_https_proxy(self, host: str, port: int) -> tuple[str, int, dict[str, str]] | None:
        route, _ = self._resolve_proxy_route("https", host, port)
        if route is None:
            return None
        hdrs = {"Proxy-Authorization": route.proxy_auth_header} if route.proxy_auth_header else {}
        return route.host, route.port, hdrs

    def _resolve_proxy_key(self, scheme: str, host: str, port: int) -> str:
        route, _ = self._resolve_proxy_route(scheme, host, port)
        return route.proxy_key if route is not None else ""

    def acquire(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout_sec: float,
        *,
        allow_reuse: bool = True,
        connect_timeout_sec: float = DEFAULT_CONNECT_TIMEOUT_SEC,
        io_deadline: float | None = None,
        proxy_key: str | None = None,
        proxy_route: _HttpProxyRoute | None = None,
    ) -> tuple[http.client.HTTPConnection, bool]:
        raw_proxy = ""
        if proxy_route is None and proxy_key is None:
            proxy_route, raw_proxy = self._resolve_proxy_route(scheme, host, port)
            proxy_key = proxy_route.proxy_key if proxy_route is not None else ""
        conn, reused = super().acquire(
            scheme,
            host,
            port,
            timeout_sec,
            allow_reuse=allow_reuse,
            connect_timeout_sec=connect_timeout_sec,
            io_deadline=io_deadline,
            proxy_key=proxy_key,
            proxy_route=proxy_route,
        )
        setattr(conn, "_avi_proxy_raw", raw_proxy)
        setattr(conn, "_avi_proxy_route", proxy_route)
        return conn, reused

    def release(
        self,
        scheme: str,
        host: str,
        port: int,
        conn: http.client.HTTPConnection,
        *,
        proxy_key: str | None = None,
    ) -> None:
        if proxy_key is None:
            try:
                proxy_key = self._resolve_proxy_key(scheme, host, port)
            except HttpTransportError:
                _close_quietly(conn)
                return
        super().release(scheme, host, port, conn, proxy_key=proxy_key)


class OpenAIResponsesRefiner(BaseRefiner):
    """Purely stateless Stage 2 refiner over OpenAI/Codex ``/responses`` SSE with ``developer`` context chunks.

    REDLINE: Never sends ``previous_response_id`` (`store=false`, `stream=true`) and strictly
    forbids ``service_tier="fast"`` or any Fast-mode flag.
    """

    provider_name = "openai"

    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials | None = None,
        *,
        provider_name: str | None = None,
        env: Mapping[str, str] | None = None,
        transport: HttpTransport | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        rand_fn: Callable[[], float] = random.random,
    ) -> None:
        self._explicit_env = env is not None and env is not os.environ
        self.cfg = cfg
        self.env: Mapping[str, str] = os.environ if env is None else dict(env)
        self.creds = creds or resolve_credentials(cfg, self.env)
        self.transport = transport
        self.clock_fn, self.sleep_fn, self.rand_fn = clock_fn, sleep_fn, rand_fn

        resolved_prov = (provider_name or cfg.refiner.provider or "openai").strip().lower()
        self.provider_name = resolved_prov
        if resolved_prov == "openai-compatible":
            if not cfg.refiner.base_url.strip():
                raise ConfigError("refiner.base_url must be explicitly set when refiner.provider is 'openai-compatible'")
            if not cfg.refiner.model.strip():
                raise ConfigError("refiner.model must be explicitly set when refiner.provider is 'openai-compatible'")
        self._default_session_uuid = str(uuid.uuid4())
        self._pool = _InstanceKeepAlivePool(self.env, explicit_env=self._explicit_env)
        self._state_lock = threading.Lock()
        self._prewarm_lock = threading.Lock()
        self._prewarm_active = 0
        self._prewarm_threads: set[threading.Thread] = set()
        self._active_conns: set[http.client.HTTPConnection] = set()
        self._cookies: OrderedDict[str, str] = OrderedDict()
        self._last_identity_key: str = ""
        self._closed = False

    def _resolve_endpoint_and_auth(
        self,
        *,
        force_refresh: bool = False,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> _ResponsesAuthTarget:
        _ = (force_refresh, is_cancelled)
        base = self.cfg.refiner.effective_base_url(self.provider_name).strip()
        if self.provider_name == "openai-compatible" and not base:
            raise ConfigError("refiner.base_url must be explicitly set when refiner.provider is 'openai-compatible'")
        url = _build_responses_url(
            base,
            default_base_url=OPENAI_DEFAULT_BASE_URL,
            provider_name=self.provider_name,
        )
        key = _resolve_refiner_api_key(self.cfg, self.creds, self.provider_name, url)
        parsed = urllib.parse.urlsplit(url)
        origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] if key else "anonymous"
        return _ResponsesAuthTarget(url=url, bearer_token=key, identity_key=f"{origin}|key:{key_hash}")

    def _extra_redaction_secrets(self, auth_target: _ResponsesAuthTarget | None = None) -> tuple[str, ...]:
        items: list[str] = list(self.creds.all_secret_values())
        if auth_target is not None:
            if auth_target.bearer_token:
                items.append(auth_target.bearer_token)
            if auth_target.account_id:
                items.append(auth_target.account_id)
        return tuple(items)

    def _sync_auth_identity(self, auth_target: _ResponsesAuthTarget) -> None:
        reset_pool = False
        with self._state_lock:
            if self._last_identity_key and self._last_identity_key != auth_target.identity_key:
                self._cookies.clear()
                reset_pool = True
            self._last_identity_key = auth_target.identity_key
        if reset_pool:
            self._pool.close_all()

    def _ingest_set_cookie_headers(self, raw_set_cookies: Sequence[str], identity_key: str) -> None:
        if not raw_set_cookies:
            return
        with self._state_lock:
            if self._last_identity_key and self._last_identity_key != identity_key:
                return
            for raw_sc in raw_set_cookies:
                if not raw_sc:
                    continue
                segments = [seg.strip() for seg in raw_sc.split(";")]
                if not segments or "=" not in segments[0]:
                    continue
                cname, cval = (x.strip() for x in segments[0].split("=", 1))
                if cname not in ALLOWED_AFFINITY_COOKIES:
                    continue
                if not cval or any(attr.lower().replace(" ", "") == "max-age=0" for attr in segments[1:]):
                    self._cookies.pop(cname, None)
                else:
                    self._cookies[cname] = cval

    def _format_cookie_header(self, identity_key: str) -> str:
        with self._state_lock:
            if (self._last_identity_key and self._last_identity_key != identity_key) or not self._cookies:
                return ""
            return "; ".join(f"{k}={v}" for k, v in self._cookies.items())

    @staticmethod
    def _is_conn_stale(conn: http.client.HTTPConnection) -> bool:
        return _is_idle_socket_stale(getattr(conn, "sock", None))

    @staticmethod
    def _shutdown_and_close_conn(conn: http.client.HTTPConnection) -> None:
        if callable(abort_fn := getattr(conn, "abort_inflight", None)):
            abort_fn()
        elif (sock := getattr(conn, "sock", None)) is not None:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except Exception:
                pass
        _close_quietly(conn)

    def _acquire_conn(
        self,
        scheme: str,
        host: str,
        port: int,
        io_timeout: float,
        *,
        allow_reuse: bool,
        conn_timeout: float,
        io_deadline: float | None = None,
    ) -> tuple[http.client.HTTPConnection, bool]:
        conn, reused = self._pool.acquire(
            scheme,
            host,
            port,
            io_timeout,
            allow_reuse=allow_reuse,
            connect_timeout_sec=conn_timeout,
            io_deadline=io_deadline,
        )
        if reused and self._is_conn_stale(conn):
            _close_quietly(conn)
            conn, reused = self._pool.acquire(
                scheme,
                host,
                port,
                io_timeout,
                allow_reuse=False,
                connect_timeout_sec=conn_timeout,
                io_deadline=io_deadline,
            )
        abort = False
        with self._state_lock:
            if self._closed:
                abort = True
            else:
                self._active_conns.add(conn)
        if abort:
            self._shutdown_and_close_conn(conn)
            raise RuntimeError("refiner closed")
        return conn, reused

    def _finish_conn(
        self,
        conn: http.client.HTTPConnection,
        *,
        scheme: str,
        host: str,
        port: int,
        identity_key: str,
        can_reuse: bool,
    ) -> None:
        pooled = False
        with self._state_lock:
            self._active_conns.discard(conn)
            if can_reuse and not self._closed and self._last_identity_key == identity_key:
                self._pool.release(scheme, host, port, conn)
                pooled = True
        if not pooled:
            _close_quietly(conn)

    def prepare_session(self, session_key: str = "") -> None:
        if self._closed or self.transport is not None:
            return
        with self._state_lock:
            if self._closed or self._prewarm_active > 0:
                return
            self._prewarm_active += 1
        th = threading.Thread(target=self._run_prewarm, name="avi-responses-prewarm", daemon=True)
        with self._state_lock:
            if self._closed:
                self._prewarm_active = max(0, self._prewarm_active - 1)
                return
            self._prewarm_threads.add(th)
        try:
            th.start()
        except Exception:
            with self._state_lock:
                self._prewarm_threads.discard(th)
                self._prewarm_active = max(0, self._prewarm_active - 1)

    def _run_prewarm(self) -> None:
        try:
            with self._prewarm_lock:
                if self._closed:
                    return
                auth_target = self._resolve_endpoint_and_auth(force_refresh=False)
                self._sync_auth_identity(auth_target)
                _, origin = _validate_request_url(auth_target.url)
                scheme, host, port, _, _ = origin
                assert port is not None
                conn_t = min(DEFAULT_CONNECT_TIMEOUT_SEC, max(0.2, float(self.cfg.refiner.timeout_sec)))
                conn, reused = self._acquire_conn(
                    scheme, host, port, conn_t, allow_reuse=True, conn_timeout=conn_t
                )
                can_reuse = False
                try:
                    if not reused:
                        conn.connect()
                    can_reuse = True
                finally:
                    self._finish_conn(
                        conn,
                        scheme=scheme,
                        host=host,
                        port=port,
                        identity_key=auth_target.identity_key,
                        can_reuse=can_reuse,
                    )
        except Exception:
            pass
        finally:
            with self._state_lock:
                self._prewarm_active = max(0, self._prewarm_active - 1)
                self._prewarm_threads.discard(threading.current_thread())

    def _build_headers(
        self,
        *,
        auth_target: _ResponsesAuthTarget,
        model: str,
        session_uuid: str,
    ) -> dict[str, str]:
        hdrs: dict[str, str] = {
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
        }
        if auth_target.bearer_token:
            hdrs["Authorization"] = f"Bearer {auth_target.bearer_token}"
        if auth_target.is_codex_subscription:
            if auth_target.account_id:
                hdrs["ChatGPT-Account-ID"] = auth_target.account_id
            if auth_target.is_fedramp:
                hdrs["X-OpenAI-Fedramp"] = "true"
            hdrs["originator"] = CODEX_ORIGINATOR
            hdrs["User-Agent"] = CODEX_USER_AGENT
            hdrs["session-id"] = session_uuid
            hdrs["thread-id"] = session_uuid
            hdrs["x-client-request-id"] = str(uuid.uuid4())
            hdrs["x-codex-routing-hint"] = f"model={model}"
        else:
            hdrs["User-Agent"] = DEFAULT_USER_AGENT
        if cookie_hdr := self._format_cookie_header(auth_target.identity_key):
            hdrs["Cookie"] = cookie_hdr
        return hdrs

    def _build_payload(
        self,
        *,
        model: str,
        effort: str,
        instructions: str,
        context_blocks: Sequence[str],
        final_block: str,
        session_uuid: str,
        is_codex_subscription: bool = False,
    ) -> dict[str, Any]:
        # Deliberately keep role="developer" for <session_reference_log>: chatgpt.com/backend-api/codex/responses
        # with store=false only indexes leading developer blocks synchronously for prefix caching (~91% vs 0% on user).
        input_items: list[dict[str, Any]] = [
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": blk}]}
            for blk in context_blocks
        ]
        input_items.append(
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": final_block}]}
        )
        payload: dict[str, Any] = {
            "model": model,
            "instructions": instructions,
            "input": input_items,
            "tools": [],
            "tool_choice": "none",
            "parallel_tool_calls": False,
            "store": False,
            "stream": True,
            "prompt_cache_key": session_uuid,
        }
        eff = (effort or "").strip().lower()
        if is_codex_subscription:
            if eff in _CONCRETE_RESPONSES_EFFORTS:
                wire_eff = _resolve_openai_reasoning_effort(model, eff, allow_max=True)
                if wire_eff is not None:
                    payload["reasoning"] = {"effort": wire_eff}
        elif self.provider_name == "openrouter":
            or_eff = _resolve_openrouter_reasoning_effort(model, eff or "none")
            if or_eff is not None:
                payload["reasoning"] = {"effort": or_eff}
        elif eff in _CONCRETE_RESPONSES_EFFORTS:
            wire_eff = _resolve_openai_reasoning_effort(
                model, eff, allow_max=(self.provider_name not in ("openai", "codex"))
            )
            if wire_eff is not None:
                payload["reasoning"] = {"effort": wire_eff}
        return payload

    def _execute_streaming_attempt(
        self,
        *,
        auth_target: _ResponsesAuthTarget,
        model: str,
        session_uuid: str,
        body_bytes: bytes,
        req_timeout: float,
        wall_deadline: float | None,
        secrets: Sequence[str],
        eff_cancelled: Callable[[], bool],
        measure_init: bool,
        t_init_start: float,
        allow_empty_output: bool = False,
        cancel_token: CancelToken | None = None,
    ) -> tuple[str, _TokenUsageTuple, int]:
        if self.transport is not None:
            init_ms = _ms(t_init_start, self.clock_fn) if measure_init else 0
            hdrs = self._build_headers(auth_target=auth_target, model=model, session_uuid=session_uuid)
            resp = self.transport(
                HttpRequest(
                    url=auth_target.url,
                    method="POST",
                    headers=hdrs,
                    body=body_bytes,
                    timeout_sec=req_timeout,
                    deadline=wall_deadline,
                    cancel_token=cancel_token,
                )
            )
            if eff_cancelled():
                return "", _EMPTY_USAGE, init_ms
            if sc_val := (resp.headers.get("set-cookie") or resp.headers.get("Set-Cookie")):
                self._ingest_set_cookie_headers([sc_val], auth_target.identity_key)
            if resp.status != 200:
                self._raise_non_200_error(resp.status, resp.headers, resp.body, secrets)
            lines = iter(resp.body.splitlines(keepends=True))
            out_txt, usage, _ = _parse_responses_sse_lines(
                lambda: next(lines, b""),
                provider_name=self.provider_name,
                resp_headers=resp.headers,
                is_cancelled=eff_cancelled,
                allow_empty_output=allow_empty_output,
            )
            return out_txt, usage, init_ms

        parsed, origin = _validate_request_url(auth_target.url)
        scheme, host, port, _, _ = origin
        assert port is not None
        path = parsed.path or "/"
        target_path = f"{path}?{parsed.query}" if parsed.query else path
        conn_timeout = min(DEFAULT_CONNECT_TIMEOUT_SEC, max(0.05, req_timeout))

        conn: http.client.HTTPConnection | None = None
        resp: http.client.HTTPResponse | None = None
        hook_id = 0
        init_ms = 0

        for stale_attempt in range(2):
            if eff_cancelled():
                return "", _EMPTY_USAGE, init_ms
            eff_io_t = req_timeout
            if wall_deadline is not None:
                rem_io = wall_deadline - time.monotonic()
                if rem_io <= 0:
                    raise TimeoutError("Responses HTTP request exceeded deadline before send")
                eff_io_t = max(0.005, min(req_timeout, rem_io))

            conn, reused = self._acquire_conn(
                scheme,
                host,
                port,
                eff_io_t,
                allow_reuse=(stale_attempt == 0),
                conn_timeout=conn_timeout,
                io_deadline=wall_deadline,
            )
            hook_id = _register_conn_abort(cancel_token, conn)
            try:
                t_conn0 = self.clock_fn()
                if not reused:
                    conn.connect()
                if measure_init and stale_attempt == 0:
                    init_ms = _ms(t_init_start, self.clock_fn)
                elif not reused:
                    init_ms += _ms(t_conn0, self.clock_fn)

                hdrs = self._build_headers(auth_target=auth_target, model=model, session_uuid=session_uuid)
                conn.request("POST", target_path, body=body_bytes, headers=hdrs)
                if wall_deadline is not None:
                    rem_hdr = wall_deadline - time.monotonic()
                    if rem_hdr <= 0:
                        raise TimeoutError("Responses HTTP header wait exceeded total deadline")
                    if (sock := getattr(conn, "sock", None)) is not None:
                        sock.settimeout(max(0.005, min(req_timeout, rem_hdr)))
                resp = conn.getresponse()
                break
            except BaseException as exc:
                _unregister_conn_abort(cancel_token, hook_id)
                hook_id = 0
                was_aborted = bool(getattr(conn, "_aborted", False)) or eff_cancelled()
                proxy_raw = str(getattr(conn, "_avi_proxy_raw", "") or "")
                proxy_route = getattr(conn, "_avi_proxy_route", None)
                self._finish_conn(
                    conn,
                    scheme=scheme,
                    host=host,
                    port=port,
                    identity_key=auth_target.identity_key,
                    can_reuse=False,
                )
                conn = None
                if (
                    isinstance(exc, _RESPONSES_STALE_CONN_ERRORS)
                    and not isinstance(exc, ssl.SSLCertVerificationError)
                    and not was_aborted
                    and reused
                    and stale_attempt == 0
                ):
                    continue
                if (
                    not was_aborted
                    and isinstance(exc, (TimeoutError, socket.timeout, http.client.HTTPException, OSError))
                    and (proxy_raw or proxy_route is not None)
                ):
                    safe_msg = _redact_proxy_error_text(str(exc), proxy_raw, proxy_route)
                    raise HttpTransportError(safe_msg, retry_kind=classify_transport_error(exc)) from None
                raise

        assert conn is not None and resp is not None
        proxy_raw = str(getattr(conn, "_avi_proxy_raw", "") or "")
        proxy_route = getattr(conn, "_avi_proxy_route", None)
        can_reuse = False
        try:
            if eff_cancelled() or bool(getattr(conn, "_aborted", False)):
                return "", _EMPTY_USAGE, init_ms
            if raw_scs := (resp.headers.get_all("Set-Cookie") or []):
                self._ingest_set_cookie_headers(raw_scs, auth_target.identity_key)

            status = int(getattr(resp, "status", None) or resp.getcode() or 200)
            resp_hdrs = {k.lower(): v for k, v in resp.headers.items()}
            if status != 200:
                err_body = resp.read(65536)
                if eff_cancelled() or bool(getattr(conn, "_aborted", False)):
                    return "", _EMPTY_USAGE, init_ms
                self._raise_non_200_error(status, resp_hdrs, err_body, secrets)

            # CRITICAL: Codex backend HTTP 200 omits Content-Type header; never check Content-Type!
            out_txt, usage, saw_eof = _parse_responses_sse_lines(
                resp.readline,
                provider_name=self.provider_name,
                resp_headers=resp_hdrs,
                is_cancelled=eff_cancelled,
                allow_empty_output=allow_empty_output,
                max_bytes=DEFAULT_MAX_RESPONSE_BYTES,
                max_line_bytes=DEFAULT_MAX_SSE_LINE_BYTES,
                supports_limit=True,
            )
            eof_drained = saw_eof and (
                (bool(getattr(resp, "chunked", False)) and resp.isclosed())
                or (not getattr(resp, "chunked", False) and getattr(resp, "length", None) == 0)
            )
            can_reuse = _can_reuse_pooled_conn(
                conn,
                resp,
                resp_hdrs.get("connection", ""),
                body_drained=eof_drained,
                aborted=bool(getattr(conn, "_aborted", False) or eff_cancelled()),
            )
            return out_txt, usage, init_ms
        except (TimeoutError, socket.timeout, http.client.HTTPException, OSError) as exc:
            if (
                not (bool(getattr(conn, "_aborted", False)) or eff_cancelled())
                and (proxy_raw or proxy_route is not None)
            ):
                safe_msg = _redact_proxy_error_text(str(exc), proxy_raw, proxy_route)
                raise HttpTransportError(safe_msg, retry_kind=classify_transport_error(exc)) from None
            raise
        finally:
            _unregister_conn_abort(cancel_token, hook_id)
            if bool(getattr(conn, "_aborted", False)) or eff_cancelled():
                can_reuse = False
            _close_quietly(resp)
            self._finish_conn(
                conn,
                scheme=scheme,
                host=host,
                port=port,
                identity_key=auth_target.identity_key,
                can_reuse=can_reuse,
            )

    def _raise_non_200_error(
        self,
        status: int,
        headers: Mapping[str, str],
        body: bytes,
        secrets: Sequence[str],
    ) -> None:
        raw_text = body.decode("utf-8", errors="replace").strip()
        try:
            parsed_json = json.loads(raw_text) if raw_text else {}
            non_json = not isinstance(parsed_json, dict)
            data: Mapping[str, Any] = parsed_json if isinstance(parsed_json, dict) else {}
        except ValueError:
            data, non_json = {}, True

        if non_json:
            err_code, err_type, err_msg, classify_data = "", "", raw_text or f"status {status}", None
        else:
            err_dict, err_msg = _extract_responses_http_error(data, raw_text)
            err_code = str(err_dict.get("code") or "").strip()
            err_type = str(err_dict.get("type") or "").strip()
            classify_data = data if "error" in data else {"error": err_dict}

        _ = secrets
        rkind, rafter, is_conc = classify_http_failure(
            self.provider_name, status, headers, classify_data, non_json=non_json
        )
        cat = classify_http_error_category(
            status,
            non_json=non_json,
            error_code=err_code,
            error_type=err_type,
            error_message=err_msg,
            retry_kind=rkind,
        )
        model_unsup = _is_codex_model_unsupported_text(status, err_code, f"{err_code} {err_type} {err_msg}")
        raise _RefinerAttemptError(
            format_http_error_summary(status, cat),
            retry_kind=rkind,
            retry_after_sec=rafter,
            is_concurrency_limit=is_conc,
            http_status=status,
            error_code=err_code,
            model_unsupported=model_unsup,
        )

    def _select_request_model(self) -> str:
        return self.cfg.refiner.effective_model(self.provider_name)

    def _maybe_switch_fallback_model(
        self,
        err: _RefinerAttemptError,
        current_model: str,
        tried_models: Collection[str] = (),
    ) -> str | None:
        _ = (err, current_model, tried_models)
        return None

    def _remember_succeeded_fallback_model(self, model: str, identity_key: str) -> None:
        _ = (model, identity_key)

    def refine(
        self,
        asr_input: AsrResult | str,
        *,
        session_key: str = "",
        tracker: SessionTracker | None = None,
        fallback_context: str = "",
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        mode: str = "agent",
        workspace_cwd: str = "",
        vocabulary_hints: str = "",
        unbound_prior_chunk: str = "",
        tail_vocabulary: str = "",
        recalled_vocabulary: str = "",
        general_history: Sequence[str] = (),
        general_history_eviction_epoch: int = 0,
    ) -> RefinerResult:
        model = self._select_request_model()
        if self.provider_name == "openai-compatible":
            if not self.cfg.refiner.base_url.strip():
                raise ConfigError("refiner.base_url must be explicitly set when refiner.provider is 'openai-compatible'")
            if not model.strip():
                raise ConfigError("refiner.model must be explicitly set when refiner.provider is 'openai-compatible'")
        validate_effort_value(self.cfg.refiner.effort, "refiner.effort", allow_empty=True)
        eff = self.cfg.refiner.effective_effort(self.provider_name)
        clean_draft, single_hop = _unpack(asr_input)
        if not clean_draft or (single_hop and not self.cfg.refiner.force_on_single_hop):
            return NoopRefiner().refine(asr_input, mode=mode)

        t0 = self.clock_fn()
        _cancel_kind = lambda: _cancel_fallback_kind(cancel_token, is_cancelled) or (
            "shutdown" if self._closed else "superseded"
        )
        eff_cancelled = lambda: (
            self._closed
            or (cancel_token is not None and cancel_token.is_cancelled())
            or bool(is_cancelled is not None and is_cancelled())
        )
        if eff_cancelled():
            return _fallback_result(clean_draft, self.provider_name, model, t0, self.clock_fn, _cancel_kind())

        context_blocks, final_block = build_refiner_request_blocks(
            self.cfg,
            clean_draft,
            session_key=session_key,
            tracker=tracker,
            fallback_context=fallback_context,
            mode=mode,
            workspace_cwd=workspace_cwd,
            vocabulary_hints=vocabulary_hints,
            unbound_prior_chunk=unbound_prior_chunk,
            tail_vocabulary=tail_vocabulary,
            recalled_vocabulary=recalled_vocabulary,
            general_history=general_history,
        )
        ctx_chunks, ctx_chars = _measure_session_context_blocks(context_blocks)
        used_prior = any(b.startswith("<prior_session_reference") for b in context_blocks)
        has_personal = mode == "general" and any(
            b.startswith("<personal_dictation_log") for b in context_blocks
        )
        session_uuid = _derive_session_uuid(
            session_key or (f"ws:{workspace_cwd}" if workspace_cwd else ""),
            self._default_session_uuid,
        )
        instructions = resolve_refiner_prompt(
            self.cfg, mode=mode, has_personal_history=has_personal
        )
        tsec = effective_refiner_timeout_sec(self.cfg.refiner.timeout_sec, len(clean_draft))

        t_init0 = self.clock_fn()
        with self._state_lock:
            wait_prewarm = self._prewarm_active > 0
        if wait_prewarm:
            while not self._prewarm_lock.acquire(timeout=0.05):
                if eff_cancelled():
                    return _fallback_result(
                        clean_draft, self.provider_name, model, t0, self.clock_fn, _cancel_kind(),
                        context_chars=ctx_chars, context_chunks=ctx_chunks,
                    )
            self._prewarm_lock.release()

        try:
            auth_box = [self._resolve_endpoint_and_auth(force_refresh=False, is_cancelled=eff_cancelled)]
            self._sync_auth_identity(auth_box[0])
        except Exception as exc:
            if eff_cancelled():
                return _fallback_result(
                    clean_draft, self.provider_name, model, t0, self.clock_fn, _cancel_kind(),
                    context_chars=ctx_chars, context_chunks=ctx_chunks,
                )
            warn = redact_secrets(str(exc), self.env, cfg=self.cfg, extra_secrets=self._extra_redaction_secrets(None))
            return _fallback_result(
                clean_draft, self.provider_name, model, t0, self.clock_fn, "asr_draft", warn,
                context_chars=ctx_chars, context_chunks=ctx_chunks,
            )

        model = self._select_request_model()
        model_box = [model]

        def _encode_body(target: _ResponsesAuthTarget, req_model: str) -> bytes:
            payload = self._build_payload(
                model=req_model,
                effort=eff,
                instructions=instructions,
                context_blocks=context_blocks,
                final_block=final_block,
                session_uuid=session_uuid,
                is_codex_subscription=target.is_codex_subscription,
            )
            return json.dumps(payload, ensure_ascii=False).encode("utf-8")

        body_box = [_encode_body(auth_box[0], model_box[0])]

        def _refresh_401() -> None:
            new_auth = self._resolve_endpoint_and_auth(force_refresh=True, is_cancelled=eff_cancelled)
            identity_changed = new_auth.identity_key != auth_box[0].identity_key
            self._sync_auth_identity(new_auth)
            model_changed = False
            if identity_changed:
                refreshed_model = self._select_request_model()
                if refreshed_model != model_box[0]:
                    model_box[0] = refreshed_model
                    tried_models.clear()
                    tried_models.add(refreshed_model)
                    switched_to_box[0] = ""
                    model_changed = True
            if model_changed or new_auth.is_codex_subscription != auth_box[0].is_codex_subscription:
                body_box[0] = _encode_body(new_auth, model_box[0])
            auth_box[0] = new_auth

        tried_models: set[str] = {model_box[0]}
        switched_to_box: list[str] = [""]

        def _switch_model(err: _RefinerAttemptError) -> bool:
            fb_mod = self._maybe_switch_fallback_model(err, model_box[0], tried_models=tried_models)
            if not fb_mod:
                return False
            tried_models.add(fb_mod)
            switched_to_box[0] = fb_mod
            model_box[0] = fb_mod
            body_box[0] = _encode_body(auth_box[0], fb_mod)
            return True

        res = _run_refiner_retry_loop(
            cfg=self.cfg,
            env=self.env,
            provider_name=self.provider_name,
            model=model_box[0],
            model_fn=lambda: model_box[0],
            clean_draft=clean_draft,
            t0=t0,
            tsec=tsec,
            clock_fn=self.clock_fn,
            sleep_fn=self.sleep_fn,
            rand_fn=self.rand_fn,
            is_cancelled=eff_cancelled,
            pacer_key_fn=lambda: make_rate_pacer_key(
                self.provider_name, auth_box[0].url, auth_box[0].bearer_token or auth_box[0].identity_key
            ),
            secrets_fn=lambda: self._extra_redaction_secrets(auth_box[0]),
            attempt_fn=lambda req_timeout, wall_dl, is_first: self._execute_streaming_attempt(
                auth_target=auth_box[0],
                model=model_box[0],
                session_uuid=session_uuid,
                body_bytes=body_box[0],
                req_timeout=req_timeout,
                wall_deadline=wall_dl,
                secrets=self._extra_redaction_secrets(auth_box[0]),
                eff_cancelled=eff_cancelled,
                measure_init=is_first,
                t_init_start=t_init0,
                allow_empty_output=(len(clean_draft) <= 6),
                cancel_token=cancel_token,
            ),
            on_401_refresh=(_refresh_401 if auth_box[0].can_refresh_on_401 else None),
            on_model_fallback=_switch_model,
            context_chars=ctx_chars,
            context_chunks=ctx_chunks,
            used_prior_session=used_prior,
            cancel_token=cancel_token,
            has_vocabulary_hints=bool((vocabulary_hints or "").strip() or (recalled_vocabulary or "").strip()),
            has_personal_history=has_personal,
        )
        if not res.used_fallback and switched_to_box[0] and res.model == switched_to_box[0]:
            self._remember_succeeded_fallback_model(res.model, auth_box[0].identity_key)
        return res

    def evict_connections(self) -> int:
        return self._pool.evict_all()

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            active = list(self._active_conns)
            self._active_conns.clear()
            threads = list(self._prewarm_threads)
            self._cookies.clear()
        for conn in active:
            self._shutdown_and_close_conn(conn)
        self._pool.close_all()
        deadline = time.monotonic() + 1.0
        for th in threads:
            if (rem := deadline - time.monotonic()) <= 0:
                break
            if th.is_alive() and th is not threading.current_thread():
                th.join(timeout=rem)


@dataclass(frozen=True)
class _CachedCodexCredentials:
    mode: str  # "chatgpt" | "api_key"
    token: str
    account_id: str = ""
    exp: int | None = None
    is_fedramp: bool = False
    source: str = "auth.json"


class CodexRefiner(OpenAIResponsesRefiner):
    """Stateless HTTP ``/responses`` Codex refiner with 30-minute proactive token refresh & Keyring support.

    REDLINE: Both HTTP refinement requests and short-lived ``getAuthStatus`` refresh helper
    processes strictly forbid Fast mode (`service_tier="fast"` is never sent).
    """

    provider_name = "codex"

    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials | None = None,
        *,
        env: Mapping[str, str] | None = None,
        runtime_dir: Path | None = None,
        transport: HttpTransport | None = None,
        app_server_cmd: list[str] | None = None,
        time_fn: Callable[[], float] = time.time,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        rand_fn: Callable[[], float] = random.random,
    ) -> None:
        super().__init__(
            cfg,
            creds,
            provider_name="codex",
            env=env,
            transport=transport,
            clock_fn=clock_fn,
            sleep_fn=sleep_fn,
            rand_fn=rand_fn,
        )
        self.runtime_dir = runtime_dir
        self._app_server_cmd = list(app_server_cmd) if app_server_cmd is not None else None
        self.time_fn = time_fn
        self._auth_lock = threading.Lock()
        self._cached_creds: _CachedCodexCredentials | None = None
        self._cached_mtime_ns: int | None = None
        self._refresh_cooldown_until: float = -1e9
        self._refresh_procs: set[subprocess.Popen[bytes]] = set()
        self._runtime_fallback_model: str = ""

    def _resolve_codex_home(self) -> Path | None:
        return resolve_codex_home_dir(self.env if self._explicit_env else None)

    def _sync_auth_identity(self, auth_target: _ResponsesAuthTarget) -> None:
        reset_pool = False
        with self._state_lock:
            if self._last_identity_key and self._last_identity_key != auth_target.identity_key:
                self._cookies.clear()
                self._runtime_fallback_model = ""
                reset_pool = True
            self._last_identity_key = auth_target.identity_key
        if reset_pool:
            self._pool.close_all()

    def _select_request_model(self) -> str:
        if self.cfg.refiner.has_explicit_model("codex"):
            return self.cfg.refiner.effective_model("codex")
        with self._state_lock:
            if self._runtime_fallback_model:
                return self._runtime_fallback_model
        return resolve_codex_default_model(self.cfg, self.env if self._explicit_env else None)

    def _pick_runtime_fallback_model(
        self,
        failed_model: str,
        *,
        exclude: Collection[str] = (),
    ) -> str:
        excluded = set(exclude) | {failed_model}
        slugs = [
            s
            for s in _read_codex_models_cache_slugs(self.env if self._explicit_env else None)
            if s not in excluded
        ]
        if slugs:
            slug_set = set(slugs)
            for cand in CODEX_PUBLIC_FALLBACK_MODELS:
                if cand in slug_set:
                    return cand
            for s in slugs:
                if _is_codex_lightweight_model_slug(s):
                    return s
        for cand in CODEX_PUBLIC_FALLBACK_MODELS:
            if cand not in excluded:
                return cand
        return ""

    def _maybe_switch_fallback_model(
        self,
        err: _RefinerAttemptError,
        current_model: str,
        tried_models: Collection[str] = (),
    ) -> str | None:
        if self.cfg.refiner.has_explicit_model("codex") or not _is_codex_model_unsupported_error(err):
            return None
        tried = set(tried_models) | {current_model}
        with self._state_lock:
            if self._runtime_fallback_model:
                if current_model == self._runtime_fallback_model:
                    self._runtime_fallback_model = ""
                elif self._runtime_fallback_model not in tried:
                    return self._runtime_fallback_model
            fb = self._pick_runtime_fallback_model(current_model, exclude=tried)
            if not fb or fb in tried:
                return None
            return fb

    def _remember_succeeded_fallback_model(self, model: str, identity_key: str) -> None:
        if self.cfg.refiner.has_explicit_model("codex") or not model:
            return
        with self._state_lock:
            if not self._last_identity_key or self._last_identity_key == identity_key:
                self._runtime_fallback_model = model

    def _resolve_auth_json_path(self) -> Path | None:
        ch = self._resolve_codex_home()
        return (ch / "auth.json") if ch is not None else None

    def _parse_auth_json_file(self, auth_path: Path) -> tuple[_CachedCodexCredentials | None, int | None]:
        try:
            st = os.stat(auth_path)
            raw = auth_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None, None
        except OSError as exc:
            raise RuntimeError(f"cannot read codex auth file {auth_path.name}: {exc}") from None

        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise RuntimeError(f"invalid JSON in codex {auth_path.name}: {exc}") from None
        if not isinstance(data, Mapping):
            raise RuntimeError(f"invalid root in codex {auth_path.name}")

        mode, token_or_key, account_id = classify_codex_auth_json(
            data, self.env, allow_empty_auth_env_key=True
        )
        if mode == "api_key":
            return _CachedCodexCredentials(mode="api_key", token=token_or_key, source="auth.json"), st.st_mtime_ns
        if mode != "chatgpt":
            return None, st.st_mtime_ns
        exp, jwt_acct_id, is_fedramp = _extract_jwt_metadata(token_or_key)
        return (
            _CachedCodexCredentials(
                mode="chatgpt",
                token=token_or_key,
                account_id=account_id or jwt_acct_id,
                exp=exp,
                is_fedramp=is_fedramp,
                source="auth.json",
            ),
            st.st_mtime_ns,
        )

    def _build_auth_refresh_cmd(self) -> list[str]:
        if self._app_server_cmd is not None:
            return list(self._app_server_cmd)
        cbin = find_codex_bin(self.env)
        if not cbin:
            raise RuntimeError("codex binary not found (install codex or log in via 'codex login')")
        return [
            cbin,
            *(x for c in _PURE_CHAT_CONFIG_OVERRIDES for x in ("-c", c)),
            *(x for f in _DISABLE for x in ("--disable", f)),
            "--enable",
            "skip_host_skill_discovery",
            "--sandbox",
            "read-only",
            "-a",
            "never",
            "app-server",
            "--stdio",
        ]

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None:
            return
        pgid = proc.pid
        for sig, wait_s in ((signal.SIGTERM, 0.15), (signal.SIGKILL, 1.0)):
            if proc.poll() is not None and not _agy_group_alive(pgid):
                break
            try:
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError):
                try:
                    if proc.poll() is None:
                        proc.send_signal(sig)
                except OSError:
                    pass
            dl = time.monotonic() + wait_s
            while time.monotonic() < dl:
                if proc.poll() is not None and not _agy_group_alive(pgid):
                    break
                time.sleep(0.02)
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:  # pragma: no cover - unkillable D-state process
                pass
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            _close_quietly(pipe)

    @staticmethod
    def _build_codex_subprocess_path(exe: str, cur_path: str, home: Path | None) -> str:
        """Ensure ``Path(exe).parent`` and standard Node/Homebrew dirs are in ``PATH`` for ``#!/usr/bin/env node``."""
        prepend: list[str] = []
        if exe and ("/" in exe or "\\" in exe):
            exe_p = Path(exe)
            if str(exe_p.parent):
                prepend.append(str(exe_p.parent))
            try:
                if exe_p.is_symlink():
                    real_p = exe_p.resolve()
                    if str(real_p.parent) and str(real_p.parent) not in prepend:
                        prepend.append(str(real_p.parent))
                    for anc in real_p.parents:
                        if anc.name == "lib":
                            prefix_bin = str(anc.parent / "bin")
                            if prefix_bin not in prepend:
                                prepend.append(prefix_bin)
                            break
            except OSError:
                pass
        existing = [seg for seg in (cur_path or "").split(os.pathsep) if seg]
        fallbacks: list[str] = []
        if home is not None:
            fallbacks.extend(
                str(home / rel)
                for rel in (
                    ".local/bin",
                    ".volta/bin",
                    ".local/share/mise/shims",
                    ".asdf/shims",
                    ".bun/bin",
                )
            )
        fallbacks.extend(
            ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin", "/usr/bin", "/bin")
        )
        merged: list[str] = []
        seen: set[str] = set()
        for entry in (*prepend, *existing, *fallbacks):
            if entry and entry not in seen:
                seen.add(entry)
                merged.append(entry)
        return os.pathsep.join(merged)

    def _call_codex_get_auth_status(
        self,
        *,
        timeout_sec: float = CODEX_AUTH_RPC_TIMEOUT_SEC,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> tuple[str, str]:
        """Run one-shot ``codex app-server`` ``initialize`` + ``getAuthStatus(includeToken, refreshToken)``."""
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)

        def _is_aborted() -> bool:
            return self._closed or (eff_cancelled is not None and eff_cancelled())

        def _cancel_error(default_msg: str) -> Exception:
            if cancel_token is not None and cancel_token.is_cancelled() and cancel_token.reason == "timeout":
                return TimeoutError("codex getAuthStatus timed out")
            return RuntimeError(default_msg)

        if _is_aborted():
            raise _cancel_error("codex refiner closed or cancelled")
        cmd = self._build_auth_refresh_cmd()
        proc_env = _clean_env(self.env)
        proc_env.pop("OPENAI_API_KEY", None)
        proc_env.pop("OPENAI_BASE_URL", None)
        for k in list(proc_env.keys()):
            if "FAST" in k.upper() and "CODEX" in k.upper():
                proc_env.pop(k, None)
        codex_home = self._resolve_codex_home()
        if codex_home is not None:
            proc_env["CODEX_HOME"] = str(codex_home)
        raw_home = (proc_env.get("HOME") or "").strip()
        home_dir = Path(raw_home) if raw_home else (codex_home.parent if codex_home is not None else None)
        proc_env["PATH"] = self._build_codex_subprocess_path(
            cmd[0] if cmd else "", proc_env.get("PATH", ""), home_dir
        )

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            env=proc_env,
            start_new_session=True,
        )
        abort_now = False
        with self._state_lock:
            if _is_aborted():
                abort_now = True
            else:
                self._refresh_procs.add(proc)
        if abort_now:
            self._terminate_proc(proc)
            raise _cancel_error("codex refiner closed or cancelled")

        deadline = time.monotonic() + max(0.05, min(CODEX_AUTH_RPC_TIMEOUT_SEC, float(timeout_sec)))
        rx_buf = bytearray()

        def _send(payload: Mapping[str, Any]) -> None:
            if proc.stdin is None or proc.poll() is not None:
                raise RuntimeError("codex app-server closed during auth check")
            proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            proc.stdin.flush()

        def _wait_id(sel: selectors.BaseSelector, stdout_fd: int, expected_id: int) -> dict[str, Any]:
            while True:
                if _is_aborted():
                    raise _cancel_error("codex auth check cancelled")
                while (nl := rx_buf.find(b"\n")) >= 0:
                    raw_line = bytes(rx_buf[:nl]).strip()
                    del rx_buf[: nl + 1]
                    if not raw_line:
                        continue
                    try:
                        msg = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if isinstance(msg, dict) and msg.get("id") == expected_id and "method" not in msg:
                        if err := msg.get("error"):
                            raise RuntimeError(f"codex RPC {expected_id} error: {err}")
                        res = msg.get("result")
                        return res if isinstance(res, dict) else {}
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("codex getAuthStatus timed out")
                if not sel.select(min(0.05, rem)):
                    continue
                chunk = os.read(stdout_fd, 8192)
                if not chunk:
                    raise RuntimeError("codex app-server exited before getAuthStatus completed")
                rx_buf.extend(chunk)

        try:
            assert proc.stdout is not None
            stdout_fd = proc.stdout.fileno()
            with selectors.DefaultSelector() as sel:
                sel.register(stdout_fd, selectors.EVENT_READ)
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "clientInfo": {"name": "agent-voice-input", "version": __version__},
                            "capabilities": {"experimentalApi": True},
                        },
                    }
                )
                _wait_id(sel, stdout_fd, 1)
                _send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "getAuthStatus",
                        "params": {"includeToken": True, "refreshToken": True},
                    }
                )
                res = _wait_id(sel, stdout_fd, 2)
            auth_method = str(res.get("authMethod") or res.get("auth_method") or "").strip().lower()
            auth_token = str(res.get("authToken") or res.get("auth_token") or "").strip()
            return auth_method, auth_token
        finally:
            with self._state_lock:
                self._refresh_procs.discard(proc)
            self._terminate_proc(proc)

    def _to_auth_target(self, creds_item: _CachedCodexCredentials) -> _ResponsesAuthTarget:
        is_sub = creds_item.mode != "api_key"
        url = _build_responses_url(
            self.cfg.refiner.base_url,
            default_base_url=CODEX_SUBSCRIPTION_BASE_URL if is_sub else OPENAI_DEFAULT_BASE_URL,
        )
        if is_sub:
            _validate_codex_subscription_url(url)
        parsed = urllib.parse.urlsplit(url)
        origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        tok_hash = hashlib.sha256(creds_item.token.encode("utf-8")).hexdigest()[:16]
        if not is_sub:
            return _ResponsesAuthTarget(
                url=url,
                bearer_token=creds_item.token,
                identity_key=f"{origin}|key:{tok_hash}",
                is_codex_subscription=False,
                can_refresh_on_401=True,
            )
        acct_part = f"acct:{creds_item.account_id}" if creds_item.account_id else f"sub:{tok_hash}"
        return _ResponsesAuthTarget(
            url=url,
            bearer_token=creds_item.token,
            identity_key=f"{origin}|{acct_part}",
            account_id=creds_item.account_id,
            is_codex_subscription=True,
            is_fedramp=creds_item.is_fedramp,
            can_refresh_on_401=True,
        )

    def _extra_redaction_secrets(self, auth_target: _ResponsesAuthTarget | None = None) -> tuple[str, ...]:
        base = list(super()._extra_redaction_secrets(auth_target))
        if (cached := self._cached_creds) is not None:
            if cached.token:
                base.append(cached.token)
            if cached.account_id:
                base.append(cached.account_id)
        return tuple(base)

    def _update_refresh_cooldown(self, creds_item: _CachedCodexCredentials, now_epoch: float) -> None:
        if (
            creds_item.mode == "api_key"
            or creds_item.exp is None
            or (creds_item.exp - now_epoch) >= CODEX_REFRESH_WINDOW_SEC
        ):
            self._refresh_cooldown_until = -1e9
        else:
            self._refresh_cooldown_until = self.clock_fn() + CODEX_REFRESH_FAILURE_COOLDOWN_SEC

    def _resolve_codex_credentials(
        self,
        *,
        force_refresh: bool = False,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        auth_timeout_sec: float | None = None,
    ) -> _CachedCodexCredentials:
        eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
        while not self._auth_lock.acquire(timeout=0.05):
            if self._closed or (eff_cancelled is not None and eff_cancelled()):
                raise RuntimeError("codex credential resolution cancelled")
        try:
            if self._closed or (eff_cancelled is not None and eff_cancelled()):
                raise RuntimeError("codex credential resolution cancelled")
            auth_path = self._resolve_auth_json_path()
            prev_creds = self._cached_creds
            parsed_this_call = False

            def _reload_from_disk() -> None:
                nonlocal parsed_this_call
                if auth_path is None:
                    return
                parsed_this_call = True
                disk_creds, mtime_ns = self._parse_auth_json_file(auth_path)
                if mtime_ns is None:
                    if self._cached_mtime_ns is not None:
                        self._cached_creds = None
                        self._cached_mtime_ns = None
                    return
                if (
                    mtime_ns != self._cached_mtime_ns
                    and disk_creds is not None
                    and (prev_creds is None or disk_creds.token != prev_creds.token)
                    and (
                        disk_creds.mode == "api_key"
                        or disk_creds.exp is None
                        or (disk_creds.exp - self.time_fn()) >= CODEX_REFRESH_WINDOW_SEC
                    )
                ):
                    self._refresh_cooldown_until = -1e9
                self._cached_creds = disk_creds
                self._cached_mtime_ns = mtime_ns

            if auth_path is not None:
                try:
                    st = os.stat(auth_path)
                except FileNotFoundError:
                    if self._cached_mtime_ns is not None:
                        self._cached_creds = None
                        self._cached_mtime_ns = None
                else:
                    if force_refresh or self._cached_creds is None or self._cached_mtime_ns != st.st_mtime_ns:
                        _reload_from_disk()

            now_epoch = self.time_fn()
            cur = self._cached_creds

            if (
                force_refresh
                and cur is not None
                and prev_creds is not None
                and cur.token != prev_creds.token
                and (cur.exp is None or (cur.exp - now_epoch) > CODEX_HARD_EXPIRY_SKEW_SEC)
            ):
                self._update_refresh_cooldown(cur, now_epoch)
                return cur

            if cur is not None and cur.mode == "api_key":
                if force_refresh:
                    raise _RefinerAttemptError("Codex API key rejected with HTTP 401", retry_kind="never")
                return cur

            rem_ttl: float | None = (cur.exp - now_epoch) if (cur is not None and cur.exp is not None) else None
            needs_proactive = rem_ttl is not None and rem_ttl < CODEX_REFRESH_WINDOW_SEC
            still_usable = (
                cur is not None
                and not force_refresh
                and (rem_ttl is None or rem_ttl > CODEX_HARD_EXPIRY_SKEW_SEC)
            )

            if cur is not None and not force_refresh and not needs_proactive:
                return cur

            if needs_proactive and still_usable and self.clock_fn() < self._refresh_cooldown_until:
                assert cur is not None
                return cur

            # Re-read disk once if not yet parsed in this call (catches same-mtime external rotation before RPC)
            if auth_path is not None and not force_refresh and not parsed_this_call:
                _reload_from_disk()
                cur = self._cached_creds
                if cur is not None:
                    if cur.mode == "api_key":
                        return cur
                    rem_ttl = (cur.exp - now_epoch) if cur.exp is not None else None
                    still_usable = rem_ttl is None or rem_ttl > CODEX_HARD_EXPIRY_SKEW_SEC
                    if rem_ttl is None or rem_ttl >= CODEX_REFRESH_WINDOW_SEC:
                        self._refresh_cooldown_until = -1e9
                        return cur

            try:
                eff_auth_timeout = (
                    float(self.cfg.refiner.timeout_sec)
                    if auth_timeout_sec is None
                    else float(auth_timeout_sec)
                )
                rpc_method, rpc_token = self._call_codex_get_auth_status(
                    timeout_sec=min(CODEX_AUTH_RPC_TIMEOUT_SEC, max(0.05, eff_auth_timeout)),
                    is_cancelled=is_cancelled,
                    cancel_token=cancel_token,
                )
            except Exception:
                if self._closed or (eff_cancelled is not None and eff_cancelled()):
                    raise
                if still_usable and cur is not None:
                    self._refresh_cooldown_until = self.clock_fn() + CODEX_REFRESH_FAILURE_COOLDOWN_SEC
                    return cur
                raise

            disk_after, mtime_after = (
                self._parse_auth_json_file(auth_path) if auth_path is not None else (None, None)
            )
            now_after = self.time_fn()
            chosen: _CachedCodexCredentials | None = None

            if (
                disk_after is not None
                and (not rpc_token or disk_after.token == rpc_token or disk_after.mode == "api_key")
                and (disk_after.exp is None or (disk_after.exp - now_after) > CODEX_HARD_EXPIRY_SKEW_SEC)
            ):
                chosen = disk_after
            elif rpc_token:
                if rpc_method in ("apikey", "api_key"):
                    cand = _CachedCodexCredentials(mode="api_key", token=rpc_token, source="codex")
                else:
                    exp_rpc, jwt_acct_rpc, fedramp_rpc = _extract_jwt_metadata(rpc_token)
                    cand = _CachedCodexCredentials(
                        mode="chatgpt",
                        token=rpc_token,
                        account_id=jwt_acct_rpc or (disk_after.account_id if disk_after else ""),
                        exp=exp_rpc,
                        is_fedramp=fedramp_rpc,
                        source="codex",
                    )
                if cand.exp is None or (cand.exp - now_after) > CODEX_HARD_EXPIRY_SKEW_SEC:
                    chosen = cand

            if chosen is not None:
                if force_refresh and prev_creds is not None and chosen.token == prev_creds.token:
                    raise _RefinerAttemptError(
                        "Codex auth refresh returned unchanged token after HTTP 401",
                        retry_kind="never",
                    )
                self._cached_creds = chosen
                self._cached_mtime_ns = mtime_after
                self._update_refresh_cooldown(chosen, now_after)
                return chosen

            if still_usable and cur is not None:
                self._refresh_cooldown_until = self.clock_fn() + CODEX_REFRESH_FAILURE_COOLDOWN_SEC
                return cur

            if cur is None and auth_path is None:
                raise RuntimeError("Codex credentials unavailable (no HOME/CODEX_HOME configured)")
            raise RuntimeError("Codex credentials unavailable or expired (run 'codex login')")
        finally:
            self._auth_lock.release()

    def _resolve_endpoint_and_auth(
        self,
        *,
        force_refresh: bool = False,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> _ResponsesAuthTarget:
        return self._to_auth_target(
            self._resolve_codex_credentials(force_refresh=force_refresh, is_cancelled=is_cancelled)
        )

    def probe_live_inference(
        self,
        *,
        target_model: str = "",
        timeout_sec: float = 30.0,
        auth_hint: str = "",
        cancel_token: CancelToken | None = None,
    ) -> tuple[str, int, str]:
        """Run a minimal live pure-text inference probe against the resolved target model (no fallback/Fast)."""
        t0 = time.monotonic()
        codex_budget = max(0.05, float(timeout_sec))
        deadline = t0 + codex_budget
        eff_model = (target_model or "").strip() or self.cfg.refiner.effective_model("codex")
        eff_cancelled = lambda: self._closed or (cancel_token is not None and cancel_token.is_cancelled())

        def _cancelled_result() -> tuple[str, int, str]:
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            if cancel_token is not None and cancel_token.is_cancelled() and cancel_token.reason == "timeout":
                return "FAIL", ms, f"FAIL ({ms}ms: Codex ping timed out after {codex_budget:.1f}s)"
            return "FAIL", ms, f"FAIL ({ms}ms: Codex ping cancelled)"

        try:
            validate_effort_value(self.cfg.refiner.effort, "refiner.effort", allow_empty=True)
            eff_effort = self.cfg.refiner.effective_effort("codex")
            c_item = self._resolve_codex_credentials(
                force_refresh=False,
                cancel_token=cancel_token,
                auth_timeout_sec=min(CODEX_AUTH_RPC_TIMEOUT_SEC, codex_budget),
            )
            if eff_cancelled():
                return _cancelled_result()
            auth_target = self._to_auth_target(c_item)
            for attempt in range(2):
                if eff_cancelled():
                    return _cancelled_result()
                rem_sec = deadline - time.monotonic()
                if rem_sec <= 0.05:
                    ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                    return "FAIL", ms, f"FAIL ({ms}ms: Codex ping exceeded {codex_budget:.1f}s deadline)"
                extra = tuple(
                    s for s in (*self._extra_redaction_secrets(auth_target), c_item.token, c_item.account_id) if s
                )
                if not auth_target.is_codex_subscription:
                    eff_tx = self.transport or make_urllib_http_transport(self.env)
                    return _probe_responses_non_streaming(
                        provider="codex",
                        cfg=self.cfg,
                        env=self.env,
                        url=auth_target.url,
                        api_key=auth_target.bearer_token,
                        target_model=eff_model,
                        effort=eff_effort,
                        transport=eff_tx,
                        t0=t0,
                        deadline=deadline,
                        extra_secrets=extra,
                        auth_hint=auth_hint,
                        cancel_token=cancel_token,
                    )
                if c_item.exp is not None and (c_item.exp - self.time_fn()) <= 0:
                    ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                    return "FAIL", ms, "FAIL (Codex JWT expired; Fix: run 'codex login')"
                session_uuid = str(uuid.uuid4())
                payload = self._build_payload(
                    model=eff_model,
                    effort=eff_effort,
                    instructions="Reply with OK.",
                    context_blocks=(),
                    final_block="Reply OK",
                    session_uuid=session_uuid,
                    is_codex_subscription=True,
                )
                body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    out_txt, _, _ = self._execute_streaming_attempt(
                        auth_target=auth_target,
                        model=eff_model,
                        session_uuid=session_uuid,
                        body_bytes=body_bytes,
                        req_timeout=rem_sec,
                        wall_deadline=deadline,
                        secrets=extra,
                        eff_cancelled=eff_cancelled,
                        measure_init=False,
                        t_init_start=t0,
                        allow_empty_output=False,
                        cancel_token=cancel_token,
                    )
                except _RefinerAttemptError as exc:
                    if exc.http_status == 401 and attempt == 0 and auth_target.can_refresh_on_401:
                        rem_refresh = deadline - time.monotonic()
                        if rem_refresh <= 0.05:
                            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                            return "FAIL", ms, f"FAIL ({ms}ms: Codex ping exceeded {codex_budget:.1f}s deadline)"
                        c_item = self._resolve_codex_credentials(
                            force_refresh=True,
                            cancel_token=cancel_token,
                            auth_timeout_sec=min(CODEX_AUTH_RPC_TIMEOUT_SEC, rem_refresh),
                        )
                        auth_target = self._to_auth_target(c_item)
                        continue
                    ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                    if exc.http_status in (401, 403):
                        hint_sfx = f"; {auth_hint}" if auth_hint else ""
                        return "FAIL", ms, f"FAIL (HTTP {exc.http_status} unauthorized, {ms}ms{hint_sfx})"
                    safe = _sanitize_probe_excerpt(str(exc), self.env, cfg=self.cfg, extra_secrets=extra, limit=160)
                    if exc.model_unsupported:
                        return "FAIL", ms, f"FAIL ({ms}ms: model '{eff_model}' rejected: {safe})"
                    return "FAIL", ms, f"FAIL ({ms}ms: {safe})"
                if eff_cancelled():
                    return _cancelled_result()
                ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                if not out_txt.strip():
                    return "FAIL", ms, f"FAIL ({ms}ms: empty live inference response for model '{eff_model}')"
                return "OK", ms, f"OK ({ms}ms, live inference verified: model={eff_model})"
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            return "FAIL", ms, f"FAIL ({ms}ms: Codex live inference probe failed)"
        except Exception as exc:
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            if cancel_token is not None and cancel_token.is_cancelled() and cancel_token.reason == "timeout":
                return "FAIL", ms, f"FAIL ({ms}ms: Codex ping timed out after {codex_budget:.1f}s)"
            safe = redact_secrets(str(exc), self.env, cfg=self.cfg, extra_secrets=self._extra_redaction_secrets(None))[:160]
            return "FAIL", ms, f"FAIL ({ms}ms: {safe})"

    def close(self) -> None:
        super().close()
        with self._state_lock:
            procs = list(self._refresh_procs)
            self._refresh_procs.clear()
        for proc in procs:
            self._terminate_proc(proc)


def inspect_codex_auth_status(cfg: Config, env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Offline, zero-subprocess check of local Codex credential state (``'OK' | 'WARN' | 'FAIL'``)."""
    src = os.environ if env is None else env
    codex_home = resolve_codex_home_dir(env)
    if codex_home is None:
        return "FAIL", "no CODEX_HOME or HOME directory configured"
    cbin = find_codex_bin(env)

    auth_path = codex_home / "auth.json"
    try:
        st = os.stat(auth_path)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        return "FAIL", redact_secrets(f"cannot stat auth.json: {exc}", src, cfg=cfg)

    if st is not None:
        if not stat.S_ISREG(st.st_mode) or st.st_size > 1_048_576:
            return "FAIL", "unsafe or oversized Codex auth.json"
        if st.st_size > 0:
            try:
                data = json.loads(auth_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                return "FAIL", redact_secrets(f"invalid Codex auth.json: {exc}", src, cfg=cfg)
            if not isinstance(data, Mapping):
                return "FAIL", "invalid root in Codex auth.json"

            auth_mode = str(data.get("auth_mode") or "").strip().lower()
            file_api_key = str(data.get("OPENAI_API_KEY") or "").strip()
            env_api_key = str(src.get("OPENAI_API_KEY") or "").strip()
            tokens = data.get("tokens") if isinstance(data.get("tokens"), Mapping) else {}
            access_token = str(tokens.get("access_token") or "").strip()
            refresh_token = str(tokens.get("refresh_token") or "").strip()

            is_api_key_mode = auth_mode in ("api_key", "apikey") or (
                auth_mode not in ("chatgpt", "chatgptauthtokens")
                and not access_token
                and not refresh_token
                and bool(file_api_key or env_api_key)
            )
            if is_api_key_mode:
                if file_api_key:
                    return "OK", "auth=api_key (auth.json)"
                if env_api_key:
                    return "OK", "auth=api_key (OPENAI_API_KEY)"
                return "FAIL", "auth_mode=api_key in auth.json, but OPENAI_API_KEY is empty"

            if access_token:
                exp, _, _ = _extract_jwt_metadata(access_token)
                if exp is None or (exp - time.time()) > CODEX_HARD_EXPIRY_SKEW_SEC:
                    return "OK", "auth=chatgpt (auth.json)"
                if refresh_token and cbin is not None:
                    return (
                        "WARN",
                        "auth=chatgpt (auth.json expired; unverified offline, pass --ping to refresh & verify)",
                    )
                return "FAIL", "Codex JWT in auth.json is expired (run 'codex login')"

            if refresh_token:
                if cbin is not None:
                    return (
                        "WARN",
                        "auth=chatgpt (auth.json refresh_token; unverified offline, pass --ping to verify)",
                    )
                return "FAIL", "auth.json has refresh_token only, and codex binary was not found"

    cfg_path = codex_home / "config.toml"
    try:
        cst = os.stat(cfg_path)
    except OSError:
        cst = None
    if cst is not None and stat.S_ISREG(cst.st_mode) and 0 < cst.st_size <= 1_048_576:
        try:
            cfg_txt = cfg_path.read_text(encoding="utf-8-sig")
        except (OSError, ValueError):
            cfg_txt = ""
        if _CODEX_KEYRING_STORE_RE.search(cfg_txt):
            if cbin is not None:
                return "WARN", "auth=keyring (config.toml; unverified offline, pass --ping to verify)"
            return "FAIL", "keyring store configured in config.toml, but codex binary was not found"

    if cbin is not None:
        return (
            "WARN",
            "auth=codex-cli (no auth.json; keyring login unverified offline, pass --ping to verify)",
        )
    return "FAIL", "no Codex credentials found in ~/.codex/auth.json (run 'codex login')"


def _probe_responses_non_streaming(
    *,
    provider: str,
    cfg: Config,
    env: Mapping[str, str],
    url: str,
    api_key: str,
    target_model: str,
    effort: str,
    transport: HttpTransport,
    t0: float,
    deadline: float,
    extra_secrets: Sequence[str],
    auth_hint: str = "",
    cancel_token: CancelToken | None = None,
) -> tuple[str, int, str]:
    """Run a minimal non-streaming ``/responses`` live inference probe (0 tools, no Fast, no fallback)."""
    if _is_forbidden_chatgpt_backend_api_url(url):
        ms = max(0, int(round((time.monotonic() - t0) * 1000)))
        return (
            "FAIL",
            ms,
            "FAIL (invalid refiner.base_url for API key auth: "
            "chatgpt.com/backend-api/* is reserved for Codex ChatGPT subscription; "
            "clear refiner.base_url)",
        )
    rem_sec = deadline - time.monotonic()
    if rem_sec <= 0.05:
        ms = max(0, int(round((time.monotonic() - t0) * 1000)))
        return "FAIL", ms, f"FAIL ({ms}ms: {provider} ping exceeded deadline)"
    payload: dict[str, Any] = {
        "model": target_model,
        "instructions": "Reply with OK.",
        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Reply OK"}]}],
        "tools": [],
        "tool_choice": "none",
        "parallel_tool_calls": False,
        "store": False,
        "stream": False,
    }
    eff = (effort or "").strip().lower()
    if provider == "openrouter":
        or_eff = _resolve_openrouter_reasoning_effort(target_model, eff or "none")
        if or_eff is not None:
            payload["reasoning"] = {"effort": or_eff}
    elif eff in _CONCRETE_RESPONSES_EFFORTS:
        wire_eff = _resolve_openai_reasoning_effort(
            target_model, eff, allow_max=(provider not in ("openai", "codex"))
        )
        if wire_eff is not None:
            payload["reasoning"] = {"effort": wire_eff}
    headers = {
        "Content-Type": "application/json",
        **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
    }
    resp = transport(
        HttpRequest(
            url=url,
            method="POST",
            headers=headers,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            timeout_sec=rem_sec,
            connect_timeout_sec=rem_sec,
            deadline=deadline,
            cancel_token=cancel_token,
        )
    )
    ms = max(0, int(round((time.monotonic() - t0) * 1000)))
    if resp.status in (401, 403):
        hint_sfx = f"; {auth_hint}" if auth_hint else ""
        return "FAIL", ms, f"FAIL (HTTP {resp.status} unauthorized, {ms}ms{hint_sfx})"
    raw_text = resp.text().strip()
    try:
        parsed = resp.json() if resp.body else {}
        non_json = not isinstance(parsed, Mapping)
        data: Mapping[str, Any] = parsed if isinstance(parsed, Mapping) else {}
    except ValueError:
        data, non_json = {}, True
    resp_status_str = str(data.get("status") or "").strip().lower()
    if resp.status != 200 or non_json or data.get("error") or resp_status_str in ("failed", "incomplete"):
        err_dict, err_msg = _extract_responses_http_error(data, raw_text) if not non_json else ({}, raw_text)
        err_code = str(err_dict.get("code") or "").strip()
        err_type = str(err_dict.get("type") or "").strip()
        excerpt = _sanitize_probe_excerpt(
            err_msg or resp_status_str, env, cfg=cfg, extra_secrets=extra_secrets
        )
        is_model_err = (not non_json) and (
            classify_http_error_category(
                resp.status,
                non_json=False,
                error_code=err_code,
                error_type=err_type,
                error_message=err_msg,
            )
            == "model_not_found"
            or _is_codex_model_unsupported_text(
                resp.status, err_code, f"{err_code} {err_type} {err_msg}"
            )
        )
        if is_model_err:
            return (
                "FAIL",
                ms,
                f"FAIL (HTTP {resp.status}, {ms}ms: model '{target_model}' rejected: {excerpt or 'unexpected HTTP status'})",
            )
        return "FAIL", ms, f"FAIL (HTTP {resp.status}, {ms}ms: {excerpt or 'unexpected HTTP status'})"
    out_text_direct = data.get("output_text")
    txts, saw_refusal = _extract_message_items_text(data.get("output"))
    if saw_refusal:
        return "FAIL", ms, f"FAIL ({ms}ms: refiner output refused for model '{target_model}')"
    final_txt = (
        out_text_direct.strip()
        if isinstance(out_text_direct, str) and out_text_direct.strip()
        else "\n".join(txts).strip()
    )
    if not final_txt:
        return "FAIL", ms, f"FAIL ({ms}ms: empty /responses output for model '{target_model}')"
    return "OK", ms, f"OK ({ms}ms, live inference verified: model={target_model})"
