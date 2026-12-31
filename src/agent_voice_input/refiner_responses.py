"""OpenAI Responses API and official ChatGPT OAuth Stage 2 refiner implementation."""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import http.client
import json
import logging
import os
from pathlib import Path
import random
import socket
import ssl
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request
import uuid

from .cancel import CancelToken, OperationCancelled, sleep_cooperative
from .config import (
    Config,
    ConfigError,
    OPENAI_DEFAULT_BASE_URL,
    ProviderCredentials,
    REFINER_PROVIDER_ALIASES,
    format_auth_login_cmd as _format_auth_login_cmd,
    redact_secrets,
    resolve_credentials,
    resolve_deepseek_endpoint_url,
    resolve_oauth_auth_dir,
    validate_effort_value,
)
from .http_retry import (
    classify_http_error_category,
    classify_http_failure,
    compute_retry_delay,
    extract_http_error_fields,
    format_http_error_summary,
    is_explicit_billing_exhaustion,
    is_policy_block_http_error,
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
    _is_sanitized_http_protocol_error,
    _proxy_bypass_no_dns,
    _redact_proxy_error_text,
    _register_conn_abort,
    _resolve_http_proxy_route,
    _select_system_proxy_url,
    _unregister_conn_abort,
    _validate_request_url,
    classify_transport_error,
    classify_transport_reason,
    sanitize_transport_exception_text,
)
from .inline_hotwords import RecentUtterance
from .llm_common import (
    AsrResult,
    _EMPTY_USAGE,
    _TokenUsageTuple,
    _extract_token_usage,
    _resolve_openai_reasoning_effort,
    _resolve_openrouter_reasoning_effort,
    extract_openai_compat_error,
)
from .openai_oauth import (
    OAuthAuthRequiredError,
    OAuthCancelledError,
    OAuthTransientError,
    get_access_token,
    is_fresh_401_token,
    read_status as read_oauth_status,
    require_401_account_sub,
    stat_signature as oauth_stat_signature,
)
from .prompts import GPT_ANTI_COMPRESSION_ADDENDUM
from .refiner_core import (
    BaseRefiner,
    NoopRefiner,
    RefinerResult,
    _RefinerAttemptError,
    _cancel_fallback_kind,
    _derive_session_uuid,
    _fallback_result,
    _is_codex_model_unsupported_text,
    _is_forbidden_chatgpt_backend_api_url,
    _is_strict_official_openai_responses_url,
    _ms,
    _resolve_refiner_api_key,
    _run_refiner_retry_loop,
    _safe_refiner_log_code,
    _safe_refiner_log_model,
    _safe_refiner_log_provider,
    _safe_refiner_log_status,
    _sanitize_probe_excerpt,
    _unpack,
    effective_refiner_timeout_sec,
    make_oauth_http_request_fn,
    prepare_refiner_turn,
)
from .session_ctx import SessionTracker

logger = logging.getLogger(__name__)

_CONCRETE_RESPONSES_EFFORTS: frozenset[str] = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
)
_OFFICIAL_OPENAI_RESPONSES_URL = f"{OPENAI_DEFAULT_BASE_URL.rstrip('/')}/responses"
_SUBSCRIPTION_USAGE_LIMIT_CODE = "subscription_sharing_usage_limit_exceeded"
_SUBSCRIPTION_SHARING_PREFIX = "subscription_sharing_"
_SUBSCRIPTION_SHARING_FALLBACK_CODE = "subscription_sharing_error"
_SUBSCRIPTION_SHARING_DISPLAY_CODES: frozenset[str] = frozenset(
    {
        "subscription_sharing_usage_limit_exceeded",
        "subscription_sharing_user_not_eligible",
        "subscription_sharing_route_not_supported",
        "subscription_sharing_unsupported_capability",
        "subscription_sharing_invalid_user",
        "subscription_sharing_usage_unavailable",
    }
)
_PROACTIVE_REFRESH_COOLDOWN_SEC: float = 30.0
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


def _build_responses_url(base_url: str, *, default_base_url: str, provider_name: str = "") -> str:
    if provider_name.strip().lower() == "deepseek":
        return resolve_deepseek_endpoint_url(base_url, "/responses")
    base = (base_url.strip() or default_base_url).rstrip("/")
    return base if base.endswith("/responses") else f"{base}/responses"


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
    "insufficient_quota",
    "insufficient_balance",
    "insufficient_credits",
    "invalid_prompt",
    "content_filter",
    "content_policy",
    "policy_violation",
    "model_not_found",
    "subscription_sharing_usage_limit_exceeded",
    "subscription_sharing_user_not_eligible",
    "subscription_sharing_route_not_supported",
    "subscription_sharing_unsupported_capability",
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


def _has_ascii_control_char(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _extract_subscription_sharing_code(err_code: str, err_type: str = "") -> str:
    """Return a strictly whitelisted ``subscription_sharing_*`` display code (or safe fallback)."""
    saw_prefix = False
    for candidate in (err_code, err_type):
        raw = candidate or ""
        low = raw.strip().lower()
        if not low.startswith(_SUBSCRIPTION_SHARING_PREFIX):
            continue
        saw_prefix = True
        if _has_ascii_control_char(raw):
            return _SUBSCRIPTION_SHARING_FALLBACK_CODE
        if low in _SUBSCRIPTION_SHARING_DISPLAY_CODES:
            return low
    return _SUBSCRIPTION_SHARING_FALLBACK_CODE if saw_prefix else ""


def _format_subscription_code_suffix(err_code: str, err_type: str = "") -> str:
    sub_code = _extract_subscription_sharing_code(err_code, err_type)
    if not sub_code:
        return ""
    if sub_code == _SUBSCRIPTION_USAGE_LIMIT_CODE:
        return f" ({sub_code}; check https://chatgpt.com/settings/usage)"
    return f" ({sub_code})"


def _classify_stream_error_event(
    provider_name: str,
    ev: Mapping[str, Any],
    ev_type: str,
    resp_headers: Mapping[str, str],
) -> _RefinerAttemptError:
    if ev_type == "response.incomplete":
        resp_obj = ev.get("response")
        if isinstance(resp_obj, Mapping):
            _, saw_refusal = _extract_message_items_text(resp_obj.get("output"))
            if saw_refusal:
                return _RefinerAttemptError(
                    "Responses output blocked by refusal", retry_kind="never"
                )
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

    raw_code = str(err_obj.get("code") or "")
    raw_etype = str(err_obj.get("type") or "")
    ext_code, ext_etype, ext_msg = extract_http_error_fields("", {"error": err_obj})
    code = ext_code or raw_code.strip()
    etype = ext_etype or raw_etype.strip()
    msg = ext_msg or code or etype or ev_type
    norm_err = dict(err_obj)
    if code and not etype:
        norm_err["type"] = code

    sub_code = _extract_subscription_sharing_code(raw_code, raw_etype)
    rkind, rafter, conc = classify_http_failure(
        provider_name, 200, resp_headers, {"error": norm_err}
    )
    low = f"{code} {etype} {msg}".lower()
    if sub_code:
        rkind, rafter, conc = "never", None, False
    elif rkind == "never":
        if (
            is_explicit_billing_exhaustion(msg, error_code=code, error_type=etype)
            or is_policy_block_http_error(msg, error_code=code, error_type=etype)
            or any(t in low for t in _RESPONSES_PERM_ERROR_TOKENS)
        ):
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
    sub_sfx = _format_subscription_code_suffix(raw_code, raw_etype)
    return _RefinerAttemptError(
        f"{ev_type} ({cat}){sub_sfx}",
        retry_kind=rkind,
        retry_after_sec=rafter,
        is_concurrency_limit=conc,
        error_code=sub_code or code,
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
        elif ev_type in ("response.refusal.delta", "response.refusal.done"):
            saw_refusal = True
        elif ev_type in ("response.content_part.added", "response.content_part.done"):
            part = ev.get("part")
            if isinstance(part, Mapping) and str(part.get("type") or "").strip() == "refusal":
                saw_refusal = True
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
            if saw_refusal or stream_err is not None:
                break
        elif line.startswith("event:"):
            cur_event_name = line[6:].lstrip(" ")
        elif line.startswith("data:"):
            cur_data_lines.append(line[6:] if line.startswith("data: ") else line[5:])

    if saw_refusal:
        raise _RefinerAttemptError("Responses output blocked by refusal", retry_kind="never")

    if stream_err is not None:
        raise stream_err

    out_txt = "".join(deltas).strip() or "\n".join(fallback_texts).strip()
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
    is_chatgpt_oauth: bool = False
    oauth_profile: str = ""
    account_sub: str = ""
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
    """Purely stateless Stage 2 refiner over official OpenAI ``/v1/responses`` SSE.

    Supports both API-key providers (``openai`` / OpenAI-compatible Responses endpoints) and
    official Sign in with ChatGPT OAuth (``provider="chatgpt"``, locked strictly to
    ``https://api.openai.com/v1/responses`` with standard ``User-Agent`` and compliant
    ``session-id`` sticky routing).

    REDLINE: Never sends ``previous_response_id`` (`store=false`, `stream=true`), never sends
    ``service_tier`` by default (only attaches ``service_tier="priority"`` on official
    ``https://api.openai.com/v1/responses`` when the user explicitly sets ``fast=True``), and
    unconditionally blocks any ``chatgpt.com/backend-api/*`` URL.
    """

    provider_name = "openai"
    _supports_oauth_account_pin = True
    _supports_allow_fast = True

    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials | None = None,
        *,
        provider_name: str | None = None,
        auth_dir: Path | str | None = None,
        oauth_http_request_fn: Any = None,
        fast: bool | None = None,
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
        self.fast: bool = (cfg.refiner.fast is True) if fast is None else (fast is True)
        self.transport = transport
        self.clock_fn, self.sleep_fn, self.rand_fn = clock_fn, sleep_fn, rand_fn
        self._auth_dir: Path | None = Path(auth_dir) if auth_dir is not None else None
        self._oauth_http_request_fn = oauth_http_request_fn

        raw_prov = (provider_name or cfg.refiner.provider or "openai").strip().lower()
        resolved_prov = REFINER_PROVIDER_ALIASES.get(raw_prov, raw_prov)
        self.provider_name = resolved_prov
        if resolved_prov == "chatgpt":
            if cfg.refiner.base_url.strip():
                raise ConfigError(
                    "refiner.base_url is not allowed when refiner.provider is 'chatgpt' "
                    "(ChatGPT OAuth tokens are locked to official https://api.openai.com/v1)"
                )
            if cfg.refiner.api_key_env.strip():
                raise ConfigError(
                    "refiner.api_key_env is not allowed when refiner.provider is 'chatgpt' "
                    "(uses OAuth via 'agent-voice-input auth login')"
                )
        elif resolved_prov == "openai-compatible":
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
        self._last_identity_key: str = ""
        self._closed = False
        self._close_cancel_token = CancelToken()
        # Cooldown map for proactive OAuth refresh transient failures:
        # (profile, account_sub) -> (cooldown_until_mono, stat_signature, token_expires_at_wall)
        self._proactive_refresh_cooldown: dict[
            tuple[str, str], tuple[float, tuple[int, ...] | None, float]
        ] = {}

    def _resolve_auth_dir(self) -> Path:
        if self._auth_dir is not None:
            return self._auth_dir
        resolved = resolve_oauth_auth_dir(self.env if self._explicit_env else None)
        if resolved is None:
            raise OAuthAuthRequiredError(
                "ChatGPT OAuth is not configured (HOME/AGENT_VOICE_INPUT_HOME unset). "
                "Run 'agent-voice-input auth login'."
            )
        return resolved

    def _build_oauth_http_request_fn(
        self, *, cancel_token: CancelToken | None, deadline: float | None
    ) -> Any:
        if self._oauth_http_request_fn is not None:
            return self._oauth_http_request_fn
        eff_tok = cancel_token if cancel_token is not None else self._close_cancel_token
        return make_oauth_http_request_fn(
            self.env, cancel_token=eff_tok, deadline=deadline
        )

    def _inspect_proactive_cooldown_state(
        self, auth_dir: Path, pinned_profile: str | None
    ) -> tuple[tuple[str, str], tuple[int, ...] | None, float | None, bool]:
        """Inspect local OAuth store for proactive-refresh cooldown eligibility (pure read)."""
        sig = oauth_stat_signature(auth_dir)
        try:
            st = read_oauth_status(auth_dir, profile=pinned_profile)
        except Exception:
            return ("", ""), sig, None, False
        prof = str(st.get("profile") or pinned_profile or "default")
        sub = str(st.get("account_sub") or "")
        exp_raw = st.get("expires_at")
        exp = float(exp_raw) if isinstance(exp_raw, (int, float)) else None
        unexpired = (
            st.get("status") == "connected"
            and bool(st.get("has_access_token"))
            and not bool(st.get("id_token_verify_pending"))
            and exp is not None
            and exp > time.time()
        )
        return (prof, sub), sig, exp, unexpired

    def _is_proactive_refresh_in_cooldown(
        self,
        key: tuple[str, str],
        sig: tuple[int, ...] | None,
        unexpired: bool,
    ) -> bool:
        if not unexpired or sig is None:
            return False
        now_mono = self.clock_fn()
        now_wall = time.time()
        with self._state_lock:
            entry = self._proactive_refresh_cooldown.get(key)
            if entry is None:
                return False
            until_mono, saved_sig, saved_exp = entry
            if now_mono >= until_mono or saved_sig != sig or now_wall >= saved_exp:
                self._proactive_refresh_cooldown.pop(key, None)
                return False
            return True

    def _note_proactive_refresh_transient_failure(
        self, auth_dir: Path, pinned_profile: str | None
    ) -> bool:
        """Record a short cooldown if an unexpired token is still available on disk."""
        key, sig, exp, unexpired = self._inspect_proactive_cooldown_state(
            auth_dir, pinned_profile
        )
        if not unexpired or sig is None or exp is None:
            return False
        until_mono = self.clock_fn() + _PROACTIVE_REFRESH_COOLDOWN_SEC
        with self._state_lock:
            self._proactive_refresh_cooldown[key] = (until_mono, sig, exp)
        return True

    def _resolve_endpoint_and_auth(
        self,
        *,
        force_refresh: bool = False,
        rejected_access_token: str | None = None,
        pinned_profile: str | None = None,
        expected_account_sub: str | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
        timeout_sec: float | None = None,
        deadline: float | None = None,
    ) -> _ResponsesAuthTarget:
        if self.provider_name == "chatgpt":
            if self.cfg.refiner.base_url.strip():
                raise ConfigError(
                    "refiner.base_url is not allowed when refiner.provider is 'chatgpt' "
                    "(ChatGPT OAuth tokens are locked to official https://api.openai.com/v1)"
                )
            if self.cfg.refiner.api_key_env.strip():
                raise ConfigError(
                    "refiner.api_key_env is not allowed when refiner.provider is 'chatgpt' "
                    "(uses OAuth via 'agent-voice-input auth login')"
                )
            url = _OFFICIAL_OPENAI_RESPONSES_URL
            auth_dir = self._resolve_auth_dir()
            eff_timeout = (
                float(timeout_sec)
                if timeout_sec is not None
                else min(30.0, max(0.5, float(self.cfg.refiner.timeout_sec)))
            )
            local_deadline = self.clock_fn() + eff_timeout
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0.02:
                    raise OAuthTransientError("OAuth token refresh timed out.")
                eff_timeout = min(eff_timeout, rem)
            req_fn = self._build_oauth_http_request_fn(
                cancel_token=cancel_token, deadline=deadline
            )
            use_leeway_zero = False
            if not force_refresh:
                cd_key, cd_sig, _, cd_unexpired = self._inspect_proactive_cooldown_state(
                    auth_dir, pinned_profile
                )
                use_leeway_zero = self._is_proactive_refresh_in_cooldown(
                    cd_key, cd_sig, cd_unexpired
                )
            try:
                oauth_kwargs: dict[str, Any] = {
                    "profile": pinned_profile,
                    "force_refresh": force_refresh,
                    "rejected_access_token": rejected_access_token,
                    "cancel_check": is_cancelled,
                    "http_request_fn": req_fn,
                    "timeout_sec": eff_timeout,
                }
                if expected_account_sub:
                    oauth_kwargs["expected_account_sub"] = expected_account_sub
                if use_leeway_zero:
                    oauth_kwargs["refresh_leeway_sec"] = 0
                tok = get_access_token(auth_dir, **oauth_kwargs)
            except OAuthTransientError:
                if not force_refresh and not use_leeway_zero and self._note_proactive_refresh_transient_failure(
                    auth_dir, pinned_profile
                ):
                    rem_retry = (
                        (deadline - time.monotonic())
                        if deadline is not None
                        else (local_deadline - self.clock_fn())
                    )
                    if rem_retry <= 0.02:
                        raise
                    fallback_kwargs: dict[str, Any] = {
                        "profile": pinned_profile,
                        "force_refresh": False,
                        "refresh_leeway_sec": 0,
                        "cancel_check": is_cancelled,
                        "http_request_fn": req_fn,
                        "timeout_sec": min(eff_timeout, rem_retry),
                    }
                    if expected_account_sub:
                        fallback_kwargs["expected_account_sub"] = expected_account_sub
                    tok = get_access_token(auth_dir, **fallback_kwargs)
                else:
                    raise
            if expected_account_sub and (tok.account_sub or "").strip() != expected_account_sub.strip():
                raise OAuthAuthRequiredError(
                    "ChatGPT OAuth account changed before request; refusing cross-account send.",
                    code="account_switched",
                    profile=pinned_profile or tok.profile,
                )
            sub_id = tok.account_sub or "unknown"
            return _ResponsesAuthTarget(
                url=url,
                bearer_token=tok.access_token,
                identity_key=f"https://api.openai.com|oauth:{tok.profile}:{sub_id}",
                is_chatgpt_oauth=True,
                oauth_profile=tok.profile,
                account_sub=tok.account_sub,
                can_refresh_on_401=True,
            )

        _ = (
            force_refresh,
            rejected_access_token,
            pinned_profile,
            expected_account_sub,
            is_cancelled,
            cancel_token,
            timeout_sec,
            deadline,
        )
        base = self.cfg.refiner.effective_base_url(self.provider_name).strip()
        if self.provider_name == "openai-compatible" and not base:
            raise ConfigError("refiner.base_url must be explicitly set when refiner.provider is 'openai-compatible'")
        url = _build_responses_url(
            base,
            default_base_url=OPENAI_DEFAULT_BASE_URL,
            provider_name=self.provider_name,
        )
        if _is_forbidden_chatgpt_backend_api_url(url):
            raise ConfigError(
                "refiner.base_url must not target chatgpt.com/backend-api/* "
                "(unsupported private endpoint; use refiner.provider = 'chatgpt' with 'agent-voice-input auth login')"
            )
        key = _resolve_refiner_api_key(self.cfg, self.creds, self.provider_name, url)
        parsed = urllib.parse.urlsplit(url)
        origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] if key else "anonymous"
        return _ResponsesAuthTarget(url=url, bearer_token=key, identity_key=f"{origin}|key:{key_hash}")

    def _extra_redaction_secrets(self, auth_target: _ResponsesAuthTarget | None = None) -> tuple[str, ...]:
        items: list[str] = list(self.creds.all_secret_values())
        if auth_target is not None and auth_target.bearer_token:
            items.append(auth_target.bearer_token)
        return tuple(items)

    def _sync_auth_identity(self, auth_target: _ResponsesAuthTarget) -> None:
        reset_pool = False
        with self._state_lock:
            if self._last_identity_key and self._last_identity_key != auth_target.identity_key:
                reset_pool = True
            self._last_identity_key = auth_target.identity_key
        if reset_pool:
            self._pool.close_all()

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
        _ = session_key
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
                conn_t = min(DEFAULT_CONNECT_TIMEOUT_SEC, max(0.2, float(self.cfg.refiner.timeout_sec)))
                prewarm_dl = time.monotonic() + conn_t
                auth_target = self._resolve_endpoint_and_auth(
                    force_refresh=False,
                    is_cancelled=lambda: self._closed or self._close_cancel_token.is_cancelled(),
                    cancel_token=self._close_cancel_token,
                    timeout_sec=conn_t,
                    deadline=prewarm_dl,
                )
                self._sync_auth_identity(auth_target)
                rem_conn = prewarm_dl - time.monotonic()
                if self._closed or rem_conn <= 0.05:
                    return
                _, origin = _validate_request_url(auth_target.url)
                scheme, host, port, _, _ = origin
                assert port is not None
                conn, reused = self._acquire_conn(
                    scheme,
                    host,
                    port,
                    rem_conn,
                    allow_reuse=True,
                    conn_timeout=rem_conn,
                    io_deadline=prewarm_dl,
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
        session_uuid: str = "",
    ) -> dict[str, str]:
        hdrs: dict[str, str] = {
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
            "User-Agent": DEFAULT_USER_AGENT,
        }
        if auth_target.bearer_token:
            hdrs["Authorization"] = f"Bearer {auth_target.bearer_token}"
        # Compliant sticky-routing header only on official /v1/responses for ChatGPT OAuth;
        # pairs with prompt_cache_key to preserve ~94-99% prefix cache hits across turns.
        if (
            auth_target.is_chatgpt_oauth
            and session_uuid
            and _is_strict_official_openai_responses_url(auth_target.url)
        ):
            hdrs["session-id"] = session_uuid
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
        url: str = "",
        fast: bool | None = None,
    ) -> dict[str, Any]:
        # Keep role="developer" for leading context blocks so OpenAI /v1/responses
        # with store=false synchronously indexes prefix cache entries across turns.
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
        }
        # Only send prompt_cache_key to official https://api.openai.com/v1/responses so
        # local session identifiers are never leaked to custom third-party gateways.
        is_official_responses = _is_strict_official_openai_responses_url(url)
        if session_uuid and is_official_responses:
            payload["prompt_cache_key"] = session_uuid
        # Opt-in Fast mode (default False): only attach service_tier="priority" for
        # official OpenAI /v1/responses requests (chatgpt OAuth or official openai API).
        use_fast = (self.fast is True) if fast is None else (fast is True)
        if use_fast and self.provider_name in ("chatgpt", "openai") and is_official_responses:
            payload["service_tier"] = "priority"
        eff = (effort or "").strip().lower()
        if self.provider_name == "openrouter":
            or_eff = _resolve_openrouter_reasoning_effort(model, eff or "none")
            if or_eff is not None:
                payload["reasoning"] = {"effort": or_eff}
        elif eff in _CONCRETE_RESPONSES_EFFORTS:
            wire_eff = _resolve_openai_reasoning_effort(
                model, eff, allow_max=(self.provider_name not in ("openai", "chatgpt"))
            )
            if wire_eff is not None:
                payload["reasoning"] = {"effort": wire_eff}
        return payload

    def _execute_streaming_attempt(
        self,
        *,
        auth_target: _ResponsesAuthTarget,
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
        if _is_forbidden_chatgpt_backend_api_url(auth_target.url):
            raise _RefinerAttemptError(
                "refusing forbidden chatgpt.com/backend-api/* URL",
                retry_kind="never",
            )
        if self.transport is not None:
            init_ms = _ms(t_init_start, self.clock_fn) if measure_init else 0
            hdrs = self._build_headers(auth_target=auth_target, session_uuid=session_uuid)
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

                hdrs = self._build_headers(auth_target=auth_target, session_uuid=session_uuid)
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
                    and (
                        proxy_raw
                        or proxy_route is not None
                        or _is_sanitized_http_protocol_error(exc)
                    )
                ):
                    rkind = classify_transport_error(exc)
                    treason = classify_transport_reason(exc)
                    safe_msg = _redact_proxy_error_text(
                        sanitize_transport_exception_text(exc), proxy_raw, proxy_route
                    )
                    raise HttpTransportError(safe_msg, retry_kind=rkind, reason=treason) from None
                raise

        assert conn is not None and resp is not None
        proxy_raw = str(getattr(conn, "_avi_proxy_raw", "") or "")
        proxy_route = getattr(conn, "_avi_proxy_route", None)
        can_reuse = False
        try:
            if eff_cancelled() or bool(getattr(conn, "_aborted", False)):
                return "", _EMPTY_USAGE, init_ms

            status = int(getattr(resp, "status", None) or resp.getcode() or 200)
            resp_hdrs = {k.lower(): v for k, v in resp.headers.items()}
            if status != 200:
                err_body = resp.read(65536)
                if eff_cancelled() or bool(getattr(conn, "_aborted", False)):
                    return "", _EMPTY_USAGE, init_ms
                self._raise_non_200_error(status, resp_hdrs, err_body, secrets)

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
                and (
                    proxy_raw
                    or proxy_route is not None
                    or _is_sanitized_http_protocol_error(exc)
                )
            ):
                rkind = classify_transport_error(exc)
                treason = classify_transport_reason(exc)
                safe_msg = _redact_proxy_error_text(
                    sanitize_transport_exception_text(exc), proxy_raw, proxy_route
                )
                raise HttpTransportError(safe_msg, retry_kind=rkind, reason=treason) from None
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
            raw_code, raw_type = "", ""
            err_code, err_type, err_msg, classify_data = "", "", raw_text or f"status {status}", None
        else:
            err_dict, err_msg = _extract_responses_http_error(data, raw_text)
            raw_code = str(err_dict.get("code") or "")
            raw_type = str(err_dict.get("type") or "")
            classify_data = data if ("error" in data or not err_dict) else {**data, "error": err_dict}
            ext_code, ext_type, ext_msg = extract_http_error_fields(raw_text, classify_data)
            err_code = ext_code or raw_code.strip()
            err_type = ext_type or raw_type.strip()
            err_msg = err_msg or ext_msg

        _ = secrets
        rkind, rafter, is_conc = classify_http_failure(
            self.provider_name,
            status,
            headers,
            classify_data,
            non_json=non_json,
            api_code=err_code,
            api_msg=err_msg,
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
        sub_code = _extract_subscription_sharing_code(raw_code, raw_type)
        sub_sfx = _format_subscription_code_suffix(raw_code, raw_type)
        raise _RefinerAttemptError(
            f"{format_http_error_summary(status, cat)}{sub_sfx}",
            retry_kind=rkind,
            retry_after_sec=rafter,
            is_concurrency_limit=is_conc,
            http_status=status,
            error_code=sub_code or err_code,
            model_unsupported=model_unsup,
        )

    def _select_request_model(self) -> str:
        return self.cfg.refiner.effective_model(self.provider_name)

    def _derive_request_session_uuid(
        self,
        *,
        session_key: str,
        workspace_cwd: str,
        auth_target: _ResponsesAuthTarget,
    ) -> str:
        raw_key = session_key.strip() or (f"ws:{workspace_cwd}" if workspace_cwd else "")
        if auth_target.is_chatgpt_oauth and raw_key:
            scoped_key = f"chatgpt:{auth_target.account_sub}:{raw_key}"
            return _derive_session_uuid(scoped_key, self._default_session_uuid)
        return _derive_session_uuid(raw_key, self._default_session_uuid)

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
        recent_utterances: Sequence[RecentUtterance] = (),
        pinned_profile: str | None = None,
        expected_account_sub: str | None = None,
        allow_fast: bool = True,
    ) -> RefinerResult:
        _ = general_history_eviction_epoch
        effective_fast = self.fast is True and allow_fast is True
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

        turn = prepare_refiner_turn(
            self.cfg, clean_draft, session_key=session_key, tracker=tracker,
            fallback_context=fallback_context, mode=mode, workspace_cwd=workspace_cwd,
            vocabulary_hints=vocabulary_hints, unbound_prior_chunk=unbound_prior_chunk,
            tail_vocabulary=tail_vocabulary, recalled_vocabulary=recalled_vocabulary,
            general_history=general_history, recent_utterances=recent_utterances,
        )
        ctx_chunks, ctx_chars = turn.context_chunks, turn.context_chars
        instructions = turn.system_prompt
        if turn.mode != "general":
            instructions = f"{instructions}{GPT_ANTI_COMPRESSION_ADDENDUM}"
        tsec = effective_refiner_timeout_sec(self.cfg.refiner.timeout_sec, len(clean_draft))
        logical_deadline = t0 + tsec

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
                if self.clock_fn() >= logical_deadline:
                    return _fallback_result(
                        clean_draft, self.provider_name, model, t0, self.clock_fn, "asr_draft",
                        f"Refiner timed out waiting for prewarm (budget={tsec:.2f}s)",
                        context_chars=ctx_chars, context_chunks=ctx_chunks,
                    )
            self._prewarm_lock.release()

        # Pre-send OAuth refresh retries are budgeted separately (max 2) from inference
        # retries so post-wake DNS recovery does not starve inference; both are summed
        # into RefinerResult.retries for accurate latency diagnostics.
        max_auth_retries = min(2, max(0, int(self.cfg.refiner.max_retries)))
        auth_attempt_no = 0
        auth_retries_used = 0
        try:
            while True:
                rem_auth = logical_deadline - self.clock_fn()
                if rem_auth <= 0.02:
                    logger.warning(
                        "refiner_fallback target=asr_draft provider=%s model=%s stage=auth_pre_send attempt=%d retries=%d kind=transient status=- code=budget_timeout stop=budget elapsed_ms=%d",
                        _safe_refiner_log_provider(self.provider_name),
                        _safe_refiner_log_model(
                            model,
                            env=self.env,
                            cfg=self.cfg,
                            extra_secrets=self._extra_redaction_secrets(None),
                        ),
                        auth_attempt_no,
                        auth_retries_used,
                        _ms(t0, self.clock_fn),
                    )
                    return _fallback_result(
                        clean_draft, self.provider_name, model, t0, self.clock_fn, "asr_draft",
                        f"Refiner HTTP request timed out before send (budget={tsec:.2f}s)",
                        retries=auth_retries_used,
                        context_chars=ctx_chars, context_chunks=ctx_chunks,
                    )
                auth_attempt_no += 1
                auth_wall_dl = (time.monotonic() + rem_auth) if self.clock_fn is time.monotonic else None
                try:
                    auth_box = [
                        self._resolve_endpoint_and_auth(
                            force_refresh=False,
                            pinned_profile=pinned_profile or None,
                            expected_account_sub=expected_account_sub or None,
                            is_cancelled=eff_cancelled,
                            cancel_token=cancel_token,
                            timeout_sec=rem_auth,
                            deadline=auth_wall_dl,
                        )
                    ]
                    self._sync_auth_identity(auth_box[0])
                    break
                except OAuthTransientError as auth_exc:
                    if eff_cancelled():
                        return _fallback_result(
                            clean_draft, self.provider_name, model, t0, self.clock_fn, _cancel_kind(),
                            retries=auth_retries_used,
                            context_chars=ctx_chars, context_chunks=ctx_chunks,
                        )
                    if not auth_exc.retryable_pre_send or auth_retries_used >= max_auth_retries:
                        raise
                    next_attempt = auth_retries_used + 1
                    rem_wait = logical_deadline - self.clock_fn()
                    delay = compute_retry_delay("transient", next_attempt, rand_fn=self.rand_fn)
                    if rem_wait <= 0.05 or delay >= rem_wait - 0.02:
                        raise
                    logger.warning(
                        "refiner_retry_scheduled provider=%s model=%s stage=auth_pre_send attempt=%d retries=%d/%d kind=transient status=%s code=oauth_transient delay_ms=%d elapsed_ms=%d",
                        _safe_refiner_log_provider(self.provider_name),
                        _safe_refiner_log_model(
                            model,
                            env=self.env,
                            cfg=self.cfg,
                            extra_secrets=self._extra_redaction_secrets(None),
                        ),
                        auth_attempt_no,
                        next_attempt,
                        max_auth_retries,
                        _safe_refiner_log_status(getattr(auth_exc, "status_code", None)),
                        max(0, int(round(delay * 1000))),
                        _ms(t0, self.clock_fn),
                    )
                    sleep_cooperative(
                        delay,
                        sleep_fn=self.sleep_fn,
                        is_cancelled=eff_cancelled,
                        cancel_token=cancel_token,
                    )
                    if eff_cancelled():
                        return _fallback_result(
                            clean_draft, self.provider_name, model, t0, self.clock_fn, _cancel_kind(),
                            retries=auth_retries_used,
                            context_chars=ctx_chars, context_chunks=ctx_chunks,
                        )
                    if (logical_deadline - self.clock_fn()) <= 0.02:
                        raise
                    auth_retries_used = next_attempt
        except OAuthCancelledError:
            return _fallback_result(
                clean_draft, self.provider_name, model, t0, self.clock_fn, _cancel_kind(),
                retries=auth_retries_used,
                context_chars=ctx_chars, context_chunks=ctx_chunks,
            )
        except Exception as exc:
            if eff_cancelled():
                return _fallback_result(
                    clean_draft, self.provider_name, model, t0, self.clock_fn, _cancel_kind(),
                    retries=auth_retries_used,
                    context_chars=ctx_chars, context_chunks=ctx_chunks,
                )
            if isinstance(exc, OAuthTransientError):
                log_kind = "transient" if exc.retryable_pre_send else "never"
                log_code = "oauth_transient"
                log_stop = (
                    "non_retryable"
                    if not exc.retryable_pre_send
                    else ("retry_limit" if auth_retries_used >= max_auth_retries else "budget")
                )
            elif isinstance(exc, OAuthAuthRequiredError):
                log_kind = "never"
                log_code = _safe_refiner_log_code(getattr(exc, "code", "") or "auth_required")
                log_stop = "non_retryable"
            else:
                log_kind = "never"
                log_code = "oauth_refresh_failed"
                log_stop = "non_retryable"
            logger.warning(
                "refiner_fallback target=asr_draft provider=%s model=%s stage=auth_pre_send attempt=%d retries=%d kind=%s status=%s code=%s stop=%s elapsed_ms=%d",
                _safe_refiner_log_provider(self.provider_name),
                _safe_refiner_log_model(
                    model,
                    env=self.env,
                    cfg=self.cfg,
                    extra_secrets=self._extra_redaction_secrets(None),
                ),
                auth_attempt_no,
                auth_retries_used,
                log_kind,
                _safe_refiner_log_status(getattr(exc, "status_code", None)),
                log_code,
                log_stop,
                _ms(t0, self.clock_fn),
            )
            warn = redact_secrets(str(exc), self.env, cfg=self.cfg, extra_secrets=self._extra_redaction_secrets(None))
            return _fallback_result(
                clean_draft, self.provider_name, model, t0, self.clock_fn, "asr_draft", warn,
                retries=auth_retries_used,
                context_chars=ctx_chars, context_chunks=ctx_chunks,
            )

        session_uuid_box = [
            self._derive_request_session_uuid(
                session_key=session_key, workspace_cwd=workspace_cwd, auth_target=auth_box[0]
            )
        ]
        wire_fast_box = [False]

        def _encode_body(target: _ResponsesAuthTarget, req_model: str, sess_uuid: str) -> bytes:
            payload = self._build_payload(
                model=req_model,
                effort=eff,
                instructions=instructions,
                context_blocks=turn.context_blocks,
                final_block=turn.final_block,
                session_uuid=sess_uuid,
                url=target.url,
                fast=effective_fast,
            )
            wire_fast_box[0] = payload.get("service_tier") == "priority"
            return json.dumps(payload, ensure_ascii=False).encode("utf-8")

        body_box = [_encode_body(auth_box[0], model, session_uuid_box[0])]

        def _refresh_401(rem_budget: float | None = None) -> None:
            prev = auth_box[0]
            prof = prev.oauth_profile or "default"
            prev_sub = require_401_account_sub(
                profile=prof,
                account_sub=prev.account_sub,
                login_cmd=_format_auth_login_cmd(prof),
            )
            eff_rem = (
                float(rem_budget)
                if rem_budget is not None
                else max(0.0, logical_deadline - self.clock_fn())
            )
            if eff_rem <= 0.02:
                raise OAuthTransientError("OAuth token refresh exceeded remaining request budget.")
            refresh_dl = (time.monotonic() + eff_rem) if self.clock_fn is time.monotonic else None
            try:
                new_auth = self._resolve_endpoint_and_auth(
                    force_refresh=True,
                    rejected_access_token=prev.bearer_token,
                    pinned_profile=prev.oauth_profile or None,
                    expected_account_sub=prev_sub,
                    is_cancelled=eff_cancelled,
                    cancel_token=cancel_token,
                    timeout_sec=eff_rem,
                    deadline=refresh_dl,
                )
            except OAuthCancelledError as cancel_exc:
                raise OperationCancelled(_cancel_kind()) from cancel_exc
            if not is_fresh_401_token(
                profile=prev.oauth_profile or new_auth.oauth_profile,
                expected_sub=prev_sub,
                actual_sub=new_auth.account_sub,
                rejected_token=prev.bearer_token,
                access_token=new_auth.bearer_token,
            ):
                raise OAuthAuthRequiredError(
                    "ChatGPT OAuth refresh returned the same rejected access token; refusing retry.",
                    code="stale_access_token",
                    profile=prev.oauth_profile or new_auth.oauth_profile,
                )
            self._sync_auth_identity(new_auth)
            new_sess_uuid = self._derive_request_session_uuid(
                session_key=session_key, workspace_cwd=workspace_cwd, auth_target=new_auth
            )
            if new_sess_uuid != session_uuid_box[0] or new_auth.url != prev.url:
                session_uuid_box[0] = new_sess_uuid
                body_box[0] = _encode_body(new_auth, model, new_sess_uuid)
            auth_box[0] = new_auth

        res = _run_refiner_retry_loop(
            cfg=self.cfg,
            env=self.env,
            provider_name=self.provider_name,
            model=model,
            clean_draft=clean_draft,
            t0=t0,
            tsec=tsec,
            clock_fn=self.clock_fn,
            sleep_fn=self.sleep_fn,
            rand_fn=self.rand_fn,
            is_cancelled=eff_cancelled,
            pacer_key_fn=lambda: make_rate_pacer_key(
                self.provider_name,
                auth_box[0].url,
                auth_box[0].identity_key
                if auth_target_is_oauth(auth_box[0])
                else (auth_box[0].bearer_token or auth_box[0].identity_key),
            ),
            secrets_fn=lambda: self._extra_redaction_secrets(auth_box[0]),
            attempt_fn=lambda req_timeout, wall_dl, is_first: self._execute_streaming_attempt(
                auth_target=auth_box[0],
                session_uuid=session_uuid_box[0],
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
            context_chars=ctx_chars,
            context_chunks=ctx_chunks,
            prior_retries=auth_retries_used,
            used_prior_session=turn.used_prior_session,
            cancel_token=cancel_token,
            has_vocabulary_hints=turn.has_vocabulary_hints,
            has_personal_history=turn.has_personal_history,
            inline_hotwords_recent_utterances=turn.grounding_recent,
        )
        if not res.used_fallback and not res.draft_backfilled and wire_fast_box[0]:
            res = replace(res, used_fast=True)
        return res

    def probe_live_inference(
        self,
        *,
        target_model: str = "",
        timeout_sec: float = 30.0,
        auth_hint: str = "",
        auth_hint_fn: Callable[[str | None], str] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> tuple[str, int, str]:
        """Run a minimal official streaming ``/v1/responses`` probe (``stream=true, store=false``, 0 tools, no Fast)."""
        t0 = self.clock_fn()
        budget = max(0.05, float(timeout_sec))
        wall_dl = time.monotonic() + budget
        eff_model = (target_model or "").strip() or self._select_request_model()
        eff_effort = self.cfg.refiner.effective_effort(self.provider_name)
        eff_cancelled = lambda: (
            self._closed
            or (cancel_token is not None and cancel_token.is_cancelled())
            or time.monotonic() >= wall_dl
        )

        def _resolve_auth_hint(profile: str) -> str:
            prof = (profile or "").strip()
            if auth_hint_fn is not None:
                return auth_hint_fn(prof or None)
            if auth_hint:
                return auth_hint
            return f"run '{_format_auth_login_cmd(prof or 'default')}'"
        auth_target: _ResponsesAuthTarget | None = None
        try:
            auth_target = self._resolve_endpoint_and_auth(
                force_refresh=False,
                is_cancelled=eff_cancelled,
                cancel_token=cancel_token,
                timeout_sec=budget,
                deadline=wall_dl,
            )
            self._sync_auth_identity(auth_target)
            payload = self._build_payload(
                model=eff_model,
                effort=eff_effort,
                instructions="Reply with OK.",
                context_blocks=(),
                final_block="Reply OK",
                session_uuid="",
                url=auth_target.url,
                fast=False,
            )
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

            refreshed = False
            while True:
                rem = wall_dl - time.monotonic()
                if rem <= 0.02:
                    ms = _ms(t0, self.clock_fn)
                    return "FAIL", ms, f"FAIL ({ms}ms: {self.provider_name} ping timed out after {budget:.1f}s)"
                try:
                    out_txt, _, _ = self._execute_streaming_attempt(
                        auth_target=auth_target,
                        session_uuid="",
                        body_bytes=body_bytes,
                        req_timeout=rem,
                        wall_deadline=wall_dl,
                        secrets=self._extra_redaction_secrets(auth_target),
                        eff_cancelled=eff_cancelled,
                        measure_init=False,
                        t_init_start=t0,
                        allow_empty_output=False,
                        cancel_token=cancel_token,
                    )
                    ms = _ms(t0, self.clock_fn)
                    if not out_txt.strip():
                        return "FAIL", ms, f"FAIL ({ms}ms: empty /responses output for model '{eff_model}')"
                    return "OK", ms, f"OK ({ms}ms, live inference verified: model={eff_model})"
                except _RefinerAttemptError as err:
                    if err.http_status == 401 and auth_target.can_refresh_on_401 and not refreshed:
                        refreshed = True
                        prev = auth_target
                        prof = prev.oauth_profile or "default"
                        prev_sub = require_401_account_sub(
                            profile=prof,
                            account_sub=prev.account_sub,
                            login_cmd=_format_auth_login_cmd(prof),
                        )
                        rem_ref = wall_dl - time.monotonic()
                        if rem_ref <= 0.02:
                            ms = _ms(t0, self.clock_fn)
                            return (
                                "FAIL",
                                ms,
                                f"FAIL ({ms}ms: {self.provider_name} ping timed out after {budget:.1f}s)",
                            )
                        new_auth = self._resolve_endpoint_and_auth(
                            force_refresh=True,
                            rejected_access_token=prev.bearer_token,
                            pinned_profile=prev.oauth_profile or None,
                            expected_account_sub=prev_sub,
                            is_cancelled=eff_cancelled,
                            cancel_token=cancel_token,
                            timeout_sec=rem_ref,
                            deadline=wall_dl,
                        )
                        if not is_fresh_401_token(
                            profile=prev.oauth_profile or new_auth.oauth_profile,
                            expected_sub=prev_sub,
                            actual_sub=new_auth.account_sub,
                            rejected_token=prev.bearer_token,
                            access_token=new_auth.bearer_token,
                        ):
                            ms = _ms(t0, self.clock_fn)
                            hint_text = _resolve_auth_hint(prev.oauth_profile or new_auth.oauth_profile)
                            return (
                                "FAIL",
                                ms,
                                f"FAIL (HTTP 401 unauthorized, {ms}ms; {hint_text})",
                            )
                        auth_target = new_auth
                        self._sync_auth_identity(auth_target)
                        continue
                    ms = _ms(t0, self.clock_fn)
                    safe = redact_secrets(
                        str(err),
                        self.env,
                        cfg=self.cfg,
                        extra_secrets=self._extra_redaction_secrets(auth_target),
                    )[:180]
                    if err.http_status == 401 and auth_target.is_chatgpt_oauth:
                        hint_text = _resolve_auth_hint(auth_target.oauth_profile)
                        return (
                            "FAIL",
                            ms,
                            f"FAIL (HTTP 401 unauthorized, {ms}ms; {hint_text})",
                        )
                    if err.model_unsupported:
                        return (
                            "FAIL",
                            ms,
                            f"FAIL ({ms}ms: model '{eff_model}' rejected: {safe})",
                        )
                    return "FAIL", ms, f"FAIL ({ms}ms: {safe})"
        except OAuthAuthRequiredError as exc:
            ms = _ms(t0, self.clock_fn)
            safe = redact_secrets(
                str(exc),
                self.env,
                cfg=self.cfg,
                extra_secrets=self._extra_redaction_secrets(auth_target),
            )[:220]
            prof = (
                (auth_target.oauth_profile if auth_target is not None else "")
                or getattr(exc, "profile", "")
            )
            eff_hint = _resolve_auth_hint(prof)
            if eff_hint and eff_hint not in safe and "agent-voice-input auth login" not in safe:
                return "FAIL", ms, f"FAIL ({ms}ms: {safe}; {eff_hint})"
            return "FAIL", ms, f"FAIL ({ms}ms: {safe})"
        except OAuthCancelledError:
            ms = _ms(t0, self.clock_fn)
            return "FAIL", ms, f"FAIL ({ms}ms: {self.provider_name} ping cancelled/timed out)"
        except Exception as exc:
            ms = _ms(t0, self.clock_fn)
            if cancel_token is not None and cancel_token.is_cancelled() and cancel_token.reason == "timeout":
                return "FAIL", ms, f"FAIL ({ms}ms: {self.provider_name} ping timed out after {budget:.1f}s)"
            safe = redact_secrets(
                sanitize_transport_exception_text(exc),
                self.env,
                cfg=self.cfg,
                extra_secrets=self._extra_redaction_secrets(auth_target),
            )[:160]
            return "FAIL", ms, f"FAIL ({ms}ms: {safe})"

    def evict_connections(self) -> int:
        return self._pool.evict_all()

    def close(self) -> None:
        self._close_cancel_token.cancel("shutdown")
        with self._state_lock:
            self._closed = True
            active = list(self._active_conns)
            self._active_conns.clear()
            threads = list(self._prewarm_threads)
        for conn in active:
            self._shutdown_and_close_conn(conn)
        self._pool.close_all()
        deadline = time.monotonic() + 1.0
        for th in threads:
            if (rem := deadline - time.monotonic()) <= 0:
                break
            if th.is_alive() and th is not threading.current_thread():
                th.join(timeout=rem)


def auth_target_is_oauth(target: _ResponsesAuthTarget) -> bool:
    return bool(target.is_chatgpt_oauth)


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
            "FAIL (invalid refiner.base_url: chatgpt.com/backend-api/* is not supported; "
            "clear refiner.base_url or use refiner.provider = 'chatgpt' with 'agent-voice-input auth login')",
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
            target_model, eff, allow_max=(provider not in ("openai", "chatgpt"))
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
    raw_text = resp.text().strip()
    try:
        parsed = resp.json() if resp.body else {}
        non_json = not isinstance(parsed, Mapping)
        data: Mapping[str, Any] = parsed if isinstance(parsed, Mapping) else {}
    except ValueError:
        data, non_json = {}, True
    if resp.status in (401, 403):
        if resp.status == 403:
            p_code, p_type, p_msg = extract_http_error_fields(raw_text, data)
            if (
                classify_http_error_category(
                    resp.status,
                    non_json=non_json,
                    error_code=p_code,
                    error_type=p_type,
                    error_message=p_msg,
                )
                == "content_policy"
            ):
                excerpt = _sanitize_probe_excerpt(p_msg, env, cfg=cfg, extra_secrets=extra_secrets)
                sfx = f": {excerpt}" if excerpt else ""
                return "FAIL", ms, f"FAIL (HTTP 403 (content_policy), {ms}ms{sfx})"
        hint_sfx = f"; {auth_hint}" if auth_hint else ""
        return "FAIL", ms, f"FAIL (HTTP {resp.status} unauthorized, {ms}ms{hint_sfx})"
    resp_status_str = str(data.get("status") or "").strip().lower()
    if resp.status != 200 or non_json or data.get("error") or resp_status_str in ("failed", "incomplete"):
        if not non_json and resp_status_str == "incomplete":
            _, inc_saw_refusal = _extract_message_items_text(data.get("output"))
            if inc_saw_refusal:
                return (
                    "FAIL",
                    ms,
                    f"FAIL ({ms}ms: refiner output blocked by refusal for model '{target_model}')",
                )
            inc_det = data.get("incomplete_details")
            inc_reason = (
                str(inc_det.get("reason") or "").strip().lower()
                if isinstance(inc_det, Mapping)
                else ""
            )
            if inc_reason in ("content_filter", "safety"):
                return (
                    "FAIL",
                    ms,
                    f"FAIL ({ms}ms: Responses stream incomplete ({inc_reason}))",
                )
        err_dict, err_msg = _extract_responses_http_error(data, raw_text) if not non_json else ({}, raw_text)
        ext_code, ext_type, ext_msg = extract_http_error_fields(raw_text, data)
        err_code = str(err_dict.get("code") or ext_code or "").strip()
        err_type = str(ext_type or err_dict.get("type") or "").strip()
        eff_msg = err_msg or ext_msg
        excerpt = _sanitize_probe_excerpt(
            eff_msg or resp_status_str, env, cfg=cfg, extra_secrets=extra_secrets
        )
        err_cat = classify_http_error_category(
            resp.status,
            non_json=non_json,
            error_code=err_code,
            error_type=err_type,
            error_message=eff_msg,
        )
        if err_cat == "content_policy":
            sfx = f": {excerpt}" if excerpt else ""
            return "FAIL", ms, f"FAIL (HTTP {resp.status} (content_policy), {ms}ms{sfx})"
        is_model_err = (not non_json) and (
            err_cat == "model_not_found"
            or _is_codex_model_unsupported_text(
                resp.status, err_code, f"{err_code} {err_type} {eff_msg}"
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
        return "FAIL", ms, f"FAIL ({ms}ms: refiner output blocked by refusal for model '{target_model}')"
    final_txt = (
        out_text_direct.strip()
        if isinstance(out_text_direct, str) and out_text_direct.strip()
        else "\n".join(txts).strip()
    )
    if not final_txt:
        return "FAIL", ms, f"FAIL ({ms}ms: empty /responses output for model '{target_model}')"
    return "OK", ms, f"OK ({ms}ms, live inference verified: model={target_model})"
