"""HTTP failure classification, Retry-After backoff, and adaptive per-credential rate pacing."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import datetime
import email.utils
import hashlib
import json
import math
import random
import re
import threading
import time
from typing import Any, Callable, Iterator, Mapping
import urllib.parse

from .cancel import CancelToken, combine_cancel_check, sleep_cooperative


def _header_ci(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    if target in headers:
        return str(headers[target] or "").strip()
    for k, v in headers.items():
        if k.lower() == target:
            return str(v or "").strip()
    return ""


def parse_retry_after(
    headers: Mapping[str, str], *, now_epoch: float | None = None
) -> float | None:
    """Parse standard ``Retry-After`` (seconds or HTTP-date) or ``Retry-After-Ms`` header."""
    raw_ms = _header_ci(headers, "retry-after-ms")
    if raw_ms:
        try:
            ms_val = float(raw_ms)
            if math.isfinite(ms_val) and ms_val >= 0:
                return ms_val / 1000.0
        except ValueError:
            pass

    raw = _header_ci(headers, "retry-after")
    if not raw:
        return None
    try:
        sec_val = float(raw)
        if math.isfinite(sec_val) and sec_val >= 0:
            return sec_val
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        ref = time.time() if now_epoch is None else now_epoch
        return max(0.0, dt.timestamp() - ref)
    except Exception:
        return None


_NON_RETRYABLE_HTTP_STATUSES = frozenset({400, 401, 402, 403, 404, 405, 410, 413, 415, 422})

_EXPLICIT_INSUFFICIENT_QUOTA_TOKENS: tuple[str, ...] = (
    "insufficient_quota",
    "insufficient quota",
)
_EXPLICIT_INSUFFICIENT_BALANCE_TOKENS: tuple[str, ...] = (
    "insufficient_balance",
    "insufficient balance",
    "insufficient_credits",
    "insufficient credits",
    "insufficient credit",
    "insufficient funds",
    "out of credits",
    "credit balance is too low",
    "credit balance too low",
    "credit balance is low",
    "credit balance is zero",
    "credit balance exhausted",
    "credit balance has been exhausted",
    "low credit balance",
    "zero credit balance",
    "no credit balance",
    "payment_required",
    "payment required",
    "arrearage",
)
_EXPLICIT_QUOTA_EXHAUSTED_PROSE_TOKENS: tuple[str, ...] = (
    "exceeded your current quota",
)
_EXPLICIT_ZERO_LIMIT_RE = re.compile(r"\blimit\s*:\s*0(?!\d|\.\d)")
_RECOVERABLE_RATE_LIMIT_HINT_RE = re.compile(
    r"\b(?:rate[\s_-]?limit|requests?\s+per\s+(?:min(?:ute)?|sec(?:ond)?|hour|day)"
    r"|tokens?\s+per\s+(?:min(?:ute)?|sec(?:ond)?|hour|day)"
    r"|too\s+many\s+requests|please\s+retry\s+in|retry[\s_-]?after"
    r"|retry\s+in\s+\d+(?:\.\d+)?(?:\s*(?:ms|s|sec|secs|second|seconds|m|min|mins|minute|minutes))?)\b"
    r"|\blimit\s*:\s*[1-9]\d*\b"
)
_EXPLICIT_RATE_LIMIT_CODES: frozenset[str] = frozenset(
    {
        "rate_limit_exceeded",
        "rate_limit",
        "ratelimit",
        "too_many_requests",
        "rate_limit_error",
        "throttling",
    }
)


def _pick_error_code(code_val: Any, status_val: Any) -> str:
    code_s = "" if code_val is None or isinstance(code_val, bool) else str(code_val).strip()
    status_s = "" if status_val is None or isinstance(status_val, bool) else str(status_val).strip()
    if code_s and not code_s.isdigit():
        return code_s
    if status_s and not status_s.isdigit():
        return status_s
    return code_s or status_s


def extract_http_error_fields(
    raw_text: str = "",
    data: Mapping[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Extract ``(error_code, error_type, error_message)`` from a JSON mapping or plain-text body."""
    if isinstance(data, Mapping) and data:
        raw_err = data.get("error")
        if not raw_err:
            choices = data.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
                raw_err = choices[0].get("error")
        if isinstance(raw_err, Mapping):
            err_code = _pick_error_code(
                raw_err.get("code") if raw_err.get("code") is not None else data.get("code"),
                raw_err.get("status") if raw_err.get("status") is not None else data.get("status"),
            )
            raw_type = str(raw_err.get("type") or data.get("type") or "").strip()
            meta = raw_err.get("metadata")
            meta_type = (
                str(meta.get("error_type") or "").strip()
                if isinstance(meta, Mapping)
                else ""
            )
            if raw_type and meta_type and meta_type.lower() not in raw_type.lower().split():
                err_type = f"{raw_type} {meta_type}"
            else:
                err_type = raw_type or meta_type
            err_msg = str(
                raw_err.get("message")
                or raw_err.get("detail")
                or data.get("message")
                or ""
            ).strip()
            return err_code, err_type, err_msg
        err_code = _pick_error_code(data.get("code"), data.get("status"))
        err_type = str(data.get("type") or "").strip()
        if isinstance(raw_err, str) and raw_err.strip():
            err_msg = raw_err.strip()
        else:
            detail = data.get("detail")
            if isinstance(detail, Mapping):
                err_msg = str(detail.get("message") or detail.get("detail") or "").strip()
            elif isinstance(detail, str) and detail.strip():
                err_msg = detail.strip()
            else:
                raw_data = data.get("_data")
                err_msg = str(
                    data.get("message")
                    or (raw_data if isinstance(raw_data, str) else "")
                    or ""
                ).strip()
        if not err_msg and raw_err is not None and not isinstance(raw_err, bool):
            err_msg = str(raw_err).strip()
        return err_code, err_type, err_msg
    return "", "", str(raw_text or "").strip()


def _explicit_billing_exhaustion_category(
    error_message: str = "",
    *,
    error_code: str = "",
    error_type: str = "",
) -> str:
    """Return ``'insufficient_quota'`` / ``'insufficient_balance'`` for unambiguous exhaustion, else ``''``."""
    code_low = str(error_code or "").strip().lower()
    type_low = str(error_type or "").strip().lower()
    msg_low = str(error_message or "").strip().lower()
    combined = f"{code_low} {type_low} {msg_low}"
    if any(tok in combined for tok in _EXPLICIT_INSUFFICIENT_QUOTA_TOKENS) or (
        _EXPLICIT_ZERO_LIMIT_RE.search(combined) is not None
    ):
        return "insufficient_quota"
    if any(tok in combined for tok in _EXPLICIT_INSUFFICIENT_BALANCE_TOKENS):
        return "insufficient_balance"
    type_tokens = set(type_low.split())
    if (
        code_low in _EXPLICIT_RATE_LIMIT_CODES
        or bool(type_tokens & _EXPLICIT_RATE_LIMIT_CODES)
        or code_low == "resource_exhausted"
        or "resource_exhausted" in type_tokens
    ):
        return ""
    if any(tok in combined for tok in _EXPLICIT_QUOTA_EXHAUSTED_PROSE_TOKENS):
        if _RECOVERABLE_RATE_LIMIT_HINT_RE.search(combined) is None:
            return "insufficient_quota"
    return ""


def is_explicit_billing_exhaustion(
    error_message: str = "",
    *,
    error_code: str = "",
    error_type: str = "",
) -> bool:
    """Return True when structured fields or text unambiguously indicate exhausted balance/quota."""
    return bool(
        _explicit_billing_exhaustion_category(
            error_message,
            error_code=error_code,
            error_type=error_type,
        )
    )


def _has_explicit_billing_exhaustion(text: str) -> bool:
    return is_explicit_billing_exhaustion(text)


_POLICY_BLOCK_STRUCTURED_CODES: frozenset[str] = frozenset(
    {
        "content_policy_violation",
        "policy_violation",
        "content_policy",
        "content_filter",
        "moderation_blocked",
        "invalid_prompt",
        "datainspectionfailed",
        "contentinspectionfailed",
        "prohibited_content",
        "model_armor",
        "jailbreak",
        "safety_violation",
        "safety",
        "recitation",
        "blocklist",
        "spii",
        "image_safety",
        "image_prohibited_content",
        "image_recitation",
    }
)
_POLICY_BLOCK_EXACT_MSG_TOKENS: tuple[str, ...] = (
    "content_policy_violation",
    "policy_violation",
    "moderation_blocked",
    "datainspectionfailed",
    "contentinspectionfailed",
    "prohibited_content",
    "safety_violation",
)
_POLICY_BLOCK_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_POLICY_BLOCK_PROSE_RE = re.compile(
    r"(?:"
    r"\b(?:blocked|rejected|filtered|flagged|stopped|(?<!connection[\s_-])refused|disallowed|prohibited|triggered|violat(?:ed|es|ing))\b"
    r"[^.\n;]{0,48}\b(?:content[\s_-]?filter|content[\s_-]?policy|safety(?:\s+(?:system|filter|policy|settings|guidelines))?|moderation|usage\s+polic(?:y|ies)|model[\s_-]?armor|jailbreak)\b"
    r"|\b(?:content[\s_-]?filter|content[\s_-]?policy|safety\s+(?:system|filter|policy)|moderation|model[\s_-]?armor)\b"
    r"[^.\n;]{0,40}\b(?:blocked|rejected|filtered|flagged|triggered|violat(?:ed|es|ing)|(?<!connection[\s_-])refused)\b"
    r"|\b(?:violat(?:ed|es|ing)|breach(?:ed|es|ing)?)\b"
    r"[^.\n;]{0,36}\b(?:usage\s+polic(?:y|ies)|content\s+polic(?:y|ies)|safety\s+polic(?:y|ies)|content\s+management\s+policy)\b"
    r"|\b(?:jailbreak\s+(?:detected|attempt|blocked)|detected\s+jailbreak)\b"
    r"|\bmay\s+contain\s+inappropriate\s+content\b"
    r"|\bcontent\s+management\s+policy\b"
    r")"
)


def is_policy_block_http_error(
    error_message: str = "",
    *,
    error_code: str = "",
    error_type: str = "",
) -> bool:
    """Return True when HTTP/API error fields unambiguously signal policy/safety blocking."""
    code_low = str(error_code or "").strip().lower()
    type_low = str(error_type or "").strip().lower()
    if code_low or type_low:
        for tok in _POLICY_BLOCK_TOKEN_RE.findall(f"{code_low} {type_low}"):
            if tok in _POLICY_BLOCK_STRUCTURED_CODES:
                return True
    msg_low = str(error_message or "").strip().lower()
    if not msg_low:
        return False
    if any(tok in msg_low for tok in _POLICY_BLOCK_EXACT_MSG_TOKENS):
        return True
    return _POLICY_BLOCK_PROSE_RE.search(msg_low) is not None


_POLICY_GEMINI_BLOCKED_RE = re.compile(
    r"gemini generatecontent blocked \((?P<reason>[a-z0-9_]{1,32})\)"
)
_POLICY_OUTPUT_BLOCKED_RE = re.compile(
    r"(?:refiner output|chat/completions|multimodal-generation) blocked \((?P<reason>content_filter|safety)\)"
)
_POLICY_RESPONSES_INCOMPLETE_RE = re.compile(
    r"responses stream incomplete \((?P<reason>content_filter|safety)\)"
)
_POLICY_CODEX_REFUSED_RE = re.compile(
    r"\bcodex-cli refused(?!\s+(?:non-openai|non-empty|cross-account))\b"
)


def detect_policy_block_reason(text: str) -> str:
    """Return a short canonical, prose-free reason tag if ``text`` signals policy/safety blocking or model refusal."""
    low = str(text or "").strip().lower()
    if not low:
        return ""
    if "(content_policy)" in low:
        return "content_policy"
    if m := _POLICY_GEMINI_BLOCKED_RE.search(low):
        return f"gemini_blocked:{m.group('reason')}"
    if "gemini generatecontent blocked (" in low:
        return "gemini_blocked"
    if "gemini safety filter blocked" in low:
        return "gemini_safety_filter"
    if m := _POLICY_OUTPUT_BLOCKED_RE.search(low):
        return f"output_blocked:{m.group('reason')}"
    if m := _POLICY_RESPONSES_INCOMPLETE_RE.search(low):
        return f"responses_incomplete:{m.group('reason')}"
    if "blocked by refusal" in low:
        return "model_refusal"
    if "agy refused the refinement turn" in low or "stopreason=refusal" in low:
        return "agy_refusal"
    if "codex-cli blocked by policy" in low:
        return "codex_policy_block"
    if _POLICY_CODEX_REFUSED_RE.search(low) is not None:
        return "codex_refusal"
    if is_policy_block_http_error(low):
        return "content_policy"
    return ""


def _is_transient_http_status(status: int) -> bool:
    return status in (408, 425, 500, 502, 503, 504) or (520 <= status <= 529)


def _is_doubao_rate_limit(status: int, api_code: str, api_msg: str) -> tuple[bool, bool]:
    """Return ``(is_rate_limit, is_concurrency_limit)`` for Doubao AUC responses."""
    if api_code in ("45000131", "45000030"):
        return False, False
    low = api_msg.lower()
    if _has_explicit_billing_exhaustion(low) or any(
        perm in low
        for perm in (
            "lifetime",
            "package exhausted",
            "trial quota exhausted",
            "arrearage",
            "overdue",
        )
    ):
        return False, False
    is_conc = "concurrency" in low or "concurrent" in low
    if status == 429:
        return True, is_conc
    if any(
        pat in low
        for pat in (
            "quota exceeded for types: qps",
            "quota exceeded for types: concurrency",
            "qps limit",
            "exceeded qps",
            "qps exceeded",
            "concurrency limit",
            "concurrent limit",
            "too many requests",
            "rate limit",
            "ratelimit",
            "request too frequent",
            "too frequent",
        )
    ):
        return True, is_conc
    return False, False


def classify_http_failure(
    provider: str,
    status: int,
    headers: Mapping[str, str],
    data: Mapping[str, Any] | None = None,
    *,
    non_json: bool = False,
    api_code: str = "",
    api_msg: str = "",
) -> tuple[str, float | None, bool]:
    """Classify an HTTP/vendor failure into ``('rate_limit' | 'transient' | 'never', retry_after, is_conc)``."""
    prov = provider.strip().lower()
    retry_after = parse_retry_after(headers)

    if non_json:
        if is_explicit_billing_exhaustion(api_msg, error_code=api_code):
            return "never", None, False
        if is_policy_block_http_error(api_msg, error_code=api_code):
            return "never", None, False
        if status == 429:
            return "rate_limit", retry_after, False
        if status in _NON_RETRYABLE_HTTP_STATUSES:
            return "never", None, False
        if status == 200 or _is_transient_http_status(status):
            return "transient", retry_after, False
        return "never", None, False

    payload = data if isinstance(data, Mapping) else {}

    if prov == "doubao":
        if is_policy_block_http_error(api_msg, error_code=api_code):
            return "never", None, False
        is_rl, is_conc = _is_doubao_rate_limit(status, api_code, api_msg)
        if is_rl:
            return "rate_limit", retry_after, is_conc
        if api_code == "45000131":
            return "never", None, False
        if api_code == "55000031" or api_code.startswith("550"):
            return "transient", retry_after, False
        if _is_transient_http_status(status):
            return "transient", retry_after, False
        return "never", None, False

    if prov == "dashscope":
        if status == 402:
            return "never", None, False
        ext_code, ext_type, ext_msg = extract_http_error_fields(api_msg, payload)
        code_low = (api_code or ext_code).strip().lower()
        type_low = ext_type.strip().lower()
        msg_str = (api_msg or ext_msg).strip().lower()
        if is_policy_block_http_error(msg_str, error_code=code_low, error_type=type_low):
            return "never", None, False
        if is_explicit_billing_exhaustion(msg_str, error_code=code_low, error_type=type_low) or any(
            perm in code_low or perm in type_low or perm in msg_str
            for perm in ("arrearage", "allocationquota", "freetieronly", "invalidapikey")
        ):
            return "never", None, False
        is_conc = "concurrency" in code_low or "concurrency" in msg_str
        if (
            status == 429
            or code_low.startswith("throttling")
            or "rate_limit" in code_low
            or "ratelimit" in code_low
            or "rate_limit" in type_low
            or "ratelimit" in type_low
            or "throttl" in type_low
            or "requests rate limit" in msg_str
        ):
            return "rate_limit", retry_after, is_conc
        if (
            _is_transient_http_status(status)
            or code_low.startswith(("internalerror", "serviceunavailable", "modelunavailable"))
            or "system error" in msg_str
        ):
            return "transient", retry_after, False
        return "never", None, False

    if prov == "gemini":
        pf = payload.get("promptFeedback")
        if isinstance(pf, Mapping) and pf.get("blockReason"):
            return "never", None, False
        raw_err = payload.get("error")
        err_dict = raw_err if isinstance(raw_err, Mapping) else {}
        g_code = err_dict.get("code")
        ext_code, ext_type, ext_msg = extract_http_error_fields(api_msg, payload)
        g_status = (str(err_dict.get("status") or "").strip() or ext_code).upper()
        g_msg = (ext_msg or api_msg).lower()
        if status == 402 or g_code == 402:
            return "never", None, False
        if is_policy_block_http_error(g_msg, error_code=g_status, error_type=ext_type):
            return "never", None, False
        if g_status in (
            "INVALID_ARGUMENT",
            "PERMISSION_DENIED",
            "UNAUTHENTICATED",
            "NOT_FOUND",
            "FAILED_PRECONDITION",
        ):
            return "never", None, False
        if is_explicit_billing_exhaustion(g_msg, error_code=g_status, error_type=ext_type):
            return "never", None, False
        if status == 429 or g_code == 429 or g_status == "RESOURCE_EXHAUSTED":
            return "rate_limit", retry_after, ("concurrent" in g_msg)
        if (
            _is_transient_http_status(status)
            or g_code in (500, 502, 503, 504)
            or g_status in ("UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED")
        ):
            return "transient", retry_after, False
        return "never", None, False

    # OpenRouter / OpenAI / ChatGPT OAuth / Groq / SiliconFlow / Volcengine Ark / OpenAI-compatible
    raw_err = payload.get("error")
    choices = payload.get("choices")
    choice0 = (
        choices[0]
        if isinstance(choices, list) and choices and isinstance(choices[0], Mapping)
        else {}
    )
    if not raw_err and isinstance(choice0.get("error"), Mapping):
        raw_err = choice0.get("error")
    err_dict = raw_err if isinstance(raw_err, Mapping) else {}
    err_code = err_dict.get("code")
    ext_code, ext_type, ext_msg = extract_http_error_fields(api_msg, payload)
    err_code_low = (api_code or ext_code).strip().lower()
    err_type = ext_type.strip().lower()
    err_msg = (ext_msg or api_msg).lower()
    meta = err_dict.get("metadata")
    meta_type = str(meta.get("error_type") or "").strip().lower() if isinstance(meta, Mapping) else ""
    err_type_tokens = set(err_type.split())
    if meta_type:
        err_type_tokens.add(meta_type)
    finish_reason = str(choice0.get("finish_reason") or "").strip().lower()

    if status == 402 or err_code == 402:
        return "never", None, False
    if is_policy_block_http_error(err_msg, error_code=err_code_low, error_type=f"{err_type} {meta_type}"):
        return "never", None, False
    if err_code_low.startswith("subscription_sharing_") or any(
        tok.startswith("subscription_sharing_") for tok in err_type_tokens
    ):
        return "never", None, False
    if is_explicit_billing_exhaustion(err_msg, error_code=err_code_low, error_type=err_type):
        return "never", None, False
    if err_code in _NON_RETRYABLE_HTTP_STATUSES or bool(
        err_type_tokens
        & {
            "invalid_request_error",
            "authentication_error",
            "permission_error",
            "not_found_error",
        }
    ):
        return "never", None, False

    is_conc = "concurrency" in err_msg or "concurrent" in err_msg
    if (
        status == 429
        or err_code == 429
        or "rate_limit" in err_type
        or "rate_limit" in meta_type
        or "throttl" in err_type
        or str(err_code).lower() in ("rate_limit_exceeded", "server_overloaded")
    ):
        return "rate_limit", retry_after, is_conc

    if (
        _is_transient_http_status(status)
        or (isinstance(err_code, int) and _is_transient_http_status(err_code))
        or meta_type in ("provider_overloaded", "provider_unavailable", "server", "timeout")
        or bool(err_type_tokens & {"server_error", "internal_error", "service_unavailable", "timeout"})
        or (finish_reason == "error" and status == 200)
    ):
        return "transient", retry_after, False

    return "never", None, False


_DOUBAO_NON_ERROR_CODES = frozenset({"20000000", "20000001", "20000002", "20000003"})


def classify_http_response_rate_limit(
    provider: str,
    status: int,
    headers: Mapping[str, str],
    body: bytes,
) -> tuple[bool, float | None, bool]:
    """Detect confirmed HTTP/vendor rate-limit responses before releasing pacer serial locks."""
    prov = provider.strip().lower()
    api_code = ""
    api_msg = ""
    if prov == "doubao":
        api_code = _header_ci(headers, "x-api-status-code")
        api_msg = _header_ci(headers, "x-api-message")
        if status == 200 and api_code in _DOUBAO_NON_ERROR_CODES:
            return False, None, False
    elif status == 200:
        if not body:
            return False, None, False
        low_b = body.lower()
        if (
            b"error" not in low_b
            and b"throttl" not in low_b
            and b"resource_exhausted" not in low_b
            and b"rate_limit" not in low_b
        ):
            return False, None, False

    data: Mapping[str, Any] = {}
    non_json = False
    stripped = body.strip()
    decoded = ""
    if stripped:
        decoded = stripped.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(decoded)
            if isinstance(parsed, Mapping):
                data = parsed
            else:
                non_json = True
        except ValueError:
            non_json = True

    if prov == "doubao":
        hdr_obj = data.get("header") if isinstance(data.get("header"), Mapping) else {}
        if not api_code:
            api_code = str(hdr_obj.get("code") or data.get("code") or "").strip()
        if status == 200 and api_code in _DOUBAO_NON_ERROR_CODES:
            return False, None, False
        if status == 200 and not non_json and not api_code and isinstance(data.get("result"), Mapping):
            return False, None, False
        if not api_msg:
            api_msg = str(hdr_obj.get("message") or data.get("message") or "").strip()
            if not api_msg and stripped:
                api_msg = stripped[:512].decode("utf-8", errors="replace").strip()
        non_json = non_json and not api_code
    elif non_json and decoded and not api_msg:
        api_msg = decoded.strip()

    rkind, rafter, is_conc = classify_http_failure(
        prov,
        status,
        headers,
        data,
        non_json=non_json,
        api_code=api_code,
        api_msg=api_msg,
    )
    return rkind == "rate_limit", rafter, is_conc


_HTTP_CAT_PARAM_ERR_RE = re.compile(
    r"(?i)\b(?:unsupported|invalid|unknown)\s+(?:\w+\s+)?(?:parameter|param|value|argument|field|option|header|setting|config)\b"
)
_HTTP_CAT_MODEL_UNSUPPORTED_RE = re.compile(
    r"(?i)(?:model_not_found|model_not_supported|invalid_model|unknown_model|unsupported_model"
    r"|model_not_allowed|model_not_enabled|model_not_available|model_unavailable"
    r"|\b(?:invalid|unknown|unsupported|unavailable|unrecognized|disallowed|no\s+such)\s+(?:the\s+)?model\b"
    r"(?!\s+(?:parameter|param|value|argument|field|option|setting|config)\b)"
    r"|\bmodel\b(?!\s+(?:parameter|param|value|argument|field|option|setting|config)\b)"
    r"[^:;\n]{0,80}?(?:does\s+not\s+exist|is\s+not\s+found|not\s+found"
    r"|is\s+not\s+supported|not\s+supported|is\s+unsupported|unsupported"
    r"|is\s+invalid|is\s+unknown|is\s+unrecognized"
    r"|is\s+not\s+allowed|not\s+allowed|is\s+not\s+enabled|not\s+enabled"
    r"|is\s+not\s+available|not\s+available|is\s+unavailable|unavailable"
    r"|(?:do\s+not|don't)\s+have\s+access|no\s+access)"
    r"|(?:(?:do\s+not|don't)\s+have\s+access|no\s+access)\s+to\s+(?:the\s+)?model\b)"
)


def classify_http_error_category(
    status: int,
    *,
    non_json: bool = False,
    error_code: str = "",
    error_type: str = "",
    error_message: str = "",
    retry_kind: str = "",
) -> str:
    """Map an upstream HTTP/API failure to a bounded, prose-free diagnostic category."""
    if non_json:
        if status == 401:
            return "unauthorized"
        if status == 402:
            return "insufficient_balance"
        is_policy_nj = is_policy_block_http_error(
            error_message, error_code=error_code, error_type=error_type
        )
        if status == 403 and not is_policy_nj:
            return "forbidden"
        if status == 404:
            return "not_found"
        if status == 413:
            return "payload_too_large"
        if billing_cat := _explicit_billing_exhaustion_category(
            error_message, error_code=error_code, error_type=error_type
        ):
            return billing_cat
        if status == 429:
            return "rate_limited"
        if is_policy_nj:
            return "content_policy"
        if status in (408, 504):
            return "timeout"
        if status >= 500:
            return "server_error"
        return "non_json"

    code_low = str(error_code or "").strip().lower()
    type_low = str(error_type or "").strip().lower()
    type_tokens = set(type_low.split())
    msg_low = str(error_message or "").strip().lower()
    combined = f"{code_low} {type_low} {msg_low}"

    if (
        status == 401
        or code_low in ("invalid_api_key", "authentication_error", "unauthenticated", "invalidapikey")
        or "authentication_error" in type_tokens
    ):
        return "unauthorized"
    if "subscription_sharing_usage_limit_exceeded" in combined:
        return "quota_exceeded"
    if billing_cat := _explicit_billing_exhaustion_category(
        msg_low, error_code=code_low, error_type=type_low
    ):
        return billing_cat
    if status == 402:
        return "insufficient_balance"
    if code_low in _EXPLICIT_RATE_LIMIT_CODES or bool(type_tokens & _EXPLICIT_RATE_LIMIT_CODES):
        return "rate_limited"
    if any(
        tok in combined
        for tok in (
            "quota_exceeded",
            "allocationquota",
            "freetieronly",
        )
    ):
        return "quota_exceeded"
    if code_low in (
        "model_not_found",
        "model_not_supported",
        "invalid_model",
        "unknown_model",
        "unsupported_model",
        "model_not_allowed",
        "model_not_enabled",
        "model_not_available",
        "model_unavailable",
    ) or (
        status in (200, 400, 404)
        and not _HTTP_CAT_PARAM_ERR_RE.search(combined)
        and _HTTP_CAT_MODEL_UNSUPPORTED_RE.search(combined)
    ):
        return "model_not_found"
    is_sub_sharing = code_low.startswith("subscription_sharing_") or any(
        tok.startswith("subscription_sharing_") for tok in type_tokens
    )
    is_policy_block = is_policy_block_http_error(
        msg_low, error_code=code_low, error_type=type_low
    )
    if (
        (
            (
                status == 403
                or code_low in ("permission_denied", "forbidden")
                or "permission_error" in type_tokens
            )
            and not is_policy_block
        )
        or code_low in (
            "subscription_sharing_user_not_eligible",
            "subscription_sharing_invalid_user",
        )
        or bool(
            type_tokens
            & {
                "subscription_sharing_user_not_eligible",
                "subscription_sharing_invalid_user",
            }
        )
    ):
        return "forbidden"
    if code_low in (
        "subscription_sharing_route_not_supported",
        "subscription_sharing_unsupported_capability",
    ) or bool(
        type_tokens
        & {
            "subscription_sharing_route_not_supported",
            "subscription_sharing_unsupported_capability",
        }
    ):
        return "bad_request"
    if is_sub_sharing:
        if "usage_limit" in combined or "quota" in combined:
            return "quota_exceeded"
        if status == 400:
            return "bad_request"
        return "forbidden"
    if (
        status == 429
        or retry_kind == "rate_limit"
        or any(
            tok in combined
            for tok in (
                "rate_limit",
                "ratelimit",
                "throttling",
                "resource_exhausted",
                "too_many_requests",
                "too many requests",
            )
        )
    ):
        return "rate_limited"
    if is_policy_block:
        return "content_policy"
    if any(
        tok in combined
        for tok in ("context_length_exceeded", "maximum context length", "token limit")
    ):
        return "context_length_exceeded"
    if status == 413:
        return "payload_too_large"
    if status == 404 or code_low == "not_found" or "not_found_error" in type_tokens:
        return "not_found"
    if (
        status == 400
        or code_low in ("invalid_request_error", "invalid_argument", "bad_request")
        or "invalid_request_error" in type_tokens
    ):
        return "bad_request"
    if (
        status in (408, 504)
        or code_low in ("deadline_exceeded", "timeout")
        or "timeout" in type_tokens
    ):
        return "timeout"
    if (
        status >= 500
        or code_low
        in ("internal", "unavailable", "server_error", "internal_error", "service_unavailable")
        or bool(type_tokens & {"server_error", "internal_error", "service_unavailable"})
        or retry_kind == "transient"
    ):
        return "server_error"
    return "upstream_error"


def format_http_error_summary(status: int, category: str, *, prefix: str = "") -> str:
    """Format a prose-free diagnostic HTTP failure summary ``[prefix ]HTTP <status> (<category>)``."""
    lead = f"{prefix.strip()} " if prefix and prefix.strip() else ""
    return f"{lead}HTTP {status} ({category})"


RATE_LIMIT_MIN_MAX_RETRIES: int = 5


def effective_max_retries_for_error(max_retries: int, retry_kind: str) -> int:
    """Return effective retry cap for ``retry_kind`` while strictly honoring ``max_retries == 0``."""
    base = max(0, int(max_retries))
    if base <= 0:
        return 0
    if retry_kind == "rate_limit":
        return max(base, RATE_LIMIT_MIN_MAX_RETRIES)
    return base


def compute_retry_delay(
    retry_kind: str,
    retry_index: int,
    *,
    retry_after_sec: float | None = None,
    rand_fn: Callable[[], float] = random.random,
) -> float:
    """Compute equal-jitter backoff delay for 1-based ``retry_index`` honoring ``Retry-After``."""
    idx = max(1, int(retry_index))
    u = max(0.0, min(1.0, float(rand_fn())))
    if retry_kind == "rate_limit":
        cap = min(8.0, float(2**idx))
    else:
        cap = min(2.0, 0.25 * float(2 ** (idx - 1)))
    jittered = cap * (0.5 + 0.5 * u)
    if retry_after_sec is not None and retry_after_sec > 0:
        return max(jittered, float(retry_after_sec))
    return jittered


@dataclass
class _PacerBucket:
    next_allowed_at: float = 0.0
    blocked_until: float = 0.0
    cooldown_until: float = 0.0
    serialize_until: float = 0.0
    min_interval_sec: float = 0.55
    inflight_lock: threading.Lock = field(default_factory=threading.Lock)


class _ProviderRatePacer:
    """Lightweight per-credential request pacer activated ONLY after a real rate-limit event."""

    DEFAULT_MIN_INTERVAL_SEC = 0.55
    MAX_ADAPTIVE_MIN_INTERVAL_SEC = 2.0
    DEFAULT_COOLDOWN_SEC = 60.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, _PacerBucket] = {}

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()

    def note_rate_limit(
        self,
        key: str,
        *,
        now: float,
        retry_after_sec: float | None = None,
        is_concurrency: bool = False,
        min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC,
        cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
    ) -> None:
        if not key:
            return
        del is_concurrency  # Any HTTP 429 / rate_limit serializes during cooldown to prevent chunk collision.
        with self._lock:
            b = self._buckets.get(key)
            was_cooling = b is not None and now < max(b.cooldown_until, b.serialize_until)
            if b is None:
                b = _PacerBucket()
                self._buckets[key] = b
            if was_cooling:
                base_interval = min(
                    self.MAX_ADAPTIVE_MIN_INTERVAL_SEC,
                    max(float(min_interval_sec), b.min_interval_sec * 1.5),
                )
            else:
                base_interval = float(min_interval_sec)
            if retry_after_sec is not None and retry_after_sec > 0:
                base_interval = max(
                    base_interval,
                    min(float(retry_after_sec), self.MAX_ADAPTIVE_MIN_INTERVAL_SEC),
                )
            b.min_interval_sec = base_interval
            floor_wait = (
                max(b.min_interval_sec, float(retry_after_sec))
                if (retry_after_sec is not None and retry_after_sec > 0)
                else b.min_interval_sec
            )
            b.blocked_until = max(b.blocked_until, now + floor_wait)
            b.next_allowed_at = max(b.next_allowed_at, b.blocked_until)
            cd_until = max(now + float(cooldown_sec), b.next_allowed_at)
            b.cooldown_until = max(b.cooldown_until, cd_until)
            b.serialize_until = max(b.serialize_until, cd_until)

    @contextlib.contextmanager
    def guard(
        self,
        key: str,
        *,
        deadline: float | None,
        clock_fn: Callable[[], float],
        sleep_fn: Callable[[float], None],
        is_cancelled: Callable[[], bool] | None = None,
        cancel_token: CancelToken | None = None,
    ) -> Iterator[bool]:
        if not key:
            yield False
            return
        eff_cancelled = combine_cancel_check(is_cancelled, cancel_token)
        now = clock_fn()
        with self._lock:
            b = self._buckets.get(key)
            if b is None or (now >= b.cooldown_until and now >= b.serialize_until):
                b = None
            else:
                need_serial = now < b.serialize_until
                inflight_lock = b.inflight_lock
        if b is None:
            yield False
            return

        acquired_serial = False
        waited = False
        if need_serial:
            t_lock = clock_fn()
            if eff_cancelled is not None or (deadline is not None and clock_fn is time.monotonic):
                while True:
                    if eff_cancelled is not None and eff_cancelled():
                        yield False
                        return
                    if deadline is not None and clock_fn is time.monotonic:
                        rem_lock = deadline - clock_fn()
                        if rem_lock <= 0:
                            raise TimeoutError("rate-limit concurrency queue exceeded timeout budget")
                        step_to = min(0.05, rem_lock) if eff_cancelled is not None else max(0.005, rem_lock)
                    else:
                        step_to = 0.05
                    if inflight_lock.acquire(timeout=max(0.002, step_to)):
                        acquired_serial = True
                        break
                    if deadline is not None and clock_fn is time.monotonic and (deadline - clock_fn()) <= 0:
                        raise TimeoutError("rate-limit concurrency queue exceeded timeout budget")
            else:
                inflight_lock.acquire()
                acquired_serial = True
            waited = (clock_fn() - t_lock) > 0.001

        try:
            with self._lock:
                now2 = clock_fn()
                if now2 < b.cooldown_until:
                    slot_at = max(now2, b.next_allowed_at, b.blocked_until)
                    if deadline is not None and slot_at >= deadline:
                        raise TimeoutError("rate-limit pacing exceeded remaining timeout budget")
                    b.next_allowed_at = slot_at + b.min_interval_sec
                    wait_sec = max(0.0, slot_at - now2)
                    waited_until = slot_at
                else:
                    wait_sec = 0.0
                    waited_until = now2
            while wait_sec > 0:
                waited = True
                sleep_cooperative(
                    wait_sec,
                    sleep_fn=sleep_fn,
                    is_cancelled=eff_cancelled,
                    cancel_token=cancel_token,
                )
                if eff_cancelled is not None and eff_cancelled():
                    break
                with self._lock:
                    now_after = clock_fn()
                    if b.blocked_until > waited_until and b.blocked_until > now_after:
                        target_at = b.blocked_until
                        if deadline is not None and target_at >= deadline:
                            raise TimeoutError("rate-limit pacing exceeded remaining timeout budget")
                        b.next_allowed_at = max(b.next_allowed_at, target_at + b.min_interval_sec)
                        wait_sec = target_at - now_after
                        waited_until = target_at
                    else:
                        wait_sec = 0.0
            yield waited
        finally:
            if acquired_serial:
                inflight_lock.release()


def make_rate_pacer_key(provider_name: str, base_url: str, secret: str = "") -> str:
    raw_url = base_url.strip()
    try:
        host = (urllib.parse.urlsplit(raw_url).netloc or raw_url).lower()
    except ValueError:
        host = raw_url.lower()
    fp = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12] if secret else "anon"
    return f"{provider_name.strip().lower()}|{host}|{fp}"


_RATE_PACER = _ProviderRatePacer()


def reset_rate_limit_pacers() -> None:
    """Clear process-local adaptive rate-limit pacer state (used in unit tests)."""
    _RATE_PACER.reset()
