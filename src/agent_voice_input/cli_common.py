"""Shared CLI formatting, path display, credential state, and host detection helpers."""
from __future__ import annotations

import dataclasses, json, os, shlex, shutil, stat, subprocess, sys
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
    from .config import detect_codex_local_auth_mode, find_agy_bin

    resolved = str(ref_info.get("provider") or "").strip().lower()
    if resolved == "codex":
        raw_auth_mode = ref_info.get("auth_mode")
        auth_mode = (
            raw_auth_mode.strip().lower()
            if isinstance(raw_auth_mode, str) and raw_auth_mode.strip()
            else detect_codex_local_auth_mode(env)
        )
        if auth_mode in ("chatgpt", "keyring"):
            return None
    if not find_agy_bin(env):
        return None
    cfg_path = _display_config_file_path(cfg, env)
    if resolved == "off":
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

    if provider in ("off", "agy") or (ref_info is not None and ref_info.get("bypassed")):
        return None
    if provider == "codex":
        if (
            ref_info is not None
            and ref_info.get("auth_mode") == "api_key"
            and ref_info.get("auth_source") == "env"
            and "OPENAI_API_KEY" in placeholder_keys
        ):
            return "OPENAI_API_KEY"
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

    if provider in ("off", "agy") or (ref_info is not None and ref_info.get("bypassed")):
        return None
    if provider == "codex":
        if (
            ref_info is not None
            and ref_info.get("auth_mode") == "api_key"
            and ref_info.get("auth_source") == "env"
            and (raw_oai := str(env.get("OPENAI_API_KEY") or ""))
            and (rsn := find_invalid_credential_reason(raw_oai))
        ):
            return "OPENAI_API_KEY", rsn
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
