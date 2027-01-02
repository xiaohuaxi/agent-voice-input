"""Shared CLI formatting, path display, credential state, and host detection helpers."""
from __future__ import annotations

import dataclasses, json, os, re, shlex, shutil, stat, subprocess, sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Config, ProviderCredentials


def _is_macbook_laptop() -> bool:
    """Return True only on macOS MacBook laptops (desktop Macs like Mac mini/Studio/iMac/Pro return False)."""
    from .config import _is_macbook_laptop as _cfg_is_macbook_laptop

    return _cfg_is_macbook_laptop(platform=sys.platform, run_fn=subprocess.run)


def _which_from_env(env: Mapping[str, str] | None) -> Callable[[str], str | None]:
    if env is None or "PATH" not in env:
        return shutil.which
    raw_path = env.get("PATH") or ""
    if not raw_path:
        return lambda _name: None
    return lambda name: shutil.which(name, path=raw_path)


def _format_codex_cli_upgrade_tip(
    pipe: Mapping[str, Any] | None,
    *,
    cfg: Config | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Zero-subprocess gentle upgrade tip when Stage 2 runs via local ``codex-cli``."""
    if not isinstance(pipe, Mapping):
        return None
    ref_info = pipe.get("refiner")
    if not isinstance(ref_info, Mapping):
        return None
    if bool(ref_info.get("bypassed")):
        return None
    resolved = str(ref_info.get("provider") or "").strip().lower()
    if resolved != "codex-cli" or ref_info.get("ready") is not True:
        return None
    configured = str(ref_info.get("configured_provider") or "").strip().lower()
    if not configured and cfg is not None:
        configured = str(cfg.refiner.provider or "").strip().lower()
    if configured == "codex-cli":
        cfg_path = _display_config_file_path(cfg, env) if cfg is not None else "config.toml"
        return (
            "Using local Codex CLI (ChatGPT subscription) for Stage 2; "
            'run \'agent-voice-input auth login\' and set refiner.provider = "auto" or "chatgpt" '
            f"in {cfg_path} anytime for faster direct official OAuth."
        )
    return (
        "Using local Codex CLI (ChatGPT subscription) for Stage 2; "
        "run 'agent-voice-input auth login' anytime for faster direct official OAuth."
    )


CODEX_FAST_TIP_PLAN_TYPES: frozenset[str] = frozenset({"prolite", "pro", "promax"})


def _format_codex_cli_fast_tip(
    pipe: Mapping[str, Any] | None,
    *,
    cfg: Config | None = None,
    env: Mapping[str, str] | None = None,
    plan_type: str = "",
) -> str | None:
    """Return a concise opt-in Fast-mode tip for high-tier Pro ChatGPT plans on ``codex-cli``."""
    if not isinstance(pipe, Mapping):
        return None
    ref_info = pipe.get("refiner")
    if not isinstance(ref_info, Mapping):
        return None
    if bool(ref_info.get("bypassed")):
        return None
    resolved = str(ref_info.get("provider") or "").strip().lower()
    if resolved != "codex-cli" or ref_info.get("ready") is not True:
        return None
    if (ref_info.get("fast") is True) or (cfg is not None and cfg.refiner.fast is True):
        return None
    eff_plan = (plan_type or str(ref_info.get("plan_type") or "")).strip().lower()
    if eff_plan not in CODEX_FAST_TIP_PLAN_TYPES:
        return None
    cfg_path = _display_config_file_path(cfg, env) if cfg is not None else "config.toml"
    return (
        f"ChatGPT {eff_plan} plan detected: set fast = true under [refiner] in {cfg_path} "
        "to enable turn-scoped Fast refinement (~1.5x-2x faster, ~2x quota; never edits ~/.codex/config.toml)."
    )


def _format_codex_cli_audio_quota_notice(
    pipe: Mapping[str, Any] | None,
) -> str | None:
    """Return the transparent ChatGPT subscription quota estimate when ``codex-cli`` audio is active."""
    if not isinstance(pipe, Mapping):
        return None
    asr_info = pipe.get("asr")
    if not isinstance(asr_info, Mapping):
        return None
    resolved = str(asr_info.get("provider") or "").strip().lower()
    if resolved != "codex-cli" or asr_info.get("ready") is not True:
        return None
    from .config import format_codex_cli_audio_quota_notice

    est = asr_info.get("quota_estimate")
    return format_codex_cli_audio_quota_notice(est if isinstance(est, Mapping) else None)


def _format_codex_cli_audio_opt_in_tip(
    pipe: Mapping[str, Any] | None,
    *,
    cfg: Config | None,
    env: Mapping[str, str],
    codex_cli_status: Mapping[str, Any] | None = None,
) -> str | None:
    """Zero-subprocess gentle hint to opt into ``asr.provider = 'codex-cli'`` when ASR is unready and Stage 2 is configured."""
    if cfg is None or not isinstance(pipe, Mapping) or cfg.refiner.force_on_single_hop:
        return None
    asr_info = pipe.get("asr")
    ref_info = pipe.get("refiner")
    if not isinstance(asr_info, Mapping) or not isinstance(ref_info, Mapping):
        return None
    if asr_info.get("ready") is True:
        return None
    if str(asr_info.get("configured_provider") or "").strip().lower() != "auto":
        return None
    if str(asr_info.get("provider") or "").strip().lower() == "codex-cli":
        return None
    ref_prov = str(ref_info.get("provider") or "").strip().lower()
    if ref_prov in ("", "off"):
        return None
    if codex_cli_status is not None:
        c_state = str(codex_cli_status.get("state") or "").strip().lower()
        if c_state != "chatgpt":
            return None
    else:
        from .config import inspect_codex_bin

        c_bin, c_err = inspect_codex_bin(env)
        if not c_bin or c_err:
            return None
    cfg_path = _display_config_file_path(cfg, env)
    return (
        "local Codex CLI detected (not auto-selected for ASR because Stage 2 refiner is configured); "
        f'set provider = "codex-cli" under [asr] in {cfg_path} for zero-API-key ChatGPT audio dictation'
    )


def _format_codex_cli_unready_note(
    info: Mapping[str, Any],
    *,
    cfg: Config | None = None,
    creds: ProviderCredentials | None = None,
    env: Mapping[str, str] | None = None,
    stage: str = "refiner",
) -> str:
    unsafe_err = str(info.get("unsafe_cli_error") or "").strip()
    unsafe_var = str(info.get("unsafe_cli_var") or "").strip()
    if unsafe_err:
        from .config import redact_secrets

        extra_secrets = creds.all_secret_values() if creds is not None else ()
        unsafe_err = redact_secrets(unsafe_err, env, cfg=cfg, extra_secrets=extra_secrets)
        return f"unsafe {unsafe_var or 'CODEX_BIN'}: {unsafe_err}"
    status_cat = str(info.get("status_category") or "").strip().lower()
    c_st = str(info.get("codex_cli_state") or "").strip().lower()
    if status_cat == "usage_limit":
        return "ChatGPT usage limit reached"
    if status_cat == "missing_cli" or c_st == "missing_cli":
        return "codex CLI not found"
    if status_cat == "no_audio_model":
        return "no audio-capable model available"
    if status_cat == "config_error":
        return "Codex CLI config error"
    if status_cat == "config_conflict":
        return "config conflict"
    if c_st == "not_logged_in":
        return "not logged in; run 'codex login'"
    if c_st == "other_auth":
        return "Codex CLI uses API key, not ChatGPT subscription"
    if status_cat == "auth_error":
        return "authentication failed; run 'codex login'"
    if c_st == "skipped":
        return "probe skipped in isolated env"
    if status_cat == "unavailable":
        return "audio unavailable" if stage == "asr" else "refiner unavailable"
    if status_cat:
        return f"runtime error ({status_cat})"
    return "status probe failed"


def _format_agy_opt_in_tip(
    pipe: Mapping[str, Any] | None,
    *,
    cfg: Config | None,
    env: Mapping[str, str],
) -> str | None:
    """Zero-subprocess tip when local ``agy`` CLI is installed but excluded from ``refiner.provider = 'auto'``."""
    if cfg is None or not isinstance(pipe, Mapping):
        return None
    ref_info = pipe.get("refiner")
    if not isinstance(ref_info, Mapping):
        return None
    if str(ref_info.get("configured_provider") or "").strip().lower() != "auto":
        return None
    if bool(ref_info.get("bypassed")):
        return None
    from .config import find_agy_bin

    resolved = str(ref_info.get("provider") or "").strip().lower()
    if resolved == "codex-cli":
        return None
    if resolved == "chatgpt" and bool(ref_info.get("ready")):
        return None
    if not find_agy_bin(env):
        return None
    cfg_path = _display_config_file_path(cfg, env)
    asr_info = pipe.get("asr") if isinstance(pipe.get("asr"), Mapping) else {}
    if resolved == "off":
        if asr_info.get("ready") is False and not cfg.refiner.force_on_single_hop:
            return (
                "local 'agy' CLI detected (not auto-selected because keychain login/billing cannot be "
                f'verified offline); set provider = "agy" under [refiner] in {cfg_path} for Stage 2 refinement, '
                'or under [asr] for fast zero-API-key single-hop audio (two-stage ASR+refiner remains recommended for heavy dictation)'
            )
        return (
            "local 'agy' CLI detected (not auto-selected because keychain login/billing cannot be "
            f'verified offline); set provider = "agy" under [refiner] in {cfg_path} to enable Stage 2 refinement'
        )
    return (
        f"local 'agy' CLI detected (not auto-selected; currently using {resolved}); "
        f'set provider = "agy" under [refiner] in {cfg_path} to use local agy for Stage 2 refinement'
    )


def _stage2_only_key_labels(cfg: Config, creds: ProviderCredentials) -> list[str]:
    """Return configured Stage 2-only credential env names that cannot drive Stage 1 ASR."""
    labels: list[str] = []
    if creds.volcengine is not None:
        labels.append(creds.volcengine.source_env)
    if cfg.refiner.api_key_env.strip() and creds.refiner_custom is not None:
        if creds.refiner_custom.source_env not in labels:
            labels.append(creds.refiner_custom.source_env)
    return labels


def _display_env_file_path(
    env: Mapping[str, str] | None = None,
    *,
    config_path: str | Path | None = None,
) -> str:
    from .config import default_env_file_candidates

    try:
        cands = default_env_file_candidates(env, config_path=config_path)
    except Exception:
        cands = []
    return str(cands[0]) if cands else "~/.agent-voice-input/.env"


def _display_config_file_path(
    cfg: Config,
    env: Mapping[str, str] | None = None,
) -> str:
    if cfg.config_path:
        return cfg.config_path
    from .config import default_config_file_candidates, expand_user_path

    src = os.environ if env is None else env
    if explicit_cfg := (src.get("AGENT_VOICE_INPUT_CONFIG") or "").strip():
        return str(expand_user_path(explicit_cfg, env=src))
    try:
        cands = default_config_file_candidates(env)
    except Exception:
        cands = []
    return str(cands[0]) if cands else "~/.agent-voice-input/config.toml"


def _inspect_hotwords_path_info(hw_path: Path) -> dict[str, Any]:
    """Inspect ``personal.txt`` and its ``hotwords/`` parent directory symlink/realpath metadata."""
    hw_dir = hw_path.parent
    dir_is_symlink = False
    dir_symlink_target = ""
    try:
        st_dir = os.lstat(hw_dir)
        dir_is_symlink = stat.S_ISLNK(st_dir.st_mode)
        if dir_is_symlink:
            dir_symlink_target = os.readlink(hw_dir)
    except OSError:
        pass
    try:
        dir_realpath = os.path.realpath(str(hw_dir))
    except OSError:
        dir_realpath = str(hw_dir)
    try:
        file_realpath = os.path.realpath(str(hw_path))
    except OSError:
        file_realpath = str(hw_path)
    file_exists = False
    file_is_symlink = False
    try:
        st_file = os.lstat(hw_path)
        file_is_symlink = stat.S_ISLNK(st_file.st_mode)
        file_exists = stat.S_ISREG(st_file.st_mode)
    except OSError:
        pass
    return {
        "path": _recover_utf8_surrogates(str(hw_path)),
        "realpath": _recover_utf8_surrogates(file_realpath),
        "exists": file_exists,
        "file_is_symlink": file_is_symlink,
        "dir": _recover_utf8_surrogates(str(hw_dir)),
        "dir_is_symlink": dir_is_symlink,
        "dir_symlink_target": _recover_utf8_surrogates(dir_symlink_target),
        "dir_realpath": _recover_utf8_surrogates(dir_realpath),
    }


def _is_dotenv_template_placeholder(value: str) -> bool:
    from .config import is_template_placeholder_value

    return is_template_placeholder_value(value)


def _find_dotenv_placeholder_keys(
    cfg: Config,
    env: Mapping[str, str],
) -> list[tuple[str, Path]]:
    """Inspect only .env files loaded by this tool for unchanged template placeholders (never scans process env)."""
    from .config import (
        CREDENTIAL_ENV_ORDER,
        default_env_file_candidates,
        expand_user_path,
        parse_env_text,
    )

    known_keys: set[str] = set()
    for names in CREDENTIAL_ENV_ORDER.values():
        known_keys.update(names)
    if k_asr := cfg.asr.api_key_env.strip():
        known_keys.add(k_asr)
    if k_ref := cfg.refiner.api_key_env.strip():
        known_keys.add(k_ref)

    hits: list[tuple[str, Path]] = []
    seen_keys: set[str] = set()
    for raw_cand in default_env_file_candidates(env, config_path=cfg.config_path or None):
        path = expand_user_path(raw_cand, env=env)
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        for key, raw_val in parse_env_text(content).items():
            if key not in known_keys or key in seen_keys:
                continue
            if _is_dotenv_template_placeholder(raw_val) and env.get(key) == raw_val:
                seen_keys.add(key)
                hits.append((key, path))
    return hits


def _resolve_asr_effective_key(
    provider: str,
    cfg: Config,
    creds: ProviderCredentials,
    *,
    use_custom_env: bool = True,
) -> Any:
    """Resolve the active Stage 1 ASR credential item matching provider auth precedence."""
    if use_custom_env and cfg.asr.api_key_env.strip():
        return creds.asr_custom
    if provider == "openai-compatible":
        return creds.openai
    if provider == "doubao":
        return creds.doubao_key
    return creds.for_provider(provider)


def _is_doubao_single_header_auth(key_item: Any) -> bool:
    """Return True when the effective Doubao key uses canonical single-header DOUBAO_SPEECH_API_KEY auth."""
    return (
        key_item is not None
        and key_item.source_env.strip().upper() == "DOUBAO_SPEECH_API_KEY"
    )


def _stage_placeholder_key(
    stage: str,
    provider: str,
    cfg: Config,
    creds: ProviderCredentials,
    placeholder_keys: frozenset[str],
    *,
    ref_info: Mapping[str, Any] | None = None,
) -> str | None:
    """Return the active .env placeholder variable name for ``stage`` if its resolved credential is a placeholder."""
    if not placeholder_keys:
        return None
    if stage == "asr":
        item = _resolve_asr_effective_key(provider, cfg, creds)
        if item is not None and item.source_env in placeholder_keys:
            return item.source_env
        if (
            provider == "doubao"
            and not _is_doubao_single_header_auth(item)
            and creds.doubao_app_id is not None
            and creds.doubao_app_id.source_env in placeholder_keys
        ):
            return creds.doubao_app_id.source_env
        return None

    if provider in ("off", "agy", "chatgpt", "codex-cli") or (
        ref_info is not None and ref_info.get("bypassed")
    ):
        return None
    if cfg.refiner.api_key_env.strip():
        item = creds.refiner_custom
    elif provider == "openai-compatible":
        item = creds.openai
    else:
        item = creds.for_provider(provider)
    return item.source_env if (item is not None and item.source_env in placeholder_keys) else None


@dataclasses.dataclass(frozen=True)
class _PlaceholderState:
    hits: tuple[tuple[str, Path], ...]
    keys: frozenset[str]
    asr_key: str | None
    refiner_key: str | None


@dataclasses.dataclass(frozen=True)
class _InvalidCredState:
    asr_key: tuple[str, str] | None
    refiner_key: tuple[str, str] | None


def _stage_invalid_credential(
    stage: str,
    provider: str,
    cfg: Config,
    creds: ProviderCredentials,
    env: Mapping[str, str],
    *,
    ref_info: Mapping[str, Any] | None = None,
    use_custom_env: bool = True,
) -> tuple[str, str] | None:
    """Return ``(env_var_name, redacted_reason)`` when the active stage API key has invalid chars."""
    from .config import find_invalid_credential_reason

    if not provider:
        return None
    if stage == "asr":
        item = _resolve_asr_effective_key(
            provider, cfg, creds, use_custom_env=use_custom_env
        )
        if item is not None and (rsn := find_invalid_credential_reason(item.value)):
            return item.source_env, rsn
        if (
            provider == "doubao"
            and not _is_doubao_single_header_auth(item)
            and creds.doubao_app_id is not None
            and (rsn := find_invalid_credential_reason(creds.doubao_app_id.value))
        ):
            return creds.doubao_app_id.source_env, rsn
        return None

    if provider in ("off", "agy", "chatgpt", "codex-cli") or (
        ref_info is not None and ref_info.get("bypassed")
    ):
        return None
    if use_custom_env and cfg.refiner.api_key_env.strip():
        item = creds.refiner_custom
    elif provider == "openai-compatible":
        item = creds.openai
    else:
        item = creds.for_provider(provider)
    if item is not None and (rsn := find_invalid_credential_reason(item.value)):
        return item.source_env, rsn
    return None


def _resolve_invalid_credential_state(
    cfg: Config,
    env: Mapping[str, str],
    creds: ProviderCredentials,
    pipe: Mapping[str, Any],
) -> _InvalidCredState:
    """Inspect active Stage 1/2 credentials for non-ASCII or internal whitespace corruption."""
    asr_info = pipe.get("asr") if isinstance(pipe.get("asr"), Mapping) else {}
    ref_info = pipe.get("refiner") if isinstance(pipe.get("refiner"), Mapping) else {}
    eff_asr = str(asr_info.get("provider") or "").strip()
    eff_ref = str(ref_info.get("provider") or "").strip()
    return _InvalidCredState(
        asr_key=_stage_invalid_credential("asr", eff_asr, cfg, creds, env),
        refiner_key=_stage_invalid_credential(
            "refiner", eff_ref, cfg, creds, env, ref_info=ref_info
        ),
    )


def _resolve_placeholder_state(
    cfg: Config,
    env: Mapping[str, str],
    creds: ProviderCredentials,
    pipe: Mapping[str, Any],
) -> _PlaceholderState:
    """Resolve active .env template placeholder state for Stage 1 ASR and Stage 2 Refiner."""
    hits = tuple(_find_dotenv_placeholder_keys(cfg, env))
    keys = frozenset(k for k, _ in hits)
    if not keys:
        return _PlaceholderState(hits=(), keys=keys, asr_key=None, refiner_key=None)
    asr_info = pipe.get("asr") if isinstance(pipe.get("asr"), Mapping) else {}
    ref_info = pipe.get("refiner") if isinstance(pipe.get("refiner"), Mapping) else {}
    eff_asr = str(asr_info.get("provider") or "").strip()
    eff_ref = str(ref_info.get("provider") or "").strip()
    asr_ph = _stage_placeholder_key("asr", eff_asr, cfg, creds, keys) if eff_asr else None
    ref_ph = (
        _stage_placeholder_key("refiner", eff_ref, cfg, creds, keys, ref_info=ref_info)
        if eff_ref
        else None
    )
    return _PlaceholderState(hits=hits, keys=keys, asr_key=asr_ph, refiner_key=ref_ph)


def _format_cli_config_flag(
    config_arg: str | Path | None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Format an explicit ``--config <quoted-abs-path>`` suffix for copyable CLI suggestions."""
    raw = str(config_arg).strip() if config_arg is not None else ""
    if not raw:
        return ""
    from .config import expand_user_path

    p = expand_user_path(raw, env=env)
    try:
        abs_str = str(p.resolve())
    except OSError:
        abs_str = os.path.abspath(str(p))
    return f" --config {shlex.quote(abs_str)}"


def _format_auth_login_cmd(profile: str | None = None) -> str:
    """Format ``agent-voice-input auth login`` preserving a non-default ``--profile``."""
    from .config import format_auth_login_cmd

    return format_auth_login_cmd(profile)


def _recover_utf8_surrogates(token: str) -> str:
    """Decode POSIX ``LC_ALL=C`` surrogate-escaped UTF-8 CLI text tokens back to Unicode."""
    if not any(0xDC80 <= ord(ch) <= 0xDCFF for ch in token):
        return token
    try:
        return token.encode("utf-8", errors="surrogateescape").decode("utf-8")
    except UnicodeDecodeError:
        return token


def _json_dumps_stdout(obj: Any, *, indent: int | None = None) -> str:
    """Serialize JSON for stdout without corrupting non-ASCII text under non-UTF-8 stream encodings."""
    out_enc = str(getattr(sys.stdout, "encoding", "") or "").strip().lower().replace("_", "-")
    use_ascii = bool(out_enc) and out_enc not in ("utf-8", "utf8")
    return json.dumps(obj, ensure_ascii=use_ascii, indent=indent)


_KV_LABEL_WIDTH: int = 10


_ZERO_HOOK_MACOS_TERM_PROGRAMS: frozenset[str] = frozenset(
    {"ghostty", "apple_terminal", "iterm.app"}
)


_DESKTOP_IDE_TERM_PROGRAMS: frozenset[str] = frozenset(
    {"vscode", "cursor", "windsurf", "zed", "trae", "antigravity", "kiro"}
)


def _kv_line(label: str, value: str) -> str:
    return f"{label:<{_KV_LABEL_WIDTH}}{value}"


def _is_confirmed_zero_hook_env(
    env: Mapping[str, str], *, platform_name: str | None = None
) -> bool:
    """Return True only when the current terminal is confirmed to support zero-hook exact routing."""
    if (env.get("TMUX") or "").strip():
        return True
    plat = platform_name if platform_name is not None else sys.platform
    if plat == "darwin":
        term_prog = (env.get("TERM_PROGRAM") or "").strip().lower()
        if term_prog in _ZERO_HOOK_MACOS_TERM_PROGRAMS:
            return True
    return False


def _is_desktop_ide_integrated_terminal(env: Mapping[str, str]) -> bool:
    """Return True when running inside a recognized desktop IDE integrated terminal."""
    term_prog = (env.get("TERM_PROGRAM") or "").strip().lower()
    if term_prog in _DESKTOP_IDE_TERM_PROGRAMS:
        return True
    if (env.get("TERMINAL_EMULATOR") or "").strip().lower() == "jetbrains-jediterm":
        return True
    if (env.get("ZED_TERM") or "").strip().lower() in ("1", "true", "yes"):
        return True
    return False


def _format_integrate_tip_lines(
    env: Mapping[str, str],
    *,
    home_dir: str | Path | None = None,
    platform_name: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> list[str]:
    if _is_confirmed_zero_hook_env(env, platform_name=platform_name) or _is_desktop_ide_integrated_terminal(env):
        return []
    from .integrate import _detect_platform, inspect_integrations
    from .platform_wsl import is_wsl

    plat_tag = _detect_platform(platform_name, env)
    if plat_tag == "linux" and is_wsl(env):
        plat_tag = "wsl"
    statuses = inspect_integrations(
        home_dir=home_dir,
        env=env,
        platform=plat_tag,
        which_fn=which_fn if which_fn is not None else _which_from_env(env),
    )
    missing = [s.cli for s in statuses if s.installed and not s.configured]
    if not missing:
        return []
    cli_list = ", ".join(missing)
    pad = " " * _KV_LABEL_WIDTH
    if plat_tag == "windows":
        reason_line = (
            "Recommended on native Windows: single- and multi-window terminal session "
            "binding relies on OSC 2 title hooks and PowerShell $PROFILE (no ConPTY process scan)."
        )
    else:
        reason_line = (
            "Only needed if running multiple non-tmux windows in the same directory; "
            "without it, multi-window sessions may lose context or mix up project terms."
        )
    return [
        _kv_line("Tip", f"run 'agent-voice-input integrate' (for {cli_list})"),
        f"{pad}{reason_line}",
    ]


def _chatgpt_status_category(ref: Mapping[str, Any]) -> str:
    """Resolve ChatGPT OAuth status category from a refiner snapshot, preserving legacy field precedence."""
    from .config import classify_chatgpt_status

    raw_cat = ref.get("status_category")
    status_cat = raw_cat.strip().lower() if isinstance(raw_cat, str) else ""
    auth_st = str(ref.get("auth_status") or "").strip().lower()
    is_missing_scope = status_cat == "missing_scope" or (
        auth_st == "connected" and ref.get("has_required_scope") is False
    )
    if is_missing_scope:
        eff_auth_st = "connected"
        eff_has_scope = False
    elif status_cat == "reauth_required" or auth_st == "reauth_required":
        eff_auth_st = "reauth_required"
        eff_has_scope = True
    elif status_cat == "logged_out" or auth_st == "logged_out":
        eff_auth_st = "logged_out"
        eff_has_scope = True
    else:
        eff_auth_st = auth_st
        eff_has_scope = True

    classified = classify_chatgpt_status(
        auth_status=eff_auth_st,
        ready=bool(ref.get("ready")),
        corrupted=bool(ref.get("corrupted")) or auth_st == "corrupted" or status_cat == "corrupted",
        permissions_ok=(status_cat != "permissions_error" and ref.get("permissions_ok") is not False),
        has_required_scope=eff_has_scope,
        config_conflict=(status_cat == "config_conflict" or auth_st == "config_conflict"),
    )
    if classified in ("connected", "not_logged_in") and status_cat:
        return status_cat
    return classified


def _format_pipeline_rows(
    pipeline: Mapping[str, Any] | None,
    *,
    cfg: Config | None = None,
    creds: ProviderCredentials | None = None,
    env: Mapping[str, str] | None = None,
    include_effort: bool = False,
    show_auto_source: bool = False,
) -> list[str]:
    if not isinstance(pipeline, Mapping) or not pipeline:
        return []
    asr = pipeline.get("asr")
    ref = pipeline.get("refiner")
    if not isinstance(asr, Mapping) and not isinstance(ref, Mapping):
        summary = str(pipeline.get("summary") or "").strip()
        return [_kv_line("Pipeline", summary)] if summary else []

    rows: list[str] = []
    if isinstance(asr, Mapping):
        raw_asr_prov = str(asr.get("configured_provider") or "").strip()
        a_prov = str(asr.get("provider") or "").strip()
        a_model = str(asr.get("model") or "").strip()
        a_base = f"{a_prov} / {a_model}" if (a_prov and a_model) else (a_prov or a_model)
        a_notes: list[str] = []
        if show_auto_source and raw_asr_prov == "auto" and a_prov == "codex-cli":
            a_notes.append("auto -> codex-cli")
        if asr.get("ready") is False:
            if a_prov == "codex-cli":
                a_notes.append(
                    _format_codex_cli_unready_note(
                        asr, cfg=cfg, creds=creds, env=env, stage="asr"
                    )
                )
            elif a_prov == "agy":
                unsafe_err = str(asr.get("unsafe_cli_error") or "").strip()
                unsafe_var = str(asr.get("unsafe_cli_var") or "").strip()
                if unsafe_err:
                    from .config import redact_secrets

                    extra_secrets = creds.all_secret_values() if creds is not None else ()
                    unsafe_err = redact_secrets(
                        unsafe_err, env, cfg=cfg, extra_secrets=extra_secrets
                    )
                    a_notes.append(f"unsafe {unsafe_var or 'AGY_BIN'}: {unsafe_err}")
                else:
                    a_notes.append("agy CLI not found")
            else:
                a_notes.append("missing API key")
        elif a_prov == "codex-cli":
            a_notes.append("local codex CLI login")
        elif a_prov == "agy":
            a_notes.append("local agy CLI login")
        elif cfg is not None and creds is not None:
            if cfg.asr.api_key_env.strip():
                a_notes.append(
                    creds.asr_custom.source_env
                    if creds.asr_custom is not None
                    else cfg.asr.api_key_env.strip()
                )
            elif a_prov == "openai-compatible":
                a_notes.append(creds.openai.source_env if creds.openai is not None else "loopback")
            else:
                a_item = creds.for_provider(a_prov)
                if a_item is not None:
                    a_notes.append(a_item.source_env)
        if include_effort and (a_eff := str(asr.get("effort") or "").strip()):
            if asr.get("single_hop") or a_eff != "none":
                a_notes.append(f"effort={a_eff}")
        if a_prov == "codex-cli" and asr.get("ready") is not False:
            asr_fast_flag = asr.get("fast")
            is_asr_fast = (
                (asr_fast_flag is True)
                if asr_fast_flag is not None
                else bool(cfg is not None and cfg.refiner.fast is True)
            )
            if is_asr_fast:
                a_notes.append("fast")
        if a_base:
            a_note = ", ".join(a_notes)
            rows.append(_kv_line("ASR", f"{a_base} ({a_note})" if a_note else a_base))

    if isinstance(ref, Mapping):
        raw_prov = str(ref.get("configured_provider") or "").strip()
        r_prov = str(ref.get("provider") or "").strip()
        r_model = str(ref.get("model") or "").strip()
        if ref.get("bypassed"):
            r_txt = "bypassed (single-hop ASR; inline voice hotwords disabled)"
        elif r_prov == "off":
            if raw_prov == "off":
                r_txt = "off"
            elif show_auto_source and raw_prov == "auto":
                r_txt = "auto -> off (no Stage 2 credentials)"
            else:
                r_txt = "off (no Stage 2 credentials)"
        else:
            r_base = f"{r_prov} / {r_model}" if (r_prov and r_model) else (r_prov or r_model)
            r_notes: list[str] = []
            if show_auto_source and raw_prov == "auto" and r_prov:
                r_notes.append(f"auto -> {r_prov}")
            if ref.get("ready") is False:
                unsafe_err = str(ref.get("unsafe_cli_error") or "").strip()
                unsafe_var = str(ref.get("unsafe_cli_var") or "").strip()
                if unsafe_err:
                    from .config import redact_secrets

                    extra_secrets = creds.all_secret_values() if creds is not None else ()
                    unsafe_err = redact_secrets(unsafe_err, env, cfg=cfg, extra_secrets=extra_secrets)
                if r_prov == "agy":
                    r_notes.append(
                        f"unsafe {unsafe_var or 'AGY_BIN'}: {unsafe_err}"
                        if unsafe_err
                        else "agy CLI not found"
                    )
                elif r_prov == "codex-cli":
                    r_notes.append(
                        _format_codex_cli_unready_note(
                            ref, cfg=cfg, creds=creds, env=env, stage="refiner"
                        )
                    )
                elif r_prov == "chatgpt":
                    status_cat = _chatgpt_status_category(ref)
                    if status_cat == "config_conflict":
                        r_notes.append("config conflict")
                    elif status_cat == "corrupted":
                        r_notes.append("auth file corrupted")
                    elif status_cat == "permissions_error":
                        r_notes.append("auth permissions too open")
                    elif status_cat == "missing_scope":
                        r_notes.append("missing direct scope")
                    elif status_cat == "reauth_required":
                        r_notes.append("re-login required")
                    elif status_cat == "logged_out":
                        r_notes.append("logged out")
                    else:
                        r_notes.append("not logged in")
                else:
                    r_notes.append("missing API key")
            elif r_prov == "codex-cli":
                r_notes.append("local codex CLI login")
            elif cfg is not None and creds is not None:
                if r_prov == "chatgpt":
                    acct = str(ref.get("account_email_masked") or "").strip()
                    prof = str(ref.get("auth_profile") or "default").strip()
                    if acct:
                        r_notes.append(f"ChatGPT OAuth: {acct}")
                    elif prof and prof != "default":
                        r_notes.append(f"ChatGPT OAuth ({prof})")
                    else:
                        r_notes.append("ChatGPT OAuth")
                elif r_prov == "agy":
                    r_notes.append("local agy CLI login")
                elif cfg.refiner.api_key_env.strip():
                    r_notes.append(
                        creds.refiner_custom.source_env
                        if creds.refiner_custom is not None
                        else cfg.refiner.api_key_env.strip()
                    )
                elif r_prov == "openai-compatible":
                    r_notes.append(creds.openai.source_env if creds.openai is not None else "loopback")
                else:
                    r_item = creds.for_provider(r_prov)
                    if r_item is not None:
                        r_notes.append(r_item.source_env)
            if include_effort and (r_eff := str(ref.get("effort") or "").strip()):
                r_notes.append(f"effort={r_eff}")
            if ref.get("ready") is not False:
                ref_fast_flag = ref.get("fast")
                is_fast = (
                    (ref_fast_flag is True)
                    if ref_fast_flag is not None
                    else bool(cfg is not None and cfg.refiner.fast is True and cfg.refiner.supports_fast(r_prov))
                )
                if is_fast:
                    r_notes.append("fast")
            r_note = ", ".join(r_notes)
            r_txt = f"{r_base} ({r_note})" if r_note else r_base
        if r_txt:
            rows.append(_kv_line("Refiner", r_txt))

    return rows


_SAFE_HTTP_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "unauthorized",
        "insufficient_balance",
        "insufficient_quota",
        "quota_exceeded",
        "model_not_found",
        "forbidden",
        "rate_limited",
        "context_length_exceeded",
        "payload_too_large",
        "not_found",
        "bad_request",
        "timeout",
        "server_error",
        "non_json",
        "upstream_error",
    }
)


_SAFE_HTTP_SUMMARY_RE = re.compile(r"\bHTTP\s+([1-5]\d{2})\s*\(([a-z_]+)\)")


_SAFE_REFINER_REASON_MAP: dict[str, str] = {
    "missing_key": "missing_key",
    "auth": "auth_error",
    "billing": "billing_or_balance",
    "quota": "quota_or_rate_limit",
    "model": "model_not_found",
    "timeout": "timeout_or_network",
}


def _format_safe_refiner_warning(raw_warning: Any) -> str:
    """Map a refiner warning string strictly to a whitelisted safe reason (never echoes raw prose)."""
    txt = str(raw_warning or "").strip()
    if not txt:
        return ""
    if m := _SAFE_HTTP_SUMMARY_RE.search(txt):
        status_code, cat = m.group(1), m.group(2)
        if cat in _SAFE_HTTP_ERROR_CATEGORIES:
            if status_code == "402" and cat == "quota_exceeded":
                return "HTTP 402 (insufficient_balance)"
            return f"HTTP {status_code} ({cat})"
    low = txt.lower()
    if "protocol block" in low or "echoed protocol" in low:
        return "protocol_echo"
    from .hud import _classify_upstream_error

    kind = _classify_upstream_error(txt)
    return _SAFE_REFINER_REASON_MAP.get(kind, "refiner_error")


def _is_personal_hotwords_target(
    target: Path | None,
    env: Mapping[str, str] | None = None,
    *,
    home_dir: str | Path | None = None,
) -> bool:
    """Return True when ``target`` resolves to the user's personal hotwords file."""
    if target is None:
        return False
    from .hotwords import resolve_personal_hotwords_path

    src_env = os.environ if env is None else env
    candidates: list[Path] = []
    hw_path = resolve_personal_hotwords_path(env=src_env, home_dir=home_dir)
    if hw_path is not None:
        candidates.append(hw_path)
    if home_dir is not None:
        candidates.append(Path(home_dir) / ".agent-voice-input" / "hotwords" / "personal.txt")
    elif raw_home := str(src_env.get("HOME") or "").strip():
        candidates.append(Path(raw_home) / ".agent-voice-input" / "hotwords" / "personal.txt")
    try:
        target_exp = target.expanduser()
        target_real = os.path.realpath(str(target_exp))
        target_res = target_exp.resolve(strict=False)
    except OSError:
        return False
    for cand in candidates:
        try:
            cand_exp = cand.expanduser()
            try:
                if os.path.samefile(str(target_exp), str(cand_exp)):
                    return True
            except OSError:
                pass
            if (
                target_real == os.path.realpath(str(cand_exp))
                or target_res == cand_exp.resolve(strict=False)
            ):
                return True
        except OSError:
            continue
    return False
