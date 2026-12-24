"""Standalone OpenAI / ChatGPT OAuth 2.0 + PKCE + OIDC client.

Uses only the Python 3.9+ standard library and vendored ``py_zerokit`` atomic I/O
and file-locking primitives. Deliberately has zero imports from any application
business module so it can be reused standalone across repositories.
"""

from __future__ import annotations

import base64
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import sys
import time
from typing import Any, Callable, NoReturn, Optional
import urllib.error
import urllib.parse
import urllib.request
import uuid

# Concentrated vendored primitive imports (swap only this block when copying standalone).
from ._vendor.py_zerokit.atomic_io import (
    DirectorySyncError,
    UnsafeTargetError,
    atomic_write_text,
)
from ._vendor.py_zerokit.file_lock import (
    FileLock,
    LockBusyError,
    UnsafeLockFileError,
    acquire as _acquire_file_lock,
)

ISSUER = "https://auth.openai.com"
AUTHORIZE_URL = "https://auth.openai.com/api/accounts/authorize"
TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
REVOKE_URL = "https://auth.openai.com/api/accounts/oauth/revoke"
JWKS_URL = "https://auth.openai.com/.well-known/jwks.json"

# OAuth 2.0 RFC 8707 resource indicator (composed from host/path to keep this module
# standalone without repeating HTTP API base URL literals).
_DEFAULT_RESOURCE_HOST = "api.openai.com"
_DEFAULT_RESOURCE_PATH = "/v1"
DEFAULT_RESOURCE = f"https://{_DEFAULT_RESOURCE_HOST}{_DEFAULT_RESOURCE_PATH}"

REQUIRED_SCOPE = "chatgpt.tokens.use.direct"
DEFAULT_SCOPES = (
    "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
)
DEFAULT_APP_NAME = "agent-voice-input"
DYNAMIC_CLIENT_ID = "dynamic_agent_client"
DEFAULT_PROFILE = "default"
DEFAULT_PROMPT_MESSAGE = (
    "Authorize agent-voice-input to use your ChatGPT subscription "
    "for voice transcript refinement."
)

STORE_VERSION = 1
STORE_FILENAME = "chatgpt.json"
JWKS_CACHE_FILENAME = "jwks_cache.json"
STORE_LOCK_FILENAME = "chatgpt.lock"
LOGIN_LOCK_FILENAME = "chatgpt-login.lock"
CALLBACK_PATH = "/auth/callback"

JWKS_CACHE_TTL_SEC = 24 * 3600
DEFAULT_REFRESH_LEEWAY_SEC = 600
DEFAULT_KEEPALIVE_MAX_AGE_SEC = 14 * 86400
DEFAULT_LOGIN_TIMEOUT_SEC = 300.0
DEFAULT_HTTP_TIMEOUT_SEC = 15.0
DEFAULT_REVOKE_TIMEOUT_SEC = 5.0

_JWT_EXP_LEEWAY_SEC = 60
_MIN_RSA_MODULUS_BITS = 2048
_MAX_RSA_MODULUS_BITS = 8192
_MAX_RSA_MODULUS_BYTES = _MAX_RSA_MODULUS_BITS // 8
_MAX_RSA_EXPONENT_BYTES = 8
_MAX_RSA_MODULUS_B64_LEN = ((_MAX_RSA_MODULUS_BYTES * 4) + 2) // 3
_MAX_RSA_EXPONENT_B64_LEN = ((_MAX_RSA_EXPONENT_BYTES * 4) + 2) // 3
_MAX_STORE_BYTES = 1 * 1024 * 1024
_MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024
_MAX_STDIN_BUFFER_BYTES = 16 * 1024
_MAX_TIMESTAMP_SEC = 253_402_300_799
_MAX_EXPIRES_IN_SEC = 365 * 86400 * 10
_CALLBACK_CLIENT_TIMEOUT_SEC = 2.0
_CALLBACK_CANCEL_CLIENT_TIMEOUT_SEC = 0.5
_TERMINAL_HTTP_STATUSES = frozenset({400, 401, 403})

# RFC 8017 Section 9.2 Notes 1 DER-encoded DigestInfo prefix for SHA-256.
_SHA256_DIGEST_INFO_PREFIX = bytes.fromhex(
    "3031300d060960864801650304020105000420"
)

VALID_STATUSES = frozenset({"connected", "logged_out", "reauth_required"})

_REAUTH_ERROR_CODES = frozenset(
    {
        "invalid_grant",
        "refresh_token_reused",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "token_expired",
        "subscription_sharing_invalid_user",
    }
)
_REAUTH_ERROR_CODES_BY_LEN = tuple(sorted(_REAUTH_ERROR_CODES, key=len, reverse=True))
_KNOWN_OAUTH_ERROR_CODES = _REAUTH_ERROR_CODES | frozenset(
    {
        "access_denied",
        "bad_request",
        "consent_required",
        "forbidden",
        "insufficient_scope",
        "interaction_required",
        "invalid_client",
        "invalid_request",
        "invalid_scope",
        "invalid_token",
        "login_required",
        "not_found",
        "rate_limit_exceeded",
        "server_error",
        "service_unavailable",
        "temporarily_unavailable",
        "too_many_requests",
        "unauthorized",
        "unauthorized_client",
        "unsupported_grant_type",
        "unsupported_response_type",
        "unsupported_token_type",
    }
)

_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")

_CALLBACK_SUCCESS_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'>"
    "<title>Sign-in Complete</title></head><body>"
    "<h1>Sign-in received</h1>"
    "<p>You may close this tab and return to your terminal.</p>"
    "</body></html>"
).encode("utf-8")

_CALLBACK_ERROR_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'>"
    "<title>Sign-in Error</title></head><body>"
    "<h1>Sign-in could not be completed</h1>"
    "<p>Return to your terminal for details.</p>"
    "</body></html>"
).encode("utf-8")

HttpRequestFn = Callable[
    [str, str, dict[str, str], Optional[bytes], float],
    tuple[int, bytes],
]


class OpenAIOAuthError(Exception):
    """Base error for OpenAI / ChatGPT OAuth operations."""


class OAuthAuthRequiredError(OpenAIOAuthError):
    """User interaction is required to (re-)authenticate with ChatGPT."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "reauth_required",
        profile: str = DEFAULT_PROFILE,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.profile = profile


class OAuthLoginError(OpenAIOAuthError):
    """Interactive OAuth login flow failed."""


class OAuthTransientError(OpenAIOAuthError):
    """Transient network, JWKS, or upstream service error."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable_pre_send: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable_pre_send = bool(retryable_pre_send)


_PRE_SEND_UNREACHABLE_ERRNOS = frozenset(
    e
    for e in (
        getattr(errno, "ECONNREFUSED", None),
        getattr(errno, "ENETUNREACH", None),
        getattr(errno, "EHOSTUNREACH", None),
        getattr(errno, "ENETDOWN", None),
        getattr(errno, "EHOSTDOWN", None),
        # Windows Winsock unreachable/refused codes (portable across platforms).
        10050,  # WSAENETDOWN
        10051,  # WSAENETUNREACH
        10061,  # WSAECONNREFUSED
        10064,  # WSAEHOSTDOWN
        10065,  # WSAEHOSTUNREACH
    )
    if e is not None
)


def _is_retryable_pre_send_network_error(exc: BaseException) -> bool:
    """Return True iff *exc* proves failure occurred before any HTTP request bytes were sent."""
    inner = exc.reason if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException) else exc
    if isinstance(inner, (ssl.SSLError, http.client.HTTPException)) or isinstance(
        exc, (ssl.SSLError, http.client.HTTPException)
    ):
        return False
    if isinstance(inner, (socket.gaierror, ConnectionRefusedError)):
        return True
    if isinstance(inner, OSError) and getattr(inner, "errno", None) in _PRE_SEND_UNREACHABLE_ERRNOS:
        return True
    return False


class OAuthStorageError(OpenAIOAuthError):
    """Local auth directory or state file is unsafe, invalid, or unreadable."""


class _PostReplaceSyncError(OAuthStorageError):
    """Internal marker for parent-directory fsync failure after os.replace() succeeded."""


class OAuthCancelledError(OpenAIOAuthError):
    """Operation was cancelled via ``cancel_check``."""


class _IdTokenVerificationError(OAuthAuthRequiredError):
    """Internal marker for deterministic id_token cryptographic/claim rejection."""


class _JwksProtocolError(OpenAIOAuthError):
    """Internal marker for reachable-but-protocol-invalid JWKS responses."""


class _HttpBodyTooLargeError(OAuthTransientError):
    """Internal marker for HTTP responses exceeding the bounded read size."""


@dataclass(frozen=True)
class OAuthEndpoints:
    """OAuth/OIDC endpoint configuration (defaults to production OpenAI endpoints)."""

    issuer: str = ISSUER
    authorize_url: str = AUTHORIZE_URL
    token_url: str = TOKEN_URL
    revoke_url: str = REVOKE_URL
    jwks_url: str = JWKS_URL
    resource: str = DEFAULT_RESOURCE


DEFAULT_ENDPOINTS = OAuthEndpoints()


@dataclass(frozen=True)
class AccessTokenResult:
    """Resolved bearer token and minimal non-secret metadata."""

    access_token: str
    profile: str
    account_sub: str
    expires_at: int
    token_type: str = "Bearer"
    refreshed: bool = False

    def __post_init__(self) -> None:
        if not _is_valid_token_value(self.access_token):
            raise OAuthAuthRequiredError(
                "Invalid access_token format; please sign in again.",
                code="invalid_token",
                profile=self.profile or DEFAULT_PROFILE,
            )
        if not _is_valid_token_value(self.token_type):
            raise OAuthAuthRequiredError(
                "Invalid token_type format; please sign in again.",
                code="invalid_token",
                profile=self.profile or DEFAULT_PROFILE,
            )

    def __repr__(self) -> str:
        return (
            f"AccessTokenResult(profile={self.profile!r}, "
            f"account_sub={self.account_sub!r}, expires_at={self.expires_at!r}, "
            f"token_type={self.token_type!r}, refreshed={self.refreshed!r}, "
            "access_token='<redacted>')"
        )


@dataclass(frozen=True)
class LoginResult:
    """Redacted summary returned after a successful interactive login."""

    profile: str
    account_sub: str
    account_email_masked: str
    client_id_prefix: str
    expires_at: int
    scopes: tuple[str, ...]
    reused_client: bool


@dataclass(frozen=True)
class LogoutResult:
    """Redacted summary returned after a local-first logout."""

    profile: str
    had_tokens: bool
    forgot_client: bool
    revoked: bool
    revoke_error: str = ""


@dataclass(frozen=True)
class _CallbackPayload:
    code: str = field(default="", repr=False)
    client_id: str = ""
    error: str = ""


def _const_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(
        a.encode("utf-8", errors="surrogatepass"),
        b.encode("utf-8", errors="surrogatepass"),
    )


def _is_valid_token_value(value: Any) -> bool:
    """Return True iff ``value`` is non-empty printable ASCII (0x21..0x7E) without whitespace/CTL."""
    return (
        isinstance(value, str)
        and bool(value)
        and all(0x21 <= ord(ch) <= 0x7E for ch in value)
    )


def _find_invalid_token_field(entry: dict[str, Any]) -> str:
    """Return the first profile token field containing illegal characters, or ``""``."""
    if entry["access_token"] and not _is_valid_token_value(entry["access_token"]):
        return "access_token"
    if entry["refresh_token"] and not _is_valid_token_value(entry["refresh_token"]):
        return "refresh_token"
    if not _is_valid_token_value(entry["token_type"]):
        return "token_type"
    return ""


def _is_valid_http_header_name(name: Any) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and all(0x21 <= ord(ch) <= 0x7E and ch != ":" for ch in name)
    )


def _is_valid_http_header_value(value: Any) -> bool:
    return isinstance(value, str) and all(
        ch == "\t" or 0x20 <= ord(ch) <= 0x7E for ch in value
    )


def _validate_profile_name(profile: str) -> str:
    if (
        not isinstance(profile, str)
        or not _PROFILE_NAME_RE.fullmatch(profile)
        or profile in (".", "..")
    ):
        raise OAuthStorageError(
            "Invalid profile name (must match ^[A-Za-z0-9._-]{1,64}$ and not be '.' or '..')."
        )
    return profile


def _check_cancel(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check is not None and cancel_check():
        raise OAuthCancelledError("Operation cancelled.")


def _has_required_scope(scope_str: str) -> bool:
    if not isinstance(scope_str, str) or not scope_str.strip():
        return False
    return REQUIRED_SCOPE in scope_str.split()


def _mask_client_id(client_id: str) -> str:
    if not isinstance(client_id, str) or not client_id:
        return ""
    if len(client_id) <= 4:
        return "..."
    if len(client_id) <= 8:
        return client_id[:2] + "..."
    return client_id[:8] + "..."


def _mask_email(email: str) -> str:
    if not isinstance(email, str) or "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    local = local.strip()
    domain = domain.strip()
    if not local or not domain:
        return ""
    return f"{local[0]}***@{domain}"


def _sanitize_error_code(raw: Any, default: str = "unknown_error") -> str:
    if isinstance(raw, str):
        token = raw.strip().lower()
        if token in _KNOWN_OAUTH_ERROR_CODES:
            return token
    return default


def _parse_timestamp(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        if value <= 0:
            return 0
        secs = value // 1000 if value > 1_000_000_000_000 else value
        return secs if 0 < secs <= _MAX_TIMESTAMP_SEC else 0
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0:
            return 0
        ts = value / 1000.0 if value > 1e12 else value
        if not math.isfinite(ts) or ts <= 0 or ts > _MAX_TIMESTAMP_SEC:
            return 0
        return int(ts)
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 128:
            return 0
        try:
            int_val = int(text)
        except ValueError:
            int_val = None
        if int_val is not None:
            return _parse_timestamp(int_val)
        try:
            flt_val = float(text)
        except (ValueError, OverflowError):
            flt_val = None
        if flt_val is not None:
            return _parse_timestamp(flt_val)
        iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
        except (ValueError, OverflowError, OSError):
            return 0
        if not math.isfinite(ts) or ts <= 0 or ts > _MAX_TIMESTAMP_SEC:
            return 0
        return int(ts)
    return 0


def _parse_expires_in(value: Any, *, default: int = 3600) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        if value > _MAX_EXPIRES_IN_SEC or value < -_MAX_EXPIRES_IN_SEC:
            return default
        return max(0, value)
    if isinstance(value, float):
        num = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 64:
            return default
        try:
            num = float(text)
        except (ValueError, OverflowError):
            return default
    else:
        return default
    if not math.isfinite(num) or num > _MAX_EXPIRES_IN_SEC or num < -_MAX_EXPIRES_IN_SEC:
        return default
    return max(0, int(num))


def _parse_jwt_numeric_date(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    if not math.isfinite(num) or num < 0 or num > _MAX_TIMESTAMP_SEC:
        return None
    return num


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    if not isinstance(data, str) or not data or not _B64URL_RE.fullmatch(data):
        raise ValueError("Invalid base64url segment")
    padded = data + ("=" * (-len(data) % 4))
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _loads_external_json(text: str) -> Any:
    """Parse JSON text, normalizing decoder, int-digit, and recursion errors to ValueError."""
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ValueError("Invalid JSON payload.") from exc


def _generate_pkce_pair() -> tuple[str, str]:
    """Generate an RFC 7636 S256 (code_verifier, code_challenge) pair."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = _b64url_encode(digest)
    return verifier, challenge


_WIN_REPARSE_LINK_TAGS = frozenset(
    {
        getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
        getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
    }
)

_WIN32_TOKEN_QUERY = 0x0008
_WIN32_TOKEN_USER = 1
_WIN32_TOKEN_OWNER = 4
_WIN32_SE_FILE_OBJECT = 1
_WIN32_OWNER_SECURITY_INFORMATION = 0x00000001
_WIN32_DACL_SECURITY_INFORMATION = 0x00000004
_WIN32_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_WIN32_SDDL_REVISION_1 = 1
_WIN32_ERROR_INSUFFICIENT_BUFFER = 122
_WIN32_ACL_SIZE_INFORMATION = 2
_WIN32_ACCESS_ALLOWED_ACE_TYPE = 0
_WIN32_ACCESS_DENIED_ACE_TYPE = 1
_WIN32_ACCESS_ALLOWED_ACE_SID_OFFSET = 8
_WIN32_WELL_KNOWN_LOCAL_SYSTEM_SID = 22
_WIN32_WELL_KNOWN_BUILTIN_ADMIN_SID = 26
_WIN32_SECURITY_MAX_SID_SIZE = 68
_WIN32_SEC_API: Any = None


def _load_win32_sec_api() -> Any:  # pragma: no cover - Windows Win32 DLL loader
    global _WIN32_SEC_API
    if _WIN32_SEC_API is not None:
        return _WIN32_SEC_API
    import ctypes
    from types import SimpleNamespace

    c_int, c_u32, c_vp, c_wp = ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_wchar_p
    p_int, p_u32, p_vp = ctypes.POINTER(c_int), ctypes.POINTER(c_u32), ctypes.POINTER(c_vp)

    class _Win32AclSizeInfo(ctypes.Structure):
        _fields_ = [
            ("AceCount", c_u32),
            ("AclBytesInUse", c_u32),
            ("AclBytesFree", c_u32),
        ]

    def _bind(dll: Any, name: str, argtypes: list[Any], restype: Any) -> Any:
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = argtypes, restype
        return fn

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _WIN32_SEC_API = SimpleNamespace(
        get_current_process=_bind(k32, "GetCurrentProcess", [], c_vp),
        open_process_token=_bind(adv, "OpenProcessToken", [c_vp, c_u32, p_vp], c_int),
        get_token_information=_bind(adv, "GetTokenInformation", [c_vp, c_u32, c_vp, c_u32, p_u32], c_int),
        convert_sid_to_string_sid=_bind(adv, "ConvertSidToStringSidW", [c_vp, p_vp], c_int),
        convert_string_sd_to_sd=_bind(adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [c_wp, c_u32, p_vp, p_u32], c_int),
        get_sd_dacl=_bind(adv, "GetSecurityDescriptorDacl", [c_vp, p_int, p_vp, p_int], c_int),
        get_named_security_info=_bind(adv, "GetNamedSecurityInfoW", [c_wp, c_u32, c_u32, p_vp, p_vp, p_vp, p_vp, p_vp], c_u32),
        set_named_security_info=_bind(adv, "SetNamedSecurityInfoW", [c_wp, c_u32, c_u32, c_vp, c_vp, c_vp, c_vp], c_u32),
        get_acl_information=_bind(adv, "GetAclInformation", [c_vp, c_vp, c_u32, c_u32], c_int),
        get_ace=_bind(adv, "GetAce", [c_vp, c_u32, p_vp], c_int),
        equal_sid=_bind(adv, "EqualSid", [c_vp, c_vp], c_int),
        create_well_known_sid=_bind(adv, "CreateWellKnownSid", [c_u32, c_vp, c_vp, p_u32], c_int),
        close_handle=_bind(k32, "CloseHandle", [c_vp], c_int),
        local_free=_bind(k32, "LocalFree", [c_vp], c_vp),
        get_last_error=ctypes.get_last_error,
        set_last_error=ctypes.set_last_error,
        c_int=c_int,
        c_uint32=c_u32,
        c_void_p=c_vp,
        acl_size_info_cls=_Win32AclSizeInfo,
        create_string_buffer=ctypes.create_string_buffer,
        sizeof=ctypes.sizeof,
        byref=ctypes.byref,
        addressof=ctypes.addressof,
        string_at=ctypes.string_at,
        wstring_at=ctypes.wstring_at,
    )
    return _WIN32_SEC_API


def _win32_is_valid_sid(sid: str) -> bool:
    return bool(sid and sid.startswith("S-") and all(ch.isdigit() or ch == "-" for ch in sid[2:]))


def _win32_sid_ptr_to_string(api: Any, sid_ptr: int) -> str:
    str_ptr = api.c_void_p(0)
    api.set_last_error(0)
    if not api.convert_sid_to_string_sid(sid_ptr, api.byref(str_ptr)) or not str_ptr.value:
        raise OSError(errno.EACCES, f"ConvertSidToStringSidW failed (winerror={int(api.get_last_error())})")
    try:
        return str(api.wstring_at(str_ptr.value))
    finally:
        api.local_free(str_ptr.value)


def _win32_read_token_sid_buf(api: Any, token_h: int, info_class: int) -> tuple[Any, int] | None:
    needed = api.c_uint32(0)
    api.set_last_error(0)
    ok = api.get_token_information(token_h, info_class, None, 0, api.byref(needed))
    err = int(api.get_last_error())
    if (not ok and err != _WIN32_ERROR_INSUFFICIENT_BUFFER) or int(needed.value) < int(api.sizeof(api.c_void_p)):
        return None
    buf = api.create_string_buffer(int(needed.value))
    if not api.get_token_information(token_h, info_class, buf, int(needed.value), api.byref(needed)):
        return None
    sid_ptr = api.c_void_p.from_buffer(buf).value
    return (buf, int(sid_ptr)) if sid_ptr else None


def _win32_read_token_sid(api: Any, token_h: int, info_class: int) -> str | None:
    pair = _win32_read_token_sid_buf(api, token_h, info_class)
    if pair is None:
        return None
    _buf, sid_ptr = pair
    return _win32_sid_ptr_to_string(api, sid_ptr)


def _win32_current_user_sid_bufs(api: Any) -> tuple[list[Any], list[int]]:
    token_h = api.c_void_p(0)
    api.set_last_error(0)
    if not api.open_process_token(api.get_current_process(), _WIN32_TOKEN_QUERY, api.byref(token_h)):
        raise OSError(errno.EACCES, f"OpenProcessToken failed (winerror={int(api.get_last_error())})")
    try:
        user_pair = _win32_read_token_sid_buf(api, token_h.value, _WIN32_TOKEN_USER)
        if user_pair is None:
            raise OSError(errno.EINVAL, "Invalid current user SID.")
        bufs: list[Any] = [user_pair[0]]
        ptrs: list[int] = [user_pair[1]]
        owner_pair = _win32_read_token_sid_buf(api, token_h.value, _WIN32_TOKEN_OWNER)
        if owner_pair is not None:
            bufs.append(owner_pair[0])
            ptrs.append(owner_pair[1])
        return bufs, ptrs
    finally:
        if token_h.value:
            api.close_handle(token_h.value)


def _win32_create_well_known_sid_buf(api: Any, well_known_type: int) -> tuple[Any, int]:
    buf = api.create_string_buffer(_WIN32_SECURITY_MAX_SID_SIZE)
    cb = api.c_uint32(_WIN32_SECURITY_MAX_SID_SIZE)
    api.set_last_error(0)
    if not api.create_well_known_sid(well_known_type, None, buf, api.byref(cb)):
        raise OSError(
            errno.EACCES,
            f"CreateWellKnownSid({well_known_type}) failed (winerror={int(api.get_last_error())})",
        )
    return buf, int(api.addressof(buf))


def _win32_current_user_sids() -> tuple[str, frozenset[str]]:
    api = _load_win32_sec_api()
    token_h = api.c_void_p(0)
    api.set_last_error(0)
    if not api.open_process_token(api.get_current_process(), _WIN32_TOKEN_QUERY, api.byref(token_h)):
        raise OSError(errno.EACCES, f"OpenProcessToken failed (winerror={int(api.get_last_error())})")
    try:
        user_sid = _win32_read_token_sid(api, token_h.value, _WIN32_TOKEN_USER)
        if not user_sid or not _win32_is_valid_sid(user_sid):
            raise OSError(errno.EINVAL, "Invalid current user SID.")
        valid = {user_sid}
        owner_sid = _win32_read_token_sid(api, token_h.value, _WIN32_TOKEN_OWNER)
        if owner_sid and _win32_is_valid_sid(owner_sid):
            valid.add(owner_sid)
        return user_sid, frozenset(valid)
    finally:
        if token_h.value:
            api.close_handle(token_h.value)


def _win32_path_owner_sid(path: Path) -> str:
    api = _load_win32_sec_api()
    owner_psid = api.c_void_p(0)
    sd_ptr = api.c_void_p(0)
    rc = int(
        api.get_named_security_info(
            os.fspath(path),
            _WIN32_SE_FILE_OBJECT,
            _WIN32_OWNER_SECURITY_INFORMATION,
            api.byref(owner_psid),
            None,
            None,
            None,
            api.byref(sd_ptr),
        )
    )
    try:
        if rc != 0 or not owner_psid.value:
            raise OSError(errno.EACCES, f"GetNamedSecurityInfoW failed (winerror={rc})")
        return _win32_sid_ptr_to_string(api, owner_psid.value)
    finally:
        if sd_ptr.value:
            api.local_free(sd_ptr.value)


def _win32_is_owned_by_current_user(path: Path) -> bool:
    try:
        owner_sid = _win32_path_owner_sid(path)
        _, valid_sids = _win32_current_user_sids()
    except OSError:
        return False
    return owner_sid.upper() in {s.upper() for s in valid_sids}


def _win32_is_path_private(path: Path) -> bool:
    """Read-only Win32 binary ACL privacy check (owner == current user, non-NULL DACL, allowed SIDs only)."""
    try:
        api = _load_win32_sec_api()
        user_bufs, user_sid_ptrs = _win32_current_user_sid_bufs(api)
        sys_buf, sys_sid_ptr = _win32_create_well_known_sid_buf(api, _WIN32_WELL_KNOWN_LOCAL_SYSTEM_SID)
        admin_buf, admin_sid_ptr = _win32_create_well_known_sid_buf(api, _WIN32_WELL_KNOWN_BUILTIN_ADMIN_SID)
    except OSError:
        return False

    # Keep ctypes buffers referenced while their raw SID pointers are compared via EqualSid.
    _keepalive = (user_bufs, sys_buf, admin_buf)
    allowed_sid_ptrs = tuple(user_sid_ptrs) + (sys_sid_ptr, admin_sid_ptr)

    owner_psid = api.c_void_p(0)
    dacl_ptr = api.c_void_p(0)
    sd_ptr = api.c_void_p(0)
    rc = int(
        api.get_named_security_info(
            os.fspath(path),
            _WIN32_SE_FILE_OBJECT,
            _WIN32_OWNER_SECURITY_INFORMATION | _WIN32_DACL_SECURITY_INFORMATION,
            api.byref(owner_psid),
            None,
            api.byref(dacl_ptr),
            None,
            api.byref(sd_ptr),
        )
    )
    try:
        if rc != 0 or not owner_psid.value or not dacl_ptr.value:
            return False
        if not any(bool(api.equal_sid(owner_psid.value, u_ptr)) for u_ptr in user_sid_ptrs):
            return False
        acl_info = api.acl_size_info_cls()
        if not api.get_acl_information(
            dacl_ptr.value,
            api.byref(acl_info),
            api.sizeof(acl_info),
            _WIN32_ACL_SIZE_INFORMATION,
        ):
            return False
        for idx in range(int(acl_info.AceCount)):
            ace_ptr = api.c_void_p(0)
            if not api.get_ace(dacl_ptr.value, idx, api.byref(ace_ptr)) or not ace_ptr.value:
                return False
            hdr = api.string_at(ace_ptr.value, 4)
            if len(hdr) != 4:
                return False
            ace_type, _ace_flags, ace_size = struct.unpack("<BBH", hdr)
            if ace_type == _WIN32_ACCESS_DENIED_ACE_TYPE:
                continue
            if ace_type != _WIN32_ACCESS_ALLOWED_ACE_TYPE or ace_size <= _WIN32_ACCESS_ALLOWED_ACE_SID_OFFSET:
                return False
            ace_sid_ptr = int(ace_ptr.value) + _WIN32_ACCESS_ALLOWED_ACE_SID_OFFSET
            if not any(bool(api.equal_sid(ace_sid_ptr, allowed_ptr)) for allowed_ptr in allowed_sid_ptrs):
                return False
        return True
    finally:
        del _keepalive
        if sd_ptr.value:
            api.local_free(sd_ptr.value)


def _win32_harden_private_dacl(path: Path, *, is_dir: bool) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise OAuthStorageError(f"Cannot inspect {path.name}: {exc.strerror or type(exc).__name__}") from exc
    if _is_reparse_link(st):
        raise OAuthStorageError(f"Refusing to apply ACL to symlink path: {path.name}")
    try:
        owner_sid = _win32_path_owner_sid(path)
        user_sid, valid_sids = _win32_current_user_sids()
    except OSError as exc:
        raise OAuthStorageError(f"Failed to verify Windows owner for {path.name}: {type(exc).__name__}") from exc
    if owner_sid.upper() not in {s.upper() for s in valid_sids}:
        raise OAuthStorageError(f"Refusing path owned by another user: {path.name}")

    api = _load_win32_sec_api()
    flags = "OICI" if is_dir else ""
    sddl = f"D:P(A;{flags};FA;;;SY)(A;{flags};FA;;;BA)(A;{flags};FA;;;{user_sid})"
    sd_ptr = api.c_void_p(0)
    api.set_last_error(0)
    if not api.convert_string_sd_to_sd(sddl, _WIN32_SDDL_REVISION_1, api.byref(sd_ptr), None):
        raise OAuthStorageError(f"Failed to build Windows private ACL for {path.name}.")
    try:
        dacl_present = api.c_int(0)
        dacl_ptr = api.c_void_p(0)
        dacl_defaulted = api.c_int(0)
        if (
            not api.get_sd_dacl(sd_ptr.value, api.byref(dacl_present), api.byref(dacl_ptr), api.byref(dacl_defaulted))
            or not dacl_present.value
            or not dacl_ptr.value
        ):
            raise OAuthStorageError(f"Failed to extract Windows private DACL for {path.name}.")
        rc = int(
            api.set_named_security_info(
                os.fspath(path),
                _WIN32_SE_FILE_OBJECT,
                _WIN32_DACL_SECURITY_INFORMATION | _WIN32_PROTECTED_DACL_SECURITY_INFORMATION,
                None,
                None,
                dacl_ptr.value,
                None,
            )
        )
        if rc != 0:
            raise OAuthStorageError(f"Failed to tighten Windows ACL for {path.name} (winerror={rc}).")
    finally:
        if sd_ptr.value:
            api.local_free(sd_ptr.value)


def _is_reparse_link(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name != "posix":
        return getattr(st, "st_reparse_tag", 0) in _WIN_REPARSE_LINK_TAGS
    return False


def _is_mode_private(st_mode: int, path: Optional[Path] = None) -> bool:
    if os.name != "posix":
        if path is None:
            return False
        try:
            st = os.lstat(path)
        except OSError:
            return False
        if _is_reparse_link(st):
            return False
        return _win32_is_path_private(path)
    return (stat.S_IMODE(st_mode) & 0o077) == 0


def open_permissions_fix_hint() -> str:
    """Return platform-appropriate guidance for restricting overly open auth permissions."""
    if os.name != "posix":
        return "NTFS permissions too open; restrict directory/file ACL to current user only"
    return "too open; restrict with chmod 700 / chmod 600"


def _inspect_auth_dir(auth_dir: Path, *, require_private: bool = False) -> tuple[bool, bool]:
    """Return ``(exists, permissions_ok)`` for ``auth_dir`` after safety checks."""
    try:
        st = os.lstat(auth_dir)
    except FileNotFoundError:
        return False, True
    except OSError as exc:
        raise OAuthStorageError(f"Cannot inspect auth directory: {exc.strerror or type(exc).__name__}") from exc

    if _is_reparse_link(st):
        raise OAuthStorageError("Refusing to use symlink auth directory.")
    if not stat.S_ISDIR(st.st_mode):
        raise OAuthStorageError("Auth path is not a directory.")
    if os.name == "posix":
        if hasattr(os, "geteuid") and callable(os.geteuid) and st.st_uid != os.geteuid():  # pragma: no branch - POSIX always has geteuid
            raise OAuthStorageError("Auth directory is owned by another user.")
    else:
        if not _win32_is_owned_by_current_user(auth_dir):
            raise OAuthStorageError("Auth directory is owned by another user.")
    is_private = _is_mode_private(st.st_mode, auth_dir)
    if require_private and not is_private:
        if os.name != "posix":
            raise OAuthStorageError(
                "Auth directory NTFS permissions are too open; restrict its ACL to the current user only."
            )
        raise OAuthStorageError(
            "Auth directory permissions are too open; restrict it with chmod 700."
        )
    return True, is_private


def _validate_existing_auth_dir(auth_dir: Path, *, require_private: bool = False) -> bool:
    """Return True if ``auth_dir`` exists and is a safe owned directory; False if missing."""
    exists, _ = _inspect_auth_dir(auth_dir, require_private=require_private)
    return exists


def _ensure_auth_dir(auth_dir: Path) -> Path:
    """Create ``auth_dir`` if absent and enforce non-symlink, same-UID/owner, private permissions."""
    if not _validate_existing_auth_dir(auth_dir):
        parent = auth_dir.parent
        if parent != auth_dir and not parent.exists():
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.mkdir(auth_dir, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise OAuthStorageError(
                f"Failed to create auth directory: {exc.strerror or exc}"
            ) from exc

    _validate_existing_auth_dir(auth_dir)

    if os.name != "posix":
        # Windows cannot os.open() directories and lacks fchmod; enforce owner + protected DACL.
        _win32_harden_private_dacl(auth_dir, is_dir=True)
        return auth_dir

    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(str(auth_dir), dir_flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise OAuthStorageError("Refusing symlink or non-directory auth path.") from exc
        raise OAuthStorageError(
            f"Failed to open auth directory: {exc.strerror or exc}"
        ) from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise OAuthStorageError("Auth path is not a directory.")
        if hasattr(os, "geteuid") and callable(os.geteuid) and st.st_uid != os.geteuid():  # pragma: no branch - POSIX always has geteuid
            raise OAuthStorageError("Auth directory is owned by another user.")
        if stat.S_IMODE(st.st_mode) != 0o700 and hasattr(os, "fchmod") and callable(os.fchmod):  # pragma: no branch - POSIX always has fchmod
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return auth_dir


def _read_private_json_with_privacy(
    path: Path,
    *,
    allow_corrupt: bool = False,
    require_private: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    """Read a JSON object from ``path`` without following symlinks and report mode privacy."""
    if os.name != "posix":
        try:
            pre_st = os.lstat(path)
        except FileNotFoundError:
            return None, True
        except OSError as exc:
            raise OAuthStorageError(
                f"Failed to open {path.name}: {exc.strerror or type(exc).__name__}"
            ) from exc
        if _is_reparse_link(pre_st):
            raise OAuthStorageError(f"Refusing to follow symlink file: {path.name}")
        if not stat.S_ISREG(pre_st.st_mode):
            raise OAuthStorageError(f"Refusing non-regular file: {path.name}")
        if not _win32_is_owned_by_current_user(path):
            raise OAuthStorageError(f"Refusing file owned by another user: {path.name}")

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, True
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OAuthStorageError(f"Refusing to follow symlink file: {path.name}") from exc
        raise OAuthStorageError(
            f"Failed to open {path.name}: {exc.strerror or type(exc).__name__}"
        ) from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OAuthStorageError(f"Refusing non-regular file: {path.name}")
        if os.name == "posix" and hasattr(os, "geteuid") and callable(os.geteuid) and st.st_uid != os.geteuid():
            raise OAuthStorageError(f"Refusing file owned by another user: {path.name}")
        is_private = _is_mode_private(st.st_mode, path)
        if require_private and not is_private:
            if os.name != "posix":
                raise OAuthStorageError(
                    f"NTFS permissions on {path.name} are too open; restrict its ACL to the current user only."
                )
            raise OAuthStorageError(
                f"Permissions on {path.name} are too open; restrict it with chmod 600."
            )
        if st.st_size > _MAX_STORE_BYTES:
            if allow_corrupt:
                return None, is_private
            raise OAuthStorageError(f"File exceeds size limit: {path.name}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw_bytes = fh.read(_MAX_STORE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw_bytes) > _MAX_STORE_BYTES:
        if allow_corrupt:
            return None, is_private
        raise OAuthStorageError(f"File exceeds size limit: {path.name}")

    try:
        raw = raw_bytes.decode("utf-8")
        parsed = _loads_external_json(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        if allow_corrupt:
            return None, is_private
        raise OAuthStorageError(f"Corrupt JSON in {path.name}.") from exc

    if not isinstance(parsed, dict):
        if allow_corrupt:
            return None, is_private
        raise OAuthStorageError(f"Unexpected JSON root type in {path.name}.")
    return parsed, is_private


def _read_private_json(
    path: Path,
    *,
    allow_corrupt: bool = False,
    require_private: bool = False,
) -> dict[str, Any] | None:
    """Read a JSON object from ``path`` without following symlinks."""
    parsed, _ = _read_private_json_with_privacy(
        path, allow_corrupt=allow_corrupt, require_private=require_private
    )
    return parsed


def _write_private_json(auth_dir: Path, filename: str, payload: dict[str, Any]) -> None:
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if len(serialized.encode("utf-8")) > _MAX_STORE_BYTES:
        raise OAuthStorageError(f"Refusing to write {filename}: payload exceeds size limit.")
    _ensure_auth_dir(auth_dir)
    target = auth_dir / filename
    try:
        atomic_write_text(target, serialized, mode=0o600)
    except DirectorySyncError as exc:
        raise _PostReplaceSyncError(
            f"Failed to sync directory after writing {filename}: {type(exc).__name__}"
        ) from exc
    except (UnsafeTargetError, OSError) as exc:
        raise OAuthStorageError(f"Failed to write {filename}: {type(exc).__name__}") from exc
    if os.name != "posix":
        try:
            _win32_harden_private_dacl(target, is_dir=False)
        except OAuthStorageError as exc:
            raise _PostReplaceSyncError(
                f"Failed to tighten Windows ACL after writing {filename}: {exc}"
            ) from exc


def _acquire_lock(auth_dir: Path, filename: str, *, blocking: bool) -> FileLock:
    _ensure_auth_dir(auth_dir)
    lock_path = auth_dir / filename
    try:
        return _acquire_file_lock(lock_path, blocking=blocking, mode=0o600)
    except LockBusyError:
        raise
    except (UnsafeLockFileError, OSError) as exc:
        raise OAuthStorageError(
            f"Unsafe or inaccessible lock file {filename}: {type(exc).__name__}"
        ) from exc


def _remaining_deadline_timeout(
    deadline: float | None,
    fallback_timeout: float,
    *,
    context: str = "OAuth operation",
) -> float:
    if deadline is None:
        return max(0.01, float(fallback_timeout))
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise OAuthTransientError(f"{context} timed out.")
    return max(0.01, min(float(fallback_timeout), rem))


def _acquire_lock_bounded(
    auth_dir: Path,
    filename: str,
    *,
    deadline: float | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> FileLock:
    _check_cancel(cancel_check)
    if deadline is None and cancel_check is None:
        return _acquire_lock(auth_dir, filename, blocking=True)
    while True:
        _check_cancel(cancel_check)
        try:
            return _acquire_lock(auth_dir, filename, blocking=False)
        except LockBusyError:
            pass
        _check_cancel(cancel_check)
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise OAuthTransientError(f"Timed out waiting for lock file {filename}.")
            sleep_sec = min(0.02, max(0.001, rem))
        else:
            sleep_sec = 0.02
        time.sleep(sleep_sec)


def _empty_profile_entry() -> dict[str, Any]:
    return {
        "client_id": "",
        "ext_agent_host_id": "",
        "status": "logged_out",
        "access_token": "",
        "refresh_token": "",
        "id_token": "",
        "token_type": "Bearer",
        "scope": "",
        "expires_at": 0,
        "earliest_refresh_at": 0,
        "obtained_at": 0,
        "refreshed_at": 0,
        "account_sub": "",
        "account_email": "",
        "id_token_verify_pending": False,
        "id_token_received_at": None,
        "last_error": "",
    }


def _require_nonblank_connected_tokens(entry: dict[str, Any], profile_name: str = "") -> None:
    if (
        entry["status"] == "connected"
        and not entry["access_token"].strip()
        and not entry["refresh_token"].strip()
    ):
        label = f"Profile '{profile_name}'" if profile_name else "Profile entry"
        raise OAuthStorageError(
            f"{label} is marked 'connected' but is missing both access_token and refresh_token."
        )


def _normalize_profile_entry(
    raw: Any,
    *,
    profile_name: str = "",
    strict_tokens: bool = False,
) -> dict[str, Any]:
    label = f"Profile '{profile_name}'" if profile_name else "Profile entry"
    if not isinstance(raw, dict):
        raise OAuthStorageError(f"{label} must be a JSON object.")
    raw_status = raw.get("status")
    if not isinstance(raw_status, str) or raw_status not in VALID_STATUSES:
        raise OAuthStorageError(f"{label} has an invalid status value.")
    entry = _empty_profile_entry()
    entry["status"] = raw_status
    for str_key in (
        "client_id",
        "ext_agent_host_id",
        "access_token",
        "refresh_token",
        "id_token",
        "token_type",
        "scope",
        "account_sub",
        "account_email",
        "last_error",
    ):
        val = raw.get(str_key)
        if isinstance(val, str):
            entry[str_key] = val
    if not entry["token_type"]:
        entry["token_type"] = "Bearer"
    for int_key in ("expires_at", "earliest_refresh_at", "obtained_at", "refreshed_at"):
        entry[int_key] = _parse_timestamp(raw.get(int_key))
    entry["id_token_verify_pending"] = bool(raw.get("id_token_verify_pending", False))
    parsed_id_ts = _parse_jwt_numeric_date(raw.get("id_token_received_at"))
    entry["id_token_received_at"] = (
        parsed_id_ts if parsed_id_ts is not None and parsed_id_ts > 0 else None
    )
    if entry["id_token_verify_pending"] and entry["id_token_received_at"] is None:
        fallback_ts = entry["refreshed_at"] or entry["obtained_at"]
        if fallback_ts > 0:
            entry["id_token_received_at"] = float(fallback_ts)
    if entry["status"] == "logged_out" and any(
        bool(entry[k]) or bool(raw.get(k))
        for k in ("access_token", "refresh_token", "id_token")
    ):
        raise OAuthStorageError(
            f"{label} is marked 'logged_out' but still contains residual tokens."
        )
    if strict_tokens:
        _require_nonblank_connected_tokens(entry, profile_name)
        bad_field = _find_invalid_token_field(entry)
        if bad_field:
            raise OAuthStorageError(f"{label} contains an invalid {bad_field}.")
    return entry


def _clear_entry_tokens(
    entry: dict[str, Any],
    *,
    status: str,
    last_error: str = "",
    forget_client: bool = False,
) -> None:
    entry["status"] = status
    entry["access_token"] = ""
    entry["refresh_token"] = ""
    entry["id_token"] = ""
    entry["token_type"] = "Bearer"
    entry["expires_at"] = 0
    entry["earliest_refresh_at"] = 0
    entry["id_token_verify_pending"] = False
    entry["id_token_received_at"] = None
    entry["last_error"] = last_error
    if forget_client:
        entry["client_id"] = ""
        entry["ext_agent_host_id"] = ""
        entry["account_sub"] = ""
        entry["account_email"] = ""


def _read_store_with_privacy(
    auth_dir: Path,
    *,
    require_private: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    raw, file_private = _read_private_json_with_privacy(
        auth_dir / STORE_FILENAME,
        allow_corrupt=False,
        require_private=require_private,
    )
    if raw is None:
        return None, file_private
    version = raw.get("version")
    if version != STORE_VERSION:
        raise OAuthStorageError(f"Unsupported store version: {version!r}")
    if "active_profile" not in raw:
        raise OAuthStorageError("Store is missing required 'active_profile' field.")
    active = raw.get("active_profile")
    if not isinstance(active, str) or not _PROFILE_NAME_RE.fullmatch(active) or active in (".", ".."):
        raise OAuthStorageError("Store contains an invalid active_profile name.")
    raw_profiles = raw.get("profiles")
    if not isinstance(raw_profiles, dict):
        raise OAuthStorageError("Store 'profiles' field must be an object.")
    profiles: dict[str, dict[str, Any]] = {}
    for pname, pentry in raw_profiles.items():
        _validate_profile_name(pname)
        profiles[pname] = _normalize_profile_entry(
            pentry,
            profile_name=pname,
        )
    if active not in profiles:
        raise OAuthStorageError(f"Store active_profile '{active}' is missing from profiles.")
    return (
        {
            "version": STORE_VERSION,
            "active_profile": active,
            "profiles": profiles,
        },
        file_private,
    )


def _read_store(
    auth_dir: Path,
    *,
    require_private: bool = False,
) -> dict[str, Any] | None:
    store, _ = _read_store_with_privacy(
        auth_dir,
        require_private=require_private,
    )
    return store


def _empty_store() -> dict[str, Any]:
    return {
        "version": STORE_VERSION,
        "active_profile": DEFAULT_PROFILE,
        "profiles": {},
    }


def _write_store(
    auth_dir: Path,
    store: dict[str, Any],
    *,
    strict_profiles: Collection[str] | None = None,
) -> None:
    # Defense-in-depth: never persist dynamic_agent_client or unreadable entries.
    # Enforce strict_tokens only on modified profiles so an unrelated corrupted
    # profile on disk does not block another profile's refresh, reauth, login, or logout.
    for pname, entry in store.get("profiles", {}).items():
        if isinstance(entry, dict) and entry.get("client_id") == DYNAMIC_CLIENT_ID:
            raise OAuthStorageError("Refusing to persist dynamic_agent_client.")
        is_strict = strict_profiles is None or pname in strict_profiles
        _normalize_profile_entry(
            entry,
            profile_name=pname,
            strict_tokens=is_strict,
        )
    _write_private_json(auth_dir, STORE_FILENAME, store)


def _read_bounded_http_body(
    stream: Any, host: str, *, status_code: int | None = None
) -> bytes:
    data = stream.read(_MAX_HTTP_BODY_BYTES + 1)
    if len(data) > _MAX_HTTP_BODY_BYTES:
        raise _HttpBodyTooLargeError(
            f"Response from {host} exceeded size limit.",
            status_code=status_code,
        )
    return data


def _default_http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout_sec: float,
) -> tuple[int, bytes]:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or "unknown-host"
    for h_name, h_val in headers.items():
        if not _is_valid_http_header_name(h_name) or not _is_valid_http_header_value(h_val):
            raise OpenAIOAuthError("Refusing HTTP request with invalid header.")
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    context = ssl.create_default_context() if parsed.scheme == "https" else None
    status_code: int | None = None
    try:
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec, context=context) as resp:
                status_code = int(resp.status)
                return status_code, _read_bounded_http_body(resp, host, status_code=status_code)
        except urllib.error.HTTPError as exc:
            status_code = int(exc.code)
            try:
                err_body = _read_bounded_http_body(exc, host, status_code=status_code)
            finally:
                exc.close()
            return status_code, err_body
    except (
        urllib.error.URLError,
        TimeoutError,
        ssl.SSLError,
        OSError,
        http.client.HTTPException,
    ) as exc:
        raise OAuthTransientError(
            f"Network error contacting {host}: {type(exc).__name__}",
            status_code=status_code,
            retryable_pre_send=(
                status_code is None and _is_retryable_pre_send_network_error(exc)
            ),
        ) from exc


def _extract_oauth_error_code(status_code: int, body: bytes) -> str:
    fallback = f"http_{status_code}"
    try:
        payload = _loads_external_json(body.decode("utf-8", errors="replace"))
    except ValueError:
        return fallback
    if not isinstance(payload, dict):
        return fallback

    err = payload.get("error")
    if isinstance(err, dict):
        code = err.get("code") or err.get("error_code") or err.get("type")
        if isinstance(code, str) and code.strip():
            return _sanitize_error_code(code, fallback)
    elif isinstance(err, str) and err.strip():
        err_code = _sanitize_error_code(err, fallback)
        if err_code in _REAUTH_ERROR_CODES:
            return err_code
        nested_code = payload.get("error_code") or payload.get("code")
        if isinstance(nested_code, str) and nested_code.strip():
            sanitized_nested = _sanitize_error_code(nested_code, "")
            if sanitized_nested in _REAUTH_ERROR_CODES:
                return sanitized_nested
        if status_code in _TERMINAL_HTTP_STATUSES:
            desc = payload.get("error_description")
            if isinstance(desc, str):
                desc_lower = desc.lower()
                for terminal in _REAUTH_ERROR_CODES_BY_LEN:
                    if terminal in desc_lower:
                        return terminal
        return err_code

    code = payload.get("error_code") or payload.get("code")
    if isinstance(code, str) and code.strip():
        return _sanitize_error_code(code, fallback)
    return fallback


def _post_form_json(
    url: str,
    form: dict[str, str],
    *,
    timeout_sec: float,
    http_request_fn: HttpRequestFn | None = None,
) -> tuple[int, dict[str, Any] | None, bytes]:
    requester = http_request_fn or _default_http_request
    encoded = urllib.parse.urlencode(form).encode("ascii")
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }
    status_code, body = requester("POST", url, headers, encoded, timeout_sec)
    parsed: dict[str, Any] | None = None
    try:
        candidate = _loads_external_json(body.decode("utf-8"))
        if isinstance(candidate, dict):
            parsed = candidate
    except (UnicodeDecodeError, ValueError):
        parsed = None
    return status_code, parsed, body


def _best_effort_revoke(
    *,
    revoke_url: str,
    client_id: str,
    token: str,
    token_type_hint: str,
    timeout_sec: float,
    http_request_fn: HttpRequestFn | None = None,
) -> tuple[bool, str]:
    if not _is_valid_token_value(token) or not client_id or client_id == DYNAMIC_CLIENT_ID:
        return False, ""
    requester = http_request_fn or _default_http_request
    encoded = urllib.parse.urlencode(
        {
            "token": token,
            "token_type_hint": token_type_hint,
            "client_id": client_id,
        }
    ).encode("ascii")
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }
    try:
        status_code, body = requester("POST", revoke_url, headers, encoded, timeout_sec)
    except (
        OpenAIOAuthError,
        urllib.error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
    ):
        return False, "revoke_network_error"
    if 200 <= status_code < 300:
        return True, ""
    return False, _extract_oauth_error_code(status_code, body)


def _decode_jwt_parts(token: str) -> tuple[str, str, dict[str, Any], dict[str, Any], bytes]:
    if not isinstance(token, str):
        raise ValueError("JWT must be a string")
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("JWT must contain exactly 3 dot-separated segments")
    header_b64, payload_b64, sig_b64 = parts
    header_obj = _loads_external_json(_b64url_decode(header_b64).decode("utf-8"))
    payload_obj = _loads_external_json(_b64url_decode(payload_b64).decode("utf-8"))
    if not isinstance(header_obj, dict) or not isinstance(payload_obj, dict):
        raise ValueError("JWT header and payload must be JSON objects")
    sig_bytes = _b64url_decode(sig_b64)
    return header_b64, payload_b64, header_obj, payload_obj, sig_bytes


def _decode_jwt_payload_unverified(token: str) -> dict[str, Any]:
    _, _, _, payload_obj, _ = _decode_jwt_parts(token)
    return payload_obj


def _parse_rsa_jwk(jwk: dict[str, Any]) -> tuple[int, int, int] | None:
    if not isinstance(jwk, dict) or jwk.get("kty") != "RSA":
        return None
    use = jwk.get("use")
    if use is not None and use != "sig":
        return None
    alg = jwk.get("alg")
    if alg is not None and alg != "RS256":
        return None
    n_b64 = jwk.get("n")
    e_b64 = jwk.get("e")
    if not isinstance(n_b64, str) or not isinstance(e_b64, str):
        return None
    if len(n_b64) > _MAX_RSA_MODULUS_B64_LEN or len(e_b64) > _MAX_RSA_EXPONENT_B64_LEN:
        return None
    try:
        n_bytes = _b64url_decode(n_b64)
        e_bytes = _b64url_decode(e_b64)
    except ValueError:
        return None
    n = int.from_bytes(n_bytes, "big")
    e = int.from_bytes(e_bytes, "big")
    n_bits = n.bit_length()
    if n_bits < _MIN_RSA_MODULUS_BITS or n_bits > _MAX_RSA_MODULUS_BITS or (n & 1) == 0:
        return None
    if e < 3 or (e & 1) == 0 or e >= n:
        return None
    k = (n_bits + 7) // 8
    return n, e, k


def _verify_rs256_signature(
    signing_input: bytes,
    sig_bytes: bytes,
    *,
    n: int,
    e: int,
    k: int,
) -> bool:
    if len(sig_bytes) != k:
        return False
    sig_int = int.from_bytes(sig_bytes, "big")
    if sig_int < 0 or sig_int >= n:
        return False
    em = pow(sig_int, e, n).to_bytes(k, "big")
    digest = hashlib.sha256(signing_input).digest()
    digest_info = _SHA256_DIGEST_INFO_PREFIX + digest
    ps_len = k - len(digest_info) - 3
    if ps_len < 8:
        return False
    expected_em = b"\x00\x01" + (b"\xff" * ps_len) + b"\x00" + digest_info
    return hmac.compare_digest(em, expected_em)


def _select_jwk_candidates(
    keys: list[dict[str, Any]],
    kid: str | None,
) -> list[dict[str, Any]]:
    if kid is not None:
        return [k for k in keys if isinstance(k, dict) and k.get("kid") == kid]
    return [k for k in keys if isinstance(k, dict) and k.get("kty") == "RSA"]


def _verify_rs256_jwt(
    token: str,
    keys: list[dict[str, Any]],
    *,
    expected_issuer: str,
    expected_client_id: str,
    expected_nonce: str | None = None,
    expected_sub: str | None = None,
    now: float | None = None,
    leeway_sec: int = _JWT_EXP_LEEWAY_SEC,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, Any]:
    """Verify an RS256 OIDC ID token using RFC 8017 PKCS#1 v1.5 and standard claims."""
    try:
        header_b64, payload_b64, header, payload, sig_bytes = _decode_jwt_parts(token)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _IdTokenVerificationError(
            "Malformed ID token.", code="id_token_malformed", profile=profile
        ) from exc

    if header.get("alg") != "RS256":
        raise _IdTokenVerificationError(
            "Unsupported ID token algorithm.", code="id_token_alg", profile=profile
        )
    crit = header.get("crit")
    if crit is not None and (not isinstance(crit, list) or len(crit) > 0):
        raise _IdTokenVerificationError(
            "Unsupported critical JWT header extension.",
            code="id_token_crit",
            profile=profile,
        )

    kid_raw = header.get("kid")
    if kid_raw is not None and (not isinstance(kid_raw, str) or not kid_raw):
        raise _IdTokenVerificationError(
            "Invalid ID token kid header.", code="id_token_kid", profile=profile
        )

    candidates = _select_jwk_candidates(keys, kid_raw)
    if not candidates:
        raise _IdTokenVerificationError(
            "No matching JWK found for ID token.", code="id_token_key_missing", profile=profile
        )

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    valid_key_found = False
    verified = False
    for jwk in candidates:
        parsed_key = _parse_rsa_jwk(jwk)
        if parsed_key is None:
            continue
        valid_key_found = True
        n, e, k = parsed_key
        if _verify_rs256_signature(signing_input, sig_bytes, n=n, e=e, k=k):
            verified = True
            break

    if not valid_key_found:
        raise _IdTokenVerificationError(
            "Matching JWK rejected (weak or invalid RSA key parameters).",
            code="id_token_weak_key",
            profile=profile,
        )
    if not verified:
        raise _IdTokenVerificationError(
            "ID token RS256 signature verification failed.",
            code="id_token_bad_sig",
            profile=profile,
        )

    iss = payload.get("iss")
    if not isinstance(iss, str) or not _const_eq(iss, expected_issuer):
        raise _IdTokenVerificationError(
            "ID token issuer mismatch.", code="id_token_iss", profile=profile
        )

    aud = payload.get("aud")
    aud_ok = False
    multi_aud = False
    if isinstance(aud, str):
        aud_ok = _const_eq(aud, expected_client_id)
    elif isinstance(aud, list) and aud and all(isinstance(item, str) for item in aud):
        aud_ok = any(_const_eq(item, expected_client_id) for item in aud)
        multi_aud = len(aud) > 1
    if not aud_ok:
        raise _IdTokenVerificationError(
            "ID token audience mismatch.", code="id_token_aud", profile=profile
        )

    if multi_aud or "azp" in payload:
        azp = payload.get("azp")
        if not isinstance(azp, str) or not _const_eq(azp, expected_client_id):
            raise _IdTokenVerificationError(
                "ID token authorized party mismatch.", code="id_token_aud", profile=profile
            )

    cur_now = time.time() if now is None else now
    exp_num = _parse_jwt_numeric_date(payload.get("exp"))
    if exp_num is None:
        raise _IdTokenVerificationError(
            "ID token missing valid exp claim.", code="id_token_exp", profile=profile
        )
    if cur_now > exp_num + leeway_sec:
        raise _IdTokenVerificationError(
            "ID token has expired.", code="id_token_expired", profile=profile
        )

    if "nbf" in payload:
        nbf_num = _parse_jwt_numeric_date(payload.get("nbf"))
        if nbf_num is None:
            raise _IdTokenVerificationError(
                "ID token has invalid nbf claim.", code="id_token_nbf", profile=profile
            )
        if cur_now + leeway_sec < nbf_num:
            raise _IdTokenVerificationError(
                "ID token is not yet valid.", code="id_token_nbf", profile=profile
            )

    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise _IdTokenVerificationError(
            "ID token missing non-empty sub claim.", code="id_token_sub", profile=profile
        )

    if expected_nonce is not None:
        nonce = payload.get("nonce")
        if not isinstance(nonce, str) or not _const_eq(nonce, expected_nonce):
            raise _IdTokenVerificationError(
                "ID token nonce mismatch.", code="id_token_nonce", profile=profile
            )

    if expected_sub is not None:
        if not _const_eq(sub, expected_sub):
            raise _IdTokenVerificationError(
                "ID token subject mismatch.", code="sub_mismatch", profile=profile
            )

    return payload


def _read_jwks_cache(auth_dir: Path) -> tuple[int, list[dict[str, Any]]] | None:
    if not _validate_existing_auth_dir(auth_dir):
        return None
    cached = _read_private_json(auth_dir / JWKS_CACHE_FILENAME, allow_corrupt=True)
    if cached is None:
        return None
    fetched_at = _parse_timestamp(cached.get("fetched_at"))
    keys = cached.get("keys")
    if fetched_at <= 0 or not isinstance(keys, list):
        return None
    valid_keys = [k for k in keys if isinstance(k, dict)]
    return fetched_at, valid_keys


def _fetch_and_cache_jwks(
    auth_dir: Path,
    *,
    jwks_url: str,
    timeout_sec: float,
    now: float,
    http_request_fn: HttpRequestFn | None = None,
) -> list[dict[str, Any]]:
    requester = http_request_fn or _default_http_request
    try:
        status_code, body = requester(
            "GET", jwks_url, {"Accept": "application/json"}, None, timeout_sec
        )
    except _HttpBodyTooLargeError as exc:
        raise _JwksProtocolError("JWKS endpoint response exceeded size limit.") from exc
    if status_code == 429 or status_code >= 500:
        raise OAuthTransientError(f"JWKS endpoint returned HTTP {status_code}.")
    if status_code < 200 or status_code >= 300:
        raise _JwksProtocolError(f"JWKS endpoint returned HTTP {status_code}.")
    try:
        payload = _loads_external_json(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _JwksProtocolError("JWKS endpoint returned invalid JSON.") from exc
    keys = payload.get("keys") if isinstance(payload, dict) else None
    if not isinstance(keys, list):
        raise _JwksProtocolError("JWKS response missing 'keys' list.")
    valid_keys = [k for k in keys if isinstance(k, dict)]
    _write_private_json(
        auth_dir,
        JWKS_CACHE_FILENAME,
        {"fetched_at": int(now), "keys": valid_keys},
    )
    return valid_keys


def _verify_id_token_with_jwks(
    auth_dir: Path,
    id_token: str,
    *,
    expected_issuer: str,
    expected_client_id: str,
    jwks_url: str,
    timeout_sec: float,
    now: float,
    jwt_now: float | None = None,
    expected_nonce: str | None = None,
    expected_sub: str | None = None,
    profile: str = DEFAULT_PROFILE,
    http_request_fn: HttpRequestFn | None = None,
) -> dict[str, Any]:
    """Verify an ID token against locally cached JWKS, fetching once on miss or expiry."""
    try:
        _, _, header, _, _ = _decode_jwt_parts(id_token)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _IdTokenVerificationError(
            "Malformed ID token.", code="id_token_malformed", profile=profile
        ) from exc

    kid_raw = header.get("kid")
    kid = kid_raw if isinstance(kid_raw, str) and kid_raw else None

    keys: list[dict[str, Any]] | None = None
    cached = _read_jwks_cache(auth_dir)
    if cached is not None:
        fetched_at, cached_keys = cached
        is_fresh = (now - fetched_at) < JWKS_CACHE_TTL_SEC
        if is_fresh and _select_jwk_candidates(cached_keys, kid):
            keys = cached_keys

    if keys is None:
        keys = _fetch_and_cache_jwks(
            auth_dir,
            jwks_url=jwks_url,
            timeout_sec=timeout_sec,
            now=now,
            http_request_fn=http_request_fn,
        )

    return _verify_rs256_jwt(
        id_token,
        keys,
        expected_issuer=expected_issuer,
        expected_client_id=expected_client_id,
        expected_nonce=expected_nonce,
        expected_sub=expected_sub,
        now=now if jwt_now is None else jwt_now,
        profile=profile,
    )


def _is_expired(entry: dict[str, Any], now: float) -> bool:
    expires_at = int(entry.get("expires_at") or 0)
    return expires_at <= 0 or now >= expires_at


def _needs_refresh(entry: dict[str, Any], now: float, leeway_sec: int) -> bool:
    if not entry.get("access_token"):
        return True
    if _is_expired(entry, now):
        return True
    earliest = int(entry.get("earliest_refresh_at") or 0)
    if earliest > 0 and now < earliest:
        return False
    expires_at = int(entry.get("expires_at") or 0)
    return now >= (expires_at - max(0, int(leeway_sec)))


def _require_connected_entry(
    store: dict[str, Any] | None,
    requested_profile: str | None,
) -> tuple[str, dict[str, Any]]:
    if store is None:
        target = _validate_profile_name(requested_profile) if requested_profile else DEFAULT_PROFILE
        raise OAuthAuthRequiredError(
            "Not signed in to ChatGPT.", code="not_logged_in", profile=target
        )
    target = (
        _validate_profile_name(requested_profile)
        if requested_profile is not None
        else store["active_profile"]
    )
    entry = store["profiles"].get(target)
    if entry is None:
        raise OAuthAuthRequiredError(
            f"Profile '{target}' is not configured.", code="not_logged_in", profile=target
        )
    status = entry.get("status", "reauth_required")
    if status == "logged_out":
        raise OAuthAuthRequiredError(
            f"Profile '{target}' is signed out.", code="logged_out", profile=target
        )
    if status != "connected":
        raise OAuthAuthRequiredError(
            f"Profile '{target}' requires re-authentication.",
            code="reauth_required",
            profile=target,
        )
    _require_nonblank_connected_tokens(entry, target)
    if not _has_required_scope(entry.get("scope", "")):
        raise OAuthAuthRequiredError(
            f"Profile '{target}' is missing required scope '{REQUIRED_SCOPE}'.",
            code="missing_scope",
            profile=target,
        )
    bad_token_field = _find_invalid_token_field(entry)
    if bad_token_field:
        raise OAuthAuthRequiredError(
            f"Profile '{target}' has an invalid stored {bad_token_field}; please sign in again.",
            code="invalid_token",
            profile=target,
        )
    return target, entry


def _handle_jwks_unreachable_sub_check(
    auth_dir: Path,
    store: dict[str, Any],
    target_profile: str,
    entry: dict[str, Any],
    id_token: str,
) -> None:
    """When JWKS is temporarily unreachable during refresh, still enforce ``sub`` continuity."""
    expected_sub = entry.get("account_sub") or ""
    try:
        unverified = _decode_jwt_payload_unverified(id_token)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _clear_entry_tokens(entry, status="reauth_required", last_error="id_token_malformed")
        _write_store(auth_dir, store, strict_profiles=(target_profile,))
        raise OAuthAuthRequiredError(
            "Malformed ID token received during refresh.",
            code="id_token_malformed",
            profile=target_profile,
        ) from exc

    sub = unverified.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        _clear_entry_tokens(entry, status="reauth_required", last_error="id_token_sub")
        _write_store(auth_dir, store, strict_profiles=(target_profile,))
        raise OAuthAuthRequiredError(
            "ID token missing subject claim.",
            code="id_token_sub",
            profile=target_profile,
        )
    if expected_sub and not _const_eq(sub, expected_sub):
        _clear_entry_tokens(entry, status="reauth_required", last_error="sub_mismatch")
        _write_store(auth_dir, store, strict_profiles=(target_profile,))
        raise OAuthAuthRequiredError(
            "Refreshed ID token subject does not match signed-in account.",
            code="sub_mismatch",
            profile=target_profile,
        )


def stat_signature(auth_dir: Path | str) -> tuple[int, int, int, int, int] | None:
    """Lightweight hot-reload probe via ``os.lstat`` on ``auth_dir`` and ``chatgpt.json``."""
    auth_path = Path(auth_dir)
    store_path = auth_path / STORE_FILENAME
    try:
        dir_st = os.lstat(auth_path)
        file_st = os.lstat(store_path)
    except OSError:
        return None
    return (
        dir_st.st_mode,
        file_st.st_mtime_ns,
        file_st.st_size,
        file_st.st_ino,
        file_st.st_mode,
    )


def _unconfigured_status(
    *,
    exists: bool,
    active_profile: str,
    profile: str,
    profiles: list[str],
    permissions_ok: bool = True,
) -> dict[str, Any]:
    return {
        "exists": exists,
        "active_profile": active_profile,
        "profile": profile,
        "profiles": profiles,
        "status": "not_configured",
        "connected": False,
        "permissions_ok": permissions_ok,
        "has_access_token": False,
        "has_refresh_token": False,
        "has_required_scope": False,
        "client_id_prefix": "",
        "account_sub": "",
        "account_email_masked": "",
        "expires_at": None,
        "earliest_refresh_at": None,
        "obtained_at": None,
        "refreshed_at": None,
        "id_token_verify_pending": False,
        "last_error": "",
    }


def read_status(
    auth_dir: Path | str,
    *,
    profile: str | None = None,
) -> dict[str, Any]:
    """Return a pure-offline, redacted status snapshot with zero plaintext tokens."""
    auth_path = Path(auth_dir)
    if profile is not None:
        _validate_profile_name(profile)

    dir_exists, dir_private = _inspect_auth_dir(auth_path, require_private=False)
    if not dir_exists:
        return _unconfigured_status(
            exists=False,
            active_profile=DEFAULT_PROFILE,
            profile=profile or DEFAULT_PROFILE,
            profiles=[],
            permissions_ok=True,
        )

    store, file_private = _read_store_with_privacy(auth_path, require_private=False)
    permissions_ok = bool(dir_private and file_private)
    if store is None:
        return _unconfigured_status(
            exists=False,
            active_profile=DEFAULT_PROFILE,
            profile=profile or DEFAULT_PROFILE,
            profiles=[],
            permissions_ok=permissions_ok,
        )

    active = store["active_profile"]
    target = profile or active
    entry = store["profiles"].get(target)
    profiles_list = sorted(store["profiles"].keys())
    if entry is None:
        return _unconfigured_status(
            exists=True,
            active_profile=active,
            profile=target,
            profiles=profiles_list,
            permissions_ok=permissions_ok,
        )

    _require_nonblank_connected_tokens(entry, target)
    bad_token_field = _find_invalid_token_field(entry)
    access_token_ok = _is_valid_token_value(entry["access_token"])
    refresh_token_ok = _is_valid_token_value(entry["refresh_token"])
    status = "reauth_required" if bad_token_field else entry["status"]
    last_error = "invalid_token" if bad_token_field else entry["last_error"]
    return {
        "exists": True,
        "active_profile": active,
        "profile": target,
        "profiles": profiles_list,
        "status": status,
        "connected": (
            not bad_token_field
            and status == "connected"
            and _has_required_scope(entry["scope"])
        ),
        "permissions_ok": permissions_ok,
        "has_access_token": access_token_ok,
        "has_refresh_token": refresh_token_ok,
        "has_required_scope": _has_required_scope(entry["scope"]),
        "client_id_prefix": _mask_client_id(entry["client_id"]),
        "account_sub": entry["account_sub"],
        "account_email_masked": _mask_email(entry["account_email"]),
        "expires_at": entry["expires_at"] or None,
        "earliest_refresh_at": entry["earliest_refresh_at"] or None,
        "obtained_at": entry["obtained_at"] or None,
        "refreshed_at": entry["refreshed_at"] or None,
        "id_token_verify_pending": bool(entry["id_token_verify_pending"]),
        "last_error": last_error,
    }


def set_active_profile(auth_dir: Path | str, profile: str) -> str:
    """Switch ``active_profile`` in ``chatgpt.json`` to an existing profile."""
    auth_path = Path(auth_dir)
    target = _validate_profile_name(profile)
    if not _validate_existing_auth_dir(auth_path):
        raise OAuthStorageError(f"Profile '{target}' does not exist.")
    with _acquire_lock(auth_path, STORE_LOCK_FILENAME, blocking=True):
        store = _read_store(auth_path)
        if store is None or target not in store["profiles"]:
            raise OAuthStorageError(f"Profile '{target}' does not exist.")
        store["active_profile"] = target
        _write_store(auth_path, store, strict_profiles=())
    return target


def _reconcile_pending_id_token(
    auth_path: Path,
    store: dict[str, Any],
    target_profile: str,
    entry: dict[str, Any],
    *,
    endpoints: OAuthEndpoints,
    timeout_sec: float,
    now: float,
    http_request_fn: HttpRequestFn | None,
    deadline: float | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> None:
    """Reconcile any pending ID-token verification while holding ``chatgpt.lock``."""
    if not entry["id_token_verify_pending"]:
        return
    pending_id_token = entry["id_token"]
    if not pending_id_token:
        entry["id_token_verify_pending"] = False
        entry["id_token_received_at"] = None
        _write_store(auth_path, store, strict_profiles=(target_profile,))
        return
    _check_cancel(cancel_check)
    received_at = entry.get("id_token_received_at")
    jwt_now = received_at if (received_at is not None and received_at < now) else now
    try:
        eff_timeout = _remaining_deadline_timeout(
            deadline, timeout_sec, context="JWKS verification"
        )
        claims = _verify_id_token_with_jwks(
            auth_path,
            pending_id_token,
            expected_issuer=endpoints.issuer,
            expected_client_id=entry["client_id"],
            jwks_url=endpoints.jwks_url,
            timeout_sec=eff_timeout,
            now=now,
            jwt_now=jwt_now,
            expected_sub=entry["account_sub"] or None,
            profile=target_profile,
            http_request_fn=http_request_fn,
        )
    except _IdTokenVerificationError as exc:
        _clear_entry_tokens(entry, status="reauth_required", last_error=exc.code)
        _write_store(auth_path, store, strict_profiles=(target_profile,))
        raise
    except OAuthTransientError:
        _handle_jwks_unreachable_sub_check(
            auth_path, store, target_profile, entry, pending_id_token
        )
    else:
        entry["id_token_verify_pending"] = False
        entry["id_token_received_at"] = None
        entry["account_sub"] = str(claims["sub"])
        email = claims.get("email")
        if isinstance(email, str) and email.strip():
            entry["account_email"] = email.strip()
        entry["last_error"] = ""
        _write_store(auth_path, store, strict_profiles=(target_profile,))


def _perform_refresh_locked(
    auth_path: Path,
    store: dict[str, Any],
    target_profile: str,
    entry: dict[str, Any],
    *,
    endpoints: OAuthEndpoints,
    timeout_sec: float,
    cancel_check: Callable[[], bool] | None,
    clock: Callable[[], float],
    http_request_fn: HttpRequestFn | None,
    deadline: float | None = None,
) -> AccessTokenResult:
    """Execute OAuth refresh_token rotation while holding ``chatgpt.lock``."""
    original_entry = dict(entry)

    def _invalidate_for_reauth(
        err_code: str,
        message: str,
        *,
        last_error: str | None = None,
        cause: BaseException | None = None,
    ) -> NoReturn:
        # Restore the pre-write entry snapshot before clearing tokens so oversized
        # mutated fields (e.g. scope/token_type) cannot fail the 1 MiB store write.
        restored = dict(original_entry)
        _clear_entry_tokens(
            restored,
            status="reauth_required",
            last_error=err_code if last_error is None else last_error,
        )
        store["profiles"][target_profile] = restored
        _write_store(auth_path, store, strict_profiles=(target_profile,))
        exc = OAuthAuthRequiredError(message, code=err_code, profile=target_profile)
        if cause is not None:
            raise exc from cause
        raise exc

    refresh_token = entry["refresh_token"]
    client_id = entry["client_id"]
    if not _is_valid_token_value(refresh_token) or not client_id or client_id == DYNAMIC_CLIENT_ID:
        _invalidate_for_reauth(
            "reauth_required",
            f"Profile '{target_profile}' cannot be refreshed and must sign in again.",
            last_error="missing_refresh_credentials",
        )

    _check_cancel(cancel_check)
    eff_token_timeout = _remaining_deadline_timeout(
        deadline, timeout_sec, context="Token refresh"
    )
    try:
        status_code, resp_json, raw_body = _post_form_json(
            endpoints.token_url,
            {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_token,
                "resource": endpoints.resource,
            },
            timeout_sec=eff_token_timeout,
            http_request_fn=http_request_fn,
        )
    except OAuthTransientError as exc:
        if exc.status_code == 200:
            _invalidate_for_reauth(
                "invalid_refresh_response",
                "Token refresh response was interrupted or exceeded size limit after HTTP 200; please sign in again.",
                cause=exc,
            )
        raise

    if status_code != 200:
        err_code = _extract_oauth_error_code(status_code, raw_body)
        if status_code in _TERMINAL_HTTP_STATUSES and err_code in _REAUTH_ERROR_CODES:
            _invalidate_for_reauth(
                err_code,
                f"ChatGPT session expired ({err_code}); please sign in again.",
            )
        raise OAuthTransientError(
            f"Token refresh failed temporarily ({err_code})."
        )

    if resp_json is None:
        # Upstream returned HTTP 200 and may have rotated refresh_token; never retry
        # with the stale local refresh_token after an unreadable 200 payload.
        _invalidate_for_reauth(
            "invalid_refresh_response",
            "Token refresh returned an unreadable response; please sign in again.",
        )

    new_access_token = resp_json.get("access_token")
    raw_refresh = resp_json.get("refresh_token")
    if raw_refresh is not None and not _is_valid_token_value(raw_refresh):
        _invalidate_for_reauth(
            "invalid_refresh_response",
            "Token refresh returned an invalid refresh_token; please sign in again.",
        )
    has_returned_refresh = isinstance(raw_refresh, str)
    if not _is_valid_token_value(new_access_token):
        if has_returned_refresh or (
            isinstance(new_access_token, str) and bool(new_access_token.strip())
        ):
            # The upstream server already rotated refresh_token or returned a polluted
            # access_token; never retain stale credentials or emit unsafe token chars.
            _invalidate_for_reauth(
                "invalid_refresh_response",
                "Token refresh returned an invalid response; please sign in again.",
            )
        raise OAuthTransientError("Token refresh response missing access_token.")

    raw_scope = resp_json.get("scope")
    new_scope = raw_scope.strip() if isinstance(raw_scope, str) else ""
    if new_scope and not _has_required_scope(new_scope):
        _invalidate_for_reauth(
            "missing_scope",
            f"Refreshed token is missing required scope '{REQUIRED_SCOPE}'.",
            last_error="missing_required_scope",
        )
    effective_scope = new_scope or entry["scope"]

    if "id_token" in resp_json and resp_json["id_token"] is not None:
        raw_id_token = resp_json["id_token"]
        if not isinstance(raw_id_token, str) or not raw_id_token.strip():
            _invalidate_for_reauth(
                "id_token_malformed",
                "Token refresh response contained an invalid id_token.",
            )
        new_id_token = raw_id_token
    else:
        new_id_token = ""

    new_refresh_token = raw_refresh if has_returned_refresh else refresh_token
    raw_token_type = resp_json.get("token_type")
    stripped_token_type = raw_token_type.strip() if isinstance(raw_token_type, str) else ""
    new_token_type = (
        stripped_token_type
        if _is_valid_token_value(stripped_token_type)
        else entry["token_type"]
    )
    now_received = clock()
    expires_in = _parse_expires_in(resp_json.get("expires_in"), default=3600)
    new_expires_at = int(now_received) + expires_in
    new_earliest = _parse_timestamp(resp_json.get("earliest_refresh_at"))

    # Persist rotated tokens immediately before any JWKS network I/O so an
    # interruption never loses a one-time rotated refresh_token.
    updated_entry = dict(original_entry)
    updated_entry["status"] = "connected"
    updated_entry["access_token"] = new_access_token
    updated_entry["refresh_token"] = new_refresh_token
    updated_entry["token_type"] = new_token_type
    updated_entry["scope"] = effective_scope
    updated_entry["expires_at"] = new_expires_at
    updated_entry["earliest_refresh_at"] = new_earliest
    updated_entry["refreshed_at"] = int(now_received)
    updated_entry["last_error"] = ""
    if new_id_token:
        updated_entry["id_token"] = new_id_token
        updated_entry["id_token_verify_pending"] = True
        updated_entry["id_token_received_at"] = float(now_received)
    store["profiles"][target_profile] = updated_entry
    try:
        _write_store(auth_path, store, strict_profiles=(target_profile,))
    except _PostReplaceSyncError:
        # os.replace() already committed the rotated credentials on disk; never
        # overwrite them back to reauth_required on a trailing directory fsync
        # or post-replace Windows ACL hardening error.
        raise
    except OAuthStorageError as exc:
        _invalidate_for_reauth(
            "store_write_failed",
            "Refreshed credentials could not be persisted; please sign in again.",
            cause=exc,
        )

    # Verify newly rotated ID token (pre-existing pending tokens were already reconciled).
    if new_id_token:
        _reconcile_pending_id_token(
            auth_path,
            store,
            target_profile,
            updated_entry,
            endpoints=endpoints,
            timeout_sec=timeout_sec,
            now=now_received,
            http_request_fn=http_request_fn,
            deadline=deadline,
            cancel_check=cancel_check,
        )

    now_after = clock()
    if updated_entry["expires_at"] <= now_after:
        raise OAuthTransientError("Refreshed access token expired before use")

    return AccessTokenResult(
        access_token=new_access_token,
        profile=target_profile,
        account_sub=updated_entry["account_sub"],
        expires_at=updated_entry["expires_at"],
        token_type=updated_entry["token_type"],
        refreshed=True,
    )


def get_access_token(
    auth_dir: Path | str,
    *,
    profile: str | None = None,
    force_refresh: bool = False,
    rejected_access_token: str | None = None,
    expected_account_sub: str | None = None,
    refresh_leeway_sec: int = DEFAULT_REFRESH_LEEWAY_SEC,
    timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
    cancel_check: Callable[[], bool] | None = None,
    endpoints: OAuthEndpoints = DEFAULT_ENDPOINTS,
    now_fn: Callable[[], float] | None = None,
    http_request_fn: HttpRequestFn | None = None,
) -> AccessTokenResult:
    """Return a valid ChatGPT access token, refreshing under ``chatgpt.lock`` when needed.

    When retrying after an upstream HTTP 401 with ``rejected_access_token``, callers
    should also pass the original ``AccessTokenResult.profile`` and ``account_sub``
    explicitly so retries remain pinned to the same account even if ``active_profile``
    changes or the same profile is re-logged-in with a different account concurrently.
    """
    _check_cancel(cancel_check)
    auth_path = Path(auth_dir)
    if profile is not None:
        _validate_profile_name(profile)
    clock = now_fn or time.time
    op_deadline = time.monotonic() + max(0.0, float(timeout_sec))
    rejected_tok = (
        rejected_access_token
        if isinstance(rejected_access_token, str) and rejected_access_token
        else ""
    )
    expected_sub = (
        expected_account_sub.strip()
        if isinstance(expected_account_sub, str) and expected_account_sub.strip()
        else ""
    )

    def _assert_account_sub(actual_sub: str, prof: str) -> None:
        if expected_sub and not _const_eq(actual_sub or "", expected_sub):
            raise OAuthAuthRequiredError(
                f"Profile '{prof}' switched to a different ChatGPT account.",
                code="account_switched",
                profile=prof,
            )

    # Lockless fast path (enforces private directory and file permissions).
    if not _validate_existing_auth_dir(auth_path, require_private=True):
        raise OAuthAuthRequiredError(
            "Not signed in to ChatGPT.",
            code="not_logged_in",
            profile=profile or DEFAULT_PROFILE,
        )
    fast_store = _read_store(auth_path, require_private=True)
    target_profile, fast_entry = _require_connected_entry(fast_store, profile)
    _assert_account_sub(fast_entry["account_sub"], target_profile)
    seen_access_token = fast_entry["access_token"]
    now = clock()
    if (
        not force_refresh
        and not fast_entry["id_token_verify_pending"]
        and seen_access_token
        and not _needs_refresh(fast_entry, now, refresh_leeway_sec)
    ):
        return AccessTokenResult(
            access_token=seen_access_token,
            profile=target_profile,
            account_sub=fast_entry["account_sub"],
            expires_at=fast_entry["expires_at"],
            token_type=fast_entry["token_type"],
            refreshed=False,
        )

    # Serialized slow path under chatgpt.lock.
    # Pin 401-dedup retries to the initially observed profile so an active_profile switch
    # while waiting for the lock cannot mistake another account's token for a rotation.
    locked_profile = profile if profile is not None else (target_profile if rejected_tok else None)
    _check_cancel(cancel_check)
    with _acquire_lock_bounded(
        auth_path,
        STORE_LOCK_FILENAME,
        deadline=op_deadline,
        cancel_check=cancel_check,
    ):
        _check_cancel(cancel_check)
        store = _read_store(auth_path, require_private=True)
        target_profile, entry = _require_connected_entry(store, locked_profile)
        _assert_account_sub(entry["account_sub"], target_profile)
        assert store is not None
        now = clock()

        rotated_by_peer = bool(
            entry["access_token"]
            and not _is_expired(entry, now)
            and (
                (rejected_tok and not _const_eq(entry["access_token"], rejected_tok))
                or (
                    seen_access_token
                    and not _const_eq(entry["access_token"], seen_access_token)
                )
            )
        )
        need_refresh = (
            not entry["access_token"]
            or _is_expired(entry, now)
            or (
                not rotated_by_peer
                and (force_refresh or _needs_refresh(entry, now, refresh_leeway_sec))
            )
        )

        # Always reconcile any pre-existing pending ID token before returning or refreshing
        # so a new refresh cannot silently overwrite a compromised pending ID token.
        _reconcile_pending_id_token(
            auth_path,
            store,
            target_profile,
            entry,
            endpoints=endpoints,
            timeout_sec=timeout_sec,
            now=now,
            http_request_fn=http_request_fn,
            deadline=op_deadline,
            cancel_check=cancel_check,
        )
        _assert_account_sub(entry["account_sub"], target_profile)

        if not need_refresh:
            now_after_reconcile = clock()
            if entry["expires_at"] <= now_after_reconcile:
                need_refresh = True

        if not need_refresh:
            return AccessTokenResult(
                access_token=entry["access_token"],
                profile=target_profile,
                account_sub=entry["account_sub"],
                expires_at=entry["expires_at"],
                token_type=entry["token_type"],
                refreshed=False,
            )

        refreshed_res = _perform_refresh_locked(
            auth_path,
            store,
            target_profile,
            entry,
            endpoints=endpoints,
            timeout_sec=timeout_sec,
            cancel_check=cancel_check,
            clock=clock,
            http_request_fn=http_request_fn,
            deadline=op_deadline,
        )
        _assert_account_sub(refreshed_res.account_sub, refreshed_res.profile)
        return refreshed_res


def require_401_account_sub(
    *,
    profile: str,
    account_sub: str,
    login_cmd: str = "",
) -> str:
    """Return a stripped ``account_sub`` pinned for a 401 refresh, or raise ``OAuthAuthRequiredError``."""
    cleaned_sub = (account_sub or "").strip()
    if cleaned_sub:
        return cleaned_sub
    prof = (profile or "").strip() or DEFAULT_PROFILE
    cmd = (login_cmd or "").strip()
    suffix = f"run '{cmd}'." if cmd else "please sign in again."
    raise OAuthAuthRequiredError(
        "ChatGPT OAuth credentials are missing account identity (account_sub); "
        f"refusing 401 retry — {suffix}",
        code="missing_account_sub",
        profile=prof,
    )


def is_fresh_401_token(
    *,
    profile: str,
    expected_sub: str,
    actual_sub: str,
    rejected_token: str,
    access_token: str,
    login_cmd: str = "",
) -> bool:
    """Verify a post-401 refreshed token stayed on ``expected_sub`` and rotated off ``rejected_token``.

    Raises ``OAuthAuthRequiredError(code="account_switched")`` when ``expected_sub`` or
    ``actual_sub`` is empty or mismatched. Returns ``False`` when ``access_token`` is
    empty/invalid or identical to ``rejected_token``; returns ``True`` when safe to retry.
    """
    exp_sub = (expected_sub or "").strip()
    act_sub = (actual_sub or "").strip()
    if not exp_sub or not act_sub or not _const_eq(act_sub, exp_sub):
        prof = (profile or "").strip() or DEFAULT_PROFILE
        cmd = (login_cmd or "").strip()
        suffix = f" — run '{cmd}'." if cmd else "."
        raise OAuthAuthRequiredError(
            "ChatGPT OAuth account changed during 401 refresh; "
            f"refusing cross-account retry{suffix}",
            code="account_switched",
            profile=prof,
        )
    if not _is_valid_token_value(access_token) or _const_eq(access_token, rejected_token or ""):
        return False
    return True


def _should_keepalive_refresh(
    entry: dict[str, Any] | None,
    now: float,
    max_age_sec: int,
) -> bool:
    if (
        entry is None
        or entry["status"] != "connected"
        or not _is_valid_token_value(entry["refresh_token"])
        or bool(_find_invalid_token_field(entry))
        or not _has_required_scope(entry["scope"])
    ):
        return False
    last_ts = entry["refreshed_at"] or entry["obtained_at"] or 0
    if last_ts > 0 and (now - last_ts) < max(0, int(max_age_sec)):
        return False
    if not _is_expired(entry, now):
        earliest = int(entry.get("earliest_refresh_at") or 0)
        if earliest > 0 and now < earliest:
            return False
    return True


def maybe_keepalive_refresh(
    auth_dir: Path | str,
    *,
    max_age_sec: int = DEFAULT_KEEPALIVE_MAX_AGE_SEC,
    timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
    cancel_check: Callable[[], bool] | None = None,
    endpoints: OAuthEndpoints = DEFAULT_ENDPOINTS,
    now_fn: Callable[[], float] | None = None,
    http_request_fn: HttpRequestFn | None = None,
) -> bool:
    """Silently refresh the active connected profile when older than ``max_age_sec``."""
    _check_cancel(cancel_check)
    auth_path = Path(auth_dir)
    if not _validate_existing_auth_dir(auth_path, require_private=True):
        return False
    store = _read_store(auth_path, require_private=True)
    if store is None:
        return False
    active = store["active_profile"]
    active_entry = store["profiles"].get(active)
    if active_entry is not None:
        _require_nonblank_connected_tokens(active_entry, active)
    clock = now_fn or time.time
    now = clock()
    if not _should_keepalive_refresh(active_entry, now, max_age_sec):
        return False

    op_deadline = time.monotonic() + max(0.0, float(timeout_sec))
    _check_cancel(cancel_check)
    try:
        lock_cm = _acquire_lock_bounded(
            auth_path,
            STORE_LOCK_FILENAME,
            deadline=op_deadline,
            cancel_check=cancel_check,
        )
    except OAuthTransientError:
        return False
    with lock_cm:
        _check_cancel(cancel_check)
        store = _read_store(auth_path, require_private=True)
        if store is None:
            return False
        active = store["active_profile"]
        entry = store["profiles"].get(active)
        if entry is not None:
            _require_nonblank_connected_tokens(entry, active)
        now = clock()
        if not _should_keepalive_refresh(entry, now, max_age_sec):
            return False
        assert entry is not None

        try:
            _reconcile_pending_id_token(
                auth_path,
                store,
                active,
                entry,
                endpoints=endpoints,
                timeout_sec=timeout_sec,
                now=now,
                http_request_fn=http_request_fn,
                deadline=op_deadline,
                cancel_check=cancel_check,
            )
            result = _perform_refresh_locked(
                auth_path,
                store,
                active,
                entry,
                endpoints=endpoints,
                timeout_sec=timeout_sec,
                cancel_check=cancel_check,
                clock=clock,
                http_request_fn=http_request_fn,
                deadline=op_deadline,
            )
        except (OAuthTransientError, OAuthAuthRequiredError, _JwksProtocolError):
            return False
        return result.refreshed


def _default_open_browser(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if sys.platform == "darwin":
        cmd = ["/usr/bin/open", url]
    elif sys.platform.startswith("linux"):
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return False
        xdg_open = shutil.which("xdg-open")
        if not xdg_open:
            return False
        cmd = [xdg_open, url]
    elif os.name != "posix":
        startfile = getattr(os, "startfile", None)
        if callable(startfile):
            try:
                startfile(url)
                return True
            except OSError:
                pass
        try:
            import webbrowser

            return bool(webbrowser.open(url))
        except Exception:
            return False
    else:
        return False
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10.0,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _parse_callback_query(
    query: str,
    *,
    expected_state: str,
) -> _CallbackPayload | None:
    params = urllib.parse.parse_qs(query, keep_blank_values=True)
    state_vals = params.get("state")
    if not state_vals or len(state_vals) != 1 or not state_vals[0]:
        return None
    if not _const_eq(state_vals[0], expected_state):
        return None
    error_vals = params.get("error")
    if error_vals is not None and len(error_vals) != 1:
        return None
    code_vals = params.get("code")
    if code_vals is not None and len(code_vals) != 1:
        return None
    client_vals = params.get("client_id")
    if client_vals is not None and len(client_vals) != 1:
        return None
    cb_client_id = client_vals[0].strip() if client_vals else ""
    if error_vals and error_vals[0].strip():
        return _CallbackPayload(
            error=_sanitize_error_code(error_vals[0], "access_denied"),
            client_id=cb_client_id,
        )
    if code_vals and code_vals[0].strip():
        return _CallbackPayload(
            code=code_vals[0].strip(),
            client_id=cb_client_id,
        )
    return None


def _effective_url_port(parsed: urllib.parse.SplitResult) -> int | None:
    port = parsed.port
    if port is not None:
        return port
    scheme = parsed.scheme.lower()
    if scheme == "http":
        return 80
    if scheme == "https":
        return 443
    return None


def _parse_pasted_callback_url(
    line: str,
    *,
    expected_state: str,
    expected_redirect_uri: str | None = None,
) -> _CallbackPayload | None:
    text = line.strip()
    if not text:
        return None
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return None

    if text.startswith("?"):
        query = parsed.query or text[1:]
        if not query:
            return None
        return _parse_callback_query(query, expected_state=expected_state)

    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None

    if expected_redirect_uri is not None:
        try:
            expected = urllib.parse.urlsplit(expected_redirect_uri)
            parsed_port = _effective_url_port(parsed)
            expected_port = _effective_url_port(expected)
        except ValueError:
            return None
        if (
            parsed.scheme.lower() != expected.scheme.lower()
            or (parsed.hostname or "").lower() != (expected.hostname or "").lower()
            or parsed_port != expected_port
            or parsed.path != expected.path
        ):
            return None

    if not parsed.query:
        return None
    return _parse_callback_query(parsed.query, expected_state=expected_state)


class _LoopbackCallbackServer(HTTPServer):
    allow_reuse_address = True

    def __init__(self, port: int, expected_state: str) -> None:
        self.expected_state = expected_state
        self.callback_payload: _CallbackPayload | None = None
        self.client_timeout_sec: float = _CALLBACK_CLIENT_TIMEOUT_SEC
        super().__init__(("127.0.0.1", port), _LoopbackCallbackHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Silently ignore aborted or timed-out preconnect/half-open connections.
        return


class _LoopbackCallbackHandler(BaseHTTPRequestHandler):
    server: _LoopbackCallbackServer

    def setup(self) -> None:
        self.timeout = self.server.client_timeout_sec
        super().setup()

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (TimeoutError, OSError):
            self.close_connection = True

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_static(self, status_code: int, body: bytes, content_type: str) -> None:
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urllib.parse.urlsplit(self.path)
        except ValueError:
            self._send_static(400, _CALLBACK_ERROR_HTML, "text/html; charset=utf-8")
            return
        if parsed.path != CALLBACK_PATH:
            self._send_static(404, b"Not Found\n", "text/plain; charset=utf-8")
            return
        payload = _parse_callback_query(
            parsed.query, expected_state=self.server.expected_state
        )
        if payload is None:
            self._send_static(400, _CALLBACK_ERROR_HTML, "text/html; charset=utf-8")
            return
        self.server.callback_payload = payload
        if payload.error:
            self._send_static(400, _CALLBACK_ERROR_HTML, "text/html; charset=utf-8")
            return
        self._send_static(200, _CALLBACK_SUCCESS_HTML, "text/html; charset=utf-8")


def _find_line_break(buf: bytes) -> int:
    lf = buf.find(b"\n")
    cr = buf.find(b"\r")
    if lf < 0:
        return cr
    if cr < 0:
        return lf
    return min(lf, cr)


def supports_stdin_callback_paste() -> bool:
    """Return True on platforms where ``_wait_for_callback`` monitors stdin for pasted callback URLs."""
    return os.name == "posix"


def _wait_for_callback(
    server: _LoopbackCallbackServer,
    *,
    expected_state: str,
    expected_redirect_uri: str | None = None,
    timeout_sec: float,
    notify: Callable[[str], None],
    stdin_stream: Any,
    allow_stdin_paste: bool | None,
    cancel_check: Callable[[], bool] | None,
) -> _CallbackPayload:
    sel = selectors.DefaultSelector()
    stdin_fd: int | None = None
    stdin_buf = b""
    stdin_discarding = False
    try:
        sel.register(server.socket, selectors.EVENT_READ, data="http")

        if supports_stdin_callback_paste():  # pragma: no branch - POSIX runtime
            stream = sys.stdin if stdin_stream is None else stdin_stream
            use_stdin = False
            if allow_stdin_paste is True:
                use_stdin = stream is not None
            elif allow_stdin_paste is None and stream is not None:
                try:
                    use_stdin = bool(stream.isatty())
                except (AttributeError, OSError, ValueError):
                    use_stdin = False
            if use_stdin and stream is not None:
                try:
                    fd = stream.fileno()
                    if isinstance(fd, int) and fd >= 0:
                        sel.register(fd, selectors.EVENT_READ, data="stdin")
                        stdin_fd = fd
                except (AttributeError, OSError, ValueError):
                    stdin_fd = None

        deadline = time.monotonic() + timeout_sec
        while server.callback_payload is None:
            _check_cancel(cancel_check)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OAuthLoginError("Login timed out waiting for authorization callback.")
            wait_sec = min(remaining, 0.25) if cancel_check is not None else remaining
            events = sel.select(timeout=wait_sec)
            for key, _ in events:
                if key.data == "http":
                    _check_cancel(cancel_check)
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise OAuthLoginError("Login timed out waiting for authorization callback.")
                    base_timeout = (
                        _CALLBACK_CANCEL_CLIENT_TIMEOUT_SEC
                        if cancel_check is not None
                        else _CALLBACK_CLIENT_TIMEOUT_SEC
                    )
                    server.client_timeout_sec = min(base_timeout, max(0.05, rem))
                    server.timeout = min(0.1, max(0.05, rem))
                    server.handle_request()
                    if server.callback_payload is not None:
                        break
                elif key.data == "stdin" and stdin_fd is not None:
                    try:
                        chunk = os.read(stdin_fd, 4096)
                    except OSError:
                        sel.unregister(stdin_fd)
                        stdin_fd = None
                        continue
                    if not chunk:
                        sel.unregister(stdin_fd)
                        stdin_fd = None
                        continue
                    stdin_buf += chunk
                    if stdin_discarding:
                        sep_idx = _find_line_break(stdin_buf)
                        if sep_idx >= 0:
                            stdin_buf = stdin_buf[sep_idx + 1 :]
                            stdin_discarding = False
                        else:
                            stdin_buf = b""
                            continue
                    while (sep_idx := _find_line_break(stdin_buf)) >= 0:
                        raw_line = stdin_buf[:sep_idx]
                        stdin_buf = stdin_buf[sep_idx + 1 :]
                        if len(raw_line) > _MAX_STDIN_BUFFER_BYTES:
                            notify("Ignored pasted input: line exceeds maximum length.")
                            continue
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        pasted = _parse_pasted_callback_url(
                            line,
                            expected_state=expected_state,
                            expected_redirect_uri=expected_redirect_uri,
                        )
                        if pasted is None:
                            notify("Ignored pasted input: invalid callback URL or state.")
                            continue
                        server.callback_payload = pasted
                        break
                    if server.callback_payload is not None:
                        break
                    if len(stdin_buf) > _MAX_STDIN_BUFFER_BYTES:
                        stdin_buf = b""
                        stdin_discarding = True
                        notify("Ignored pasted input: line exceeds maximum length.")

        _check_cancel(cancel_check)
        if time.monotonic() >= deadline:
            server.callback_payload = None
            raise OAuthLoginError("Login timed out waiting for authorization callback.")
        return server.callback_payload
    finally:
        sel.close()


def login(
    auth_dir: Path | str,
    *,
    profile: str = DEFAULT_PROFILE,
    new_account: bool = False,
    no_browser: bool = False,
    port: int = 0,
    timeout_sec: float = DEFAULT_LOGIN_TIMEOUT_SEC,
    http_timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
    app_name: str = DEFAULT_APP_NAME,
    scopes: str = DEFAULT_SCOPES,
    prompt_message: str = DEFAULT_PROMPT_MESSAGE,
    endpoints: OAuthEndpoints = DEFAULT_ENDPOINTS,
    open_browser_fn: Callable[[str], bool] | None = None,
    notify_fn: Callable[[str], None] | None = None,
    stdin_stream: Any = None,
    allow_stdin_paste: bool | None = None,
    cancel_check: Callable[[], bool] | None = None,
    now_fn: Callable[[], float] | None = None,
    http_request_fn: HttpRequestFn | None = None,
) -> LoginResult:
    """Run an interactive loopback OAuth 2.0 + PKCE + OIDC ChatGPT login."""
    _check_cancel(cancel_check)
    auth_path = Path(auth_dir)
    target_profile = _validate_profile_name(profile)
    if isinstance(port, bool) or not isinstance(port, int) or port < 0 or port > 65535:
        raise OAuthLoginError("Invalid callback port.")
    if timeout_sec <= 0:
        raise OAuthLoginError("Login timeout must be positive.")

    clock = now_fn or time.time

    def _notify(msg: str) -> None:
        if notify_fn is not None:
            notify_fn(msg)
        else:
            sys.stderr.write(msg + "\n")
            sys.stderr.flush()

    try:
        login_lock = _acquire_lock(auth_path, LOGIN_LOCK_FILENAME, blocking=False)
    except LockBusyError as exc:
        raise OAuthLoginError("Another ChatGPT login is already in progress.") from exc

    with login_lock:
        # Read existing client registration metadata under store lock.
        existing_client_id = ""
        existing_host_id = ""
        with _acquire_lock(auth_path, STORE_LOCK_FILENAME, blocking=True):
            existing_store = _read_store(auth_path)
            if existing_store is not None:
                existing_entry = existing_store["profiles"].get(target_profile)
                if existing_entry is not None:
                    existing_client_id = existing_entry.get("client_id", "")
                    existing_host_id = existing_entry.get("ext_agent_host_id", "")

        reused_client = bool(
            not new_account
            and existing_client_id
            and existing_client_id != DYNAMIC_CLIENT_ID
        )
        if reused_client:
            auth_client_id = existing_client_id
            ext_agent_host_id = existing_host_id or f"urn:uuid:{uuid.uuid4()}"
        else:
            auth_client_id = DYNAMIC_CLIENT_ID
            ext_agent_host_id = f"urn:uuid:{uuid.uuid4()}"

        code_verifier, code_challenge = _generate_pkce_pair()
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)

        try:
            server = _LoopbackCallbackServer(port, state)
        except OSError as exc:
            raise OAuthLoginError(
                f"Failed to bind loopback callback server: {exc.strerror or exc}"
            ) from exc

        try:
            actual_port = int(server.server_address[1])
            redirect_uri = f"http://127.0.0.1:{actual_port}{CALLBACK_PATH}"

            auth_params: dict[str, str] = {
                "response_type": "code",
                "client_id": auth_client_id,
                "redirect_uri": redirect_uri,
                "scope": scopes,
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "resource": endpoints.resource,
            }
            if not reused_client:
                auth_params["agent_name_hint"] = app_name
                auth_params["ext_agent_host_id"] = ext_agent_host_id

            authorize_url = f"{endpoints.authorize_url}?{urllib.parse.urlencode(auth_params)}"

            if prompt_message:
                _notify(prompt_message)

            opened = False
            if not no_browser:
                opener = open_browser_fn or _default_open_browser
                opened = bool(opener(authorize_url))

            if opened:
                _notify(f"Open this URL if your browser did not open: {authorize_url}")
            else:
                _notify(f"Open this URL in your browser to sign in: {authorize_url}")

            callback = _wait_for_callback(
                server,
                expected_state=state,
                expected_redirect_uri=redirect_uri,
                timeout_sec=timeout_sec,
                notify=_notify,
                stdin_stream=stdin_stream,
                allow_stdin_paste=allow_stdin_paste,
                cancel_check=cancel_check,
            )
        finally:
            server.server_close()

        if callback.error:
            raise OAuthLoginError(f"Authorization failed: {callback.error}")

        if callback.client_id == DYNAMIC_CLIENT_ID:
            raise OAuthLoginError(
                "Authorization callback returned dynamic_agent_client instead of an issued client_id."
            )
        if not reused_client:
            if not callback.client_id:
                raise OAuthLoginError(
                    "Authorization callback did not return an issued client_id."
                )
            final_client_id = callback.client_id
        else:
            final_client_id = callback.client_id or auth_client_id

        _check_cancel(cancel_check)
        status_code, token_json, raw_body = _post_form_json(
            endpoints.token_url,
            {
                "grant_type": "authorization_code",
                "code": callback.code,
                "redirect_uri": redirect_uri,
                "client_id": final_client_id,
                "code_verifier": code_verifier,
                "resource": endpoints.resource,
            },
            timeout_sec=http_timeout_sec,
            http_request_fn=http_request_fn,
        )
        if status_code != 200 or token_json is None:
            err_code = _extract_oauth_error_code(status_code, raw_body)
            raise OAuthLoginError(f"Token exchange failed ({err_code}).")

        resp_client_id = token_json.get("client_id")
        if resp_client_id == DYNAMIC_CLIENT_ID:
            raise OAuthLoginError("Token response returned invalid dynamic_agent_client.")

        access_token = token_json.get("access_token")
        refresh_token = token_json.get("refresh_token")
        id_token = token_json.get("id_token")
        resp_scope = token_json.get("scope")
        token_type = token_json.get("token_type")

        if not _is_valid_token_value(access_token):
            raise OAuthLoginError("Token response missing or invalid access_token.")
        if not isinstance(id_token, str) or not id_token.strip():
            raise OAuthLoginError("Token response missing id_token.")
        if refresh_token is None or refresh_token == "":
            refresh_str = ""
        elif _is_valid_token_value(refresh_token):
            refresh_str = refresh_token
        else:
            raise OAuthLoginError("Token response contains invalid refresh_token.")
        scope_str = resp_scope.strip() if isinstance(resp_scope, str) else ""
        stripped_token_type = token_type.strip() if isinstance(token_type, str) else ""
        token_type_str = (
            stripped_token_type
            if _is_valid_token_value(stripped_token_type)
            else "Bearer"
        )

        # Require direct ChatGPT token scope; revoke and refuse to store if absent.
        if not _has_required_scope(scope_str):
            _best_effort_revoke(
                revoke_url=endpoints.revoke_url,
                client_id=final_client_id,
                token=refresh_str or access_token,
                token_type_hint="refresh_token" if refresh_str else "access_token",
                timeout_sec=DEFAULT_REVOKE_TIMEOUT_SEC,
                http_request_fn=http_request_fn,
            )
            raise OAuthAuthRequiredError(
                f"Account did not grant required scope '{REQUIRED_SCOPE}'.",
                code="missing_scope",
                profile=target_profile,
            )

        # Initial login ID-token verification is strictly fail-closed (including nonce).
        now = clock()
        try:
            claims = _verify_id_token_with_jwks(
                auth_path,
                id_token,
                expected_issuer=endpoints.issuer,
                expected_client_id=final_client_id,
                jwks_url=endpoints.jwks_url,
                timeout_sec=http_timeout_sec,
                now=now,
                expected_nonce=nonce,
                expected_sub=None,
                profile=target_profile,
                http_request_fn=http_request_fn,
            )
        except (OAuthAuthRequiredError, OAuthTransientError, _JwksProtocolError) as exc:
            _best_effort_revoke(
                revoke_url=endpoints.revoke_url,
                client_id=final_client_id,
                token=refresh_str or access_token,
                token_type_hint="refresh_token" if refresh_str else "access_token",
                timeout_sec=DEFAULT_REVOKE_TIMEOUT_SEC,
                http_request_fn=http_request_fn,
            )
            if isinstance(exc, OAuthAuthRequiredError):
                reason = exc.code
            elif isinstance(exc, _JwksProtocolError):
                reason = "jwks_protocol_error"
            else:
                reason = "jwks_unavailable"
            raise OAuthLoginError(
                f"ID token verification failed during login ({reason})."
            ) from exc

        account_sub = str(claims["sub"])
        raw_email = claims.get("email")
        account_email = raw_email.strip() if isinstance(raw_email, str) else ""
        expires_in = _parse_expires_in(token_json.get("expires_in"), default=3600)
        now_int = int(now)
        expires_at = now_int + expires_in
        earliest_refresh_at = _parse_timestamp(token_json.get("earliest_refresh_at"))

        with _acquire_lock(auth_path, STORE_LOCK_FILENAME, blocking=True):
            store = _read_store(auth_path) or _empty_store()
            entry = _empty_profile_entry()
            entry.update(
                {
                    "client_id": final_client_id,
                    "ext_agent_host_id": ext_agent_host_id,
                    "status": "connected",
                    "access_token": access_token,
                    "refresh_token": refresh_str,
                    "id_token": id_token,
                    "token_type": token_type_str,
                    "scope": scope_str,
                    "expires_at": expires_at,
                    "earliest_refresh_at": earliest_refresh_at,
                    "obtained_at": now_int,
                    "refreshed_at": now_int,
                    "account_sub": account_sub,
                    "account_email": account_email,
                    "id_token_verify_pending": False,
                    "id_token_received_at": None,
                    "last_error": "",
                }
            )
            store["profiles"][target_profile] = entry
            store["active_profile"] = target_profile
            _write_store(auth_path, store, strict_profiles=(target_profile,))

        return LoginResult(
            profile=target_profile,
            account_sub=account_sub,
            account_email_masked=_mask_email(account_email),
            client_id_prefix=_mask_client_id(final_client_id),
            expires_at=expires_at,
            scopes=tuple(scope_str.split()),
            reused_client=reused_client,
        )


def logout(
    auth_dir: Path | str,
    *,
    profile: str | None = None,
    forget_client: bool = False,
    timeout_sec: float = DEFAULT_REVOKE_TIMEOUT_SEC,
    endpoints: OAuthEndpoints = DEFAULT_ENDPOINTS,
    http_request_fn: HttpRequestFn | None = None,
) -> LogoutResult:
    """Clear local tokens atomically first, then best-effort revoke remotely."""
    auth_path = Path(auth_dir)
    if profile is not None:
        _validate_profile_name(profile)

    if not _validate_existing_auth_dir(auth_path):
        return LogoutResult(
            profile=profile or DEFAULT_PROFILE,
            had_tokens=False,
            forgot_client=forget_client,
            revoked=False,
        )

    refresh_token = ""
    access_token = ""
    client_id = ""
    had_tokens = False
    target_profile = profile or DEFAULT_PROFILE

    with _acquire_lock(auth_path, STORE_LOCK_FILENAME, blocking=True):
        store = _read_store(auth_path)
        if store is None:
            return LogoutResult(
                profile=target_profile,
                had_tokens=False,
                forgot_client=forget_client,
                revoked=False,
            )
        target_profile = profile or store["active_profile"]
        entry = store["profiles"].get(target_profile)
        if entry is None:
            return LogoutResult(
                profile=target_profile,
                had_tokens=False,
                forgot_client=forget_client,
                revoked=False,
            )

        refresh_token = entry["refresh_token"]
        access_token = entry["access_token"]
        client_id = entry["client_id"]
        had_tokens = bool(refresh_token or access_token or entry["id_token"])

        _clear_entry_tokens(
            entry,
            status="logged_out",
            last_error="",
            forget_client=forget_client,
        )
        _write_store(auth_path, store, strict_profiles=(target_profile,))

    # Local credentials are already cleared and lock is released; attempt best-effort revoke.
    valid_refresh = refresh_token if _is_valid_token_value(refresh_token) else ""
    valid_access = access_token if _is_valid_token_value(access_token) else ""
    token_to_revoke = valid_refresh or valid_access
    hint = "refresh_token" if valid_refresh else "access_token"
    revoked, revoke_error = _best_effort_revoke(
        revoke_url=endpoints.revoke_url,
        client_id=client_id,
        token=token_to_revoke,
        token_type_hint=hint,
        timeout_sec=timeout_sec,
        http_request_fn=http_request_fn,
    )
    return LogoutResult(
        profile=target_profile,
        had_tokens=had_tokens,
        forgot_client=forget_client,
        revoked=revoked,
        revoke_error=revoke_error,
    )


__all__ = [
    "AUTHORIZE_URL",
    "AccessTokenResult",
    "CALLBACK_PATH",
    "DEFAULT_APP_NAME",
    "DEFAULT_ENDPOINTS",
    "DEFAULT_HTTP_TIMEOUT_SEC",
    "DEFAULT_KEEPALIVE_MAX_AGE_SEC",
    "DEFAULT_LOGIN_TIMEOUT_SEC",
    "DEFAULT_PROFILE",
    "DEFAULT_PROMPT_MESSAGE",
    "DEFAULT_REFRESH_LEEWAY_SEC",
    "DEFAULT_RESOURCE",
    "DEFAULT_REVOKE_TIMEOUT_SEC",
    "DEFAULT_SCOPES",
    "DYNAMIC_CLIENT_ID",
    "ISSUER",
    "JWKS_CACHE_FILENAME",
    "JWKS_CACHE_TTL_SEC",
    "JWKS_URL",
    "LOGIN_LOCK_FILENAME",
    "LoginResult",
    "LogoutResult",
    "OAuthAuthRequiredError",
    "OAuthCancelledError",
    "OAuthEndpoints",
    "OAuthLoginError",
    "OAuthStorageError",
    "OAuthTransientError",
    "OpenAIOAuthError",
    "REQUIRED_SCOPE",
    "REVOKE_URL",
    "STORE_FILENAME",
    "STORE_LOCK_FILENAME",
    "STORE_VERSION",
    "TOKEN_URL",
    "VALID_STATUSES",
    "get_access_token",
    "is_fresh_401_token",
    "login",
    "logout",
    "maybe_keepalive_refresh",
    "read_status",
    "require_401_account_sub",
    "set_active_profile",
    "stat_signature",
    "supports_stdin_callback_paste",
]
