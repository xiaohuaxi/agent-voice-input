"""Shared Stage 2 refiner types, prompt/context builders, retry loop, and base classes."""

from __future__ import annotations

from dataclasses import dataclass, replace
import http.client
import json
import logging
import os
import random
import re
import socket
import ssl
import subprocess
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import uuid

from . import _os_compat

from ._remote_probe import (
    PRIOR_SESSION_PREFIX,
    PRIOR_SESSION_SUFFIX,
    SESSION_REF_HEADER_BODY,
    SESSION_REF_SUFFIX,
    _neutralize_reserved_boundary_tags,
)
from .cancel import (
    CancelToken,
    OperationCancelled,
    combine_cancel_check as _combine_cancel_check,
    sleep_cooperative,
)
from .config import (
    Config,
    ProviderCredentials,
    is_forbidden_chatgpt_backend_api_url,
    is_openai_official_url,
    redact_secrets,
    resolve_credentials,
)
from .http_retry import (
    _RATE_PACER,
    compute_retry_delay,
    make_rate_pacer_key,
)
from .http_transport import (
    DEFAULT_CONNECT_TIMEOUT_SEC,
    HttpRequest,
    HttpResponse,
    HttpTransport,
    HttpTransportError,
    _is_loopback_url,
    classify_transport_error,
    make_urllib_http_transport,
    sanitize_transport_exception_text,
    urllib_http_transport,
)
from .inline_hotwords import (
    InlineHotwordParseResult,
    RecentUtterance,
    _escape_recent_dictation_text,
    _has_substantive_body,
    build_inline_hotwords_turn_suffix,
    has_bare_inline_hotword_ops_payload,
    strip_and_parse_inline_hotwords,
)
from .llm_common import (
    AsrContext,
    AsrResult,
    _TokenUsageTuple,
    _missing_key_hint,
    normalize_reference_block_body,
    strip_lenticular_artifacts,
)
from .prompts import (
    CODEX_NO_TOOLS_NOTE,
    REFINER_GENERAL_HISTORY_SYSTEM_PROMPT,
    REFINER_GENERAL_SYSTEM_PROMPT,
    REFINER_SYSTEM_PROMPT,
    REFINER_TASK_REMINDER,
    REFINER_TASK_REMINDER_INLINE,
    append_extra_instructions,
    append_inline_hotwords_addendum,
    strip_vocabulary_hints_echo,
)
from .session_ctx import SessionTracker

DEFAULT_REFINER_PROMPT = REFINER_SYSTEM_PROMPT
_REFINER_SESSION_UUID_NS = uuid.UUID("7f9c4e12-5a38-4b91-9e24-3c8a1d7f0b62")

logger = logging.getLogger(__name__)
# Idempotently attach a NullHandler on the package logger (without adding imports to __init__.py)
# so non-daemon CLI paths (e.g. `transcribe --json`) never emit raw WARNING lines via lastResort.
_PKG_LOGGER = logging.getLogger("agent_voice_input")
if not any(isinstance(h, logging.NullHandler) for h in _PKG_LOGGER.handlers):
    _PKG_LOGGER.addHandler(logging.NullHandler())

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_MODEL_DISPLAY_MAX_LEN = 80


def sanitize_model_display(
    raw: Any,
    *,
    redact_fn: Callable[[str], str] | None = None,
    max_len: int = _MODEL_DISPLAY_MAX_LEN,
) -> str:
    """Redact secrets, strip control characters, collapse whitespace, and cap length for model display."""
    txt = str(raw or "")
    if not txt:
        return ""
    clean_fn = redact_fn if redact_fn is not None else redact_secrets
    txt = clean_fn(txt)
    txt = _CONTROL_CHARS_RE.sub(" ", txt)
    txt = " ".join(txt.split())
    if max_len > 3 and len(txt) > max_len:
        return txt[: max_len - 3].rstrip() + "..."
    return txt[:max_len]


_SAFE_REFINER_LOG_PROVIDERS: frozenset[str] = frozenset(
    {
        "codex-cli",
        "chatgpt",
        "codex",
        "openai",
        "openrouter",
        "gemini",
        "agy",
        "deepseek",
        "dashscope",
        "volcengine",
        "groq",
        "siliconflow",
        "openai-compatible",
        "off",
    }
)
_SAFE_REFINER_LOG_CODES: frozenset[str] = frozenset(
    {
        # Local refiner / transport / CLI codes
        "budget_timeout",
        "protocol_echo",
        "transport_timeout",
        "transport_eof",
        "transport_error",
        "hard_timeout",
        "print_timeout",
        "exit",
        "no_result",
        "status",
        "protocol",
        "config",
        "empty",
        "rate_limit",
        "server_error",
        "auth",
        "billing",
        "model_not_found",
        "model_not_supported",
        "conversation",
        "tool",
        "tool_blocked",
        "denied",
        "payload_too_large",
        "missing_cli",
        "no_audio_model",
        "usage_limit",
        "oauth_refresh_failed",
        "oauth_transient",
        "auth_required",
        "stale_access_token",
        "policy",
        "filtered",
        "refusal",
        "max_tokens",
        "max_turn_requests",
        "cancelled",
        # Standard API short error codes (strict finite allowlist)
        "rate_limit_exceeded",
        "insufficient_quota",
        "billing_hard_limit_reached",
        "quota_exceeded",
        "context_length_exceeded",
        "invalid_api_key",
        "invalid_request_error",
        "authentication_error",
        "permission_denied",
        "not_found",
        "internal_error",
        "server_overloaded",
        "overloaded",
        "service_unavailable",
        "timeout",
        "bad_gateway",
        "gateway_timeout",
        "deadline_exceeded",
        "resource_exhausted",
        "content_policy_violation",
        "content_filter",
        "safety",
        "subscription_sharing_usage_limit_exceeded",
        "subscription_sharing_rate_limit_exceeded",
        "subscription_sharing_unsupported_capability",
        "subscription_sharing_invalid_request",
        "account_deactivated",
        "invalid_grant",
        "token_expired",
        "unauthorized",
        "forbidden",
    }
)
_SAFE_REFINER_LOG_KINDS: frozenset[str] = frozenset({"never", "transient", "rate_limit"})
_SAFE_REFINER_LOG_STOPS: frozenset[str] = frozenset(
    {"non_retryable", "retry_limit", "budget", "refresh_failed"}
)


def _safe_refiner_log_provider(provider: Any) -> str:
    tok = str(provider or "").strip().lower()
    return tok if tok in _SAFE_REFINER_LOG_PROVIDERS else "other"


def _safe_refiner_log_code(code: Any) -> str:
    tok = str(code or "").strip().lower()
    if not tok:
        return "-"
    return tok if tok in _SAFE_REFINER_LOG_CODES else "other"


def _safe_refiner_log_status(http_status: Any) -> str:
    if isinstance(http_status, int) and not isinstance(http_status, bool) and 100 <= http_status <= 599:
        return str(http_status)
    return "-"


def _safe_refiner_log_kind(retry_kind: Any) -> str:
    tok = str(retry_kind or "").strip().lower()
    return tok if tok in _SAFE_REFINER_LOG_KINDS else "other"


def _safe_refiner_log_stop(stop: Any) -> str:
    tok = str(stop or "").strip().lower()
    return tok if tok in _SAFE_REFINER_LOG_STOPS else "other"


_SAFE_REFINER_LOG_MODEL_RE = re.compile(r"^[A-Za-z0-9_./:@+-]{1,80}$")


def _safe_refiner_log_model(
    model: Any,
    *,
    env: Mapping[str, str],
    cfg: Config | None = None,
    extra_secrets: Sequence[str] = (),
) -> str:
    raw = str(model or "").strip()
    if not raw:
        return "-"
    redacted = redact_secrets(raw, env, cfg=cfg, extra_secrets=extra_secrets)
    if redacted != raw or not _SAFE_REFINER_LOG_MODEL_RE.fullmatch(redacted):
        return "other"
    return redacted


def _transport_error_code(exc: BaseException) -> str:
    """Classify low-level transport exceptions into deterministic allowlisted error codes."""
    if isinstance(exc, HttpTransportError):
        reason = (exc.reason or "").strip().lower()
        if "timeout" in reason or "timed_out" in reason:
            return "transport_timeout"
        if "eof" in reason or "closed" in reason or "incomplete" in reason or "reset" in reason:
            return "transport_eof"
        return "transport_error"
    cur: BaseException = exc
    if isinstance(cur, urllib.error.URLError) and isinstance(cur.reason, BaseException):
        cur = cur.reason
    if isinstance(cur, (TimeoutError, socket.timeout)):
        return "transport_timeout"
    if isinstance(
        cur,
        (
            EOFError,
            ssl.SSLEOFError,
            http.client.IncompleteRead,
            http.client.RemoteDisconnected,
            BrokenPipeError,
            ConnectionResetError,
        ),
    ):
        return "transport_eof"
    return "transport_error"


@dataclass(frozen=True)
class RefinerResult:
    text: str
    provider: str
    model: str
    latency_ms: int
    used_fallback: str = ""
    warning: str = ""
    retries: int = 0
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    init_ms: int = 0
    context_chars: int = 0
    context_chunks: int = 0
    audio_tokens: int | None = None
    used_prior_session: bool = False
    thought_chunks: int = 0
    thought_chars: int = 0
    draft_backfilled: bool = False
    inline_hotwords: InlineHotwordParseResult | None = None
    lock_wait_ms: int = 0
    used_fast: bool = False
    session_init_ms: int = 0


class _RefinerAttemptError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        retry_kind: str = "never",
        retry_after_sec: float | None = None,
        is_concurrency_limit: bool = False,
        http_status: int | None = None,
        error_code: str = "",
        model_unsupported: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_kind = retry_kind
        self.retry_after_sec = retry_after_sec
        self.is_concurrency_limit = is_concurrency_limit
        self.http_status = http_status
        self.error_code = error_code
        self.model_unsupported = model_unsupported


def _ms(t0: float, clock_fn: Callable[[], float] = time.monotonic) -> int:
    return max(0, int(round((clock_fn() - t0) * 1000)))


def _unpack(asr_input: AsrResult | str) -> tuple[str, bool]:
    return (
        (asr_input.text.strip(), asr_input.is_single_hop_refined)
        if isinstance(asr_input, AsrResult)
        else (str(asr_input).strip(), False)
    )


def _clean_model_out(
    text: str, fallback: str = "", *, strip_vocab_echo: bool = True
) -> tuple[str, bool]:
    cleaned = strip_lenticular_artifacts(text).strip()
    if (
        strip_vocab_echo
        and cleaned
        and "<vocabulary_hints" not in fallback.lower()
        and "</vocabulary_hints>" not in fallback.lower()
    ):
        cleaned = strip_vocabulary_hints_echo(cleaned).strip()
    if cleaned and "<asr_draft_to_clean>" not in fallback and "</asr_draft_to_clean>" not in fallback:
        if cleaned.startswith("<asr_draft_to_clean>"):
            cleaned = cleaned.removeprefix("<asr_draft_to_clean>").strip()
        if cleaned.endswith("</asr_draft_to_clean>"):
            cleaned = cleaned.removesuffix("</asr_draft_to_clean>").strip()
    if cleaned:
        return cleaned, False
    return strip_lenticular_artifacts(fallback).strip(), True


def _clean_out(text: str, fallback: str = "", *, strip_vocab_echo: bool = True) -> str:
    return _clean_model_out(text, fallback, strip_vocab_echo=strip_vocab_echo)[0]


_TASK_REMINDER_PHRASE_MARKERS: tuple[str, ...] = (
    "edit only the dictated draft inside",
    "zero deliberation: do not spend internal reasoning",
)
_TASK_REMINDER_PAIR_RE = re.compile(
    r"<task_reminder(?:\s[^>\n]*)?>.*?</task_reminder>",
    re.IGNORECASE | re.DOTALL,
)
_TASK_REMINDER_CLOSE_LINE_OR_TAIL_RE = re.compile(
    r"(?:^[ \t]*</task_reminder>[ \t\r]*$|</task_reminder>\s*$)",
    re.IGNORECASE | re.MULTILINE,
)
_PERSONAL_LOG_CLOSE_LINE_OR_TAIL_RE = re.compile(
    r"(?:^[ \t]*</personal_dictation_log>[ \t\r]*$|</personal_dictation_log>\s*$)",
    re.IGNORECASE | re.MULTILINE,
)
_PERSONAL_LOG_ENTRY_PREFIX_RE = re.compile(
    r"^\s*(\[\d{2}-\d{2} \d{2}:\d{2}(?: [^\]\n]{1,48})?\])\s+"
)
_RECENT_DICTATION_OPEN_RE = re.compile(
    r"<recent_dictation(?:[\s/>]|$)",
    re.IGNORECASE | re.MULTILINE,
)
_RECENT_DICTATION_CLOSE_RE = re.compile(
    r"</recent_dictation(?:\s*>|$)",
    re.IGNORECASE | re.MULTILINE,
)
_RECENT_DICTATION_ENTRY_PREFIX_RE = re.compile(
    r"^\s*(#[1-9]\s*(?:draft|final)\s*:)",
    re.IGNORECASE,
)
_PROTOCOL_HEADER_MARKERS: tuple[str, ...] = (
    "[read-only background log",
    "[read-only prior session reference",
    "[read-only personal dictation log",
    "[read-only recent dictation",
    "additional context terms (read-only):",
    "skills (spelling reference only):",
)
_PROTOCOL_BLOCK_OPEN_RE = re.compile(
    r"<(session_reference_log|prior_session_reference|personal_dictation_log|recent_dictation|workspace_git_status)"
    r"\b[^>\n]*\bread_only\s*=\s*['\"]true['\"][^>\n]*>",
    re.IGNORECASE,
)
_PROTOCOL_WHOLE_BLOCK_RE = re.compile(
    r"^\s*<(session_reference_log|prior_session_reference|personal_dictation_log|recent_dictation|workspace_git_status)"
    r"(?:\s[^>\n]*)?>.*</\1>\s*$",
    re.IGNORECASE | re.DOTALL,
)


_INLINE_HOTWORD_PROTOCOL_ECHO_ANCHORS: tuple[str, ...] = (
    "<personal_hotword_command_exception>",
    "</personal_hotword_command_exception>",
)


def _has_inline_hotword_protocol_echo_anchor(out_txt: str, clean_draft: str) -> bool:
    """Return True when output echoes an inline-hotword protocol anchor absent from the draft."""
    out_low = out_txt.lower()
    draft_low = clean_draft.lower()
    return any(
        anchor in out_low and anchor not in draft_low
        for anchor in _INLINE_HOTWORD_PROTOCOL_ECHO_ANCHORS
    )


def _is_protocol_block_echo(
    out_txt: str,
    clean_draft: str,
    *,
    has_personal_history: bool = False,
    strip_vocab_echo: bool = True,
    recent_utterances: Sequence[RecentUtterance] = (),
    check_inline_ops: bool = False,
) -> bool:
    """Return True when model output echoes internal ``<task_reminder>`` or protocol reference headers/blocks."""
    if not out_txt or not out_txt.strip():
        return False
    if check_inline_ops and has_bare_inline_hotword_ops_payload(out_txt, draft=clean_draft):
        return True
    out_low = out_txt.lower()
    draft_low = clean_draft.lower()
    for phrase in _TASK_REMINDER_PHRASE_MARKERS:
        if phrase in out_low and phrase not in draft_low:
            return True
    if _TASK_REMINDER_PAIR_RE.search(out_txt) and not _TASK_REMINDER_PAIR_RE.search(clean_draft):
        return True
    if _TASK_REMINDER_CLOSE_LINE_OR_TAIL_RE.search(out_txt) and "</task_reminder>" not in draft_low:
        return True
    if (
        _PERSONAL_LOG_CLOSE_LINE_OR_TAIL_RE.search(out_txt)
        and "</personal_dictation_log>" not in draft_low
    ):
        return True
    if _RECENT_DICTATION_OPEN_RE.search(out_txt) and "<recent_dictation" not in draft_low:
        return True
    if _RECENT_DICTATION_CLOSE_RE.search(out_txt) and "</recent_dictation" not in draft_low:
        return True
    if _has_inline_hotword_protocol_echo_anchor(out_txt, clean_draft):
        return True
    for marker in _PROTOCOL_HEADER_MARKERS:
        if marker in out_low and marker not in draft_low:
            return True
    draft_ro_tags = {m.group(1).lower() for m in _PROTOCOL_BLOCK_OPEN_RE.finditer(clean_draft)}
    for m in _PROTOCOL_BLOCK_OPEN_RE.finditer(out_txt):
        if m.group(1).lower() not in draft_ro_tags:
            return True
    if (m := _PROTOCOL_WHOLE_BLOCK_RE.match(out_txt)) and f"<{m.group(1).lower()}" not in draft_low:
        return True
    cleaned_out, backfilled = _clean_model_out(
        out_txt, clean_draft, strip_vocab_echo=strip_vocab_echo
    )
    if (
        not backfilled
        and "</personal_dictation_log>" not in draft_low
        and _PERSONAL_LOG_CLOSE_LINE_OR_TAIL_RE.search(cleaned_out)
    ):
        return True
    if has_personal_history and not backfilled:
        for line in cleaned_out.splitlines():
            if (m := _PERSONAL_LOG_ENTRY_PREFIX_RE.match(line)) and m.group(1).lower() not in draft_low:
                return True
    draft_norm_low = " ".join(draft_low.split())
    check_texts = (out_txt,) if backfilled else (out_txt, cleaned_out)
    for text_to_scan in check_texts:
        for line in text_to_scan.splitlines():
            if m := _RECENT_DICTATION_ENTRY_PREFIX_RE.match(line):
                prefix_low = " ".join(m.group(1).lower().split())
                if prefix_low not in draft_norm_low:
                    return True
    if recent_utterances:
        for idx, item in enumerate(recent_utterances, start=1):
            for kind_name, raw_field in (("draft", item.draft), ("final", item.final)):
                if raw_field:
                    escaped_field = _escape_recent_dictation_text(raw_field)
                    for cand_field in (raw_field.strip(), escaped_field):
                        if not cand_field:
                            continue
                        rec_line = f"#{idx} {kind_name}: {cand_field}".lower()
                        if rec_line in out_low and rec_line not in draft_low:
                            return True
    return False


_PROTOCOL_ECHO_PAIR_RE = re.compile(
    r"<(session_reference_log|prior_session_reference|personal_dictation_log|"
    r"recent_dictation|workspace_git_status|vocabulary_hints|task_reminder)"
    r"(?:\s[^>\n]*)?>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PROTOCOL_ECHO_STRAY_CLOSE_RE = re.compile(
    r"</(session_reference_log|prior_session_reference|personal_dictation_log|"
    r"recent_dictation|workspace_git_status|vocabulary_hints|task_reminder)\s*>",
    re.IGNORECASE,
)
_PROTOCOL_ECHO_DRAFT_TAG_RE = re.compile(
    r"</?asr_draft_to_clean(?:\s[^>\n]*)?>",
    re.IGNORECASE,
)


def _is_pure_protocol_block_echo(text: str, clean_draft: str = "") -> bool:
    """Return True when stripping echoed protocol blocks/empty shells leaves no extra body text."""
    cur = strip_lenticular_artifacts(text)
    draft_low = clean_draft.lower()
    has_echo = False

    def _strip_pair(m: re.Match[str]) -> str:
        nonlocal has_echo
        if f"<{m.group(1).lower()}" in draft_low:
            return m.group(0)
        has_echo = True
        return ""

    def _strip_close(m: re.Match[str]) -> str:
        nonlocal has_echo
        if f"</{m.group(1).lower()}" in draft_low:
            return m.group(0)
        has_echo = True
        return ""

    while True:
        nxt = _PROTOCOL_ECHO_PAIR_RE.sub(_strip_pair, cur)
        if nxt == cur:
            break
        cur = nxt
    cur = _PROTOCOL_ECHO_STRAY_CLOSE_RE.sub(_strip_close, cur)
    cur = _PROTOCOL_ECHO_DRAFT_TAG_RE.sub("", cur)
    return has_echo and not cur.strip()


def _fallback_result(
    clean_draft: str,
    provider_name: str,
    model: str,
    t0: float,
    clock_fn: Callable[[], float],
    fallback: str,
    warning: str = "",
    *,
    retries: int = 0,
    init_ms: int = 0,
    context_chars: int = 0,
    context_chunks: int = 0,
    used_prior_session: bool = False,
    lock_wait_ms: int = 0,
    session_init_ms: int = 0,
) -> RefinerResult:
    return RefinerResult(
        strip_lenticular_artifacts(clean_draft).strip(),
        provider_name,
        model,
        _ms(t0, clock_fn),
        fallback,
        warning,
        retries=retries,
        init_ms=init_ms,
        context_chars=context_chars,
        context_chunks=context_chunks,
        used_prior_session=used_prior_session,
        lock_wait_ms=max(0, int(lock_wait_ms)),
        used_fast=False,
        session_init_ms=max(0, int(session_init_ms)),
    )


def _resolve_refiner_api_key(
    cfg: Config,
    creds: ProviderCredentials,
    provider_name: str,
    url: str = "",
) -> str:
    explicit_env = cfg.refiner.api_key_env.strip()
    if explicit_env:
        if creds.refiner_custom is None or not creds.refiner_custom.value:
            raise RuntimeError(f"configured refiner.api_key_env {explicit_env!r} is not set or empty")
        return creds.refiner_custom.value
    item = creds.for_provider(provider_name)
    if item is not None and item.value:
        return item.value
    if provider_name == "openai-compatible" and url and _is_loopback_url(url):
        return ""
    raise RuntimeError(_missing_key_hint(provider_name, stage="refiner"))


_CODEX_MODEL_UNSUPPORTED_RE = re.compile(
    r"(?i)(?:model_not_found|model_not_supported"
    r"|\bmodel\b(?!\s+(?:parameter|param|value|argument|field|option|setting|config)\b)"
    r"[^:;\n]{0,80}?(?:does\s+not\s+exist|is\s+not\s+found|not\s+found"
    r"|is\s+not\s+supported|not\s+supported|is\s+unsupported|unsupported"
    r"|is\s+unavailable|unavailable|(?:do\s+not|don't)\s+have\s+access|no\s+access)"
    r"|(?:(?:do\s+not|don't)\s+have\s+access|no\s+access)\s+to\s+(?:the\s+)?model\b)"
)
_CODEX_PARAM_OR_CTX_ERR_RE = re.compile(
    r"(?i)\b(?:unsupported|invalid|unknown)\s+(?:\w+\s+)?(?:parameter|param|value|argument|field|option|header|setting|config)\b"
    r"|context_length_exceeded|maximum\s+context\s+length"
)


def _is_codex_model_unsupported_text(
    http_status: int | None, error_code: str, raw_msg: str
) -> bool:
    if http_status not in (400, 404, None):
        return False
    if error_code.strip().lower() in ("model_not_found", "model_not_supported"):
        return True
    if _CODEX_PARAM_OR_CTX_ERR_RE.search(raw_msg):
        return False
    return bool(_CODEX_MODEL_UNSUPPORTED_RE.search(raw_msg))


def _is_codex_model_unsupported_error(err: _RefinerAttemptError) -> bool:
    if err.http_status not in (400, 404, None):
        return False
    if err.model_unsupported is not None:
        return bool(err.model_unsupported)
    return _is_codex_model_unsupported_text(err.http_status, err.error_code, str(err))


def resolve_refiner_prompt(
    cfg: Config | None = None,
    *,
    mode: str = "agent",
    has_personal_history: bool = False,
    inline_hotwords_enabled: bool | None = None,
) -> str:
    if mode == "general":
        base = (
            REFINER_GENERAL_HISTORY_SYSTEM_PROMPT
            if has_personal_history
            else REFINER_GENERAL_SYSTEM_PROMPT
        )
    else:
        base = REFINER_SYSTEM_PROMPT
    extra = cfg.refiner.extra_instructions if cfg is not None else ()
    prompt = _compose_codex_instructions(append_extra_instructions(base, extra))
    if inline_hotwords_enabled is None:
        eff_inline = bool(cfg.hotwords.inline_commands) if cfg is not None else False
    else:
        eff_inline = bool(inline_hotwords_enabled)
    return append_inline_hotwords_addendum(prompt, enabled=eff_inline)


def _prepare_inline_hotwords_turn(
    cfg: Config,
    *,
    recent_utterances: Sequence[RecentUtterance] = (),
) -> tuple[str, tuple[RecentUtterance, ...]]:
    """Return ``(turn_suffix, injected_recent_utterances)`` for Stage 2 text refinement turns."""
    if not cfg.hotwords.inline_commands:
        return "", ()
    return build_inline_hotwords_turn_suffix(recent_utterances=recent_utterances)


def _compose_codex_instructions(sys_prompt: str) -> str:
    base = sys_prompt.strip()
    return base if "no tools available" in base.lower() else f"{base}{CODEX_NO_TOOLS_NOTE}"


def format_prior_session_reference_chunk(text: str) -> str:
    body = normalize_reference_block_body(text)
    if not body:
        return ""
    return f"{PRIOR_SESSION_PREFIX}{body}{PRIOR_SESSION_SUFFIX}"


def format_session_reference_chunk(text: str, *, index: int | None = None) -> str:
    body = normalize_reference_block_body(text)
    if not body:
        return ""
    idx_attr = f' chunk="{index}"' if index is not None else ""
    return f'<session_reference_log{idx_attr} read_only="true">\n{SESSION_REF_HEADER_BODY}{body}{SESSION_REF_SUFFIX}'


PERSONAL_DICTATION_LOG_OPEN = '<personal_dictation_log read_only="true">\n'
PERSONAL_DICTATION_HEADER_BODY = (
    "[READ-ONLY PERSONAL DICTATION LOG — Your own earlier standalone dictated messages "
    "(oldest -> newest; possibly unrelated topics or recipients). "
    "Spelling reference only; NEVER continue, merge, answer, or copy them.]\n"
)
PERSONAL_DICTATION_PREFIX = f"{PERSONAL_DICTATION_LOG_OPEN}{PERSONAL_DICTATION_HEADER_BODY}"
PERSONAL_DICTATION_SUFFIX = "\n</personal_dictation_log>"


def format_personal_dictation_chunk(text: str) -> str:
    """Wrap a pre-normalized personal dictation chunk in a read-only ``<personal_dictation_log>`` envelope.

    Intentionally avoids re-running global lenticular bracket pairing across entries so sealed
    prefix blocks and incremental AGY tail slices remain strictly prefix-monotonic.
    """
    body = (text or "").strip()
    if not body:
        return ""
    body = _neutralize_reserved_boundary_tags(body)
    return f"{PERSONAL_DICTATION_PREFIX}{body}{PERSONAL_DICTATION_SUFFIX}"


def format_workspace_git_block(git_context: str) -> str:
    if clean_git := normalize_reference_block_body(git_context):
        return f'<workspace_git_status read_only="true">\n{clean_git}\n</workspace_git_status>'
    return ""


def format_recalled_vocabulary_block(recalled_vocabulary: str) -> str:
    if clean_vocab := normalize_reference_block_body(recalled_vocabulary):
        return f'<vocabulary_hints read_only="true">\n{clean_vocab}\n</vocabulary_hints>'
    return ""


def build_final_refiner_block(
    draft_text: str,
    *,
    git_context: str = "",
    tail_vocabulary: str = "",
    recalled_vocabulary: str = "",
    inline_hotwords_suffix: str = "",
    inline_commands: bool = False,
) -> str:
    parts: list[str] = []
    ws_body = "\n\n".join(
        seg for seg in ((git_context or "").strip(), (tail_vocabulary or "").strip()) if seg
    )
    if git_blk := format_workspace_git_block(ws_body):
        parts.append(git_blk)
    if recalled_blk := format_recalled_vocabulary_block(recalled_vocabulary):
        parts.append(recalled_blk)
    parts.append(f"<asr_draft_to_clean>\n{draft_text.strip()}\n</asr_draft_to_clean>")
    parts.append(REFINER_TASK_REMINDER_INLINE if inline_commands else REFINER_TASK_REMINDER)
    out = "\n".join(parts)
    if inline_hotwords_suffix:
        out = f"{out}{inline_hotwords_suffix}"
    return out


def build_refiner_context_chunks(
    cfg: Config,
    *,
    session_key: str = "",
    tracker: SessionTracker | None = None,
    fallback_context: str = "",
    workspace_cwd: str = "",
    unbound_prior_chunk: str = "",
    allow_prior: bool | None = None,
    optional_deadline: float | None = None,
    cancel_token: Any = None,
) -> tuple[list[str], str]:
    max_chars = max(0, int(cfg.refiner.context_max_chars))
    include_git = bool(cfg.refiner.include_git_status)
    eff_allow_prior = (
        (cfg.refiner.cold_start_fallback or "auto").strip().lower() == "auto"
        and (True if allow_prior is None else bool(allow_prior))
    )
    prior_chunk = ""
    raw_chunks: list[str] = []
    git_ctx = ""
    has_bound_session = bool(getattr(tracker, "has_bound_session", False))
    if tracker is not None and (session_key or workspace_cwd or has_bound_session):
        ctx_kw: dict[str, Any] = {"max_chars": max_chars, "include_git_status": include_git}
        if workspace_cwd:
            ctx_kw["workspace_cwd"] = workspace_cwd
        if optional_deadline is not None or cancel_token is not None:
            ctx_kw["deadline"] = optional_deadline
            ctx_kw["cancel_token"] = cancel_token
        with_prior_fn = getattr(tracker, "get_refiner_context_with_prior", None)
        if callable(with_prior_fn):
            prior_chunk, raw_chunks, git_ctx = with_prior_fn(
                session_key, **ctx_kw, allow_prior=eff_allow_prior
            )
        else:
            raw_chunks, git_ctx = tracker.get_refiner_context(session_key, **ctx_kw)
    if (
        not prior_chunk
        and not session_key
        and not has_bound_session
        and eff_allow_prior
        and max_chars > 0
        and unbound_prior_chunk
    ):
        prior_chunk = unbound_prior_chunk
    if not prior_chunk and not raw_chunks and max_chars > 0 and fallback_context.strip():
        if not (tracker is not None and session_key and tracker.get_state(session_key) is not None):
            fb_trimmed = strip_lenticular_artifacts(fallback_context).strip()
            if len(fb_trimmed) > max_chars:
                fb_trimmed = fb_trimmed[-max_chars:]
            if fb_trimmed:
                raw_chunks = [fb_trimmed]
    blocks: list[str] = []
    if prior_chunk and (p_blk := format_prior_session_reference_chunk(prior_chunk)):
        blocks.append(p_blk)
    for chunk in raw_chunks:
        if f := format_session_reference_chunk(chunk):
            blocks.append(f)
    return blocks, git_ctx


def _is_vocab_hints_block(block: str) -> bool:
    return block.lstrip().startswith("<vocabulary_hints")


def _measure_session_context_blocks(context_blocks: Sequence[str]) -> tuple[int, int]:
    """Count session/dialogue reference blocks & chars, excluding static ``<vocabulary_hints>``."""
    sess_blocks = [b for b in context_blocks if not _is_vocab_hints_block(b)]
    return len(sess_blocks), sum(len(b) for b in sess_blocks)


def attach_single_hop_context(
    cfg: Config,
    base_ctx: AsrContext,
    *,
    tracker: SessionTracker | None = None,
    session_key: str = "",
    mode: str = "agent",
    workspace_cwd: str = "",
    vocabulary_hints: str = "",
    unbound_prior_chunk: str = "",
    allow_prior: bool | None = None,
    optional_deadline: float | None = None,
    cancel_token: Any = None,
    general_history: Sequence[str] = (),
    general_history_eviction_epoch: int = 0,
    general_app_bucket: str = "",
    origin_drifted: bool = False,
    isolate_session: bool = False,
    allow_fast: bool = True,
) -> AsrContext:
    eff_mode = (mode or "agent").strip().lower() or "agent"
    vocab_blk = vocabulary_hints.strip()
    if eff_mode == "general":
        gh_allowed = bool(
            cfg.refiner.general_history.enabled and not origin_drifted and not isolate_session
        )
        gh_tuple = (
            tuple(str(b) for b in general_history if str(b).strip())
            if gh_allowed
            else ()
        )
        return replace(
            base_ctx,
            git_status="",
            dialog_text="",
            context_blocks=(vocab_blk,) if vocab_blk else (),
            git_block="",
            mode="general",
            single_hop_prepared=True,
            dynamic_hotwords=(),
            builtin_hotwords=(),
            tail_vocabulary="",
            session_key="",
            general_history=gh_tuple,
            general_history_eviction_epoch=(int(general_history_eviction_epoch) if gh_allowed else 0),
            general_app_bucket=(
                general_app_bucket if (not origin_drifted and not isolate_session) else ""
            ),
            origin_drifted=bool(origin_drifted),
            isolate_session=bool(isolate_session),
            allow_fast=bool(allow_fast),
        )
    context_blocks, git_ctx = build_refiner_context_chunks(
        cfg,
        session_key=session_key,
        tracker=tracker,
        fallback_context=base_ctx.dialog_text,
        workspace_cwd=workspace_cwd,
        unbound_prior_chunk=unbound_prior_chunk,
        allow_prior=allow_prior,
        optional_deadline=optional_deadline,
        cancel_token=cancel_token,
    )
    if vocab_blk:
        context_blocks = [vocab_blk, *context_blocks]
    return replace(
        base_ctx,
        git_status="",
        dialog_text="",
        context_blocks=tuple(context_blocks),
        git_block=format_workspace_git_block(git_ctx),
        mode=eff_mode,
        single_hop_prepared=True,
        session_key="" if (origin_drifted or isolate_session) else session_key,
        general_history=(),
        general_history_eviction_epoch=0,
        general_app_bucket="",
        origin_drifted=bool(origin_drifted),
        isolate_session=bool(isolate_session),
        allow_fast=bool(allow_fast),
    )


def build_refiner_request_blocks(
    cfg: Config,
    clean_draft: str,
    *,
    session_key: str = "",
    tracker: SessionTracker | None = None,
    fallback_context: str = "",
    mode: str = "agent",
    workspace_cwd: str = "",
    vocabulary_hints: str = "",
    unbound_prior_chunk: str = "",
    tail_vocabulary: str = "",
    recalled_vocabulary: str = "",
    general_history: Sequence[str] = (),
    inline_hotwords_suffix: str = "",
    inline_commands: bool = False,
) -> tuple[list[str], str]:
    vocab_blk = vocabulary_hints.strip()
    if mode == "general":
        blocks = [vocab_blk] if vocab_blk else []
        if cfg.refiner.general_history.enabled and general_history:
            for chunk in general_history:
                if formatted := format_personal_dictation_chunk(chunk):
                    blocks.append(formatted)
        return blocks, build_final_refiner_block(
            clean_draft,
            git_context="",
            recalled_vocabulary=recalled_vocabulary,
            inline_hotwords_suffix=inline_hotwords_suffix,
            inline_commands=inline_commands,
        )
    context_blocks, git_ctx = build_refiner_context_chunks(
        cfg,
        session_key=session_key,
        tracker=tracker,
        fallback_context=fallback_context,
        workspace_cwd=workspace_cwd,
        unbound_prior_chunk=unbound_prior_chunk,
    )
    if vocab_blk:
        context_blocks = [vocab_blk, *context_blocks]
    return context_blocks, build_final_refiner_block(
        clean_draft,
        git_context=git_ctx,
        tail_vocabulary=tail_vocabulary,
        recalled_vocabulary=recalled_vocabulary,
        inline_hotwords_suffix=inline_hotwords_suffix,
        inline_commands=inline_commands,
    )


@dataclass(frozen=True)
class PreparedRefinerTurn:
    """Shared pre-serialization inputs and prompt metadata for a Stage 2 refiner turn."""

    mode: str
    inline_enabled: bool
    inline_suffix: str
    grounding_recent: tuple[RecentUtterance, ...]
    context_blocks: tuple[str, ...]
    final_block: str
    context_chunks: int
    context_chars: int
    used_prior_session: bool
    has_input_vocab: bool
    has_vocabulary_hints: bool
    has_personal_history: bool
    system_prompt: str


def prepare_refiner_turn(
    cfg: Config,
    clean_draft: str,
    *,
    session_key: str = "",
    tracker: SessionTracker | None = None,
    fallback_context: str = "",
    mode: str = "agent",
    workspace_cwd: str = "",
    vocabulary_hints: str = "",
    unbound_prior_chunk: str = "",
    tail_vocabulary: str = "",
    recalled_vocabulary: str = "",
    general_history: Sequence[str] = (),
    recent_utterances: Sequence[RecentUtterance] = (),
) -> PreparedRefinerTurn:
    """Normalize mode, build request blocks, measure context, and resolve base system prompt."""
    eff_mode = (mode or "agent").strip().lower() or "agent"
    inline_enabled = bool(cfg.hotwords.inline_commands)
    inline_suffix, grounding_recent = _prepare_inline_hotwords_turn(cfg, recent_utterances=recent_utterances)
    blocks_list, final_block = build_refiner_request_blocks(
        cfg, clean_draft, session_key=session_key, tracker=tracker,
        fallback_context=fallback_context, mode=eff_mode, workspace_cwd=workspace_cwd,
        vocabulary_hints=vocabulary_hints, unbound_prior_chunk=unbound_prior_chunk,
        tail_vocabulary=tail_vocabulary, recalled_vocabulary=recalled_vocabulary,
        general_history=general_history, inline_hotwords_suffix=inline_suffix,
        inline_commands=inline_enabled,
    )
    context_blocks = tuple(blocks_list)
    ctx_chunks, ctx_chars = _measure_session_context_blocks(context_blocks)
    has_personal = eff_mode == "general" and any(b.startswith(PERSONAL_DICTATION_PREFIX) for b in context_blocks)
    return PreparedRefinerTurn(
        mode=eff_mode,
        inline_enabled=inline_enabled,
        inline_suffix=inline_suffix,
        grounding_recent=grounding_recent,
        context_blocks=context_blocks,
        final_block=final_block,
        context_chunks=ctx_chunks,
        context_chars=ctx_chars,
        used_prior_session=any(b.startswith("<prior_session_reference") for b in context_blocks),
        has_input_vocab=bool(context_blocks and _is_vocab_hints_block(context_blocks[0])),
        has_vocabulary_hints=bool((vocabulary_hints or "").strip() or (recalled_vocabulary or "").strip()),
        has_personal_history=has_personal,
        system_prompt=resolve_refiner_prompt(
            cfg, mode=eff_mode, has_personal_history=has_personal, inline_hotwords_enabled=inline_enabled,
        ),
    )


def effective_refiner_timeout_sec(configured_sec: float, draft_chars: int) -> float:
    """Scale Stage 2 timeout for long transcripts (>600 chars) while preserving explicit short timeouts."""
    base = max(0.05, float(configured_sec))
    if draft_chars <= 600 or base < 10.0:
        return base
    return min(max(base, 240.0), base + (draft_chars - 600) * 0.04)


_is_forbidden_chatgpt_backend_api_url = is_forbidden_chatgpt_backend_api_url


def _is_strict_official_openai_responses_url(url: str) -> bool:
    """Return True only for exact official ``https://api.openai.com[:443]/v1/responses`` (no userinfo/query/fragment)."""
    return is_openai_official_url(url, allow_empty=False, require_responses_path=True)


def make_oauth_http_request_fn(
    env: Mapping[str, str] | None = None,
    *,
    cancel_token: CancelToken | None = None,
    deadline: float | None = None,
    transport: HttpTransport | None = None,
) -> Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, bytes]]:
    """Build an ``openai_oauth.HttpRequestFn`` backed by ``http_transport`` (honors ``.env`` proxy, deadline, CancelToken)."""
    from .openai_oauth import (
        OAuthCancelledError,
        OAuthTransientError,
        _HttpBodyTooLargeError,
        _MAX_HTTP_BODY_BYTES,
        _is_retryable_pre_send_network_error,
    )

    eff_transport = transport if transport is not None else make_urllib_http_transport(env)

    def _oauth_request(
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout_sec: float,
    ) -> tuple[int, bytes]:
        if cancel_token is not None and cancel_token.is_cancelled():
            raise OAuthCancelledError("OAuth operation cancelled.")
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or "unknown-host"
        req_timeout = max(0.01, float(timeout_sec))
        eff_deadline = deadline
        if eff_deadline is not None:
            rem = eff_deadline - time.monotonic()
            if rem <= 0:
                raise OAuthTransientError(f"OAuth request to {host} timed out.")
            req_timeout = max(0.01, min(req_timeout, rem))
        else:
            eff_deadline = time.monotonic() + req_timeout
        conn_timeout = min(DEFAULT_CONNECT_TIMEOUT_SEC, req_timeout)
        method_up = method.upper()
        is_post = method_up == "POST"
        req = HttpRequest(
            url=url,
            method=method_up,
            headers=headers,
            body=body or b"",
            timeout_sec=req_timeout,
            deadline=eff_deadline,
            connect_timeout_sec=conn_timeout,
            cancel_token=cancel_token,
            max_response_bytes=_MAX_HTTP_BODY_BYTES,
            preserve_success_on_cancel=is_post,
            allow_stale_retry=not is_post,
        )
        try:
            resp = eff_transport(req)
        except HttpTransportError as exc:
            if exc.body_too_large:
                raise _HttpBodyTooLargeError(
                    f"Response from {host} exceeded size limit.",
                    status_code=exc.status_code,
                ) from None
            if is_post and exc.status_code == 200:
                raise OAuthTransientError(
                    f"Network error contacting {host}: {exc}",
                    status_code=200,
                ) from None
            if (cancel_token is not None and cancel_token.is_cancelled()) or (
                "cancelled" in str(exc).lower()
            ):
                raise OAuthCancelledError("OAuth operation cancelled.") from None
            can_retry_pre_send = bool(
                exc.pre_send and exc.retry_kind == "transient" and exc.status_code is None
            )
            raise OAuthTransientError(
                f"Network error contacting {host}: {exc}",
                status_code=exc.status_code,
                retryable_pre_send=can_retry_pre_send,
            ) from None
        except Exception as exc:
            if cancel_token is not None and cancel_token.is_cancelled():
                raise OAuthCancelledError("OAuth operation cancelled.") from None
            raise OAuthTransientError(
                f"Network error contacting {host}: {type(exc).__name__}",
                retryable_pre_send=_is_retryable_pre_send_network_error(exc),
            ) from None
        if resp.status != 200 and cancel_token is not None and cancel_token.is_cancelled():
            raise OAuthCancelledError("OAuth operation cancelled.")
        return int(resp.status), bytes(resp.body)

    return _oauth_request


_PROBE_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_PROBE_CTRL_WS_RE = re.compile(r"[\r\n\t]+")
_PROBE_CTRL_OTHER_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]+")


def _sanitize_probe_excerpt(
    raw: str,
    env: Mapping[str, str],
    *,
    cfg: Config | None = None,
    extra_secrets: Sequence[str] = (),
    limit: int = 140,
) -> str:
    """Redact secrets and strip ANSI/control characters from probe error excerpts."""
    cleaned = _PROBE_ANSI_ESCAPE_RE.sub("", raw or "")
    cleaned = _PROBE_CTRL_WS_RE.sub(" ", cleaned)
    cleaned = _PROBE_CTRL_OTHER_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split())
    return redact_secrets(cleaned, env, cfg=cfg, extra_secrets=tuple(extra_secrets))[:limit]


def _derive_session_uuid(session_key: str, fallback_uuid: str) -> str:
    s = session_key.strip()
    return str(uuid.uuid5(_REFINER_SESSION_UUID_NS, s)) if s else fallback_uuid


def _cancel_fallback_kind(
    cancel_token: CancelToken | None,
    is_cancelled: Callable[[], bool] | None,
) -> str:
    if cancel_token is not None and cancel_token.is_cancelled():
        return cancel_token.reason or "cancelled"
    if is_cancelled is not None and is_cancelled():
        return "superseded"
    return ""


def _run_refiner_retry_loop(
    *,
    cfg: Config,
    env: Mapping[str, str],
    provider_name: str,
    model: str,
    clean_draft: str,
    t0: float,
    tsec: float,
    clock_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
    rand_fn: Callable[[], float],
    is_cancelled: Callable[[], bool] | None,
    pacer_key_fn: Callable[[], str],
    secrets_fn: Callable[[], Sequence[str]],
    attempt_fn: Callable[[float, float | None, bool], tuple[str, _TokenUsageTuple, int]],
    on_401_refresh: Callable[[float], None] | Callable[[], None] | None = None,
    model_fn: Callable[[], str] | None = None,
    context_chars: int = 0,
    context_chunks: int = 0,
    used_prior_session: bool = False,
    cancel_token: CancelToken | None = None,
    thought_stats_fn: Callable[[], tuple[int, int]] | None = None,
    has_vocabulary_hints: bool = False,
    has_personal_history: bool = False,
    inline_hotwords_recent_utterances: Sequence[RecentUtterance] = (),
    inline_hotwords_recent_fn: Callable[[], Sequence[RecentUtterance]] | None = None,
    prior_retries: int = 0,
) -> RefinerResult:
    deadline = t0 + tsec
    max_retries = max(0, int(cfg.refiner.max_retries))
    base_retries = max(0, int(prior_retries))
    attempt_no = 0
    retries_used = 0
    refreshed_401 = False
    first_attempt = True
    total_init_ms = 0
    eff_cancelled = _combine_cancel_check(is_cancelled, cancel_token)
    cancelled = (lambda: False) if eff_cancelled is None else eff_cancelled
    _cancel_kind = lambda: _cancel_fallback_kind(cancel_token, is_cancelled) or "superseded"
    _cur_model = (lambda: model) if model_fn is None else model_fn
    safe_prov = _safe_refiner_log_provider(provider_name)

    def _safe_mod(extra_secs: Sequence[str]) -> str:
        return _safe_refiner_log_model(_cur_model(), env=env, cfg=cfg, extra_secrets=extra_secs)

    def _fb(kind: str, warn: str = "") -> RefinerResult:
        return _fallback_result(
            clean_draft,
            provider_name,
            _cur_model(),
            t0,
            clock_fn,
            kind,
            warn,
            retries=base_retries + retries_used,
            init_ms=total_init_ms,
            context_chars=context_chars,
            context_chunks=context_chunks,
            used_prior_session=used_prior_session,
        )

    def _check_cancel() -> None:
        if cancel_token is not None:
            cancel_token.checkpoint()
        if cancelled():
            raise OperationCancelled(_cancel_kind())

    try:
        while True:
            _check_cancel()
            pacer_key = pacer_key_fn()
            secrets = secrets_fn()
            try:
                if clock_fn() > deadline:
                    raise _RefinerAttemptError(
                        f"Refiner HTTP request timed out before send (budget={tsec:.2f}s)",
                        retry_kind="transient",
                        error_code="budget_timeout",
                    )
                try:
                    with _RATE_PACER.guard(
                        pacer_key,
                        deadline=deadline,
                        clock_fn=clock_fn,
                        sleep_fn=sleep_fn,
                        is_cancelled=cancelled,
                        cancel_token=cancel_token,
                    ) as pacer_waited:
                        _check_cancel()
                        now_send = clock_fn()
                        if now_send > deadline:
                            raise _RefinerAttemptError(
                                f"Refiner HTTP request timed out before send (budget={tsec:.2f}s)",
                                retry_kind="transient",
                                error_code="budget_timeout",
                            )
                        raw_rem = deadline - now_send
                        # Deliberate exception: the first attempt intentionally receives the full
                        # remaining total budget (`tsec`) instead of a tighter per-attempt cap.
                        # Consequently, an attempt-1 turn `hard_timeout` that consumes the full
                        # total budget leaves `rem <= 0.02` (0 outer retries), whereas shorter
                        # per-step handshake / `thread/start` 5s `hard_timeout` failures still
                        # retry while budget remains. This avoids killing slow-but-valid utterances
                        # (e.g., `fast=false` or host swap jitter) and discarding warm thread caches.
                        # Re-evaluate only when ROADMAP.md live-evidence triggers are met.
                        req_timeout = (
                            tsec
                            if (retries_used == 0 and not pacer_waited and raw_rem >= tsec - 0.02)
                            else min(tsec, max(0.005, raw_rem))
                        )
                        wall_dl = deadline if clock_fn is time.monotonic else None
                        is_first = first_attempt
                        first_attempt = False
                        attempt_no += 1
                        out_txt, usage, step_init_ms = attempt_fn(req_timeout, wall_dl, is_first)
                        if is_first:
                            total_init_ms = step_init_ms
                except _RefinerAttemptError:
                    raise
                except Exception as exc:
                    rkind = classify_transport_error(exc)
                    raise _RefinerAttemptError(
                        sanitize_transport_exception_text(exc),
                        retry_kind=rkind,
                        error_code=_transport_error_code(exc),
                    ) from None

                _check_cancel()
                if clock_fn() > deadline + 1e-9:
                    raise _RefinerAttemptError(
                        f"Refiner HTTP response exceeded timeout budget ({tsec:.2f}s)",
                        retry_kind="transient",
                        error_code="budget_timeout",
                    )
                thought_chunks, thought_chars = (
                    thought_stats_fn() if thought_stats_fn is not None else (0, 0)
                )
                inline_res: InlineHotwordParseResult | None
                if _has_inline_hotword_protocol_echo_anchor(out_txt, clean_draft):
                    raise _RefinerAttemptError(
                        "refiner echoed protocol block",
                        retry_kind="never",
                        error_code="protocol_echo",
                    )
                if not cfg.hotwords.inline_commands:
                    if _is_protocol_block_echo(
                        out_txt,
                        clean_draft,
                        has_personal_history=has_personal_history,
                        strip_vocab_echo=has_vocabulary_hints,
                    ):
                        raise _RefinerAttemptError(
                            "refiner echoed protocol block",
                            retry_kind="never",
                            error_code="protocol_echo",
                        )
                    cleaned_out, draft_backfilled = _clean_model_out(
                        out_txt, clean_draft, strip_vocab_echo=has_vocabulary_hints
                    )
                    inline_res = None
                else:
                    eff_recent = (
                        inline_hotwords_recent_fn()
                        if inline_hotwords_recent_fn is not None
                        else inline_hotwords_recent_utterances
                    )
                    parse_res = strip_and_parse_inline_hotwords(
                        out_txt,
                        draft=clean_draft,
                        recent_utterances=eff_recent,
                        redact_fn=lambda s: redact_secrets(s, env, cfg=cfg, extra_secrets=secrets),
                    )
                    if parse_res.ops:
                        if parse_res.kind == "pure_command":
                            cleaned_out, draft_backfilled, inline_res = "", False, parse_res
                        elif _is_pure_protocol_block_echo(parse_res.clean_body, clean_draft):
                            raise _RefinerAttemptError(
                                "refiner echoed protocol block",
                                retry_kind="never",
                                error_code="protocol_echo",
                            )
                        else:
                            cleaned_body, body_empty = _clean_model_out(
                                parse_res.clean_body,
                                "",
                                strip_vocab_echo=(
                                    has_vocabulary_hints
                                    and "<vocabulary_hints" not in clean_draft.lower()
                                    and "</vocabulary_hints>" not in clean_draft.lower()
                                ),
                            )
                            if body_empty:
                                cleaned_out, draft_backfilled = "", False
                                inline_res = replace(parse_res, kind="pure_command", clean_body="")
                            elif _is_protocol_block_echo(
                                cleaned_body,
                                clean_draft,
                                has_personal_history=has_personal_history,
                                strip_vocab_echo=has_vocabulary_hints,
                                recent_utterances=eff_recent,
                                check_inline_ops=True,
                            ):
                                raise _RefinerAttemptError(
                                    "refiner echoed protocol block",
                                    retry_kind="never",
                                    error_code="protocol_echo",
                                )
                            else:
                                cleaned_out, draft_backfilled = cleaned_body, False
                                inline_res = (
                                    parse_res
                                    if cleaned_body == parse_res.clean_body
                                    else replace(parse_res, clean_body=cleaned_body)
                                )
                    else:
                        if parse_res.clean_body and _is_protocol_block_echo(
                            parse_res.clean_body,
                            clean_draft,
                            has_personal_history=has_personal_history,
                            strip_vocab_echo=has_vocabulary_hints,
                            recent_utterances=eff_recent,
                            check_inline_ops=True,
                        ):
                            raise _RefinerAttemptError(
                                "refiner echoed protocol block",
                                retry_kind="never",
                                error_code="protocol_echo",
                            )
                        cleaned_out, draft_backfilled = _clean_model_out(
                            parse_res.clean_body, clean_draft, strip_vocab_echo=has_vocabulary_hints
                        )
                        if (
                            parse_res.had_sentinel
                            and not draft_backfilled
                            and not _has_substantive_body(cleaned_out)
                        ):
                            cleaned_out, draft_backfilled = (
                                strip_lenticular_artifacts(clean_draft).strip(),
                                True,
                            )
                        inline_res = parse_res if parse_res.had_sentinel else None
                return RefinerResult(
                    cleaned_out,
                    provider_name,
                    _cur_model(),
                    _ms(t0, clock_fn),
                    retries=base_retries + retries_used,
                    input_tokens=usage[0],
                    cached_input_tokens=usage[1],
                    output_tokens=usage[2],
                    reasoning_tokens=usage[3],
                    init_ms=total_init_ms,
                    context_chars=context_chars,
                    context_chunks=context_chunks,
                    used_prior_session=used_prior_session,
                    thought_chunks=max(0, int(thought_chunks)),
                    thought_chars=max(0, int(thought_chars)),
                    draft_backfilled=draft_backfilled,
                    inline_hotwords=inline_res,
                )
            except _RefinerAttemptError as err:
                _check_cancel()
                if err.http_status == 401 and on_401_refresh is not None and not refreshed_401:
                    refreshed_401 = True
                    rem_401 = deadline - clock_fn()
                    if rem_401 <= 0.02:
                        # Unbounded retries= aligns with diag.jsonl refiner_retries (includes prior_retries);
                        # retries=k/max_retries below counts only retries within this loop.
                        logger.warning(
                            "refiner_fallback target=asr_draft provider=%s model=%s stage=refine attempt=%d retries=%d kind=%s status=%s code=%s stop=%s elapsed_ms=%d",
                            safe_prov,
                            _safe_mod(secrets),
                            attempt_no,
                            base_retries + retries_used,
                            _safe_refiner_log_kind(err.retry_kind),
                            _safe_refiner_log_status(err.http_status),
                            _safe_refiner_log_code(err.error_code),
                            "budget",
                            _ms(t0, clock_fn),
                        )
                        return _fb(
                            "asr_draft",
                            redact_secrets(str(err), env, cfg=cfg, extra_secrets=secrets),
                        )
                    try:
                        try:
                            on_401_refresh(rem_401)  # type: ignore[call-arg]
                        except TypeError as type_exc:
                            if "positional argument" not in str(type_exc):
                                raise
                            on_401_refresh()  # type: ignore[call-arg]
                        logger.info(
                            "refiner_auth_refreshed provider=%s model=%s stage=auth_401 attempt=%d status=401 elapsed_ms=%d",
                            safe_prov,
                            _safe_mod(secrets_fn()),
                            attempt_no,
                            _ms(t0, clock_fn),
                        )
                        continue
                    except OperationCancelled:
                        raise
                    except Exception as ref_exc:
                        _check_cancel()
                        ref_secrets = secrets_fn()
                        logger.warning(
                            "refiner_fallback target=asr_draft provider=%s model=%s stage=refine attempt=%d retries=%d kind=%s status=%s code=%s stop=%s elapsed_ms=%d",
                            safe_prov,
                            _safe_mod(ref_secrets),
                            attempt_no,
                            base_retries + retries_used,
                            _safe_refiner_log_kind(err.retry_kind),
                            "401",
                            "oauth_refresh_failed",
                            "refresh_failed",
                            _ms(t0, clock_fn),
                        )
                        safe_401 = redact_secrets(
                            f"{err}; refresh failed: {ref_exc}",
                            env,
                            cfg=cfg,
                            extra_secrets=ref_secrets,
                        )
                        return _fb("asr_draft", safe_401)

                now_err = clock_fn()
                if err.retry_kind == "rate_limit":
                    _RATE_PACER.note_rate_limit(
                        pacer_key,
                        now=now_err,
                        retry_after_sec=err.retry_after_sec,
                        is_concurrency=err.is_concurrency_limit,
                    )
                if err.retry_kind not in ("rate_limit", "transient"):
                    can_retry = False
                    stop_reason = "non_retryable"
                elif retries_used >= max_retries:
                    can_retry = False
                    stop_reason = "retry_limit"
                else:
                    can_retry = True
                    stop_reason = "budget"
                if can_retry:
                    rem = deadline - now_err
                    if rem <= 0.02 or (err.retry_after_sec is not None and err.retry_after_sec >= rem):
                        can_retry = False
                    else:
                        delay = compute_retry_delay(
                            err.retry_kind,
                            retries_used + 1,
                            retry_after_sec=err.retry_after_sec,
                            rand_fn=rand_fn,
                        )
                        if delay >= rem - 0.01:
                            can_retry = False
                        else:
                            # retries=k/max_retries counts only this loop's retries (never adding base_retries);
                            # refiner_fallback logs base_retries + retries_used to align with diag.jsonl refiner_retries.
                            logger.warning(
                                "refiner_retry_scheduled provider=%s model=%s stage=refine attempt=%d retries=%d/%d kind=%s status=%s code=%s delay_ms=%d elapsed_ms=%d",
                                safe_prov,
                                _safe_mod(secrets),
                                attempt_no,
                                retries_used + 1,
                                max_retries,
                                _safe_refiner_log_kind(err.retry_kind),
                                _safe_refiner_log_status(err.http_status),
                                _safe_refiner_log_code(err.error_code),
                                max(0, int(round(delay * 1000))),
                                _ms(t0, clock_fn),
                            )
                            sleep_cooperative(
                                delay,
                                sleep_fn=sleep_fn,
                                is_cancelled=cancelled,
                                cancel_token=cancel_token,
                            )
                            _check_cancel()
                            if (deadline - clock_fn()) <= 0:
                                can_retry = False
                _check_cancel()
                if not can_retry:
                    logger.warning(
                        "refiner_fallback target=asr_draft provider=%s model=%s stage=refine attempt=%d retries=%d kind=%s status=%s code=%s stop=%s elapsed_ms=%d",
                        safe_prov,
                        _safe_mod(secrets),
                        attempt_no,
                        base_retries + retries_used,
                        _safe_refiner_log_kind(err.retry_kind),
                        _safe_refiner_log_status(err.http_status),
                        _safe_refiner_log_code(err.error_code),
                        _safe_refiner_log_stop(stop_reason),
                        _ms(t0, clock_fn),
                    )
                    return _fb("asr_draft", redact_secrets(str(err), env, cfg=cfg, extra_secrets=secrets))
                retries_used += 1
    except OperationCancelled as cancel_exc:
        return _fb(cancel_exc.reason or _cancel_kind())


class BaseRefiner:
    provider_name: str = "off"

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
        allow_fast: bool = True,
    ) -> RefinerResult:
        raise NotImplementedError

    def prepare_session(self, session_key: str = "") -> None:
        pass

    def evict_connections(self) -> int:
        return 0

    def close(self) -> None:
        pass


class _HttpTransportRefiner(BaseRefiner):
    def __init__(
        self,
        cfg: Config,
        creds: ProviderCredentials | None = None,
        *,
        env: Mapping[str, str] | None = None,
        transport: HttpTransport | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        rand_fn: Callable[[], float] = random.random,
    ) -> None:
        self.cfg, self.env = cfg, (os.environ if env is None else env)
        self.creds = creds or resolve_credentials(cfg, self.env)
        self.transport = transport or (
            make_urllib_http_transport(self.env) if env is not None else urllib_http_transport
        )
        self.clock_fn, self.sleep_fn, self.rand_fn = clock_fn, sleep_fn, rand_fn

    def _send_http(
        self,
        *,
        model: str,
        clean_draft: str,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        secrets: Sequence[str],
        pacer_secret: str,
        t0: float,
        is_cancelled: Callable[[], bool] | None,
        cancel_token: CancelToken | None = None,
        parse_fn: Callable[[HttpResponse], tuple[str, _TokenUsageTuple]],
        context_chars: int,
        context_chunks: int,
        used_prior_session: bool = False,
        has_vocabulary_hints: bool = False,
        has_personal_history: bool = False,
        inline_hotwords_recent_utterances: Sequence[RecentUtterance] = (),
    ) -> RefinerResult:
        if is_forbidden_chatgpt_backend_api_url(url):
            return _fallback_result(
                clean_draft,
                self.provider_name,
                model,
                t0,
                self.clock_fn,
                "asr_draft",
                "refusing forbidden chatgpt.com/backend-api/* URL",
                context_chars=context_chars,
                context_chunks=context_chunks,
                used_prior_session=used_prior_session,
            )
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        tsec = effective_refiner_timeout_sec(self.cfg.refiner.timeout_sec, len(clean_draft))
        pacer_key = make_rate_pacer_key(self.provider_name, url, pacer_secret)

        def _attempt(req_timeout: float, wall_dl: float | None, _is_first: bool) -> tuple[str, _TokenUsageTuple, int]:
            resp = self.transport(
                HttpRequest(
                    url=url,
                    method="POST",
                    headers=headers,
                    body=body_bytes,
                    timeout_sec=req_timeout,
                    deadline=wall_dl,
                    cancel_token=cancel_token,
                )
            )
            if (cancel_token is not None and cancel_token.is_cancelled()) or (
                is_cancelled is not None and is_cancelled()
            ):
                raise _RefinerAttemptError("Refiner request cancelled", retry_kind="never")
            out_txt, usage = parse_fn(resp)
            return out_txt, usage, 0

        return _run_refiner_retry_loop(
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
            is_cancelled=is_cancelled,
            pacer_key_fn=lambda: pacer_key,
            secrets_fn=lambda: secrets,
            attempt_fn=_attempt,
            context_chars=context_chars,
            context_chunks=context_chunks,
            used_prior_session=used_prior_session,
            cancel_token=cancel_token,
            has_vocabulary_hints=has_vocabulary_hints,
            has_personal_history=has_personal_history,
            inline_hotwords_recent_utterances=inline_hotwords_recent_utterances,
        )


class NoopRefiner(BaseRefiner):
    provider_name = "off"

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
        allow_fast: bool = True,
    ) -> RefinerResult:
        _ = (recent_utterances, allow_fast)
        draft, single_hop = _unpack(asr_input)
        if single_hop and isinstance(asr_input, AsrResult):
            return RefinerResult(
                strip_lenticular_artifacts(draft).strip(),
                "off",
                "",
                0,
                "single_hop_passthrough",
                input_tokens=asr_input.input_tokens,
                cached_input_tokens=asr_input.cached_input_tokens,
                output_tokens=asr_input.output_tokens,
                reasoning_tokens=asr_input.reasoning_tokens,
                init_ms=asr_input.init_ms,
                context_chars=asr_input.context_chars,
                context_chunks=asr_input.context_chunks,
                audio_tokens=asr_input.audio_tokens,
                used_prior_session=asr_input.used_prior_session,
                thought_chunks=asr_input.thought_chunks,
                thought_chars=asr_input.thought_chars,
                lock_wait_ms=asr_input.lock_wait_ms,
                used_fast=bool(asr_input.used_fast),
                session_init_ms=max(0, int(asr_input.session_init_ms)),
            )
        return RefinerResult(
            strip_lenticular_artifacts(draft).strip(),
            "off",
            "",
            0,
            "single_hop_passthrough" if single_hop else "",
        )


_SESSION_REF_PREFIX = f'<session_reference_log read_only="true">\n{SESSION_REF_HEADER_BODY}'


def extract_appendable_ref_body(block: str) -> tuple[str, str] | None:
    """Extract ``(kind, body)`` for appendable ``<session_reference_log>`` or ``<personal_dictation_log>`` blocks."""
    for kind, prefix, suffix in (
        ("session", _SESSION_REF_PREFIX, SESSION_REF_SUFFIX),
        ("personal", PERSONAL_DICTATION_PREFIX, PERSONAL_DICTATION_SUFFIX),
    ):
        if (
            block.startswith(prefix)
            and block.endswith(suffix)
            and len(block) >= len(prefix) + len(suffix)
        ):
            return kind, block[len(prefix) : len(block) - len(suffix)]
    return None


def compute_context_delta(
    prev_blocks: tuple[str, ...], cur_blocks: Sequence[str]
) -> tuple[bool, list[str]]:
    """Return ``(can_resume, delta_blocks)`` for stateful incremental conversation continuation.

    Sealed prefix blocks (including any leading ``<vocabulary_hints>``,
    ``<prior_session_reference>``, and sealed chunks) must match byte-for-byte; only
    the previously sent trailing ``<session_reference_log>`` or ``<personal_dictation_log>``
    chunk may grow append-only at a newline boundary (plus any newly opened chunks after it).
    """
    prev_has_vocab = bool(prev_blocks and _is_vocab_hints_block(prev_blocks[0]))
    cur_has_vocab = bool(cur_blocks and _is_vocab_hints_block(cur_blocks[0]))
    if cur_has_vocab and not prev_has_vocab:
        return False, []
    n_prev = len(prev_blocks)
    if n_prev == 0:
        return True, list(cur_blocks)
    if len(cur_blocks) < n_prev:
        return False, []
    if tuple(cur_blocks[: n_prev - 1]) != prev_blocks[:-1]:
        return False, []

    prev_last = prev_blocks[-1]
    cur_same = cur_blocks[n_prev - 1]
    if cur_same == prev_last:
        return True, list(cur_blocks[n_prev:])

    prev_pair = extract_appendable_ref_body(prev_last)
    cur_pair = extract_appendable_ref_body(cur_same)
    if (
        prev_pair is None
        or cur_pair is None
        or prev_pair[0] != cur_pair[0]
        or not cur_pair[1].startswith(prev_pair[1])
    ):
        return False, []

    kind, prev_body = prev_pair
    cur_body = cur_pair[1]
    tail_added = cur_body[len(prev_body) :]
    if not tail_added.startswith("\n"):
        return False, []

    delta: list[str] = []
    formatted_tail = (
        format_session_reference_chunk(tail_added)
        if kind == "session"
        else format_personal_dictation_chunk(tail_added)
    )
    if formatted_tail:
        delta.append(formatted_tail)
    delta.extend(cur_blocks[n_prev:])
    return True, delta


def _agy_group_alive(target: Any) -> bool:
    return _os_compat.is_process_tree_alive(target)


is_process_group_alive = _agy_group_alive


def stop_process_group(
    target: _os_compat.ChildProcessTree | subprocess.Popen[str],
    *,
    fast: bool = False,
    close_stdin: Callable[[], bool] | None = None,
) -> None:
    """Stop a managed subprocess tree (or legacy bare ``Popen``) with staged escalation."""
    tree = (
        target
        if isinstance(target, _os_compat.ChildProcessTree)
        else _os_compat.ChildProcessTree(target)
    )
    proc = tree.proc
    try:
        if not fast and proc.poll() is None:
            eof_sent = False
            eff_close_stdin = close_stdin if close_stdin is not None else tree.close_stdin_fn
            if eff_close_stdin is not None:
                eof_sent = bool(eff_close_stdin())
            else:
                try:
                    if proc.stdin is not None and not proc.stdin.closed:
                        proc.stdin.close()
                    eof_sent = True
                except OSError:
                    eof_sent = False
            if eof_sent:
                grace_dl = time.monotonic() + _os_compat.process_tree_eof_grace_sec()
                while time.monotonic() < grace_dl:
                    if not tree.is_alive():
                        break
                    time.sleep(0.02)

        stages: tuple[tuple[str, float], ...] = (
            (("term", 0.15), ("kill", 1.0))
            if fast
            else (("int", 0.3), ("term", 0.5), ("kill", 1.0))
        )
        for action, wait_s in stages:
            if not tree.is_alive():
                break
            if action == "int":
                if not tree.interrupt():
                    continue
            elif action == "term":
                tree.terminate(hard=False)
            else:
                tree.terminate(hard=True)
            dl = time.monotonic() + wait_s
            while time.monotonic() < dl:
                if not tree.is_alive():
                    break
                time.sleep(0.02)
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:  # pragma: no cover - unkillable D-state process
            pass
    finally:
        tree.close()


def acquire_lock_until(
    lock: threading.Lock,
    deadline: float,
    clock_fn: Callable[[], float],
    is_aborted: Callable[[], bool],
) -> str:
    """Acquire ``lock`` within ``deadline``; returns ``""``, ``"timeout"``, or ``"cancelled"``."""
    while True:
        if is_aborted():
            return "cancelled"
        rem = deadline - clock_fn()
        if rem <= 0:
            return "timeout"
        if lock.acquire(timeout=min(0.05, max(0.0, rem))):
            if is_aborted():
                lock.release()
                return "cancelled"
            return ""
        if is_aborted():
            return "cancelled"
