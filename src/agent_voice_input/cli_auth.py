"""CLI auth subcommand family (login, status, logout) for ChatGPT subscription OAuth."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import subprocess
import sys
from typing import Any
import urllib.parse

from .cli_common import _format_auth_login_cmd, _json_dumps_stdout, _kv_line
from .config import ConfigError, load_env_files, redact_secrets, resolve_app_home_dir
from .openai_oauth import (
    DEFAULT_LOGIN_TIMEOUT_SEC,
    DEFAULT_PROFILE,
    DEFAULT_PROMPT_MESSAGE,
    REQUIRED_SCOPE,
    LoginResult,
    LogoutResult,
    OAuthCancelledError,
    OpenAIOAuthError,
    login as oauth_login,
    logout as oauth_logout,
    open_permissions_fix_hint,
    read_status as oauth_read_status,
    supports_stdin_callback_paste,
)
from .platform_wsl import is_wsl, resolve_powershell_exe
from .refiner_core import make_oauth_http_request_fn

DEFAULT_AUTH_PROVIDER = "chatgpt"
SUPPORTED_AUTH_PROVIDERS: tuple[str, ...] = ("chatgpt",)
AUTH_PROVIDER_ALIASES: dict[str, str] = {"codex": "chatgpt"}

_MIN_CUSTOM_PORT = 1024
_MAX_PORT = 65535
_MAX_LOGIN_TIMEOUT_SEC = 3600.0
_WSL_BROWSER_TIMEOUT_SEC = 10.0
_WSL_URL_ENV_VAR = "AVI_AUTH_URL"
_WSL_OPEN_COMMAND = (
    f"$u = $env:{_WSL_URL_ENV_VAR}; "
    f"Remove-Item Env:{_WSL_URL_ENV_VAR} -ErrorAction SilentlyContinue; "
    "Start-Process -FilePath $u"
)


def normalize_auth_provider(provider: str | None) -> str:
    """Normalize an optional CLI auth provider name (default ``chatgpt``, alias ``codex``)."""
    raw = (provider or "").strip()
    if not raw:
        return DEFAULT_AUTH_PROVIDER
    low = raw.lower()
    canonical = AUTH_PROVIDER_ALIASES.get(low, low)
    if canonical in SUPPORTED_AUTH_PROVIDERS:
        return canonical
    raise ValueError(
        f"Unsupported auth provider {raw!r}. Supported providers: chatgpt (alias: codex)."
    )


def resolve_auth_dir(
    env: Mapping[str, str] | None = None,
    *,
    config_path: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> Path:
    """Resolve ``<app_home>/auth`` via the repository's single ``resolve_app_home_dir`` entry."""
    _ = config_path  # External --config never redirects auth storage; isolate via AGENT_VOICE_INPUT_HOME.
    app_home = resolve_app_home_dir(env, home_dir=home_dir)
    if app_home is None:
        raise ConfigError(
            "cannot resolve auth directory: HOME and AGENT_VOICE_INPUT_HOME are unset"
        )
    return app_home / "auth"


def _is_ssh_session(env: Mapping[str, str]) -> bool:
    return any(
        bool((env.get(key) or "").strip())
        for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
    )


def _is_safe_browser_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("https", "http") and bool(parsed.netloc)


def _merge_wslenv(existing: str, var_name: str) -> str:
    target_upper = var_name.upper()
    entries = [
        part
        for part in existing.split(":")
        if part and part.split("/", 1)[0].upper() != target_upper
    ]
    entries.append(f"{var_name}/w")
    return ":".join(entries)


def _load_env_for_auth_http(
    src_env: Mapping[str, str],
    *,
    config_path: str | Path | None = None,
) -> dict[str, str]:
    """Best-effort merge of ``<app_home>/.env`` behind ``src_env`` for OAuth HTTP proxy settings."""
    try:
        return load_env_files(src_env, config_path=config_path)
    except Exception:
        return dict(src_env)


def open_browser_wsl(
    url: str,
    *,
    env: Mapping[str, str] | None = None,
    run_fn: Callable[..., Any] | None = None,
    resolve_ps_fn: Callable[[Mapping[str, str] | None], str | None] | None = None,
) -> bool:
    """Open ``url`` in the Windows default browser from WSL2 without shell interpolation."""
    if not _is_safe_browser_url(url):
        return False
    src_env = os.environ if env is None else env
    ps_resolver = resolve_ps_fn or resolve_powershell_exe
    ps_exe = ps_resolver(src_env)
    if not ps_exe:
        return False
    child_env = dict(src_env)
    child_env[_WSL_URL_ENV_VAR] = url
    child_env["WSLENV"] = _merge_wslenv(child_env.get("WSLENV", ""), _WSL_URL_ENV_VAR)
    runner = run_fn or subprocess.run
    try:
        proc = runner(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", _WSL_OPEN_COMMAND],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=child_env,
            timeout=_WSL_BROWSER_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return getattr(proc, "returncode", 1) == 0


def _stdin_is_tty(stdin_stream: Any) -> bool:
    stream = sys.stdin if stdin_stream is None else stdin_stream
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _format_utc_ts(ts: int | None) -> str:
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return ""


def _build_status_payload(
    raw_status: Mapping[str, Any],
    *,
    provider: str,
    env: Mapping[str, str],
) -> dict[str, Any]:
    """Extract a strictly redacted status snapshot with zero plaintext tokens or raw secrets."""
    has_direct_scope = bool(raw_status.get("has_required_scope", False))
    raw_err = str(raw_status.get("last_error") or "").strip()
    safe_err = redact_secrets(raw_err, env) if raw_err else ""
    return {
        "provider": provider,
        "exists": bool(raw_status.get("exists", False)),
        "status": str(raw_status.get("status") or "not_configured"),
        "connected": bool(raw_status.get("connected", False)),
        "active_profile": str(raw_status.get("active_profile") or DEFAULT_PROFILE),
        "profile": str(raw_status.get("profile") or DEFAULT_PROFILE),
        "profiles": [str(p) for p in (raw_status.get("profiles") or [])],
        "has_direct_scope": has_direct_scope,
        "has_required_scope": has_direct_scope,
        "permissions_ok": bool(raw_status.get("permissions_ok", True)),
        "has_access_token": bool(raw_status.get("has_access_token", False)),
        "has_refresh_token": bool(raw_status.get("has_refresh_token", False)),
        "client_id_prefix": str(raw_status.get("client_id_prefix") or ""),
        "account_email_masked": str(raw_status.get("account_email_masked") or ""),
        "expires_at": raw_status.get("expires_at"),
        "earliest_refresh_at": raw_status.get("earliest_refresh_at"),
        "obtained_at": raw_status.get("obtained_at"),
        "refreshed_at": raw_status.get("refreshed_at"),
        "id_token_verify_pending": bool(raw_status.get("id_token_verify_pending", False)),
        "last_error": safe_err,
    }


def _format_auth_status_human(payload: Mapping[str, Any]) -> list[str]:
    status = str(payload.get("status") or "not_configured")
    provider = str(payload.get("provider") or DEFAULT_AUTH_PROVIDER)
    profile = str(payload.get("profile") or DEFAULT_PROFILE)
    active_profile = str(payload.get("active_profile") or DEFAULT_PROFILE)
    profiles = payload.get("profiles") or []

    lines: list[str] = [
        _kv_line("Provider", provider),
        _kv_line("Status", status),
        _kv_line(
            "Profile",
            f"{profile} (active)"
            if profile == active_profile
            else f"{profile} (active: {active_profile})",
        ),
    ]
    if profiles:
        lines.append(_kv_line("Profiles", ", ".join(str(p) for p in profiles)))

    email_masked = str(payload.get("account_email_masked") or "").strip()
    if email_masked:
        lines.append(_kv_line("Account", email_masked))

    client_prefix = str(payload.get("client_id_prefix") or "").strip()
    if client_prefix:
        lines.append(_kv_line("Client", client_prefix))

    has_direct = bool(payload.get("has_direct_scope", False))
    if payload.get("exists") or status != "not_configured":
        scope_state = "granted" if has_direct else "missing"
        lines.append(_kv_line("Scope", f"{REQUIRED_SCOPE} ({scope_state})"))

    perms_ok = bool(payload.get("permissions_ok", True))
    lines.append(
        _kv_line(
            "Perms",
            "ok" if perms_ok else f"WARN ({open_permissions_fix_hint()})",
        )
    )

    exp_iso = _format_utc_ts(payload.get("expires_at"))
    if exp_iso:
        lines.append(_kv_line("Expires", exp_iso))

    ref_iso = _format_utc_ts(payload.get("refreshed_at"))
    if ref_iso:
        lines.append(_kv_line("Refreshed", ref_iso))

    if payload.get("id_token_verify_pending"):
        lines.append(_kv_line("Verify", "pending (will re-verify on next refresh)"))

    last_err = str(payload.get("last_error") or "").strip()
    if last_err:
        lines.append(_kv_line("Error", last_err))

    if not payload.get("connected"):
        lines.append(_kv_line("Next", f"run '{_format_auth_login_cmd(profile)}'"))

    return lines


def _format_auth_login_human(result: LoginResult, *, provider: str) -> list[str]:
    lines: list[str] = [
        _kv_line("Auth", f"signed in ({provider}, profile={result.profile})"),
    ]
    if result.account_email_masked:
        lines.append(_kv_line("Account", result.account_email_masked))
    if result.client_id_prefix:
        client_kind = "reused" if result.reused_client else "registered"
        lines.append(_kv_line("Client", f"{result.client_id_prefix} ({client_kind})"))
    exp_iso = _format_utc_ts(result.expires_at)
    if exp_iso:
        lines.append(_kv_line("Expires", exp_iso))
    lines.append(
        _kv_line(
            "Status",
            "ready (running daemon will pick up the updated credentials automatically; no restart needed)",
        )
    )
    return lines


def _format_auth_logout_human(
    result: LogoutResult,
    *,
    provider: str,
    safe_revoke_error: str,
) -> list[str]:
    lines: list[str] = []
    if result.had_tokens:
        lines.append(
            _kv_line("Auth", f"signed out locally ({provider}, profile={result.profile})")
        )
        if result.revoked:
            lines.append(_kv_line("Remote", "revoked"))
        elif safe_revoke_error:
            lines.append(_kv_line("Remote", f"not confirmed ({safe_revoke_error})"))
        else:
            lines.append(_kv_line("Remote", "not confirmed"))
    else:
        lines.append(
            _kv_line("Auth", f"already signed out ({provider}, profile={result.profile})")
        )
    if result.forgot_client:
        lines.append(_kv_line("Client", "removed local client registration"))
    return lines


def _validate_login_options(port: int, timeout: float) -> str | None:
    if isinstance(port, bool) or not isinstance(port, int) or (
        port != 0 and not (_MIN_CUSTOM_PORT <= port <= _MAX_PORT)
    ):
        return f"Invalid --port {port!r}: expected 0 (auto) or {_MIN_CUSTOM_PORT}..{_MAX_PORT}."
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
        or timeout > _MAX_LOGIN_TIMEOUT_SEC
    ):
        return (
            f"Invalid --timeout {timeout!r}: expected a value greater than 0 "
            f"and at most {int(_MAX_LOGIN_TIMEOUT_SEC)} seconds."
        )
    return None


def _cmd_auth_login(
    *,
    provider: str | None = None,
    profile: str = DEFAULT_PROFILE,
    new_account: bool = False,
    no_browser: bool = False,
    port: int = 0,
    timeout: float = DEFAULT_LOGIN_TIMEOUT_SEC,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    open_browser_fn: Callable[[str], bool] | None = None,
    notify_fn: Callable[[str], None] | None = None,
    stdin_stream: Any = None,
    allow_stdin_paste: bool | None = None,
    is_wsl_fn: Callable[[Mapping[str, str] | None], bool] | None = None,
) -> int:
    src_env = dict(os.environ if env is None else env)
    try:
        canon_provider = normalize_auth_provider(provider)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if opt_err := _validate_login_options(port, timeout):
        print(f"error: {opt_err}", file=sys.stderr)
        return 2

    try:
        auth_dir = resolve_auth_dir(src_env, config_path=config_path)
    except ConfigError as exc:
        print(f"config error: {redact_secrets(str(exc), src_env)}", file=sys.stderr)
        return 2

    wsl_mode = bool((is_wsl_fn or is_wsl)(src_env))
    ssh_session = _is_ssh_session(src_env)
    effective_no_browser = bool(no_browser or ssh_session)

    eff_opener = open_browser_fn
    if eff_opener is None and not effective_no_browser and wsl_mode:
        eff_opener = lambda url: open_browser_wsl(url, env=src_env)  # noqa: E731

    paste_hint_emitted = False

    def _cli_notify(msg: str) -> None:
        nonlocal paste_hint_emitted
        if notify_fn is not None:
            notify_fn(msg)
        else:
            print(msg, file=sys.stderr, flush=True)
        if not paste_hint_emitted and msg.startswith("Open this URL"):
            paste_hint_emitted = True
            can_paste = supports_stdin_callback_paste()
            if can_paste and (
                effective_no_browser
                or wsl_mode
                or allow_stdin_paste is True
                or (allow_stdin_paste is None and _stdin_is_tty(stdin_stream))
            ):
                hint = (
                    "If the browser cannot reach localhost, paste the full callback URL "
                    "here and press Enter."
                )
                if notify_fn is not None:
                    notify_fn(hint)
                else:
                    print(hint, file=sys.stderr, flush=True)
            elif (not can_paste) and (effective_no_browser or allow_stdin_paste is True):
                hint = (
                    "Complete sign-in in a browser on this machine that can reach the "
                    "localhost callback URL above."
                )
                if notify_fn is not None:
                    notify_fn(hint)
                else:
                    print(hint, file=sys.stderr, flush=True)

    http_env = _load_env_for_auth_http(src_env, config_path=config_path)
    oauth_http_fn = make_oauth_http_request_fn(http_env)

    try:
        result = oauth_login(
            auth_dir,
            profile=profile,
            new_account=bool(new_account),
            no_browser=effective_no_browser,
            port=port,
            timeout_sec=float(timeout),
            prompt_message=DEFAULT_PROMPT_MESSAGE,
            open_browser_fn=eff_opener,
            notify_fn=_cli_notify,
            stdin_stream=stdin_stream,
            allow_stdin_paste=allow_stdin_paste,
            http_request_fn=oauth_http_fn,
        )
    except (KeyboardInterrupt, OAuthCancelledError):
        print("Sign-in cancelled.", file=sys.stderr)
        return 130
    except OpenAIOAuthError as exc:
        print(f"auth error: {redact_secrets(str(exc), http_env)}", file=sys.stderr)
        return 1

    for line in _format_auth_login_human(result, provider=canon_provider):
        print(line)
    return 0


def _cmd_auth_status(
    *,
    provider: str | None = None,
    profile: str | None = None,
    as_json: bool = False,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    src_env = dict(os.environ if env is None else env)
    try:
        canon_provider = normalize_auth_provider(provider)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        auth_dir = resolve_auth_dir(src_env, config_path=config_path)
    except ConfigError as exc:
        print(f"config error: {redact_secrets(str(exc), src_env)}", file=sys.stderr)
        return 2

    try:
        raw_status = oauth_read_status(auth_dir, profile=profile)
    except OpenAIOAuthError as exc:
        print(f"auth error: {redact_secrets(str(exc), src_env)}", file=sys.stderr)
        return 1

    payload = _build_status_payload(raw_status, provider=canon_provider, env=src_env)
    if as_json:
        print(_json_dumps_stdout(payload, indent=2))
    else:
        for line in _format_auth_status_human(payload):
            print(line)
    return 0


def _cmd_auth_logout(
    *,
    provider: str | None = None,
    profile: str | None = None,
    forget_client: bool = False,
    as_json: bool = False,
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    src_env = dict(os.environ if env is None else env)
    try:
        canon_provider = normalize_auth_provider(provider)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        auth_dir = resolve_auth_dir(src_env, config_path=config_path)
    except ConfigError as exc:
        print(f"config error: {redact_secrets(str(exc), src_env)}", file=sys.stderr)
        return 2

    http_env = _load_env_for_auth_http(src_env, config_path=config_path)
    oauth_http_fn = make_oauth_http_request_fn(http_env)

    try:
        result = oauth_logout(
            auth_dir,
            profile=profile,
            forget_client=bool(forget_client),
            http_request_fn=oauth_http_fn,
        )
    except OpenAIOAuthError as exc:
        print(f"auth error: {redact_secrets(str(exc), http_env)}", file=sys.stderr)
        return 1

    safe_revoke_err = (
        redact_secrets(result.revoke_error, http_env) if result.revoke_error else ""
    )
    if as_json:
        payload = {
            "ok": True,
            "provider": canon_provider,
            "profile": result.profile,
            "had_tokens": result.had_tokens,
            "forgot_client": result.forgot_client,
            "revoked": result.revoked,
            "revoke_error": safe_revoke_err,
        }
        print(_json_dumps_stdout(payload, indent=2))
    else:
        for line in _format_auth_logout_human(
            result,
            provider=canon_provider,
            safe_revoke_error=safe_revoke_err,
        ):
            print(line)
    return 0


def _cmd_auth(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    action = str(getattr(args, "auth_action", "") or "").strip().lower()
    config_path = getattr(args, "config", None)
    provider = getattr(args, "provider", None)

    if action == "login":
        return _cmd_auth_login(
            provider=provider,
            profile=str(getattr(args, "profile", DEFAULT_PROFILE) or DEFAULT_PROFILE),
            new_account=bool(getattr(args, "new_account", False)),
            no_browser=bool(getattr(args, "no_browser", False)),
            port=getattr(args, "port", 0),
            timeout=getattr(args, "timeout", DEFAULT_LOGIN_TIMEOUT_SEC),
            config_path=config_path,
            env=env,
        )
    if action == "status":
        return _cmd_auth_status(
            provider=provider,
            profile=getattr(args, "profile", None),
            as_json=bool(getattr(args, "as_json", False)),
            config_path=config_path,
            env=env,
        )
    if action == "logout":
        return _cmd_auth_logout(
            provider=provider,
            profile=getattr(args, "profile", None),
            forget_client=bool(getattr(args, "forget_client", False)),
            as_json=bool(getattr(args, "as_json", False)),
            config_path=config_path,
            env=env,
        )

    print(
        f"error: unknown auth action {action!r} (expected: login, status, logout)",
        file=sys.stderr,
    )
    return 2
