"""CLI entrypoint for agent-voice-input (init, integrate, hotkey, daemon, start, restart, stop, status, toggle, cancel, once, retry, hotwords, doctor, diagnose, key-test, session-hook)."""
from __future__ import annotations

import argparse, dataclasses, errno, fcntl, json, locale, os, re, shlex, shutil, signal, socket, stat, subprocess, sys, threading, time, urllib.parse
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    DAEMON_CLOSE_BUDGET_SEC,
    DAEMON_STOP_GRACEFUL_TIMEOUT_SEC,
    DAEMON_STOP_TERM_TIMEOUT_SEC,
    FAST_IPC_TIMEOUTS,
    __version__,
)

if TYPE_CHECKING:
    from .config import Config, ProviderCredentials
    from .http_transport import HttpTransport


def _render_init_config_toml(
    *,
    hotkey: str = "RControl",
    asr_provider: str = "auto",
    refiner_provider: str = "auto",
) -> str:
    return (
        "# agent-voice-input configuration (chmod 600)\n"
        "# Priority: CLI flags > config.toml > built-in defaults\n"
        "# For all options & advanced tuning, see config.example.toml\n\n"
        "[hotkey]\n"
        '# Default: "RCommand" on MacBook built-in keyboards, "RControl" on desktop Macs & Windows/WSL2\n'
        '# Native Linux desktop (GNOME/KDE) ignores `key` / `trigger_mode` below and uses desktop shortcuts via `agent-voice-input hotkey setup` (default `F9` / `Shift+F9`)\n'
        '# Also supports "ROption"/"RAlt", "Fn" (macOS), "F13".."F20", etc. (avoid ROption w/ Doubao IME, Fn w/ Globe key, RShift w/ CN IME)\n'
        f'key = "{hotkey}"\n\n'
        '# macOS & Windows/WSL2 trigger mode: "tap_toggle" (tap <=0.5s to start/stop, hold 0.8s to cancel) | "ptt" (hold to speak)\n'
        'trigger_mode = "tap_toggle"\n\n'
        "[asr]\n"
        '# "auto" selects the first configured API key: dashscope -> doubao -> deepseek -> openai -> gemini -> groq -> openrouter -> siliconflow\n'
        f'provider = "{asr_provider}"\n\n'
        '# Thinking budget: "" (recommended low-latency default: "none") | "default" | "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max"\n'
        '# effort = ""\n\n'
        "[refiner]\n"
        '# "auto" prefers confirmed local `codex` ChatGPT subscription login, then configured API keys (openrouter -> deepseek -> dashscope -> gemini -> ...), or falls back to "off"\n'
        '# To reuse a local Antigravity CLI (`agy`) login instead, set provider = "agy" explicitly (excluded from "auto" because OS-keyring login/billing mode cannot be verified offline)\n'
        f'provider = "{refiner_provider}"\n\n'
        '# Thinking budget: "" (recommended default: "low" for codex/agy/openai/openrouter, "none" elsewhere) | "default" | "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max"\n'
        '# effort = ""\n\n'
        "[archive]\n"
        "# Optional local dictation history under ~/.agent-voice-input/ (0700 dirs, 0600 files; both off by default)\n"
        "# save_transcripts = false    # Monthly 14-field JSONL in transcripts/YYYY-MM.jsonl\n"
        "# save_audio = false          # 16 kHz 64 kbps MP3 in audio/<id>.mp3 (audio_max_count = 1000; 0 = unlimited)\n"
    )


_INIT_CONFIG_TOML = _render_init_config_toml()

DOCTOR_PING_TIMEOUT_SEC: float = 30.0
STARTUP_PREFLIGHT_TIMEOUT_SEC: float = 8.0
MACOS_START_WAIT_SEC: float = 25.0

_INIT_ENV_TEMPLATE = """\
# agent-voice-input API credentials (chmod 600)
# For cloud ASR, uncomment and fill in 1 Stage 1 speech recognition key below
# (local loopback openai-compatible ASR endpoints need no API key):

# === Stage 1: Speech Recognition (REQUIRED for cloud ASR — uncomment 1 key below; local loopback openai-compatible ASR needs no key) ===
# Simplest 1-Key Quick Start (each key below drives both Stage 1 ASR and Stage 2 Refiner):
#   Mainland China: DASHSCOPE_API_KEY or DEEPSEEK_API_KEY
#   Global:         OPENROUTER_API_KEY, OPENAI_API_KEY, or GEMINI_API_KEY

# Alibaba Cloud Bailian / DashScope [Mainland China] (Stage 1 qwen3-asr-flash + Stage 2 qwen3.8-flash, or single-hop qwen3.8-omni-flash)
# Console: https://bailian.console.aliyun.com/
# DASHSCOPE_API_KEY="sk-..."

# DeepSeek official API [Mainland China] (single key for Stage 1 deepseek-asr + Stage 2 deepseek-flash)
# DEEPSEEK_API_KEY="sk-..."

# OpenRouter [Global] (aggregator: Stage 1 microsoft/mai-transcribe-2 + Stage 2 google/gemini-3.8-flash)
# Console: https://openrouter.ai/keys
# OPENROUTER_API_KEY="sk-or-..."

# OpenAI [Global] (Stage 1 gpt-transcribe or single-hop gpt-audio-1.5/gpt-audio-mini + Stage 2 gpt-6-luna)
# OPENAI_API_KEY="sk-..."

# Google Gemini [Global] (single-hop Stage 1 audio + context refinement, or Stage 2 Refiner)
# GEMINI_API_KEY="AIza..."

# --- Other Supported Stage 1 Providers & Legacy Credentials ---

# Volcengine Doubao Speech (Stage 1 ASR: single-header X-Api-Key, no APP_ID needed)
# DOUBAO_SPEECH_API_KEY="..."
# Legacy dual-header app credentials (optional; ignored when DOUBAO_SPEECH_API_KEY is set):
# DOUBAO_ASR_APP_ID="..."
# DOUBAO_ASR_API_KEY="..."

# Groq Cloud (fast Stage 1 whisper-large-v3-turbo + Stage 2 llama-3.3-70b-versatile)
# GROQ_API_KEY="gsk_..."

# SiliconFlow (Stage 1 SenseVoiceSmall + Stage 2 Refiner)
# SILICONFLOW_API_KEY="sk-..."

# === Stage 2 Only: Optional Refiner (pair with a Stage 1 key above) ===
# Note: Setting ONLY a Stage 2 key below cannot transcribe speech on its own.
# Local Codex CLI login (`codex login`, auto-detected) or Antigravity CLI (`refiner.provider = "agy"`)
# can also reuse your existing CLI login for Stage 2 refinement when paired with Stage 1 ASR
# (billing depends on your CLI auth mode, e.g., subscription login vs. API key).

# Volcengine Ark (Stage 2 Refiner: doubao-seed-2-0-mini-260428)
# ARK_API_KEY="..."

# Proxy (optional): HTTPS_PROXY / HTTP_PROXY / NO_PROXY can be exported in your shell or set here (shell env takes precedence; HTTP/HTTPS proxies only, SOCKS5 not supported).
"""

_INIT_GITIGNORE_CONTENT = "/*\n!/.gitignore\n!/hotwords/\n"

_MACOS_MODIFIER_HOTKEYS = frozenset(
    {
        "rcontrol",
        "rctrl",
        "rightcontrol",
        "rightctrl",
        "lcontrol",
        "lctrl",
        "leftcontrol",
        "leftctrl",
        "control",
        "ctrl",
        "ralt",
        "roption",
        "rightalt",
        "rightoption",
        "rmenu",
        "lalt",
        "loption",
        "leftalt",
        "leftoption",
        "lmenu",
        "alt",
        "option",
        "rcommand",
        "rcmd",
        "rightcommand",
        "rightcmd",
        "lcommand",
        "lcmd",
        "leftcommand",
        "leftcmd",
        "command",
        "cmd",
        "rshift",
        "rightshift",
        "lshift",
        "leftshift",
        "shift",
        "fn",
        "function",
        "globe",
        "capslock",
        "0x3e",
        "0x3b",
        "0x3d",
        "0x3a",
        "0x36",
        "0x37",
        "0x3c",
        "0x38",
        "0x39",
        "0x3f",
        "0xb3",
    }
)


def _add_common_flags(p: argparse.ArgumentParser, *, is_sub: bool = False) -> None:
    kw: dict[str, Any] = {"default": argparse.SUPPRESS} if is_sub else {}
    p.add_argument("--config", help="Path to config.toml or config.json", **kw)
    p.add_argument(
        "--hotkey",
        dest="hotkey",
        help="Override global hotkey on macOS & Windows/WSL2 (e.g. RCommand, RControl, ROption, F18; native Linux uses 'hotkey setup')",
        **kw,
    )
    p.add_argument(
        "--asr",
        "--asr-provider",
        dest="asr",
        help="Override Stage 1 ASR provider (auto|dashscope|doubao|openrouter|gemini|openai|deepseek|groq|siliconflow|openai-compatible)",
        **kw,
    )
    p.add_argument("--asr-model", dest="asr_model", help="Override Stage 1 ASR model", **kw)
    p.add_argument(
        "--asr-api",
        dest="asr_api",
        help="Override Stage 1 ASR API protocol (auto|audio-transcriptions|chat-completions)",
        **kw,
    )
    p.add_argument(
        "--asr-effort",
        dest="asr_effort",
        help="Override Stage 1 reasoning/thinking effort (default|none|minimal|low|medium|high|xhigh|max; empty '' uses recommended default)",
        **kw,
    )
    p.add_argument(
        "--refiner",
        "--refiner-provider",
        dest="refiner",
        help="Override Stage 2 refiner provider (auto|codex|agy|deepseek|dashscope|volcengine|openrouter|gemini|openai|groq|siliconflow|openai-compatible|off)",
        **kw,
    )
    p.add_argument("--refiner-model", dest="refiner_model", help="Override Stage 2 refiner model", **kw)
    p.add_argument(
        "--refiner-api",
        dest="refiner_api",
        help="Override Stage 2 refiner API protocol (auto|chat-completions|responses)",
        **kw,
    )
    p.add_argument(
        "--refiner-effort",
        "--effort",
        dest="effort",
        help="Override Stage 2 reasoning/thinking effort (default|none|minimal|low|medium|high|xhigh|max; empty '' uses recommended default)",
        **kw,
    )


def _format_effort_display(effective: str, explicit: bool) -> str:
    eff = (effective or "").strip()
    if not eff:
        return "none (recommended)"
    return eff if explicit else f"{eff} (recommended)"


def _cred_label(item: Any, placeholder_keys: Collection[str] = ()) -> str:
    if item is None:
        return "not set"
    if item.source_env in placeholder_keys:
        return "FAIL (placeholder in .env)"
    return f"OK (via {item.source_env})"


def _check_codex_model(model: str, env: dict[str, str]) -> str:
    from .config import read_codex_models_cache

    status, slugs = read_codex_models_cache(env)
    if status == "missing":
        return "models_cache.json not found"
    if status != "ok":
        return "unreadable models_cache.json"
    return "present in models_cache.json" if model in slugs else f"NOT in models_cache.json ({model})"


def _is_macos_modifier_hotkey(raw_key: str) -> bool:
    k = (raw_key or "RControl").strip().lower() or "rcontrol"
    return k in _MACOS_MODIFIER_HOTKEYS


def _write_init_file_0600(cfg_dir: Path, target: Path, content: str, *, force: bool) -> str:
    from .config import ConfigError

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        raise ConfigError(f"cannot inspect {target}: {exc}") from None

    if st is not None and stat.S_ISDIR(st.st_mode):
        raise ConfigError(f"cannot overwrite directory: {target}")

    if not force:
        if st is not None:
            return "kept"
        try:
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
        except FileExistsError:
            return "kept"
        except OSError as exc:
            raise ConfigError(f"cannot create {target}: {exc}") from None
        closed = False
        try:
            os.fchmod(fd, 0o600)
            fobj = os.fdopen(fd, "w", encoding="utf-8")
            closed = True
            with fobj as f:
                f.write(content)
                f.flush()
        except Exception:
            if not closed:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return "created"

    tmp_path = cfg_dir / f".{target.name}.init.{os.getpid()}.{time.monotonic_ns()}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
    closed = False
    try:
        os.fchmod(fd, 0o600)
        fobj = os.fdopen(fd, "w", encoding="utf-8")
        closed = True
        with fobj as f:
            f.write(content)
            f.flush()
        os.replace(tmp_path, target)
    except Exception:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return "overwritten" if st is not None else "created"


def _write_init_gitignore_0644(target: Path, content: str) -> str:
    """Exclusively create 0644 ``.gitignore`` if absent; never overwrite an existing file (even with ``--force``)."""
    from .config import ConfigError

    st = _lstat_or_none(target)
    if st is not None:
        if stat.S_ISDIR(st.st_mode):
            raise ConfigError(f"cannot overwrite directory: {target}")
        return "kept"

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o644)
    except FileExistsError:
        return "kept"
    except OSError as exc:
        raise ConfigError(f"cannot create {target}: {exc}") from None

    closed = False
    try:
        os.fchmod(fd, 0o644)
        fobj = os.fdopen(fd, "w", encoding="utf-8")
        closed = True
        with fobj as f:
            f.write(content)
            f.flush()
    except Exception:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return "created"


def _lstat_or_none(path: Path) -> os.stat_result | None:
    from .config import ConfigError

    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"cannot inspect {path}: {exc}") from None


def _ensure_init_parent_dir(cfg_dir: Path, *, preserve_existing_mode: bool) -> None:
    from .config import ConfigError, ensure_secure_dir

    dir_st = _lstat_or_none(cfg_dir)
    if dir_st is not None and preserve_existing_mode:
        if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
            raise ConfigError(f"unsafe config parent directory (not a real directory): {cfg_dir}")
        return
    ensure_secure_dir(cfg_dir)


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


_SANDBOX_ENV_DISABLED_VALUES: frozenset[str] = frozenset(
    {"", "0", "false", "no", "none", "off", "disabled", "danger-full-access"}
)


def _detect_sandbox_env(env: Mapping[str, str]) -> str | None:
    """Conservatively detect common coding-agent sandbox environments (returns env var name or None)."""
    for var_name in (
        "CODEX_SANDBOX_NETWORK_DISABLED",
        "CODEX_SANDBOX",
        "CLAUDE_CODE_SANDBOX",
        "SANDBOX_RUNTIME",
    ):
        val = (env.get(var_name) or "").strip().lower()
        if val not in _SANDBOX_ENV_DISABLED_VALUES:
            return var_name
    return None


def _format_integrate_tip_lines(
    env: Mapping[str, str],
    *,
    home_dir: str | Path | None = None,
    platform_name: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> list[str]:
    if _is_confirmed_zero_hook_env(env, platform_name=platform_name) or _is_desktop_ide_integrated_terminal(env):
        return []
    from .integrate import inspect_integrations
    from .platform_wsl import is_wsl

    eff_plat = platform_name if platform_name is not None else sys.platform
    plat_tag = "darwin" if eff_plat == "darwin" else ("wsl" if is_wsl(env) else "linux")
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
    return [
        _kv_line("Tip", f"run 'agent-voice-input integrate' (for {cli_list})"),
        f"{pad}Only needed if running multiple non-tmux windows in the same directory; without it, multi-window sessions may lose context or mix up project terms.",
    ]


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


def _format_pipeline_rows(
    pipeline: Mapping[str, Any] | None,
    *,
    cfg: Config | None = None,
    creds: ProviderCredentials | None = None,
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
        a_prov = str(asr.get("provider") or "").strip()
        a_model = str(asr.get("model") or "").strip()
        a_base = f"{a_prov} / {a_model}" if (a_prov and a_model) else (a_prov or a_model)
        a_notes: list[str] = []
        if asr.get("ready") is False:
            a_notes.append("missing API key")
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
        if a_base:
            a_note = ", ".join(a_notes)
            rows.append(_kv_line("ASR", f"{a_base} ({a_note})" if a_note else a_base))

    if isinstance(ref, Mapping):
        raw_prov = str(ref.get("configured_provider") or "").strip()
        r_prov = str(ref.get("provider") or "").strip()
        r_model = str(ref.get("model") or "").strip()
        if ref.get("bypassed"):
            r_txt = "bypassed (single-hop ASR)"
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
                if r_prov == "agy":
                    r_notes.append("agy CLI not found")
                elif r_prov == "codex":
                    r_notes.append("not logged in")
                else:
                    r_notes.append("missing API key")
            elif cfg is not None and creds is not None:
                if r_prov == "codex":
                    auth_mode = str(ref.get("auth_mode") or "")
                    r_notes.append(
                        {
                            "chatgpt": "local Codex subscription",
                            "api_key": "Codex API key",
                            "keyring": "local Codex keyring",
                        }.get(auth_mode, "local Codex login")
                    )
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
            r_note = ", ".join(r_notes)
            r_txt = f"{r_base} ({r_note})" if r_note else r_base
        if r_txt:
            rows.append(_kv_line("Refiner", r_txt))

    return rows


def _format_init_unready_refiner_row(
    pipe: Mapping[str, Any],
    *,
    cfg: Config,
    creds: ProviderCredentials,
) -> str | None:
    """Format the ``Refiner`` line during ``init`` when Stage 1 ASR is not ready yet."""
    ref_info = pipe.get("refiner")
    if not isinstance(ref_info, Mapping):
        return None
    raw_prov = str(ref_info.get("configured_provider") or "").strip()
    r_prov = str(ref_info.get("provider") or "").strip()
    r_model = str(ref_info.get("model") or "").strip()
    if ref_info.get("bypassed"):
        return _kv_line("Refiner", "bypassed (single-hop ASR)")
    if not r_prov:
        return None
    prov_lbl = f"auto -> {r_prov}" if raw_prov == "auto" else r_prov
    if r_prov == "off":
        if raw_prov == "off":
            return _kv_line("Refiner", "off (disabled in config)")
        return _kv_line(
            "Refiner",
            "auto -> off (no Stage 2 credentials yet; adding a Stage 1 key below may also enable Stage 2)",
        )
    base = f"{prov_lbl} / {r_model}" if r_model else prov_lbl
    if ref_info.get("ready") is False:
        if r_prov == "agy":
            return _kv_line("Refiner", f"{base} (agy CLI not found)")
        if r_prov == "codex":
            return _kv_line("Refiner", f"{base} (not logged in; run 'codex login' or switch [refiner].provider)")
        return _kv_line("Refiner", f"{base} (missing API key)")
    if r_prov == "codex":
        auth_mode = str(ref_info.get("auth_mode") or "").strip()
        if auth_mode == "chatgpt":
            return _kv_line(
                "Refiner",
                f"{base} (local ChatGPT/Codex login detected — reuses your Codex plan/quota; "
                "add 1 Stage 1 speech key, or switch [refiner].provider if quota is unavailable)",
            )
        return _kv_line("Refiner", f"{base} (local login ready — just add 1 Stage 1 speech key)")
    src_note = ""
    if r_prov == "agy":
        src_note = "local agy CLI login"
    elif cfg.refiner.api_key_env.strip():
        src_note = (
            creds.refiner_custom.source_env
            if creds.refiner_custom is not None
            else cfg.refiner.api_key_env.strip()
        )
    elif r_prov == "openai-compatible":
        src_note = creds.openai.source_env if creds.openai is not None else "loopback"
    else:
        r_item = creds.for_provider(r_prov)
        if r_item is not None:
            src_note = r_item.source_env
    tail = f"{src_note} — add 1 Stage 1 speech key" if src_note else "add 1 Stage 1 speech key"
    return _kv_line("Refiner", f"{base} ({tail})")


def _parse_integrate_cli_targets(raw_cli: list[str] | None) -> str | list[str]:
    if not raw_cli:
        return "all"
    tokens: list[str] = []
    for raw in raw_cli:
        for part in str(raw).split(","):
            tok = part.strip().lower()
            if tok:
                tokens.append(tok)
    if not tokens:
        raise ValueError("--cli must specify 'all' or one or more of: claude, codex, agy")
    return "all" if tokens == ["all"] else tokens


def _cmd_integrate(
    *,
    status: bool = False,
    dry_run: bool = False,
    cli_targets: list[str] | None = None,
    uninstall: bool = False,
    as_json: bool = False,
    env: Mapping[str, str] | None = None,
    home_dir: str | Path | None = None,
    cache_dir: str | Path | None = None,
    platform: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> int:
    from .integrate import (
        _normalize_targets,
        apply_integrations,
        format_actions_json,
        format_actions_text,
        format_status_json,
        format_status_text,
        inspect_integrations,
    )

    try:
        parsed_targets = _parse_integrate_cli_targets(cli_targets)
        is_all, selected = _normalize_targets(parsed_targets)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    eff_which = which_fn if which_fn is not None else _which_from_env(env)
    if status:
        statuses = inspect_integrations(
            home_dir=home_dir, env=env, platform=platform, which_fn=eff_which
        )
        if not is_all:
            sel_set = set(selected)
            statuses = [s for s in statuses if s.cli in sel_set]
        ok = not any(s.error for s in statuses)
        if as_json:
            payload = {
                "ok": ok,
                "mode": "status",
                "items": format_status_json(statuses),
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(format_status_text(statuses))
        return 0 if ok else 1

    actions = apply_integrations(
        parsed_targets,
        dry_run=dry_run,
        uninstall=uninstall,
        home_dir=home_dir,
        cache_dir=cache_dir,
        env=env,
        platform=platform,
        which_fn=eff_which,
    )
    ok = not any(a.action == "error" for a in actions)
    if as_json:
        payload = {
            "ok": ok,
            "mode": "uninstall" if uninstall else "install",
            "dry_run": bool(dry_run),
            "actions": format_actions_json(actions),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_actions_text(actions, dry_run=dry_run))
    return 0 if ok else 1


def _stage2_only_key_labels(cfg: Config, creds: ProviderCredentials) -> list[str]:
    """Return configured Stage 2-only credential env names that cannot drive Stage 1 ASR."""
    labels: list[str] = []
    if creds.volcengine is not None:
        labels.append(creds.volcengine.source_env)
    if cfg.refiner.api_key_env.strip() and creds.refiner_custom is not None:
        if creds.refiner_custom.source_env not in labels:
            labels.append(creds.refiner_custom.source_env)
    return labels


_TMUX_SHORTCUT_MARKER: str = "# agent-voice-input: tmux pane voice toggle"


def _render_tmux_pane_shortcut_line(env: Mapping[str, str]) -> str:
    """Build a 1-line ~/.tmux.conf binding that passes exact socket/pane/tty to ``toggle``."""
    from .linux_hotkeys import build_gnome_hotkey_command

    base_cmd = build_gnome_hotkey_command(["toggle"], env=env)
    # Escape any single quote inside base_cmd for tmux's single-quoted run-shell string.
    safe_inner = base_cmd.replace("'", "'\"'\"'")
    return (
        "bind-key -n M-v run-shell -b "
        f"'{safe_inner} --tmux-socket \"#{{socket_path}}\" "
        "--tmux-pane \"#{pane_id}\" --tmux-client-tty \"#{client_tty}\"'"
    )


def _ensure_tmux_conf_hotkey(tmux_conf: Path, env: Mapping[str, str]) -> str:
    """Idempotently append the anchored tmux pane voice shortcut line to ``tmux_conf``."""
    from .config import ConfigError

    real_target = tmux_conf.resolve(strict=False) if tmux_conf.is_symlink() else tmux_conf
    if real_target.exists() and real_target.is_dir():
        raise ConfigError(f"cannot edit directory as tmux config: {tmux_conf}")

    existing = ""
    existed = real_target.is_file()
    mode = 0o644
    if existed:
        try:
            mode = stat.S_IMODE(os.stat(real_target).st_mode)
            existing = real_target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read {tmux_conf}: {exc}") from None
        if _TMUX_SHORTCUT_MARKER in existing:
            return "kept"

    block = f"{_TMUX_SHORTCUT_MARKER}\n{_render_tmux_pane_shortcut_line(env)}\n"
    if existing and not existing.endswith("\n"):
        new_content = existing + "\n\n" + block
    elif existing:
        new_content = existing + ("\n" if not existing.endswith("\n\n") else "") + block
    else:
        new_content = block

    parent = real_target.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp_path = parent / f".{real_target.name}.avi.{os.getpid()}.{time.monotonic_ns()}.tmp"
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, mode)
    closed = False
    try:
        os.fchmod(fd, mode)
        fobj = os.fdopen(fd, "w", encoding="utf-8")
        closed = True
        with fobj as f:
            f.write(new_content)
            f.flush()
        os.replace(tmp_path, real_target)
    except Exception:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return "updated" if existed else "created"


def _format_hotkey_conflict_suggestion(
    res: Mapping[str, Any],
    *,
    is_kde: bool,
    requested_binding: str | None = None,
    requested_cancel_binding: str | None = None,
    no_cancel: bool = False,
) -> str:
    conflict_slots = {
        str(c.get("slot") or "").strip().lower() for c in (res.get("conflicts") or [])
    }
    suggested = str(res.get("suggested_binding") or "").strip()
    suggested_cancel = str(res.get("suggested_cancel_binding") or "").strip()
    default_toggle = "Meta+Shift+V" if is_kde else "<Super><Shift>v"
    default_cancel = "Meta+Shift+X" if is_kde else "<Super><Shift>x"
    req_toggle = (requested_binding or "").strip()
    req_cancel = (requested_cancel_binding or "").strip()

    def _fmt_cmd(*extra_args: str) -> str:
        return shlex.join(["agent-voice-input", "hotkey", "setup", *extra_args])

    if conflict_slots == {"cancel"}:
        alt_cancel = suggested_cancel or suggested or default_cancel
        prefix = ["--binding", req_toggle] if req_toggle else []
        cmd_alt = _fmt_cmd(*prefix, "--cancel-binding", alt_cancel)
        cmd_nc = _fmt_cmd(*prefix, "--no-cancel")
        return f"{cmd_alt} or {cmd_nc}"
    if "toggle" in conflict_slots and "cancel" in conflict_slots:
        alt_toggle = suggested or default_toggle
        alt_cancel = suggested_cancel or (default_cancel if default_cancel != alt_toggle else "")
        if alt_cancel and alt_cancel != alt_toggle:
            cmd_both = _fmt_cmd("--binding", alt_toggle, "--cancel-binding", alt_cancel)
            cmd_nc = _fmt_cmd("--binding", alt_toggle, "--no-cancel")
            return f"{cmd_both} (or {cmd_nc})"
        return _fmt_cmd("--binding", alt_toggle, "--no-cancel")
    alt_toggle = suggested or default_toggle
    if no_cancel:
        return _fmt_cmd("--binding", alt_toggle, "--no-cancel")
    if req_cancel:
        return _fmt_cmd("--binding", alt_toggle, "--cancel-binding", req_cancel)
    return _fmt_cmd("--binding", alt_toggle)


def _cmd_hotkey(
    *,
    action: str,
    binding: str | None = None,
    cancel_binding: str | None = None,
    no_cancel: bool = False,
    force: bool = False,
    as_json: bool = False,
    env: Mapping[str, str] | None = None,
) -> int:
    from .platform_wsl import is_wsl

    src_env = dict(os.environ if env is None else env)
    act = (action or "").strip().lower()
    if sys.platform == "darwin" or (sys.platform == "linux" and is_wsl(src_env)) or sys.platform != "linux":
        plat_tag = "darwin" if sys.platform == "darwin" else ("wsl2" if sys.platform == "linux" else sys.platform)
        msg = (
            f"'hotkey {act}' manages native Linux desktop shortcuts (GNOME gsettings / KDE Plasma kglobalaccel). "
            "On macOS and Windows/WSL2, configure [hotkey].key in ~/.agent-voice-input/config.toml "
            "and test with 'agent-voice-input key-test'."
        )
        if as_json:
            print(
                _json_dumps_stdout(
                    {
                        "ok": act == "status",
                        "supported": False,
                        "platform": plat_tag,
                        "action": act,
                        "message": msg,
                    },
                    indent=2,
                )
            )
        else:
            print(_kv_line("Platform", plat_tag))
            print(_kv_line("Note", msg))
        return 0 if act == "status" else 1

    from .linux_env import (
        DEFAULT_GNOME_CANCEL_BINDING,
        DEFAULT_GNOME_TOGGLE_BINDING,
        DEFAULT_KDE_CANCEL_BINDING,
        DEFAULT_KDE_TOGGLE_BINDING,
        detect_linux_session,
    )
    from .linux_hotkeys import (
        build_gnome_hotkey_command,
        get_linux_hotkey_status,
        remove_linux_hotkeys,
        setup_linux_hotkeys,
    )

    sess = detect_linux_session(src_env)
    toggle_cmd = build_gnome_hotkey_command(["toggle", "--desktop-hotkey"], env=src_env)
    cancel_cmd = build_gnome_hotkey_command(["cancel"], env=src_env)
    tmux_line = _render_tmux_pane_shortcut_line(src_env)

    if sess.kind in ("ssh", "headless"):
        err_msg = (
            f"no local Linux desktop session detected ({sess.kind}); "
            "run 'agent-voice-input hotkey setup' inside a local Ubuntu/Kubuntu desktop terminal"
        )
        if as_json:
            print(
                _json_dumps_stdout(
                    {
                        "ok": act == "status",
                        "desktop": sess.desktop,
                        "session_kind": sess.kind,
                        "action": act,
                        "skipped": True,
                        "error": err_msg,
                        "toggle_command": toggle_cmd,
                        "cancel_command": cancel_cmd,
                    },
                    indent=2,
                )
            )
        else:
            print(_kv_line("Session", sess.kind))
            print(
                _kv_line("Note" if act == "status" else "Error", err_msg),
                file=(sys.stdout if act == "status" else sys.stderr),
            )
        return 0 if act == "status" else 1

    if sess.desktop not in ("gnome", "kde"):
        if as_json:
            print(
                _json_dumps_stdout(
                    {
                        "ok": True,
                        "desktop": sess.desktop,
                        "session_kind": sess.kind,
                        "action": act,
                        "manual_required": True,
                        "toggle_command": toggle_cmd,
                        "cancel_command": cancel_cmd,
                        "tmux_binding": tmux_line,
                    },
                    indent=2,
                )
            )
        else:
            print(_kv_line("Desktop", f"{sess.desktop} ({sess.kind})"))
            print(_kv_line("Toggle", toggle_cmd))
            print(_kv_line("Cancel", cancel_cmd))
            print(_kv_line("Tmux", tmux_line))
            print(_kv_line("Note", "Bind the Toggle/Cancel commands in your desktop environment's shortcut settings."))
        return 0

    is_kde = sess.desktop == "kde"
    desktop_label = "KDE Plasma" if is_kde else "GNOME"
    default_toggle = DEFAULT_KDE_TOGGLE_BINDING if is_kde else DEFAULT_GNOME_TOGGLE_BINDING
    default_cancel = DEFAULT_KDE_CANCEL_BINDING if is_kde else DEFAULT_GNOME_CANCEL_BINDING

    if act == "status":
        res = get_linux_hotkey_status(env=src_env)
        if as_json:
            print(
                _json_dumps_stdout(
                    {"desktop": sess.desktop, "session_kind": sess.kind, **res},
                    indent=2,
                )
            )
            return 0 if res.get("ok") else 1
        print(_kv_line("Desktop", f"{desktop_label} ({sess.kind})"))
        if not res.get("ok"):
            print(_kv_line("Error", str(res.get("error") or f"failed to read {desktop_label} keybindings")), file=sys.stderr)
            return 1
        t_slot = res.get("toggle") or {}
        c_slot = res.get("cancel") or {}
        if t_slot.get("registered"):
            valid_note = "" if t_slot.get("command_valid") else " [WARNING: command executable not found]"
            print(_kv_line("Toggle", f"{t_slot.get('binding')} -> {t_slot.get('command')}{valid_note}"))
        else:
            print(_kv_line("Toggle", "not configured"))
        if c_slot.get("registered"):
            valid_note = "" if c_slot.get("command_valid") else " [WARNING: command executable not found]"
            print(_kv_line("Cancel", f"{c_slot.get('binding')} -> {c_slot.get('command')}{valid_note}"))
        else:
            print(_kv_line("Cancel", "not configured"))
        for conf in res.get("conflicts") or []:
            print(_kv_line("Conflict", f"{conf.get('slot')} conflicts with {conf.get('source')} ({conf.get('binding')})"))
        if not res.get("configured"):
            print(_kv_line("Next", "run 'agent-voice-input hotkey setup'"))
        return 0

    if act == "setup":
        eff_toggle = (binding or "").strip() or default_toggle
        eff_cancel = None if no_cancel else ((cancel_binding or "").strip() or default_cancel)
        res = setup_linux_hotkeys(
            binding=eff_toggle,
            cancel_binding=eff_cancel,
            env=src_env,
            force=bool(force),
        )
        if as_json:
            print(
                _json_dumps_stdout(
                    {"desktop": sess.desktop, "session_kind": sess.kind, "action": "setup", **res},
                    indent=2,
                )
            )
            return 0 if res.get("ok") else 1
        if res.get("ok"):
            print(_kv_line("Desktop", f"{desktop_label} ({sess.kind})"))
            print(_kv_line("Toggle", f"{res['toggle_binding']} -> {res['toggle_command']}"))
            if res.get("cancel_binding"):
                print(_kv_line("Cancel", f"{res['cancel_binding']} -> {res['cancel_command']}"))
            else:
                print(_kv_line("Cancel", "disabled (--no-cancel)"))
            if res.get("conflicts"):
                c_txt = ", ".join(f"{c.get('slot')} vs {c.get('source')}" for c in res["conflicts"])
                print(_kv_line("Warning", f"registered with --force despite conflicts: {c_txt}"))
            if is_kde and res.get("toggle_binding") == "F9":
                print(
                    _kv_line(
                        "Note",
                        "global F9 overrides in-app F9 on KDE (e.g. Dolphin Places sidebar); "
                        "change anytime with 'agent-voice-input hotkey setup --binding \"Meta+Shift+V\"'",
                    )
                )
            print(_kv_line("Next", f"press {res['toggle_binding']} after 'agent-voice-input start'"))
            return 0
        if res.get("error") == "hotkey_conflict":
            print(f"error: {desktop_label} shortcut conflict detected:", file=sys.stderr)
            for conf in res.get("conflicts") or []:
                comp_note = (
                    f" [{conf.get('component')}]"
                    if conf.get("component") and conf.get("component") != conf.get("source")
                    else ""
                )
                print(
                    f"  - {conf.get('slot')}: {conf.get('binding')} conflicts with {conf.get('source')}{comp_note}",
                    file=sys.stderr,
                )
            fix_cmd = _format_hotkey_conflict_suggestion(
                res,
                is_kde=is_kde,
                requested_binding=binding,
                requested_cancel_binding=cancel_binding,
                no_cancel=bool(no_cancel),
            )
            if is_kde:
                if res.get("force_rejected"):
                    print(
                        "Note: KDE refuses to overwrite external component shortcuts even with --force.",
                        file=sys.stderr,
                    )
                print(f"Fix: choose a free shortcut, e.g. {fix_cmd}", file=sys.stderr)
            else:
                print(
                    f"Fix: choose another key (e.g. {fix_cmd}) or pass --force to override.",
                    file=sys.stderr,
                )
            return 1
        print(f"error: {res.get('error') or f'failed to register {desktop_label} shortcuts'}", file=sys.stderr)
        if is_kde:
            print(
                f"Fallback: configure manually in KDE System Settings -> Keyboard -> Shortcuts "
                f"(Toggle: {toggle_cmd} | Cancel: {cancel_cmd})",
                file=sys.stderr,
            )
        return 1

    if act == "remove":
        res = remove_linux_hotkeys(env=src_env)
        if as_json:
            print(
                _json_dumps_stdout(
                    {"desktop": sess.desktop, "session_kind": sess.kind, "action": "remove", **res},
                    indent=2,
                )
            )
            return 0 if res.get("ok") else 1
        if res.get("ok"):
            removed = res.get("removed_paths") or []
            if removed:
                noun = "KDE Plasma shortcut(s)" if is_kde else "GNOME custom shortcut(s)"
                print(_kv_line("Hotkey", f"removed {len(removed)} {noun}"))
            else:
                noun = "KDE Plasma shortcuts" if is_kde else "GNOME custom shortcuts"
                print(_kv_line("Hotkey", f"no agent-voice-input {noun} were registered"))
            return 0
        print(f"error: {res.get('error') or f'failed to remove {desktop_label} shortcuts'}", file=sys.stderr)
        return 1

    print(f"error: unsupported hotkey action: {action!r}", file=sys.stderr)
    return 2


def _cmd_linux_key_test(env: Mapping[str, str], *, as_json: bool = False) -> int:
    """Native Linux handler for ``key-test`` (never falls back to WSL PowerShell)."""
    from .linux_env import detect_linux_session
    from .linux_hotkeys import get_linux_hotkey_status

    sess = detect_linux_session(env)
    hk_status: dict[str, Any] | None = None
    if sess.kind in ("wayland", "x11") and sess.desktop in ("gnome", "kde"):
        hk_status = get_linux_hotkey_status(env=env)
    desktop_label = "KDE Plasma" if sess.desktop == "kde" else "GNOME"
    payload: dict[str, Any] = {
        "ok": True,
        "platform": "linux",
        "session_kind": sess.kind,
        "desktop": sess.desktop,
        "supported_raw_key_test": False,
        "message": (
            "Native Linux uses desktop shortcuts (e.g. GNOME/KDE global shortcuts or tmux Alt+V) "
            "instead of a low-level raw keyboard hook. Use 'agent-voice-input hotkey status' "
            "to inspect shortcuts and 'agent-voice-input toggle' to test triggering the daemon."
        ),
        "next": ["agent-voice-input hotkey status", "agent-voice-input toggle"],
    }
    if hk_status is not None:
        payload["hotkey_status"] = hk_status
    if as_json:
        print(_json_dumps_stdout(payload, indent=2))
        return 0
    print(_kv_line("Platform", f"native Linux ({sess.desktop} / {sess.kind})"))
    print(_kv_line("Note", payload["message"]))
    if hk_status is not None and hk_status.get("ok"):
        t_slot = hk_status.get("toggle") or {}
        if hk_status.get("configured"):
            print(_kv_line("Hotkey", f"{desktop_label} toggle={t_slot.get('binding')} (registered)"))
        else:
            print(_kv_line("Hotkey", f"{desktop_label} shortcut not configured (run 'agent-voice-input hotkey setup')"))
    print(_kv_line("Next", "run 'agent-voice-input hotkey status' or 'agent-voice-input toggle'"))
    return 0


def _linux_desktop_preflight(
    env: Mapping[str, str], *, require_verified_x11: bool = False
) -> str | None:
    """Validate native Linux desktop session BEFORE stopping old daemon or creating runtime files."""
    if sys.platform != "linux":
        return None
    from .platform_wsl import is_wsl

    if is_wsl(env):
        return None
    from .platform_linux import validate_linux_desktop_session

    try:
        validate_linux_desktop_session(env, require_verified_x11=require_verified_x11)
    except RuntimeError as exc:
        return f"error: {exc}"
    return None


def _cmd_init(
    config_path: str | Path | None = None,
    *,
    force: bool = False,
    asr_provider: str | None = None,
    refiner_provider: str | None = None,
    hotkey: str | None = None,
    setup_hotkey: bool | None = None,
    input_fn: Callable[[str], str] | None = None,
    env: Mapping[str, str] | None = None,
    home_dir: str | Path | None = None,
) -> int:
    from .audio_proc import resolve_ffmpeg_bin
    from .config import (
        VALID_ASR_PROVIDERS,
        VALID_REFINER_PROVIDERS,
        Config,
        ConfigError,
        detect_codex_local_auth_mode,
        detect_legacy_config_migration_hint,
        ensure_app_dir,
        explain_pipeline_selection,
        load_config,
        load_env_files,
        normalize_asr_provider,
        normalize_refiner_provider,
        redact_secrets,
        resolve_app_home_dir,
        resolve_credentials,
        resolve_target_config_paths,
        validate_hotkey_for_platform,
    )
    from .platform_wsl import is_wsl

    src_env = os.environ if env is None else env
    plat_tag = "darwin" if sys.platform == "darwin" else ("wsl" if is_wsl(src_env) else "linux")

    if asr_provider is not None:
        norm_asr = normalize_asr_provider(asr_provider)
        if norm_asr not in VALID_ASR_PROVIDERS:
            raise ConfigError(
                f"--asr must be one of {sorted(VALID_ASR_PROVIDERS)}, got {asr_provider!r}"
            )
    else:
        norm_asr = "auto"

    if refiner_provider is not None:
        norm_ref = normalize_refiner_provider(refiner_provider)
        if norm_ref not in VALID_REFINER_PROVIDERS:
            raise ConfigError(
                f"--refiner must be one of {sorted(VALID_REFINER_PROVIDERS)}, got {refiner_provider!r}"
            )
    else:
        norm_ref = "auto"

    auto_macbook_hotkey = False
    if hotkey is not None:
        norm_hotkey = validate_hotkey_for_platform(hotkey, plat_tag, "--hotkey")
    elif _is_macbook_laptop():
        norm_hotkey = "RCommand"
        auto_macbook_hotkey = True
    else:
        norm_hotkey = "RControl"

    cli_cfg_str = str(config_path).strip() if config_path is not None else ""
    cfg_dir, toml_path, env_path = resolve_target_config_paths(
        config_path=config_path, env=src_env, home_dir=home_dir
    )
    if toml_path.suffix.lower() == ".json":
        raise ConfigError(
            f"init generates TOML config; target path cannot end with .json: {toml_path}"
        )
    if toml_path.name.lower() in (".env", ".gitignore"):
        raise ConfigError(
            f"init target --config path cannot be {toml_path.name!r}: {toml_path}"
        )
    if _is_personal_hotwords_target(toml_path, src_env, home_dir=home_dir):
        raise ConfigError(
            f"init target --config path cannot overwrite personal hotwords file: {toml_path}"
        )

    app_home = resolve_app_home_dir(src_env, home_dir=home_dir)
    in_app_home = (
        app_home is not None
        and os.path.realpath(str(cfg_dir)) == os.path.realpath(str(app_home))
    )

    # Check legacy XDG migration hint BEFORE writing <app_home>/config.toml.
    legacy_hint = detect_legacy_config_migration_hint(src_env, home_dir=home_dir)

    toml_content = _render_init_config_toml(
        hotkey=norm_hotkey,
        asr_provider=norm_asr,
        refiner_provider=norm_ref,
    )

    if in_app_home:
        from .hotwords import DEFAULT_PERSONAL_HOTWORDS_TEMPLATE

        assert app_home is not None
        gitignore_path = cfg_dir / ".gitignore"
        hotwords_dir = cfg_dir / "hotwords"
        hotwords_path = hotwords_dir / "personal.txt"
        toml_st = _lstat_or_none(toml_path)
        env_st = _lstat_or_none(env_path)
        gi_st = _lstat_or_none(gitignore_path)
        hw_dir_st = _lstat_or_none(hotwords_dir)
        hw_st = _lstat_or_none(hotwords_path)
        if hw_dir_st is not None and not stat.S_ISDIR(hw_dir_st.st_mode) and not stat.S_ISLNK(hw_dir_st.st_mode):
            raise ConfigError(f"unsafe hotwords directory (not a directory): {hotwords_dir}")
        for p, st in (
            (toml_path, toml_st),
            (env_path, env_st),
            (gitignore_path, gi_st),
            (hotwords_path, hw_st),
        ):
            if st is not None and stat.S_ISDIR(st.st_mode):
                raise ConfigError(f"cannot overwrite directory: {p}")

        will_write_any = force or toml_st is None or env_st is None or gi_st is None or hw_st is None
        if will_write_any:
            ensure_app_dir(app_home, create=True)
            if cfg_dir != app_home:
                ensure_app_dir(cfg_dir, create=True)

        state_toml = _write_init_file_0600(cfg_dir, toml_path, toml_content, force=force)
        if state_toml == "kept":
            print(_kv_line("Config", f"kept {toml_path} (pass --force to overwrite config.toml; .env is preserved)"))
        else:
            print(_kv_line("Config", f"{state_toml} {toml_path} (0600)"))
            if auto_macbook_hotkey:
                print(
                    _kv_line(
                        "Hotkey",
                        "RCommand (detected MacBook built-in keyboard; pass --hotkey RControl for external keyboard)",
                    )
                )

        # Never overwrite an existing .env even under --force to protect user API keys.
        state_env = _write_init_file_0600(cfg_dir, env_path, _INIT_ENV_TEMPLATE, force=False)
        if state_env == "kept":
            print(
                _kv_line(
                    "Env",
                    f"kept {env_path} (existing credentials preserved; delete manually to reset template)",
                )
            )
        else:
            print(_kv_line("Env", f"{state_env} {env_path} (0600)"))

        state_gi = _write_init_gitignore_0644(gitignore_path, _INIT_GITIGNORE_CONTENT)
        if state_gi == "kept":
            print(_kv_line("Gitignore", f"kept {gitignore_path}"))
        else:
            print(_kv_line("Gitignore", f"created {gitignore_path} (0644)"))

        # Never overwrite an existing personal.txt even under --force to protect user hotwords.
        if hw_st is None:
            ensure_app_dir(hotwords_dir, create=True)
        state_hw = _write_init_file_0600(
            hotwords_dir, hotwords_path, DEFAULT_PERSONAL_HOTWORDS_TEMPLATE, force=False
        )
        if state_hw == "kept":
            print(_kv_line("Hotwords", f"kept {hotwords_path} (existing personal hotwords preserved)"))
        else:
            print(
                _kv_line(
                    "Hotwords",
                    f"{state_hw} {hotwords_path} (0600, starter developer terms — edit or delete freely)",
                )
            )
        cred_target_label = str(env_path)
    else:
        toml_st = _lstat_or_none(toml_path)
        if toml_st is not None and stat.S_ISDIR(toml_st.st_mode):
            raise ConfigError(f"cannot overwrite directory: {toml_path}")
        if force or toml_st is None:
            _ensure_init_parent_dir(cfg_dir, preserve_existing_mode=True)

        state_toml = _write_init_file_0600(cfg_dir, toml_path, toml_content, force=force)
        if state_toml == "kept":
            print(_kv_line("Config", f"kept {toml_path} (pass --force to overwrite config.toml)"))
        else:
            print(_kv_line("Config", f"{state_toml} {toml_path} (0600)"))
            if auto_macbook_hotkey:
                print(
                    _kv_line(
                        "Hotkey",
                        "RCommand (detected MacBook built-in keyboard; pass --hotkey RControl for external keyboard)",
                    )
                )

        if app_home is not None:
            cred_target_label = str(app_home / ".env")
            print(
                _kv_line(
                    "Env",
                    f"skipped in external --config directory (put credentials in {cred_target_label} or process environment)",
                )
            )
        else:
            cred_target_label = "your process environment"
            print(
                _kv_line(
                    "Env",
                    "skipped in external --config directory (provide credentials via process environment variables)",
                )
            )

    if state_toml == "kept":
        ignored_init_flags: list[str] = []
        if asr_provider is not None:
            ignored_init_flags.append(f"--asr {asr_provider}")
        if refiner_provider is not None:
            ignored_init_flags.append(f"--refiner {refiner_provider}")
        if hotkey is not None:
            ignored_init_flags.append(f"--hotkey {hotkey}")
        if ignored_init_flags:
            print(
                _kv_line(
                    "Warning",
                    f"WARN: {', '.join(ignored_init_flags)} not written because {toml_path} already exists; "
                    "edit config.toml manually or re-run with --force to overwrite config.toml (.env is preserved)",
                )
            )

    if legacy_hint:
        print(_kv_line("Migrate", legacy_hint))

    # Zero-network local environment summary
    try:
        eff_cfg, eff_env = load_config(
            config_path=config_path,
            env=src_env,
            home_dir=home_dir,
            is_macbook=_is_macbook_laptop(),
        )
    except ConfigError as exc:
        try:
            eff_env = load_env_files(src_env, config_path=config_path, home_dir=home_dir)
        except Exception:
            eff_env = dict(src_env)
        safe_err = redact_secrets(str(exc), eff_env)
        src_kind = str(getattr(exc, "source_kind", "") or "").strip()
        src_path_str = str(getattr(exc, "source_path", "") or "").strip()
        if src_kind == "env_encoding" or str(exc).startswith("cannot decode env file "):
            bad_env_lbl = src_path_str or str(env_path)
            print(_kv_line("Error", f"invalid .env encoding ({bad_env_lbl}): {safe_err}"), file=sys.stderr)
            print(
                _kv_line(
                    "Next",
                    f"re-save {bad_env_lbl} as UTF-8, then re-run 'agent-voice-input doctor'",
                ),
                file=sys.stderr,
            )
        else:
            bad_cfg_lbl = src_path_str or str(toml_path)
            print(_kv_line("Error", f"invalid config file ({bad_cfg_lbl}): {safe_err}"), file=sys.stderr)
            print(
                _kv_line(
                    "Next",
                    f"fix the syntax/value error in {bad_cfg_lbl}, then re-run 'agent-voice-input doctor'",
                ),
                file=sys.stderr,
            )
        return 1

    host_dep_missing = False
    try:
        resolve_ffmpeg_bin(env=eff_env)
    except Exception:
        host_dep_missing = True
        ff_cmd = "brew install ffmpeg" if sys.platform == "darwin" else "sudo apt install ffmpeg"
        print(_kv_line("Warning", f"ffmpeg not found (install via '{ff_cmd}')"))

    if sys.platform == "darwin":
        from .platform_macos import check_macos_clt_ready

        clt_ok, clt_err = check_macos_clt_ready(eff_env)
        if not clt_ok:
            host_dep_missing = True
            clt_msg = (
                clt_err
                or "Xcode Command Line Tools not installed; run 'xcode-select --install'"
            )
            print(_kv_line("Warning", clt_msg))

    creds = resolve_credentials(eff_cfg, eff_env)
    pipe = explain_pipeline_selection(eff_cfg, creds, eff_env)
    ph_state = _resolve_placeholder_state(eff_cfg, eff_env, creds, pipe)
    inv_state = _resolve_invalid_credential_state(eff_cfg, eff_env, creds, pipe)
    for ph_key, ph_path in ph_state.hits:
        print(
            _kv_line(
                "Warning",
                f"{ph_key} in {ph_path} still uses a template placeholder — replace it with your real API key",
            )
        )
    seen_inv: set[str] = set()
    for inv_item in (inv_state.asr_key, inv_state.refiner_key):
        if inv_item is not None and inv_item[0] not in seen_inv:
            seen_inv.add(inv_item[0])
            print(
                _kv_line(
                    "Warning",
                    f"{inv_item[0]} {inv_item[1]} — re-paste a plain ASCII API key in {cred_target_label} or your shell environment",
                )
            )
    if ph_state.asr_key or inv_state.asr_key:
        pipe["asr"]["ready"] = False
    if ph_state.refiner_key or inv_state.refiner_key:
        pipe["refiner"]["ready"] = False
    asr_ready = bool(pipe["asr"]["ready"])
    agy_tip = _format_agy_opt_in_tip(pipe, cfg=eff_cfg, env=eff_env)

    cfg_flag = f" --config {shlex.quote(cli_cfg_str)}" if cli_cfg_str else ""
    print()
    if asr_ready:
        if host_dep_missing:
            print(_kv_line("Status", "Stage 1 key found, but host dependency missing (see Warning above)"))
        else:
            print(_kv_line("Status", "ready out of the box (local check; run 'doctor --ping' to verify connectivity)"))
        for row in _format_pipeline_rows(pipe, cfg=eff_cfg, creds=creds, show_auto_source=True):
            print(row)
        ref_info = pipe.get("refiner") if isinstance(pipe.get("refiner"), Mapping) else {}
        if (
            str(ref_info.get("configured_provider") or "") == "auto"
            and str(ref_info.get("provider") or "") == "off"
            and not bool(ref_info.get("bypassed"))
        ):
            agy_tail = "" if agy_tip else ' (for Antigravity CLI, set refiner.provider = "agy" explicitly)'
            print(
                _kv_line(
                    "Note",
                    "Stage 1 ASR can dictate raw transcripts right away. "
                    "For Stage 2 refinement, add an LLM key (e.g. DEEPSEEK_API_KEY / DASHSCOPE_API_KEY / OPENROUTER_API_KEY) "
                    f"or run 'codex login'{agy_tail}.",
                )
            )
        else:
            print(
                _kv_line(
                    "Note",
                    f"No need to edit {cred_target_label} unless you want a different provider.",
                )
            )
        if agy_tip:
            print(_kv_line("Tip", agy_tip))
        print(
            _kv_line(
                "Next",
                f"agent-voice-input doctor{cfg_flag} --ping && agent-voice-input start{cfg_flag}",
            )
        )
    else:
        if stage2_only := _stage2_only_key_labels(eff_cfg, creds):
            key_names = ", ".join(stage2_only)
            print(
                _kv_line(
                    "Note",
                    f"detected Stage 2 refiner-only key ({key_names}), which cannot transcribe "
                    "Stage 1 speech — still add 1 Stage 1 speech key below.",
                )
            )
        if ref_row := _format_init_unready_refiner_row(pipe, cfg=eff_cfg, creds=creds):
            print(ref_row)
        if agy_tip:
            print(_kv_line("Tip", agy_tip))
        pad = " " * _KV_LABEL_WIDTH
        quoted_env = shlex.quote(cred_target_label)
        mac_edit_note = (
            f"\n{pad}   (macOS: avoid TextEdit smart quotes; use nano, vim, or VS Code)"
            if plat_tag == "darwin"
            else ""
        )
        print(
            f"{_kv_line('Next', f'1. Edit {cred_target_label} — remove leading # and add 1 Stage 1 speech key:')}\n"
            f"{pad}   Open: nano {quoted_env}  (or: code {quoted_env}){mac_edit_note}\n"
            f"{pad}   - Mainland China: DASHSCOPE_API_KEY (https://bailian.console.aliyun.com/) or DEEPSEEK_API_KEY\n"
            f"{pad}   - Global:         OPENROUTER_API_KEY (https://openrouter.ai/keys), OPENAI_API_KEY, or GEMINI_API_KEY\n"
            f"{pad}2. Verify & start: agent-voice-input doctor{cfg_flag} --ping && agent-voice-input start{cfg_flag}"
        )

    for tip_line in _format_integrate_tip_lines(
        eff_env,
        home_dir=home_dir,
        platform_name=("darwin" if plat_tag == "darwin" else "linux"),
    ):
        print(tip_line)

    if plat_tag == "linux":
        _init_linux_desktop_shortcuts(
            eff_env,
            setup_hotkey=setup_hotkey,
            input_fn=input_fn,
            home_dir=home_dir,
        )
    return 0


def _init_linux_desktop_shortcuts(
    env: Mapping[str, str],
    *,
    setup_hotkey: bool | None = None,
    input_fn: Callable[[str], str] | None = None,
    home_dir: str | Path | None = None,
) -> None:
    """Handle GNOME/KDE Plasma shortcut setup and optional idempotent ~/.tmux.conf pane binding during ``init``."""
    from ._tmux import resolve_tmux_bin
    from .linux_env import (
        DEFAULT_GNOME_CANCEL_BINDING,
        DEFAULT_GNOME_TOGGLE_BINDING,
        DEFAULT_KDE_CANCEL_BINDING,
        DEFAULT_KDE_TOGGLE_BINDING,
        detect_linux_session,
    )
    from .linux_hotkeys import setup_linux_hotkeys

    sess = detect_linux_session(env)
    if sess.kind not in ("wayland", "x11"):
        if setup_hotkey is True:
            print(
                _kv_line(
                    "Hotkey",
                    f"skipped desktop shortcut setup ({sess.kind} session; run 'agent-voice-input hotkey setup' in a local desktop terminal)",
                )
            )
        return

    if sess.desktop not in ("gnome", "kde"):
        if setup_hotkey is True:
            print(
                _kv_line(
                    "Hotkey",
                    f"desktop={sess.desktop}; run 'agent-voice-input hotkey setup' for exact toggle/cancel commands",
                )
            )
        return

    if setup_hotkey is False:
        return

    is_kde = sess.desktop == "kde"
    desktop_label = "KDE Plasma" if is_kde else "GNOME"
    def_toggle = DEFAULT_KDE_TOGGLE_BINDING if is_kde else DEFAULT_GNOME_TOGGLE_BINDING
    def_cancel = DEFAULT_KDE_CANCEL_BINDING if is_kde else DEFAULT_GNOME_CANCEL_BINDING

    is_interactive = (input_fn is not None) or (sys.stdin.isatty() and sys.stdout.isatty())
    prompt_fn = input_fn if input_fn is not None else input
    tmux_bin = resolve_tmux_bin(env)
    tmux_line = _render_tmux_pane_shortcut_line(env) if tmux_bin else ""

    if setup_hotkey is None and not is_interactive:
        print(
            _kv_line(
                "Hotkey",
                f"{desktop_label} ({sess.kind}) detected; run 'agent-voice-input hotkey setup' "
                f"(or 'agent-voice-input init --setup-hotkey') to register {def_toggle}",
            )
        )
        if tmux_bin:
            print(
                _kv_line(
                    "Tmux",
                    f"optional ~/.tmux.conf pane shortcut (Wayland/X11 exact CLI context): {tmux_line}",
                )
            )
        return

    want_desktop_hotkey = True
    if setup_hotkey is None:
        try:
            ans = (
                prompt_fn(
                    f"Register {desktop_label} global shortcuts ({def_toggle} toggle, "
                    f"{def_cancel} cancel)? [Y/n]: "
                )
                or ""
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            ans = "n"
        want_desktop_hotkey = ans in ("", "y", "yes")

    if want_desktop_hotkey:
        hk_res = setup_linux_hotkeys(env=env)
        if hk_res.get("ok"):
            print(
                _kv_line(
                    "Hotkey",
                    f"registered {desktop_label} shortcuts ({hk_res['toggle_binding']} toggle, "
                    f"{hk_res['cancel_binding']} cancel)",
                )
            )
            if is_kde and hk_res.get("toggle_binding") == "F9":
                print(
                    _kv_line(
                        "Note",
                        "global F9 overrides in-app F9 on KDE (e.g. Dolphin Places sidebar); "
                        "change anytime with 'agent-voice-input hotkey setup --binding \"Meta+Shift+V\"'",
                    )
                )
        elif hk_res.get("error") == "hotkey_conflict":
            fix_cmd = _format_hotkey_conflict_suggestion(hk_res, is_kde=is_kde)
            print(
                _kv_line(
                    "Warning",
                    f"{desktop_label} default shortcut conflicts with an existing binding; run {fix_cmd}",
                )
            )
        else:
            print(
                _kv_line(
                    "Warning",
                    f"could not register {desktop_label} shortcuts ({hk_res.get('error') or 'unknown error'})",
                )
            )

    if tmux_bin:
        eff_home = (
            Path(home_dir)
            if home_dir is not None
            else Path((env.get("HOME") or os.path.expanduser("~") or "").strip())
        )
        tmux_conf = eff_home / ".tmux.conf"
        if setup_hotkey is None:
            try:
                ans_tmux = (
                    prompt_fn(
                        f"Add optional Alt+V tmux pane shortcut to {tmux_conf} "
                        "(recommended for Wayland CLI repo context & direct paste)? [y/N]: "
                    )
                    or ""
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans_tmux = "n"
            if ans_tmux in ("y", "yes"):
                try:
                    t_state = _ensure_tmux_conf_hotkey(tmux_conf, env)
                    if t_state == "kept":
                        print(_kv_line("Tmux", f"shortcut already present in {tmux_conf}"))
                    else:
                        print(
                            _kv_line(
                                "Tmux",
                                f"{t_state} {tmux_conf} with Alt+V voice toggle (reload via: tmux source-file {tmux_conf})",
                            )
                        )
                except Exception as exc:
                    print(_kv_line("Warning", f"could not update {tmux_conf}: {exc}"))
            else:
                print(_kv_line("Tmux", f"skipped ~/.tmux.conf (add manually later: {tmux_line})"))
        else:
            print(
                _kv_line(
                    "Tmux",
                    f"detected tmux; optional 1-line ~/.tmux.conf pane shortcut: {tmux_line}",
                )
            )
        print(
            _kv_line(
                "Tip",
                "for multi-window CLI session binding, run 'agent-voice-input integrate'",
            )
        )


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


def _provider_auth_fix_hint(
    provider: str,
    *,
    stage: str,
    cfg: Config,
    env: Mapping[str, str] | None = None,
) -> str:
    from .config import CREDENTIAL_ENV_ORDER

    prov = provider.strip().lower()
    env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
    explicit_env = (cfg.asr.api_key_env if stage == "asr" else cfg.refiner.api_key_env).strip()
    if explicit_env:
        return f"check {explicit_env} in {env_path}"
    if prov == "codex":
        return f"check OPENAI_API_KEY or run 'codex login' (or check {env_path})"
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
    if prov in ("doubao", "codex", "agy"):
        return None
    try:
        key_val = _resolve_stage_http_key(stage, prov, cfg, creds)
        url, _ = _build_ping_http_spec(prov, base_url, key_val)
        return ("http", url, key_val)
    except Exception:
        return None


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
    )
    from .http_transport import (
        HttpRequest,
        _close_quietly,
        _validate_request_url,
        make_urllib_http_transport,
    )
    from .refiner import probe_api_key_refiner_inference
    from .refiner_core import (
        _is_forbidden_chatgpt_backend_api_url,
        _sanitize_probe_excerpt,
    )
    from .refiner_responses import CodexRefiner

    prov = provider.strip().lower()
    budget = max(0.2, float(timeout_sec))
    eff_model = (target_model or "").strip() or (
        cfg.asr.effective_model(prov) if stage == "asr" else cfg.refiner.effective_model(prov)
    )
    eff_tx = transport or make_urllib_http_transport(env)
    if prov == "doubao":
        from .asr_doubao import DoubaoAsrProvider

        db_prov = DoubaoAsrProvider(cfg, creds, env=env, transport=eff_tx)
        return db_prov.probe_ping(timeout_sec=budget)
    if prov == "codex":
        t0 = time.monotonic()
        codex_budget = max(0.05, float(timeout_sec))
        deadline = t0 + codex_budget
        ping_cfg = dataclasses.replace(
            cfg,
            refiner=dataclasses.replace(cfg.refiner, timeout_sec=min(float(cfg.refiner.timeout_sec), codex_budget)),
        )
        ref = CodexRefiner(ping_cfg, creds, env=env, transport=transport)
        try:
            if allow_inference and stage == "refiner":
                return ref.probe_live_inference(
                    target_model=eff_model,
                    timeout_sec=codex_budget,
                    auth_hint=_provider_auth_fix_hint("codex", stage="refiner", cfg=cfg, env=env),
                    cancel_token=cancel_token,
                )
            c_item = ref._resolve_codex_credentials(force_refresh=False, cancel_token=cancel_token)
            extra = tuple(s for s in (*creds.all_secret_values(), c_item.token, c_item.account_id) if s)
            if cancel_token is not None and cancel_token.is_cancelled():
                ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                if cancel_token.reason == "timeout":
                    return "FAIL", ms, f"FAIL ({ms}ms: Codex ping timed out after {codex_budget:.1f}s)"
                return "FAIL", ms, f"FAIL ({ms}ms: Codex ping cancelled)"
            rem_sec = deadline - time.monotonic()
            if rem_sec <= 0.05:
                ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                return "FAIL", ms, f"FAIL ({ms}ms: Codex ping exceeded {codex_budget:.1f}s deadline)"
            if c_item.mode == "api_key":
                url, hdrs = _build_ping_http_spec(
                    "openai", cfg.refiner.base_url or OPENAI_DEFAULT_BASE_URL, c_item.token
                )
                if _is_forbidden_chatgpt_backend_api_url(url):
                    ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                    return (
                        "FAIL",
                        ms,
                        "FAIL (invalid refiner.base_url for API key auth: "
                        "chatgpt.com/backend-api/* is reserved for Codex ChatGPT subscription; "
                        "clear refiner.base_url)",
                    )
                resp = eff_tx(
                    HttpRequest(
                        url=url,
                        method="GET",
                        headers=hdrs,
                        body=b"",
                        timeout_sec=rem_sec,
                        connect_timeout_sec=rem_sec,
                        cancel_token=cancel_token,
                    )
                )
                ms = max(0, int(round((time.monotonic() - t0) * 1000)))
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
                if resp.status in (401, 403):
                    hint = _provider_auth_fix_hint("codex", stage="refiner", cfg=cfg, env=env)
                    return "FAIL", ms, f"FAIL (HTTP {resp.status} unauthorized, {ms}ms; {hint})"
                excerpt = _sanitize_probe_excerpt(resp.text().strip(), env, cfg=cfg, extra_secrets=extra)
                return "FAIL", ms, f"FAIL (HTTP {resp.status}, {ms}ms: {excerpt or 'unexpected HTTP status'})"

            if c_item.exp is not None and (c_item.exp - ref.time_fn()) <= 0:
                ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                return "FAIL", ms, "FAIL (Codex JWT expired; Fix: run 'codex login')"
            target_url = ref._to_auth_target(c_item).url
            _, origin = _validate_request_url(target_url)
            scheme, host, port, _, _ = origin
            assert port is not None
            if transport is not None:
                resp = transport(
                    HttpRequest(
                        url=target_url,
                        method="GET",
                        headers={"Authorization": f"Bearer {c_item.token}"},
                        body=b"",
                        timeout_sec=rem_sec,
                        connect_timeout_sec=rem_sec,
                        cancel_token=cancel_token,
                    )
                )
                ms = max(0, int(round((time.monotonic() - t0) * 1000)))
                if resp.status in (200, 405):
                    return (
                        "OK",
                        ms,
                        f"OK ({ms}ms, TLS+endpoint reachable; model access not verified — omit --no-infer to run live inference check)",
                    )
                excerpt = _sanitize_probe_excerpt(resp.text().strip(), env, cfg=cfg, extra_secrets=extra)
                return "FAIL", ms, f"FAIL (HTTP {resp.status}, {ms}ms: {excerpt or 'unreachable'})"
            conn, _ = ref._pool.acquire(
                scheme, host, port, rem_sec, allow_reuse=False, connect_timeout_sec=rem_sec
            )
            try:
                conn.connect()
            finally:
                _close_quietly(conn)
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            return (
                "OK",
                ms,
                f"OK ({ms}ms, TLS handshake + JWT valid; model access not verified — omit --no-infer to run live inference check)",
            )
        except Exception as exc:
            ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            if cancel_token is not None and cancel_token.is_cancelled() and cancel_token.reason == "timeout":
                return "FAIL", ms, f"FAIL ({ms}ms: Codex ping timed out after {codex_budget:.1f}s)"
            safe = redact_secrets(str(exc), env, cfg=cfg, extra_secrets=ref._extra_redaction_secrets(None))[:160]
            return "FAIL", ms, f"FAIL ({ms}ms: {safe})"
        finally:
            ref.close()
    if prov == "agy":
        from .refiner_agy import AgyRefiner

        agy_budget = max(0.05, float(timeout_sec))
        ping_cfg = dataclasses.replace(
            cfg,
            refiner=dataclasses.replace(
                cfg.refiner,
                model=eff_model,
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
                f"FAIL (invalid {field_lbl}: chatgpt.com/backend-api/* is reserved for Codex ChatGPT subscription; "
                f"clear {field_lbl})",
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
            excerpt = _sanitize_probe_excerpt(resp.text().strip(), env, cfg=cfg, extra_secrets=extra_sec)
            out = ("FAIL", ms, f"FAIL (HTTP {resp.status}, {ms}ms: {excerpt or 'unexpected status'})")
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
    # for local subprocess probes (agy acp and codex app-server run in their own process groups).
    subproc_provs = ("agy", "codex")
    subproc_reap_reserve = min(1.5, max(0.35, budget * 0.20)) if budget >= 0.5 else (budget * 0.45)
    subproc_soft_deadline = t_start + max(0.05, budget - subproc_reap_reserve)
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
                rem_probe = max(0.05, subproc_soft_deadline - time.monotonic())
            else:
                rem_probe = max(0.05, deadline - time.monotonic())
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

    all_secrets = tuple(creds.all_secret_values())
    rows: list[tuple[str, str]] = []
    for st_name, prov, st, ms, raw_msg in results:
        if st != "FAIL":
            continue
        clean_msg = redact_secrets(raw_msg, env, cfg=cfg, extra_secrets=all_secrets)
        low = clean_msg.lower()
        if any(tok in low for tok in ("timed out", "timeout", "exceeded", "deadline")):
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
        elif "http 401" in low or "http 403" in low or "unauthorized" in low or "jwt expired" in low:
            rows.append(("WARN", f"{st_name}({prov}): {clean_msg}"))
            if prov == "codex" and "jwt expired" in low:
                rows.append(("Fix:", "run 'codex login' then 'agent-voice-input doctor --ping'"))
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


def _command_matches_voice_hook(val: Any) -> bool:
    from .integrate import _is_any_voice_hook

    return _is_any_voice_hook(val)


def _event_entries_have_voice_hook(entries: Any) -> bool:
    if not isinstance(entries, list):
        return False
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        if _command_matches_voice_hook(item.get("command")):
            return True
        nested = item.get("hooks")
        if isinstance(nested, list):
            for sub in nested:
                if isinstance(sub, Mapping) and _command_matches_voice_hook(sub.get("command")):
                    return True
    return False


_KNOWN_HOOK_EVENT_NAMES: frozenset[str] = frozenset(
    {
        "SessionStart",
        "SessionEnd",
        "UserPromptSubmit",
        "PreInvocation",
        "PostInvocation",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "PermissionRequest",
        "Notification",
        "Stop",
        "SubagentStart",
        "SubagentStop",
        "PreCompact",
        "BeforeAgent",
        "AfterAgent",
        "BeforeModel",
        "AfterModel",
        "BeforeTool",
        "AfterTool",
        "BeforeToolSelection",
        "PreCompress",
    }
)


def _hook_map_has_voice_hook(obj: Any) -> bool:
    if not isinstance(obj, Mapping):
        return False
    for key, val in obj.items():
        if key in _KNOWN_HOOK_EVENT_NAMES and _event_entries_have_voice_hook(val):
            return True
        if isinstance(val, Mapping):
            for sub_key, sub_val in val.items():
                if sub_key in _KNOWN_HOOK_EVENT_NAMES and _event_entries_have_voice_hook(sub_val):
                    return True
    return False


def _json_has_voice_hook_command(data: Any, *, is_hooks_file: bool) -> bool:
    if not isinstance(data, Mapping):
        return False
    if "hooks" in data and _hook_map_has_voice_hook(data.get("hooks")):
        return True
    if is_hooks_file:
        return _hook_map_has_voice_hook(data)
    return False


def _toml_has_codex_voice_hook(raw_text: str) -> bool:
    from .config import ConfigError, parse_toml
    from .integrate import has_codex_voice_title

    try:
        parsed = parse_toml(raw_text)
    except ConfigError:
        return False
    return has_codex_voice_title(parsed)


def _count_active_session_registry(rt_dir: Path) -> int:
    sdir = rt_dir / "sessions"
    try:
        if sdir.is_dir() and not sdir.is_symlink():
            return sum(
                1
                for e in sdir.iterdir()
                if e.name.endswith(".json") and not e.name.startswith(".")
            )
    except OSError:
        return 0
    return 0


def _inspect_hook_summary(env: Mapping[str, str], rt_dir: Path) -> str:
    from .config import expand_user_path

    codex_home_raw = (env.get("CODEX_HOME") or "").strip()
    codex_cfg_path = (
        expand_user_path(codex_home_raw, env=env) / "config.toml"
        if codex_home_raw
        else expand_user_path("~/.codex/config.toml", env=env)
    )
    configured: list[str] = []
    for label, paths in (
        ("claude", (expand_user_path("~/.claude/settings.json", env=env),)),
        (
            "gemini/agy",
            (
                expand_user_path("~/.gemini/config/hooks.json", env=env),
                expand_user_path("~/.gemini/hooks.json", env=env),
                expand_user_path("~/.gemini/settings.json", env=env),
            ),
        ),
        ("codex", (codex_cfg_path,)),
    ):
        for p in paths:
            try:
                if p.is_file() and p.stat().st_size <= 524_288:
                    hook_txt = p.read_text(encoding="utf-8", errors="ignore")
                    matched = False
                    if p.suffix.lower() == ".json":
                        try:
                            parsed_json = json.loads(hook_txt)
                        except ValueError:
                            parsed_json = None
                        matched = _json_has_voice_hook_command(
                            parsed_json, is_hooks_file=(p.name.lower() == "hooks.json")
                        )
                    else:
                        matched = _toml_has_codex_voice_hook(hook_txt)
                    if matched:
                        configured.append(label)
                        break
            except OSError:
                continue
    active_reg = _count_active_session_registry(rt_dir)
    hooks_txt = ", ".join(configured) if configured else "none configured (optional)"
    return f"hooks={hooks_txt}, active_registry_entries={active_reg}"


@dataclasses.dataclass
class _DoctorState:
    cfg: Config
    env: dict[str, str]
    creds: ProviderCredentials
    rt_dir: Path
    as_json: bool
    all_secrets: tuple[str, ...]
    ok_all: bool = True
    lines_out: list[str] = dataclasses.field(default_factory=list)
    fixes: list[str] = dataclasses.field(default_factory=list)
    platform_kind: str = "linux"
    ffmpeg_ok: bool = False
    fg_title: str = ""
    fg_tty: str = ""
    fg_cwd: str = ""
    fg_pid: int = 0
    fg_process: str = ""
    fg_bundle_id: str = ""
    fg_document: str = ""
    eff_asr: str = ""
    eff_asr_model: str = ""
    eff_asr_url: str = ""
    eff_asr_api: str = ""
    asr_ready: bool = False
    asr_is_single_hop: bool = False
    daemon_running: bool = False
    daemon_pid: int | None = None
    daemon_state: str = "stopped"
    daemon_version: str = ""
    daemon_build_id: str = ""
    daemon_code_drift: bool = False
    daemon_drift_reason: str = ""
    daemon_config_drift: bool = False
    daemon_config_drift_reason: str = ""
    daemon_shim_ok: bool | None = None
    daemon_shim_error: str = ""
    daemon_error: str = ""
    macos_hotkey_listen_missing: bool = False
    linux_session_kind: str = ""
    linux_desktop: str = ""
    linux_is_desktop: bool = False
    linux_hotkey_configured: bool = False
    linux_hotkey_binding: str = ""
    linux_host_report: dict[str, Any] = dataclasses.field(default_factory=dict)
    config_arg: str = ""
    failed_sections: set[str] = dataclasses.field(default_factory=set)
    match: Any = None
    remote_ssh_ok: bool | None = None
    resolved_default_ssh: str = ""
    raw_ref_prov: str = ""
    resolved_ref_prov: str = ""
    eff_ref_model: str = ""
    eff_ref_url: str = ""
    ref_ping_needed: bool = False
    pipeline: dict[str, Any] = dataclasses.field(default_factory=dict)
    ping_results: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    hooks_report: dict[str, Any] = dataclasses.field(default_factory=dict)
    hotwords_report: dict[str, Any] = dataclasses.field(default_factory=dict)
    migration_hint: str = ""
    placeholder_hits: list[tuple[str, Path]] = dataclasses.field(default_factory=list)
    placeholder_keys: frozenset[str] = frozenset()
    asr_placeholder_key: str | None = None
    ref_placeholder_key: str | None = None
    asr_invalid_key: tuple[str, str] | None = None
    ref_invalid_key: tuple[str, str] | None = None

    def clean(self, text: str) -> str:
        from .config import redact_secrets

        return redact_secrets(text, self.env, cfg=self.cfg, extra_secrets=self.all_secrets)

    def emit(self, line: str) -> None:
        safe = self.clean(line)
        self.lines_out.append(safe)
        if not self.as_json:
            print(safe)

    def emit_fix(self, fix_cmd: str) -> None:
        safe_fix = self.clean(fix_cmd)
        self.fixes.append(safe_fix)
        self.emit(f"            Fix: {safe_fix}")

    def mark_failed(self, section: str) -> None:
        self.ok_all = False
        self.failed_sections.add(section)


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


def _doctor_check_env_and_ffmpeg(st: _DoctorState) -> None:
    from .audio_proc import resolve_ffmpeg_bin
    from .config import default_env_file_candidates, detect_legacy_config_migration_hint

    st.emit(f"[python]    OK ({sys.version.split()[0]}, runtime={st.rt_dir})")
    st.emit(f"[config]    {st.cfg.config_path or 'defaults (no config.toml)'}")
    if mig_hint := detect_legacy_config_migration_hint(st.env):
        st.migration_hint = mig_hint
        st.emit(f"[migrate]   INFO {mig_hint}")
    seen_env_inodes: set[tuple[int, int]] = set()
    for cand_env in default_env_file_candidates(st.env, config_path=st.cfg.config_path or None):
        try:
            st_env = os.stat(cand_env)
        except OSError:
            continue
        inode_key = (st_env.st_dev, st_env.st_ino)
        if inode_key in seen_env_inodes:
            continue
        seen_env_inodes.add(inode_key)
        if stat.S_ISREG(st_env.st_mode) and (st_env.st_mode & 0o077) != 0:
            mode_oct = oct(stat.S_IMODE(st_env.st_mode))
            real_target = cand_env.resolve() if cand_env.is_symlink() else cand_env
            st.emit(
                f"[env-perm]  WARN {cand_env} has open permissions ({mode_oct}; recommend: chmod 600 {real_target})"
            )

    try:
        ff_bin = resolve_ffmpeg_bin(env=st.env)
        st.ffmpeg_ok = True
        st.emit(f"[ffmpeg]    OK ({ff_bin})")
    except Exception as exc:
        st.emit(f"[ffmpeg]    FAIL ({exc})")
        st.emit_fix("brew install ffmpeg" if sys.platform == "darwin" else "sudo apt install ffmpeg")
        st.mark_failed("host")

    from .http_transport import inspect_proxy_config_warning

    if proxy_warn := inspect_proxy_config_warning(st.env):
        warn_detail, fix_hint = proxy_warn
        st.emit(f"[proxy]     WARN {warn_detail}")
        st.emit_fix(fix_hint)


def _doctor_check_macos_host(st: _DoctorState) -> None:
    from .config import ConfigError, validate_hotkey_for_platform
    from .platform_macos import probe_macos_host

    st.platform_kind = "darwin"
    canon_hk = ""
    try:
        canon_hk = validate_hotkey_for_platform(st.cfg.hotkey.key, "darwin")
    except ConfigError as exc:
        st.mark_failed("host")
        st.emit(f"[hotkey]    FAIL {exc}")
    if canon_hk == "RControl" and _is_macbook_laptop():
        st.emit(
            "[hotkey]    WARN hotkey is set to RControl on a MacBook "
            '(ignore if using an external full-size keyboard with Right Ctrl; '
            'for built-in keyboard, set key = "RCommand" (recommended) or "ROption"/"Fn" in config.toml)'
        )
    m = probe_macos_host(st.cfg, st.env, announce_compile=(not st.as_json))
    st.fg_title = str(m.get("fg_title") or "")
    st.fg_tty = str(m.get("fg_tty") or "")
    st.fg_cwd = str(m.get("fg_cwd") or "")
    st.fg_pid = int(m.get("fg_pid") or 0)
    st.fg_process = str(m.get("fg_process") or "")
    st.fg_bundle_id = str(m.get("fg_bundle_id") or "")
    st.fg_document = str(m.get("fg_document") or "")
    devs = m.get("audio_devices") or []
    devs_str = ", ".join(devs) if devs else "none listed (check mic device or grant Microphone permission)"
    is_ssh_env = any(str(st.env.get(k) or "").strip() for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))
    is_local_gui = (
        m.get("caller_has_graphic_session") is not False
        and not bool(m.get("caller_is_remote_session"))
        and not is_ssh_env
    )
    avf_fail = is_local_gui and (m.get("avfoundation_ok") is False)
    avf_label = "OK" if m.get("avfoundation_ok") else ("FAIL" if avf_fail else "WARN")
    st.emit(
        f"[macos-aud] avfoundation={avf_label} "
        f"device={m.get('configured_audio_device')} inputs={devs_str} | "
        f"pbcopy={'OK' if m.get('pbcopy_ok') else 'FAIL'} tmux={m.get('tmux_active')}"
    )
    if avf_fail:
        st.mark_failed("host")
        st.emit_fix("connect/enable an input microphone in System Settings -> Sound -> Input")
    shim_fail = (m.get("swiftc_ok") is False) or (m.get("mac_shim_ok") is False)
    shim_desc = (
        f"OK ({m.get('mac_shim_bin')})"
        if m.get("mac_shim_ok")
        else f"FAIL ({m.get('mac_shim_error') or 'unavailable'})"
    )
    if m.get("swiftc_ok"):
        swiftc_desc = f"OK ({m.get('swiftc_bin')})"
    elif m.get("clt_ok") is False:
        swiftc_desc = "MISSING CLT (run 'xcode-select --install')"
    else:
        swiftc_desc = "FAIL (not found)" if m.get("swiftc_ok") is False else "WARN (not found)"
    mac_ui_info = f" ui_lang={m.get('ui_lang')}" if m.get("ui_lang") else ""
    st.emit(f"[mac-shim]  swiftc={swiftc_desc} shim={shim_desc}{mac_ui_info}")
    if shim_fail:
        st.mark_failed("host")
        shim_err_low = str(m.get("mac_shim_error") or "").lower()
        if m.get("swiftc_ok") and "xcodebuild -license" in shim_err_low:
            st.emit_fix("sudo xcodebuild -license accept")
        else:
            st.emit_fix("xcode-select --install")
    if m.get("fg_surface_id"):
        st.emit(
            f"[macos-fg]  app={m.get('fg_process')!r} surface={m.get('fg_surface_id')} "
            f"tty={m.get('fg_tty') or '-'} cwd={m.get('fg_cwd') or '-'} title={st.fg_title!r}"
        )
    elif m.get("fg_tty") or m.get("fg_cwd"):
        st.emit(
            f"[macos-fg]  app={m.get('fg_process')!r} "
            f"tty={m.get('fg_tty') or '-'} cwd={m.get('fg_cwd') or '-'} title={st.fg_title!r}"
        )
    else:
        st.emit(f"[macos-fg]  app={m.get('fg_process')!r} title={st.fg_title!r}")
    caller_mic = str(m.get("caller_mic_auth") or "").strip().lower()
    tcc_prefix = f"caller_mic_auth={caller_mic} | " if caller_mic else ""
    st.emit(f"[macos-tcc] {tcc_prefix}{m.get('permissions_hint')}")
    if is_local_gui and caller_mic in ("denied", "restricted"):
        st.mark_failed("host")
        st.emit(f"[macos-tcc] FAIL Microphone permission is {caller_mic}")
        st.emit_fix('open "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"')
    elif caller_warn := str(m.get("caller_mic_warning") or "").strip():
        st.emit(
            f"[macos-tcc] WARN (current shell context: {caller_warn}; "
            "note: reflects this shell, not an already-running GUI daemon)"
        )
    elif is_local_gui and caller_mic == "not_determined":
        st.emit(
            "[macos-tcc] INFO Microphone permission not yet requested; "
            "macOS will prompt for authorization on your first recording."
        )
    elif not is_local_gui and caller_mic == "authorized":
        has_remote_session = (
            m.get("caller_has_graphic_session") is False
            or bool(m.get("caller_is_remote_session"))
        )
        ssh_label = (
            "remote/SSH shell detected"
            if has_remote_session
            else "SSH environment variable detected"
        )
        st.emit(
            f"[macos-tcc] NOTE {ssh_label}; microphone capture uses the daemon host's TCC grant "
            "(if starting a new daemon, run 'agent-voice-input restart' from a local macOS GUI terminal)."
        )
    if m.get("ax_trusted") is False:
        st.emit(
            '[macos-ax]  WARN Accessibility not granted (Ghostty/tmux direct delivery works; '
            'without it, Cmd+V in other apps and window-title/session binding in third-party terminals/desktop apps fail: '
            'open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility")'
        )
    if (
        not _is_macos_modifier_hotkey(st.cfg.hotkey.key)
        and m.get("listen_event_access") is False
        and m.get("ax_trusted") is False
    ):
        st.macos_hotkey_listen_missing = True
        st.emit(
            '[macos-im]  WARN Input Monitoring not granted for non-modifier hotkey '
            '(open "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent")'
        )
    if m.get("pbcopy_ok") is False:
        st.mark_failed("host")


def _resolve_wsl_cmd_exe_path(env: Mapping[str, str]) -> str:
    from .platform_wsl import resolve_powershell_exe

    ps_exe = resolve_powershell_exe(env)
    if ps_exe:
        p = Path(ps_exe)
        if p.parent.name.lower() == "v1.0" and p.parent.parent.name.lower() == "windowspowershell":
            cand = p.parent.parent.parent / "cmd.exe"
            if cand.is_file():
                return str(cand)
    return "/mnt/c/Windows/System32/cmd.exe"


def _doctor_check_wsl_host(st: _DoctorState) -> None:
    from .config import ConfigError, validate_hotkey_for_platform
    from .platform_wsl import probe_wsl_host, resolve_wsl_effective_audio_source

    st.platform_kind = "wsl2"
    try:
        validate_hotkey_for_platform(st.cfg.hotkey.key, "wsl")
    except ConfigError as exc:
        st.mark_failed("host")
        st.emit(f"[hotkey]    FAIL {exc}")
    w = probe_wsl_host(st.cfg, st.env, announce_slow=(not st.as_json))
    st.fg_title = str(w.get("fg_title") or "")
    st.fg_process = str(w.get("fg_process") or "")
    ps_ok = bool(w.get("powershell_ok"))
    eff_backend, eff_pulse_src = resolve_wsl_effective_audio_source(
        st.cfg, st.env, has_powershell=ps_ok
    )
    pulse_ok = (
        bool(w.get("pulse_source_ok"))
        if (eff_pulse_src != "RDPSource" and "pulse_source_ok" in w)
        else bool(w.get("pulse_rdp_ok"))
    )
    winmm_n = int(w.get("winmm_devs") or 0)
    has_wasapi_key = "wasapi_ok" in w
    wasapi_ok = bool(w.get("wasapi_ok")) if has_wasapi_key else False
    wasapi_state = str(w.get("wasapi_state") or "").strip()
    if eff_backend == "pulse":
        has_wsl_audio = pulse_ok
    elif has_wasapi_key:
        # Default auto/wasapi uses Windows WASAPI capture inside win_shim.ps1;
        # do not let WSLg's virtual silent RDPSource or waveIn device count mask wasapi_ok=False.
        has_wsl_audio = wasapi_ok
    else:
        has_wsl_audio = pulse_ok or winmm_n > 0
    ui_info = f" ui_lang={w.get('ui_lang')}" if w.get("ui_lang") else ""
    wasapi_lbl = "OK" if wasapi_ok else ("WARN" if eff_backend == "pulse" else "FAIL")
    wasapi_detail = f" ({wasapi_state})" if (not wasapi_ok and wasapi_state) else ""
    wasapi_prefix = f"WASAPI={wasapi_lbl}{wasapi_detail}, " if has_wasapi_key else ""
    pulse_lbl = f"PulseAudio ({eff_pulse_src})" if eff_pulse_src != "RDPSource" else "PulseAudio RDPSource"
    pulse_status = "OK" if pulse_ok else ("FAIL" if eff_backend == "pulse" else "WARN")
    st.emit(
        f"[wsl-audio] {wasapi_prefix}{pulse_lbl}={pulse_status}, winmm waveIn devs={winmm_n}"
    )
    st.emit(
        f"[win-shim]  PowerShell={'OK (' + str(w.get('ps_version')) + ')' if ps_ok else 'FAIL'} fg={w.get('fg_process')!r}{ui_info}"
    )
    if not ps_ok:
        st.mark_failed("host")
        if ps_err := str(w.get("ps_error") or "").strip()[:180]:
            st.emit(f"[win-shim]  FAIL error={ps_err}")
            low_pe = ps_err.lower()
            if any(
                tok in low_pe
                for tok in (
                    "executionpolicy",
                    "execution policy",
                    "constrainedlanguage",
                    "constrained language",
                )
            ):
                st.emit(
                    "[win-shim]  HINT Windows PowerShell ExecutionPolicy/ConstrainedLanguage blocked win_shim.ps1; "
                    "check Windows Group Policy / AppLocker or allow ExecutionPolicy Bypass"
                )
            elif any(
                tok in low_pe
                for tok in (
                    "invalid argument",
                    "exec format error",
                    "wsl_interop",
                )
            ):
                st.emit(
                    "[win-shim]  HINT WSL_INTEROP appears stale (common in SSH or old tmux panes); "
                    "open a new Windows Terminal WSL tab and retry"
                )
        st.emit_fix(
            "open a new Windows Terminal WSL tab and retry (or check WSL interop / Windows PowerShell)"
        )
    if not has_wsl_audio:
        st.mark_failed("host")
        if eff_backend == "pulse":
            st.emit_fix(
                f"check PulseAudio/WSLg source {eff_pulse_src!r} via 'pactl list short sources' "
                '(or switch audio.wsl_source = "wasapi" / "auto" in config.toml)'
            )
        else:
            cmd_exe = _resolve_wsl_cmd_exe_path(st.env)
            low_ws = wasapi_state.lower()
            if "no_default" in low_ws or "inactive" in low_ws:
                st.emit_fix(
                    "unlock Windows and select a default microphone in Windows Settings -> System -> Sound -> Input "
                    f"(or run '{cmd_exe} /c start ms-settings:sound')"
                )
            else:
                st.emit_fix(
                    "enable microphone access in Windows Settings -> Privacy & security -> Microphone "
                    f"(or run '{cmd_exe} /c start ms-settings:privacy-microphone')"
                )


def _linux_missing_apt_packages(
    info: Mapping[str, Any],
    *,
    ffmpeg_ok: bool,
) -> list[str]:
    """Return ordered deduplicated Debian/Ubuntu apt packages missing for the detected Linux session."""
    sess_kind = str(info.get("session_kind") or "").strip().lower()
    desktop = str(info.get("desktop") or "other").strip().lower()
    tools = info.get("tools") if isinstance(info.get("tools"), Mapping) else {}
    pkgs: list[str] = []

    def _add(pkg: str) -> None:
        if pkg not in pkgs:
            pkgs.append(pkg)

    if not ffmpeg_ok and not tools.get("ffmpeg"):
        _add("ffmpeg")
    if sess_kind not in ("wayland", "x11"):
        return pkgs
    if not tools.get("pactl"):
        _add("pulseaudio-utils")
    if sess_kind == "wayland":
        if not tools.get("wl_copy"):
            _add("wl-clipboard")
        if not tools.get("gdbus") or (desktop == "gnome" and not tools.get("gsettings")):
            _add("libglib2.0-bin")
    elif sess_kind == "x11":
        if not tools.get("xprop"):
            _add("x11-utils")
        if not tools.get("xclip"):
            _add("xclip")
        if not tools.get("xdotool"):
            _add("xdotool")
        if not tools.get("gdbus") or (desktop == "gnome" and not tools.get("gsettings")):
            _add("libglib2.0-bin")
    return pkgs


def _doctor_check_linux_host(st: _DoctorState) -> None:
    from .platform_linux import probe_linux_host

    st.platform_kind = "linux"
    info = probe_linux_host(st.cfg, st.env)
    sess_kind = str(info.get("session_kind") or "headless").strip().lower()
    desktop = str(info.get("desktop") or "other").strip().lower()
    is_desktop = bool(info.get("is_desktop"))
    tools = info.get("tools") if isinstance(info.get("tools"), Mapping) else {}

    st.linux_session_kind = sess_kind
    st.linux_desktop = desktop
    st.linux_is_desktop = is_desktop
    st.linux_host_report = dict(info)
    x11_auth_status = str(info.get("x11_auth_status") or "").strip().lower()
    x11_auth_err = str(info.get("x11_auth_error") or "").strip()

    # [platform]
    if sess_kind == "wayland":
        st.emit(
            f"[platform]  OK Ubuntu/Linux ({desktop} / wayland; global shortcut copies to clipboard — "
            "bind tmux Alt+V for CLI repo context & direct pane paste)"
        )
    elif sess_kind == "x11":
        has_xclip = bool(tools.get("xclip"))
        has_x11_auto_tools = bool(tools.get("xprop") and has_xclip and tools.get("xdotool"))
        if x11_auth_status == "auth_failed":
            st.mark_failed("host")
            auth_note = f": {x11_auth_err}" if x11_auth_err else ""
            st.emit(f"[platform]  FAIL Ubuntu/Linux ({desktop} / x11; X11 display authorization failed{auth_note})")
            st.emit_fix("check DISPLAY and XAUTHORITY, or run in your current local graphical terminal")
        elif not has_xclip:
            st.mark_failed("host")
            st.emit(
                f"[platform]  FAIL Ubuntu/Linux ({desktop} / x11; xclip not found — "
                "clipboard delivery unavailable)"
            )
        elif x11_auth_status == "ok":
            if has_x11_auto_tools:
                x11_cap = "window routing + auto-paste & clipboard restore ready"
            else:
                x11_cap = "clipboard-only (install x11-utils & xdotool for window routing & auto-paste)"
            st.emit(f"[platform]  OK Ubuntu/Linux ({desktop} / x11; {x11_cap})")
        else:
            auth_note = f": {x11_auth_err}" if x11_auth_err else ""
            if has_x11_auto_tools:
                x11_cap = f"tools installed, display authorization unverified{auth_note}"
            else:
                x11_cap = (
                    f"clipboard-only, display authorization unverified{auth_note} "
                    "(install x11-utils & xdotool for window routing & auto-paste)"
                )
            st.emit(f"[platform]  WARN Ubuntu/Linux ({desktop} / x11; {x11_cap})")
    elif sess_kind in ("ssh", "headless"):
        st.emit(
            f"[platform]  SKIP native Linux ({sess_kind}; desktop daemon requires a local graphical session; "
            "CLI 'once --file --dry-run' ready)"
        )
    else:
        st.mark_failed("host")
        st.emit(
            f"[platform]  FAIL native Linux inconsistent session ({info.get('session_reason')}; "
            f"WAYLAND_DISPLAY={info.get('wayland_display')!r}, DISPLAY={info.get('x11_display')!r})"
        )
        st.emit_fix("run 'agent-voice-input doctor' / 'start' in a local graphical terminal session")

    # [audio]
    pulse_ok = bool(info.get("pulse_ok"))
    pulse_err = str(info.get("pulse_error") or "").strip()
    def_src = str(info.get("default_source") or "").strip()
    sel_src = str(info.get("selected_source") or "").strip()
    def_is_mon = bool(info.get("default_is_monitor"))
    has_mic = bool(info.get("has_physical_mic"))
    mic_cnt = int(info.get("non_monitor_source_count") or 0)
    if not is_desktop:
        if pulse_ok and has_mic:
            st.emit(f"[audio]     OK pulse/pipewire (default={def_src or 'default'}, physical_mics={mic_cnt})")
        else:
            detail = pulse_err or ("default source is loopback monitor" if def_is_mon else "no physical microphone")
            st.emit(f"[audio]     SKIP ({sess_kind}; {detail})")
    else:
        if not tools.get("pactl"):
            st.mark_failed("host")
            st.emit("[audio]     FAIL pactl not found (cannot probe PulseAudio/PipeWire sources)")
        elif not pulse_ok:
            st.mark_failed("host")
            st.emit(f"[audio]     FAIL PulseAudio/PipeWire unreachable ({pulse_err or 'connection failed'})")
            st.emit_fix("check audio daemon with 'pactl info' (or restart pipewire-pulse / pulseaudio)")
        elif not has_mic:
            st.mark_failed("host")
            st.emit(
                f"[audio]     FAIL no physical microphone source found "
                f"(default={def_src or '-'}, non_monitor_sources=0)"
            )
            st.emit_fix(
                "connect/enable a microphone and inspect 'pactl list short sources' "
                "(or configure [audio].linux_source in config.toml)"
            )
        elif def_is_mon and not sel_src:
            st.mark_failed("host")
            st.emit(
                f"[audio]     FAIL default audio source is a loopback monitor ({def_src}); "
                f"physical_mics={mic_cnt}"
            )
            st.emit_fix(
                "select a physical input in Sound Settings or run 'pactl set-default-source <source>' "
                "(see 'pactl list short sources')"
            )
        else:
            src_disp = sel_src or def_src or "default"
            st.emit(f"[audio]     OK pulse/pipewire (source={src_disp}, physical_mics={mic_cnt})")

    # [hotkey]
    if not is_desktop:
        st.emit(f"[hotkey]    SKIP ({sess_kind}; desktop shortcuts require a local graphical session)")
    elif desktop == "gnome":
        hk = info.get("hotkey_status") if isinstance(info.get("hotkey_status"), Mapping) else {}
        if hk.get("gsettings_available") is False:
            st.emit("[hotkey]    WARN gsettings not found (required for GNOME custom shortcut setup)")
        elif not hk.get("ok"):
            st.emit(f"[hotkey]    WARN GNOME gsettings check failed ({hk.get('error') or 'unknown error'})")
        else:
            t_slot = hk.get("toggle") if isinstance(hk.get("toggle"), Mapping) else {}
            c_slot = hk.get("cancel") if isinstance(hk.get("cancel"), Mapping) else {}
            conflicts = hk.get("conflicts") if isinstance(hk.get("conflicts"), list) else []
            if hk.get("configured"):
                st.linux_hotkey_configured = True
                st.linux_hotkey_binding = str(t_slot.get("binding") or "")
                if not t_slot.get("command_valid"):
                    st.emit(
                        f"[hotkey]    WARN GNOME toggle={st.linux_hotkey_binding} points to missing executable "
                        f"({t_slot.get('command')})"
                    )
                    st.emit_fix("agent-voice-input hotkey setup")
                elif conflicts:
                    c_desc = ", ".join(
                        f"{c.get('slot')} vs {c.get('source')}" for c in conflicts[:3] if isinstance(c, Mapping)
                    )
                    st.emit(f"[hotkey]    WARN GNOME toggle={st.linux_hotkey_binding} conflicts with {c_desc}")
                    st.emit_fix("agent-voice-input hotkey setup --binding '<Super><Shift>v'")
                else:
                    c_note = (
                        f", cancel={c_slot.get('binding')}"
                        if (c_slot.get("registered") and c_slot.get("binding"))
                        else ""
                    )
                    st.emit(
                        f"[hotkey]    OK GNOME custom shortcut (toggle={st.linux_hotkey_binding}{c_note})"
                    )
            else:
                st.emit("[hotkey]    WARN GNOME custom shortcut not registered yet")
                st.emit_fix("agent-voice-input hotkey setup")
    elif desktop == "kde":
        hk = info.get("hotkey_status") if isinstance(info.get("hotkey_status"), Mapping) else {}
        if hk.get("gdbus_available") is False:
            st.emit("[hotkey]    WARN gdbus not found (required for KDE Plasma shortcut setup)")
        elif not hk.get("ok"):
            st.emit(f"[hotkey]    WARN KDE Plasma kglobalaccel check failed ({hk.get('error') or 'unknown error'})")
        else:
            t_slot = hk.get("toggle") if isinstance(hk.get("toggle"), Mapping) else {}
            c_slot = hk.get("cancel") if isinstance(hk.get("cancel"), Mapping) else {}
            conflicts = hk.get("conflicts") if isinstance(hk.get("conflicts"), list) else []
            if hk.get("configured"):
                st.linux_hotkey_configured = True
                st.linux_hotkey_binding = str(t_slot.get("binding") or "")
                if not t_slot.get("command_valid"):
                    st.emit(
                        f"[hotkey]    WARN KDE Plasma toggle={st.linux_hotkey_binding} points to missing executable "
                        f"({t_slot.get('command')})"
                    )
                    st.emit_fix("agent-voice-input hotkey setup")
                elif conflicts:
                    c_desc = ", ".join(
                        f"{c.get('slot')} vs {c.get('source')}" for c in conflicts[:3] if isinstance(c, Mapping)
                    )
                    st.emit(f"[hotkey]    WARN KDE Plasma toggle={st.linux_hotkey_binding} conflicts with {c_desc}")
                    st.emit_fix("agent-voice-input hotkey setup --binding 'Meta+Shift+V'")
                else:
                    c_note = (
                        f", cancel={c_slot.get('binding')}"
                        if (c_slot.get("registered") and c_slot.get("binding"))
                        else ""
                    )
                    st.emit(
                        f"[hotkey]    OK KDE Plasma global shortcut (toggle={st.linux_hotkey_binding}{c_note})"
                    )
            else:
                st.emit("[hotkey]    WARN KDE Plasma global shortcut not registered yet")
                st.emit_fix("agent-voice-input hotkey setup")
    else:
        st.emit(
            f"[hotkey]    INFO desktop={desktop} "
            "(bind 'agent-voice-input toggle --desktop-hotkey' in your WM/DE; "
            "run 'agent-voice-input hotkey setup' for commands)"
        )

    if is_desktop and sess_kind == "wayland" and (
        st.cfg.hotkey.scope in ("terminals", "coding") or st.cfg.hotkey.ignore_apps
    ):
        st.emit(
            f"[hotkey]    NOTE Wayland global shortcut cannot inspect foreground app name for "
            f"scope={st.cfg.hotkey.scope!r}/ignore_apps; use tmux Alt+V or X11 for app-scoped filtering"
        )

    # [clipboard]
    if not is_desktop:
        st.emit(f"[clipboard] SKIP ({sess_kind}; desktop clipboard requires a local graphical session)")
    elif sess_kind == "wayland":
        if tools.get("wl_copy"):
            st.emit(f"[clipboard] OK wl-copy ({tools['wl_copy']})")
        elif tools.get("xclip") and info.get("x11_display"):
            st.emit(
                f"[clipboard] WARN wl-copy not found; using XWayland xclip fallback ({tools['xclip']}) — "
                "install wl-clipboard for reliable native Wayland clipboard sync"
            )
        else:
            st.mark_failed("host")
            st.emit("[clipboard] FAIL wl-copy not found (required for Wayland clipboard delivery)")
    elif sess_kind == "x11":
        has_xprop = bool(tools.get("xprop"))
        has_xclip = bool(tools.get("xclip"))
        has_xdotool = bool(tools.get("xdotool"))
        if x11_auth_status == "auth_failed":
            st.mark_failed("host")
            auth_note = f" ({x11_auth_err})" if x11_auth_err else ""
            st.emit(f"[clipboard] FAIL X11 display authorization failed{auth_note}; auto-paste & clipboard unavailable")
        elif has_xprop and has_xclip and has_xdotool:
            if x11_auth_status == "ok":
                st.emit("[clipboard] OK xclip + xdotool + xprop (X11 auto-paste & window routing ready)")
            else:
                auth_note = f": {x11_auth_err}" if x11_auth_err else ""
                st.emit(
                    f"[clipboard] WARN xclip + xdotool + xprop installed, "
                    f"but X11 display authorization unverified{auth_note}"
                )
        elif has_xclip:
            missing_x = [n for n, ok in (("xprop", has_xprop), ("xdotool", has_xdotool)) if not ok]
            st.emit(
                f"[clipboard] WARN xclip OK, missing {', '.join(missing_x)} "
                "(clipboard-only until x11-utils & xdotool are installed)"
            )
        else:
            st.mark_failed("host")
            st.emit("[clipboard] FAIL xclip not found (required for X11 clipboard delivery)")

    # [hud]
    if not is_desktop:
        st.emit(f"[hud]       SKIP ({sess_kind}; desktop notifications require a local graphical session)")
    elif info.get("notify_ok"):
        srv = str(info.get("notify_server") or "").strip()
        srv_note = f" ({srv[:60]})" if srv else ""
        st.emit(f"[hud]       OK gdbus org.freedesktop.Notifications{srv_note}")
    else:
        n_err = str(info.get("notify_error") or "notification service unavailable").strip()
        st.emit(f"[hud]       WARN {n_err} (daemon will still run without HUD toast notifications)")

    # Single copyable apt install command for all missing Wayland/X11 desktop packages
    if is_desktop:
        missing_pkgs = _linux_missing_apt_packages(info, ffmpeg_ok=st.ffmpeg_ok)
        if missing_pkgs:
            st.emit_fix("sudo apt install -y " + " ".join(missing_pkgs))


def _doctor_check_platform(st: _DoctorState) -> None:
    from .platform_wsl import is_wsl

    if sys.platform == "darwin":
        _doctor_check_macos_host(st)
    elif is_wsl(st.env):
        _doctor_check_wsl_host(st)
    else:
        _doctor_check_linux_host(st)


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


def _is_alternative_provider_placeholder(
    stage: str,
    provider: str,
    cfg: Config,
    creds: ProviderCredentials,
    env: Mapping[str, str],
    placeholder_keys: frozenset[str],
) -> bool:
    """Return True when an alternative provider's effective credentials rely on a .env template placeholder."""
    if not placeholder_keys:
        return False
    if stage == "refiner" and provider == "codex":
        from .config import detect_codex_local_auth

        codex_mode, codex_src = detect_codex_local_auth(env)
        return (
            codex_mode == "api_key"
            and codex_src == "env"
            and "OPENAI_API_KEY" in placeholder_keys
        )
    return _stage_placeholder_key(stage, provider, cfg, creds, placeholder_keys) is not None


def _rebuild_doctor_pipeline_summary(pipeline: dict[str, Any]) -> None:
    """Rebuild ``pipeline['summary']`` from the current ``asr`` and ``refiner`` sub-dicts."""
    asr_info = pipeline["asr"]
    ref_info = pipeline["refiner"]

    eff_asr = str(asr_info.get("provider") or "")
    eff_asr_model = str(asr_info.get("model") or "")
    asr_reason = str(asr_info.get("reason") or "")
    asr_part = f"ASR {eff_asr}/{eff_asr_model} ({asr_reason})"

    raw_ref_prov = str(ref_info.get("configured_provider") or "")
    resolved_ref = str(ref_info.get("provider") or "")
    eff_ref_model = str(ref_info.get("model") or "")
    ref_reason = str(ref_info.get("reason") or "")
    if raw_ref_prov == "off":
        ref_part = "Refiner off"
    elif ref_info.get("bypassed"):
        ref_part = "Refiner bypassed (single-hop ASR)"
    elif resolved_ref == "off":
        ref_part = f"Refiner off ({ref_reason})"
    else:
        ref_part = f"Refiner {resolved_ref}/{eff_ref_model} ({ref_reason})"

    asr_alts = [str(p) for p in (asr_info.get("alternatives") or [])]
    ref_alts = [str(p) for p in (ref_info.get("alternatives") or [])]
    alt_bits: list[str] = []
    if asr_alts:
        alt_bits.append(f"asr=[{', '.join(asr_alts)}]")
    if ref_alts:
        alt_bits.append(f"refiner=[{', '.join(ref_alts)}]")
    alt_tail = f" | alternatives: {', '.join(alt_bits)}" if alt_bits else ""
    pipeline["summary"] = f"{asr_part} -> {ref_part}{alt_tail}"


def _is_alternative_provider_invalid(
    stage: str,
    provider: str,
    cfg: Config,
    creds: ProviderCredentials,
    env: Mapping[str, str],
) -> bool:
    """Return True when an alternative provider's effective credentials contain invalid characters."""
    from .config import detect_codex_local_auth, find_invalid_credential_reason

    if stage == "refiner" and provider == "codex":
        codex_mode, codex_src = detect_codex_local_auth(env)
        return (
            codex_mode == "api_key"
            and codex_src == "env"
            and find_invalid_credential_reason(str(env.get("OPENAI_API_KEY") or "")) is not None
        )
    return (
        _stage_invalid_credential(stage, provider, cfg, creds, env, use_custom_env=False)
        is not None
    )


def _sync_doctor_pipeline_placeholders(st: _DoctorState) -> None:
    """Reconcile ``st.pipeline`` reasons and alternatives against placeholder and invalid keys."""
    asr_info = st.pipeline["asr"]
    ref_info = st.pipeline["refiner"]

    asr_alts = [
        p
        for p in (asr_info.get("alternatives") or [])
        if not (
            st.placeholder_keys
            and _is_alternative_provider_placeholder("asr", str(p), st.cfg, st.creds, st.env, st.placeholder_keys)
        )
        and not _is_alternative_provider_invalid("asr", str(p), st.cfg, st.creds, st.env)
    ]
    ref_alts = [
        p
        for p in (ref_info.get("alternatives") or [])
        if not (
            st.placeholder_keys
            and _is_alternative_provider_placeholder("refiner", str(p), st.cfg, st.creds, st.env, st.placeholder_keys)
        )
        and not _is_alternative_provider_invalid("refiner", str(p), st.cfg, st.creds, st.env)
    ]
    asr_info["alternatives"] = asr_alts
    ref_info["alternatives"] = ref_alts

    if st.asr_placeholder_key:
        asr_info["ready"] = False
        raw_asr_reason = str(asr_info.get("reason") or "")
        if raw_asr_reason.startswith("auto priority ("):
            asr_info["reason"] = f"placeholder key in .env: {st.asr_placeholder_key}"
        elif "placeholder key" not in raw_asr_reason:
            asr_info["reason"] = f"{raw_asr_reason}; placeholder key in .env: {st.asr_placeholder_key}"
    elif st.asr_invalid_key is not None:
        asr_info["ready"] = False
        raw_asr_reason = str(asr_info.get("reason") or "")
        if raw_asr_reason.startswith("auto priority ("):
            asr_info["reason"] = f"invalid key: {st.asr_invalid_key[0]}"
        elif "invalid key" not in raw_asr_reason:
            asr_info["reason"] = f"{raw_asr_reason}; invalid key: {st.asr_invalid_key[0]}"

    if st.ref_placeholder_key:
        ref_info["ready"] = False
        raw_ref_reason = str(ref_info.get("reason") or "")
        if raw_ref_reason.startswith(("auto priority (", "auto fallback to Codex API key")):
            ref_info["reason"] = f"placeholder key in .env: {st.ref_placeholder_key}"
        elif "placeholder key" not in raw_ref_reason:
            ref_info["reason"] = f"{raw_ref_reason}; placeholder key in .env: {st.ref_placeholder_key}"
    elif st.ref_invalid_key is not None:
        ref_info["ready"] = False
        raw_ref_reason = str(ref_info.get("reason") or "")
        if raw_ref_reason.startswith(("auto priority (", "auto fallback to Codex API key")):
            ref_info["reason"] = f"invalid key: {st.ref_invalid_key[0]}"
        elif "invalid key" not in raw_ref_reason:
            ref_info["reason"] = f"{raw_ref_reason}; invalid key: {st.ref_invalid_key[0]}"


def _emit_doctor_pipeline(st: _DoctorState) -> None:
    _sync_doctor_pipeline_placeholders(st)
    if agy_tip := _format_agy_opt_in_tip(st.pipeline, cfg=st.cfg, env=st.env):
        st.emit(f"[refiner]   NOTE {agy_tip}")
    _rebuild_doctor_pipeline_summary(st.pipeline)
    st.emit(f"[pipeline]  {st.pipeline['summary']}")


def _doctor_check_asr(st: _DoctorState) -> None:
    cfg, creds = st.cfg, st.creds
    asr_info = st.pipeline["asr"]
    st.eff_asr = str(asr_info["provider"])
    st.eff_asr_model = str(asr_info["model"])
    st.eff_asr_url = cfg.asr.effective_base_url(st.eff_asr)
    st.eff_asr_api = str(asr_info["api"])
    asr_ph_key = st.asr_placeholder_key
    asr_inv_key = st.asr_invalid_key
    st.asr_ready = bool(asr_info["ready"]) and not bool(asr_ph_key) and not bool(asr_inv_key)
    if asr_ph_key or asr_inv_key:
        asr_info["ready"] = False
        st.mark_failed("asr")
    st.asr_is_single_hop = bool(asr_info["single_hop"])

    ph_keys = st.placeholder_keys
    configured_keys: list[str] = []
    for name, item in (
        ("dashscope", creds.dashscope),
        ("deepseek", creds.deepseek),
    ):
        if item is not None:
            configured_keys.append(f"{name}={_cred_label(item, ph_keys)}")

    doubao_eff_key = (
        _resolve_asr_effective_key("doubao", cfg, creds)
        if st.eff_asr == "doubao"
        else creds.doubao_key
    )
    doubao_single_key = _is_doubao_single_header_auth(doubao_eff_key)
    if doubao_single_key:
        doubao_label = f"doubao={_cred_label(doubao_eff_key, ph_keys)}"
        if creds.doubao_app_id is not None:
            doubao_label += f" (legacy app_id via {creds.doubao_app_id.source_env} ignored)"
        configured_keys.append(doubao_label)
    elif doubao_eff_key is not None or creds.doubao_app_id is not None:
        if creds.doubao_app_id is not None:
            configured_keys.append(
                f"doubao={_cred_label(doubao_eff_key, ph_keys)} "
                f"(app_id={_cred_label(creds.doubao_app_id, ph_keys)})"
            )
        else:
            configured_keys.append(f"doubao={_cred_label(doubao_eff_key, ph_keys)}")

    for name, item in (
        ("volcengine", creds.volcengine),
        ("openrouter", creds.openrouter),
        ("gemini", creds.gemini),
        ("openai", creds.openai),
        ("groq", creds.groq),
        ("siliconflow", creds.siliconflow),
    ):
        if item is not None:
            configured_keys.append(f"{name}={_cred_label(item, ph_keys)}")
    if cfg.asr.api_key_env.strip():
        configured_keys.append(f"asr_custom={_cred_label(creds.asr_custom, ph_keys)}")

    auto_unconfigured = (
        str(asr_info.get("configured_provider") or "") == "auto"
        and not st.asr_ready
        and str(asr_info.get("reason") or "").startswith("auto default fallback")
    )
    if auto_unconfigured:
        st.emit(
            "[asr]       selected=auto (none configured; no Stage 1 ASR key found) -> FAIL (MISSING KEY)"
        )
    else:
        eff_asr_effort = _format_effort_display(
            str(asr_info.get("effort") or cfg.asr.effective_effort(st.eff_asr)),
            cfg.asr.has_explicit_effort(st.eff_asr),
        )
        asr_status_label = (
            "OK"
            if st.asr_ready
            else (
                "FAIL (PLACEHOLDER KEY)"
                if asr_ph_key
                else ("FAIL (INVALID KEY)" if asr_inv_key else "FAIL (MISSING KEY)")
            )
        )
        st.emit(
            f"[asr]       selected={st.eff_asr} (model={st.eff_asr_model}, api={st.eff_asr_api}, effort={eff_asr_effort}) -> "
            f"{asr_status_label}"
        )
    st.emit(f"[keys]      {', '.join(configured_keys) if configured_keys else 'none configured'}")
    for ph_key, ph_path in st.placeholder_hits:
        st.mark_failed("asr" if ph_key == st.asr_placeholder_key else "keys")
        st.emit(f"[keys]      FAIL {ph_key} in {ph_path} still uses a template placeholder")
        st.emit_fix(f"replace placeholder {ph_key} in {ph_path} with your real API key")
    if asr_inv_key is not None:
        inv_var, inv_rsn = asr_inv_key
        env_path = _display_env_file_path(st.env, config_path=cfg.config_path or None)
        st.emit(f"[keys]      FAIL {inv_var} {inv_rsn}")
        st.emit_fix(
            f"fix {inv_var} in {env_path} or your shell environment (remove smart/curly quotes or whitespace and paste a plain ASCII API key)"
        )
    if not st.asr_ready and not asr_ph_key and not asr_inv_key:
        st.mark_failed("asr")
        if stage2_only := _stage2_only_key_labels(cfg, creds):
            key_names = ", ".join(stage2_only)
            st.emit(
                f"[asr]       NOTE detected Stage 2 refiner-only key ({key_names}), "
                "which cannot be used for Stage 1 speech recognition; still add 1 Stage 1 ASR key"
            )
        from .config import default_env_file_candidates

        has_cfg_or_env = bool(cfg.config_path) or any(
            p.is_file()
            for p in default_env_file_candidates(st.env, config_path=cfg.config_path or None)
        )
        init_prefix = "" if has_cfg_or_env else "run 'agent-voice-input init' then "
        env_path = _display_env_file_path(st.env, config_path=cfg.config_path or None)
        st.emit_fix(
            f"{init_prefix}set DASHSCOPE_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY "
            "(or DOUBAO_SPEECH_API_KEY / OPENROUTER_API_KEY) "
            f"in {env_path}"
        )


def _doctor_check_hotwords(st: _DoctorState) -> None:
    from .hotwords import (
        HOTWORDS_MAX_BYTES,
        HOTWORDS_MAX_ENTRIES,
        STAGE2_HOTWORDS_MAX_CHARS,
        STAGE2_HOTWORDS_MAX_ITEMS,
        load_hotwords_table,
        resolve_hotwords_quota_spec,
        resolve_personal_hotwords_path,
        summarize_stage2_hotwords_budget,
    )

    s1_spec = (
        resolve_hotwords_quota_spec(
            st.eff_asr,
            model=st.eff_asr_model,
            api=st.eff_asr_api,
            base_url=st.eff_asr_url,
        )
        if st.eff_asr
        else None
    )
    s1_unsupported = s1_spec is not None and s1_spec.max_terms == 0
    s1_note = " | stage1_hotwords=unsupported (stage2 only)" if s1_unsupported else ""

    hw_path = resolve_personal_hotwords_path(env=st.env)
    if hw_path is None:
        st.hotwords_report = {
            "path": "",
            "exists": False,
            "dir_is_symlink": False,
            "dir_realpath": "",
            "counts": {
                "total": 0,
                "kept": 0,
                "dropped_count": 0,
                "used_chars": 0,
                "max_items": STAGE2_HOTWORDS_MAX_ITEMS,
                "max_chars": STAGE2_HOTWORDS_MAX_CHARS,
                "warnings_count": 0,
            },
            "issues": {},
        }
        st.emit("[hotwords]  none (HOME and AGENT_VOICE_INPUT_HOME unset)")
        return

    path_info = _inspect_hotwords_path_info(hw_path)
    table = load_hotwords_table(hw_path, env=st.env, use_cache=False, strict_encoding=False)
    s2 = summarize_stage2_hotwords_budget(table)
    safe_counts = s2.as_safe_counts_dict()
    file_symlink_rejected = any("symlink" in w.lower() for w in table.file_warnings)
    # Privacy guardrail: only integer counters, line numbers, and category flags enter doctor JSON/lines
    # (never emit hotword terms, aliases, or dropped vocabulary text).
    issues: dict[str, Any] = {
        "encoding_error": bool(table.encoding_error),
        "file_warnings_count": len(table.file_warnings),
        "file_symlink_rejected": file_symlink_rejected,
        "size_limit_exceeded": bool(table.size_limit_exceeded),
        "entry_limit_exceeded": bool(table.entry_limit_exceeded),
        "conflict_lines": list(table.conflict_lines),
        "legacy_sections_count": len(table.legacy_sections),
        "ambiguous_aliases_count": len(table.ambiguous_aliases),
        "alias_warnings_count": len(table.alias_warnings),
        "invalid_lines_count": len(table.invalid_lines),
        "stage2_truncated": bool(s2.truncated),
    }
    st.hotwords_report = {
        "path": path_info["path"],
        "exists": bool(table.exists),
        "dir_is_symlink": bool(path_info["dir_is_symlink"]),
        "dir_realpath": path_info["dir_realpath"] if path_info["dir_is_symlink"] else "",
        "counts": safe_counts,
        "issues": issues,
        "stage1_supported": not s1_unsupported,
    }

    sym_note = f" (symlink -> {path_info['dir_realpath']})" if path_info["dir_is_symlink"] else ""
    warn_parts: list[str] = []
    if table.encoding_error:
        warn_parts.append("non-UTF-8 encoding")
    if file_symlink_rejected:
        warn_parts.append("personal.txt is a symlink (symlink hotwords/ dir instead)")
    elif table.file_warnings:
        warn_parts.append(f"{len(table.file_warnings)} file warning(s)")
    if table.size_limit_exceeded:
        warn_parts.append(f"exceeded {HOTWORDS_MAX_BYTES // 1024} KiB limit")
    if table.entry_limit_exceeded:
        warn_parts.append(
            f"exceeded {HOTWORDS_MAX_ENTRIES} entries limit ({table.total_valid_entries})"
        )
    if table.conflict_lines:
        ln_csv = ",".join(str(ln) for ln in table.conflict_lines[:5])
        warn_parts.append(f"{len(table.conflict_lines)} git conflict block(s) at line(s) {ln_csv}")
    if table.legacy_sections:
        warn_parts.append(f"{len(table.legacy_sections)} legacy [section] header(s)")
    if table.ambiguous_aliases:
        warn_parts.append(f"{len(table.ambiguous_aliases)} ambiguous alias(es)")
    if table.alias_warnings:
        warn_parts.append(f"{len(table.alias_warnings)} alias conflict(s)")
    if table.invalid_lines:
        warn_parts.append(f"{len(table.invalid_lines)} invalid line(s)")
    if s2.dropped_count > 0:
        warn_parts.append(f"stage2 overflow ({s2.dropped_count} dropped)")

    if warn_parts:
        st.emit(
            f"[hotwords]  WARN {hw_path}{sym_note} "
            f"(total={safe_counts['total']}, stage2={safe_counts['kept']}/{safe_counts['max_items']}, "
            f"dropped={safe_counts['dropped_count']}; {'; '.join(warn_parts)}){s1_note}"
        )
        if file_symlink_rejected:
            st.emit_fix(
                "replace the personal.txt symlink with a regular file or symlink the hotwords/ directory instead, "
                "then run 'agent-voice-input hotwords list'"
            )
        elif table.encoding_error:
            st.emit_fix(f"re-save {hw_path} as UTF-8, then run 'agent-voice-input hotwords list'")
        else:
            st.emit_fix(
                "run 'agent-voice-input hotwords list' to inspect and resolve hotwords warnings or overflow"
            )
    elif table.exists:
        st.emit(
            f"[hotwords]  OK {hw_path}{sym_note} "
            f"(total={safe_counts['total']}, stage2={safe_counts['kept']}/{safe_counts['max_items']}, "
            f"{safe_counts['used_chars']}/{safe_counts['max_chars']} chars){s1_note}"
        )
    else:
        st.emit(f"[hotwords]  OK {hw_path}{sym_note} (not created yet; optional){s1_note}")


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


def _doctor_check_daemon_and_session(st: _DoctorState) -> None:
    from .config import compute_config_signature, resolve_config_source_path
    from .control_ipc import describe_daemon_drift, probe_daemon_status
    from .session_ctx import SessionTracker

    cfg_flag = _format_cli_config_flag(st.config_arg, st.env)
    dst = probe_daemon_status(st.rt_dir, timeout_sec=0.5)
    if dst.get("ok"):
        st.daemon_running = True
        st.daemon_pid = int(dst.get("pid") or 0) or None
        st.daemon_state = str(dst.get("state") or "idle")
        cur_cfg_sig = compute_config_signature(st.cfg.config_path or None, st.env)
        cur_cfg_path = resolve_config_source_path(st.cfg.config_path or None, st.env)
        drift = describe_daemon_drift(
            dst,
            current_config_sig=cur_cfg_sig,
            current_config_path=cur_cfg_path,
        )
        st.daemon_version = drift["running_version"]
        st.daemon_build_id = drift["running_build_id"]
        st.daemon_code_drift = bool(drift["drifted"])
        st.daemon_drift_reason = drift["reason"]
        st.daemon_config_drift = bool(drift["config_drift"])
        st.daemon_config_drift_reason = drift["config_drift_reason"]
        shim_ok_raw = dst.get("shim_ok")
        st.daemon_shim_ok = shim_ok_raw if isinstance(shim_ok_raw, bool) else None
        st.daemon_shim_error = st.clean(str(dst.get("shim_error") or "").strip())
        run_pipe = dst.get("pipeline")
        run_asr = run_pipe.get("asr") if isinstance(run_pipe, Mapping) else None
        if not st.daemon_config_drift and st.asr_ready and isinstance(run_asr, Mapping) and run_asr.get("ready") is False:
            st.daemon_config_drift = True
            st.daemon_config_drift_reason = "running daemon has no Stage 1 ASR key loaded"
        ver_tag = f", version={st.daemon_version}" if st.daemon_version else ""
        st.emit(f"[daemon]    running (pid={st.daemon_pid}, state={st.daemon_state}{ver_tag})")
        mac_hint = " (from a local macOS GUI terminal)" if st.platform_kind == "darwin" else ""
        if st.daemon_shim_ok is False:
            st.mark_failed("daemon")
            shim_err_txt = st.daemon_shim_error or "native hotkey/HUD bridge unavailable"
            st.emit(f"[daemon]    FAIL native hotkey/HUD bridge unavailable ({shim_err_txt})")
            st.emit_fix(
                f"fix the native bridge/permission error above, then run 'agent-voice-input restart{cfg_flag}'{mac_hint}"
            )
        if st.daemon_code_drift:
            st.emit(
                f"[daemon]    WARN {st.daemon_drift_reason}; run 'agent-voice-input restart{cfg_flag}'{mac_hint} to update"
            )
        if st.daemon_config_drift:
            st.emit(
                f"[daemon]    WARN {st.daemon_config_drift_reason}; run 'agent-voice-input restart{cfg_flag}'{mac_hint} to reload"
            )
    elif dst.get("state") == "unresponsive":
        st.daemon_running = False
        st.daemon_pid = int(dst.get("pid") or 0) or None
        st.daemon_state = "unresponsive"
        st.daemon_error = str(dst.get("error") or "control socket unresponsive")
        st.emit(
            f"[daemon]    WARN unresponsive (pid={st.daemon_pid or '-'}, {st.daemon_error}; "
            f"try 'agent-voice-input restart{cfg_flag}')"
        )
    elif dst.get("state") == "error":
        st.daemon_running = False
        st.daemon_state = "error"
        st.daemon_error = str(dst.get("error") or "control socket error")
        st.mark_failed("daemon")
        st.emit(f"[daemon]    FAIL {st.daemon_error}")
    else:
        st.daemon_state = "stopped"
        st.emit(f"[daemon]    stopped (start via 'agent-voice-input start{cfg_flag}')")

    st.match = SessionTracker(env=st.env, runtime_dir=st.rt_dir, remote_cfg=st.cfg.remote).resolve_session(
        st.fg_title,
        window_tty=st.fg_tty,
        window_cwd=st.fg_cwd,
        window_pid=st.fg_pid,
        window_process=st.fg_process,
        bundle_id=st.fg_bundle_id,
        document=st.fg_document,
    )
    sess_base = (
        f"{st.match.session_key} ({st.match.matched_by})"
        if st.match
        else "none matched (will use empty context)"
    )
    if st.platform_kind == "linux" and st.linux_host_report:
        ltools = st.linux_host_report.get("tools")
        has_tmux = bool(isinstance(ltools, Mapping) and ltools.get("tmux"))
        if has_tmux:
            tc = int(st.linux_host_report.get("tmux_clients") or 0)
            tp = int(st.linux_host_report.get("tmux_panes") or 0)
            sess_base = f"{sess_base} | tmux=ok (clients={tc}, panes={tp})"
        else:
            sess_base = f"{sess_base} | tmux=not installed (optional)"
    st.emit(f"[session]   {sess_base}")
    st.emit(f"[hooks]     {_inspect_hook_summary(st.env, st.rt_dir)}")
    from .integrate import inspect_integrations

    hook_statuses = inspect_integrations(
        env=st.env,
        platform=st.platform_kind,
        which_fn=_which_from_env(st.env),
    )
    st.hooks_report = {
        "necessity": hook_statuses[0].necessity if hook_statuses else "optional",
        "note": hook_statuses[0].note if hook_statuses else "",
        "active_registry_entries": _count_active_session_registry(st.rt_dir),
        "clis": {
            s.cli: {
                "installed": s.installed,
                "configured": s.configured,
                "config_path": s.config_path,
                "resolved_path": s.resolved_path,
                "is_symlink": s.is_symlink,
                "necessity": s.necessity,
                "recommended": s.necessity == "recommended",
                "detected_via": s.detected_via,
                "error": s.error,
            }
            for s in hook_statuses
        },
    }


def _doctor_check_remote_ssh(st: _DoctorState) -> None:
    from .remote_ssh import resolve_ssh_executable

    cfg = st.cfg
    if not cfg.remote.hosts:
        st.emit('[remote]    off (optional: set [remote] hosts = ["<host>"] in config.toml for SSH Linux sessions)')
        return
    missing_bins: list[str] = []
    resolved_bins: list[str] = []
    for h_cfg in cfg.remote.hosts:
        raw_sb = h_cfg.ssh_bin or cfg.remote.ssh_bin or "ssh"
        exe_sb = resolve_ssh_executable(raw_sb, env=st.env)
        if exe_sb:
            if exe_sb not in resolved_bins:
                resolved_bins.append(exe_sb)
        elif raw_sb not in missing_bins:
            missing_bins.append(raw_sb)
    st.resolved_default_ssh = resolved_bins[0] if resolved_bins else ""
    host_names_csv = ", ".join(h.name for h in cfg.remote.hosts)
    if missing_bins:
        st.remote_ssh_ok = False
        st.mark_failed("remote")
        st.emit(f"[remote]    FAIL hosts=[{host_names_csv}] missing ssh_bin={', '.join(missing_bins)}")
        st.emit_fix('install openssh-client or set remote.ssh_bin = "ssh.exe" on WSL2')
    else:
        st.remote_ssh_ok = True
        st.emit(
            f"[remote]    OK hosts=[{host_names_csv}] (timeout_ms={cfg.remote.timeout_ms}, ssh={st.resolved_default_ssh})"
        )


def _doctor_check_refiner(st: _DoctorState) -> None:
    from .config import find_agy_bin, find_codex_bin
    from .llm_common import _missing_key_hint
    from .refiner_responses import inspect_codex_auth_status

    cfg = st.cfg
    ref_info = st.pipeline["refiner"]
    raw_ref_prov = str(ref_info["configured_provider"])
    st.raw_ref_prov = raw_ref_prov
    st.resolved_ref_prov = str(ref_info["provider"])
    extra_n = len(cfg.refiner.extra_instructions)
    extra_tag = f", extra_instructions={extra_n}" if extra_n else ""

    if raw_ref_prov == "off":
        st.emit("[refiner]   off")
        _emit_doctor_pipeline(st)
        return
    if ref_info["bypassed"]:
        target_lbl = st.resolved_ref_prov if raw_ref_prov != "auto" else "Stage 2"
        st.emit(
            f"[refiner]   bypassed (single-hop ASR passthrough{extra_tag}; set refiner.force_on_single_hop=true to run {target_lbl})"
        )
        _emit_doctor_pipeline(st)
        return
    if raw_ref_prov == "auto" and st.resolved_ref_prov == "off":
        st.emit(
            "[refiner]   WARN auto -> off (no Stage 2 credentials set; raw Stage 1 ASR draft will be delivered. "
            "Optional fix: set DEEPSEEK_API_KEY / DASHSCOPE_API_KEY or run 'codex login')"
        )
        _emit_doctor_pipeline(st)
        return
    if st.resolved_ref_prov == "codex":
        eff_ref_api = str(ref_info["api"])
        eff_ref_effort = _format_effort_display(
            str(ref_info["effort"]), cfg.refiner.has_explicit_effort("codex")
        )
        st.eff_ref_model = str(ref_info["model"])
        prov_disp = "auto -> codex" if raw_ref_prov == "auto" else "codex"
        ref_ph_key = st.ref_placeholder_key
        if ref_ph_key:
            ref_info["ready"] = False
            st.mark_failed("refiner")
            st.emit(
                f"[refiner]   FAIL (PLACEHOLDER KEY) {prov_disp} (model={st.eff_ref_model}, "
                f"api={eff_ref_api}, effort={eff_ref_effort}{extra_tag})"
            )
            _emit_doctor_pipeline(st)
            return
        if st.ref_invalid_key is not None:
            inv_var, inv_rsn = st.ref_invalid_key
            ref_info["ready"] = False
            st.mark_failed("refiner")
            st.emit(
                f"[refiner]   FAIL (INVALID KEY) {prov_disp} (model={st.eff_ref_model}, "
                f"api={eff_ref_api}, effort={eff_ref_effort}{extra_tag})"
            )
            if st.asr_invalid_key is None or st.asr_invalid_key[0] != inv_var:
                env_path = _display_env_file_path(st.env, config_path=cfg.config_path or None)
                st.emit(f"[keys]      FAIL {inv_var} {inv_rsn}")
                st.emit_fix(
                    f"fix {inv_var} in {env_path} or your shell environment (remove smart/curly quotes or whitespace and paste a plain ASCII API key)"
                )
            _emit_doctor_pipeline(st)
            return
        auth_state, auth_note = inspect_codex_auth_status(cfg, st.env)
        if (
            auth_state == "OK"
            and auth_note == "auth=api_key (OPENAI_API_KEY)"
            and "OPENAI_API_KEY" in st.placeholder_keys
        ):
            st.ref_placeholder_key = "OPENAI_API_KEY"
            ref_info["ready"] = False
            st.mark_failed("refiner")
            st.emit(
                f"[refiner]   FAIL (PLACEHOLDER KEY) {prov_disp} (model={st.eff_ref_model}, "
                f"api={eff_ref_api}, effort={eff_ref_effort}{extra_tag})"
            )
            _emit_doctor_pipeline(st)
            return
        if auth_state in ("OK", "WARN"):
            st.ref_ping_needed = True
            cbin = find_codex_bin(st.env)
            bin_tag = f", refresh_bin={cbin}" if cbin else ""
            st.emit(
                f"[refiner]   {auth_state} {prov_disp} (model={st.eff_ref_model} "
                f"[{_check_codex_model(st.eff_ref_model, st.env)}], api={eff_ref_api}, "
                f"effort={eff_ref_effort}, {auth_note}{bin_tag}{extra_tag})"
            )
        else:
            ref_info["ready"] = False
            ref_info["reason"] = st.clean(auth_note)
            st.emit(
                f"[refiner]   FAIL {prov_disp} (model={st.eff_ref_model}, api={eff_ref_api}, "
                f"effort={eff_ref_effort}{extra_tag}) -> {auth_note}"
            )
            env_path = _display_env_file_path(st.env, config_path=cfg.config_path or None)
            st.emit_fix(f"run 'codex login' or set DEEPSEEK_API_KEY / DASHSCOPE_API_KEY in {env_path}")
            st.mark_failed("refiner")
        _emit_doctor_pipeline(st)
        return
    if st.resolved_ref_prov == "agy":
        eff_ref_api = str(ref_info["api"])
        eff_ref_effort = _format_effort_display(
            str(ref_info["effort"]), cfg.refiner.has_explicit_effort("agy")
        )
        st.eff_ref_model = str(ref_info["model"])
        agy_bin = find_agy_bin(st.env)
        if agy_bin:
            st.ref_ping_needed = True
            st.emit(
                f"[refiner]   OK agy (model={st.eff_ref_model}, api={eff_ref_api}, "
                f"effort={eff_ref_effort}, bin={agy_bin}{extra_tag})"
            )
        else:
            st.emit(
                f"[refiner]   FAIL agy (model={st.eff_ref_model}, api={eff_ref_api}, "
                f"effort={eff_ref_effort}{extra_tag}) -> agy CLI not found in PATH"
            )
            st.emit_fix("install Antigravity CLI ('agy'), set AGY_BIN, or switch refiner.provider")
            st.mark_failed("refiner")
        _emit_doctor_pipeline(st)
        return

    eff_ref_api = str(ref_info["api"])
    eff_ref_effort = _format_effort_display(
        str(ref_info["effort"]), cfg.refiner.has_explicit_effort(st.resolved_ref_prov)
    )
    st.eff_ref_model = str(ref_info["model"])
    st.eff_ref_url = cfg.refiner.effective_base_url(st.resolved_ref_prov)
    prov_disp = f"auto -> {st.resolved_ref_prov}" if raw_ref_prov == "auto" else st.resolved_ref_prov
    ref_ph_key = st.ref_placeholder_key
    ref_inv_key = st.ref_invalid_key
    ref_ready = bool(ref_info["ready"]) and not bool(ref_ph_key) and not bool(ref_inv_key)
    if ref_ph_key or ref_inv_key:
        ref_info["ready"] = False
        st.mark_failed("refiner")
    ref_status_label = (
        "OK"
        if ref_ready
        else (
            "FAIL (PLACEHOLDER KEY)"
            if ref_ph_key
            else ("FAIL (INVALID KEY)" if ref_inv_key else "FAIL (MISSING KEY)")
        )
    )
    st.emit(
        f"[refiner]   {ref_status_label} {prov_disp} "
        f"(model={st.eff_ref_model}, api={eff_ref_api}, effort={eff_ref_effort}{extra_tag})"
    )
    if ref_ready:
        st.ref_ping_needed = True
    else:
        st.mark_failed("refiner")
        if ref_inv_key is not None:
            inv_var, inv_rsn = ref_inv_key
            env_path = _display_env_file_path(st.env, config_path=cfg.config_path or None)
            if st.asr_invalid_key is None or st.asr_invalid_key[0] != inv_var:
                st.emit(f"[keys]      FAIL {inv_var} {inv_rsn}")
                st.emit_fix(
                    f"fix {inv_var} in {env_path} or your shell environment (remove smart/curly quotes or whitespace and paste a plain ASCII API key)"
                )
        elif not ref_ph_key:
            if cfg.refiner.api_key_env.strip():
                env_path = _display_env_file_path(st.env, config_path=cfg.config_path or None)
                st.emit_fix(f"set {cfg.refiner.api_key_env.strip()} in {env_path}")
            else:
                st.emit_fix(_missing_key_hint(st.resolved_ref_prov, stage="refiner"))
    _emit_doctor_pipeline(st)


def _ping_failure_fix_hint(
    detail: str,
    *,
    provider: str,
    env: Mapping[str, str],
    cfg: Config,
) -> str | None:
    """Return an actionable Fix: hint for classified ping timeout/quota failures."""
    from .hud import _classify_upstream_error

    kind = _classify_upstream_error(detail)
    if kind == "timeout":
        env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
        return (
            f"network/timeout error — if behind a proxy, set HTTPS_PROXY=http://127.0.0.1:<port> "
            f"in {env_path} (HTTP proxy, not socks5) and retry, or switch to a Mainland China provider "
            "(e.g. dashscope / deepseek)"
        )
    if kind == "quota":
        return (
            f"quota/billing error for '{provider}' — check provider console service activation, "
            "account balance, or rate limits"
        )
    return None


def _doctor_run_pings(
    st: _DoctorState,
    *,
    ping: bool,
    remote_ping: bool,
    no_infer: bool = False,
    transport: HttpTransport | None,
) -> None:
    from .remote_ssh import RemoteSshManager

    if ping:
        allow_ref_infer = not bool(no_infer)
        if not st.as_json and (st.asr_ready or st.ref_ping_needed):
            mode_hint = (
                "connectivity/auth only"
                if no_infer
                else "connectivity & live model inference"
            )
            print(
                f"[ping]      probing active endpoints ({mode_hint}, timeout {int(DOCTOR_PING_TIMEOUT_SEC)}s)...",
                file=sys.stderr,
                flush=True,
            )
        ping_cache: dict[tuple[str, str, str], Any] = {}
        if st.asr_ready:
            st_asr, ms_asr, msg_asr = _probe_stage_ping(
                stage="asr",
                provider=st.eff_asr,
                cfg=st.cfg,
                creds=st.creds,
                env=st.env,
                base_url=st.eff_asr_url,
                transport=transport,
                cache=ping_cache,
                target_model=st.eff_asr_model,
                allow_inference=False,
            )
            st.ping_results["asr"] = {
                "provider": st.eff_asr,
                "status": st_asr,
                "latency_ms": ms_asr,
                "detail": st.clean(msg_asr),
                "verified_inference": bool(st.eff_asr == "doubao" and st_asr == "OK"),
            }
            st.emit(f"[ping]      asr({st.eff_asr}): {msg_asr}")
            if st_asr == "FAIL":
                st.mark_failed("asr")
                if p_hint := _ping_failure_fix_hint(
                    msg_asr, provider=st.eff_asr, env=st.env, cfg=st.cfg
                ):
                    st.emit_fix(p_hint)
        if st.ref_ping_needed:
            st_ref, ms_ref, msg_ref = _probe_stage_ping(
                stage="refiner",
                provider=st.resolved_ref_prov,
                cfg=st.cfg,
                creds=st.creds,
                env=st.env,
                base_url=st.eff_ref_url,
                transport=transport,
                cache=ping_cache,
                target_model=st.eff_ref_model,
                allow_inference=allow_ref_infer,
            )
            st.ping_results["refiner"] = {
                "provider": st.resolved_ref_prov,
                "status": st_ref,
                "latency_ms": ms_ref,
                "detail": st.clean(msg_ref),
                "verified_inference": bool(allow_ref_infer and st_ref == "OK"),
            }
            st.emit(f"[ping]      refiner({st.resolved_ref_prov}): {msg_ref}")
            if st_ref == "FAIL":
                st.mark_failed("refiner")
                if p_hint := _ping_failure_fix_hint(
                    msg_ref, provider=st.resolved_ref_prov, env=st.env, cfg=st.cfg
                ):
                    st.emit_fix(p_hint)

    if ping or remote_ping:
        if not st.cfg.remote.hosts:
            if remote_ping:
                st.emit("[ping]      remote: skipped (no [remote] hosts configured in config.toml)")
                st.ping_results["remote"] = {}
        elif st.remote_ssh_ok:
            rem_ping_map: dict[str, dict[str, Any]] = {}
            rm_doc = RemoteSshManager(st.cfg.remote, env=st.env, runtime_dir=st.rt_dir)
            try:
                for h_cfg in st.cfg.remote.hosts:
                    st_rm, ms_rm, msg_rm = rm_doc.probe_host_ping(h_cfg)
                    rem_ping_map[h_cfg.name] = {
                        "ssh_target": h_cfg.ssh_target,
                        "status": st_rm,
                        "latency_ms": ms_rm,
                        "detail": st.clean(msg_rm),
                    }
                    st.emit(f"[ping]      remote({h_cfg.name}): {msg_rm}")
                    if st_rm == "FAIL":
                        st.mark_failed("remote")
            finally:
                rm_doc.close()
            st.ping_results["remote"] = rem_ping_map


def _doctor_emit_json_report(st: _DoctorState, *, include_ping: bool) -> None:
    def _redact_json_obj(val: Any) -> Any:
        if isinstance(val, str):
            return st.clean(val)
        if isinstance(val, dict):
            return {str(k): _redact_json_obj(v) for k, v in val.items()}
        if isinstance(val, (list, tuple)):
            return [_redact_json_obj(v) for v in val]
        return val

    from .config import format_archive_status_dict

    cfg = st.cfg
    daemon_report: dict[str, Any] = {
        "running": st.daemon_running,
        "pid": st.daemon_pid,
        "state": st.daemon_state,
        "version": st.daemon_version,
        "build_id": st.daemon_build_id,
        "code_drift": st.daemon_code_drift,
        "config_drift": st.daemon_config_drift,
    }
    if st.daemon_drift_reason:
        daemon_report["drift_reason"] = st.daemon_drift_reason
    if st.daemon_config_drift_reason:
        daemon_report["config_drift_reason"] = st.daemon_config_drift_reason
    if st.daemon_shim_ok is not None:
        daemon_report["shim_ok"] = st.daemon_shim_ok
    if st.daemon_shim_error:
        daemon_report["shim_error"] = st.daemon_shim_error
    if st.daemon_error:
        daemon_report["error"] = st.daemon_error
    report: dict[str, Any] = {
        "ok": st.ok_all,
        "version": __version__,
        "platform": st.platform_kind,
        "config_path": cfg.config_path or "",
        "ffmpeg_ok": st.ffmpeg_ok,
        "daemon": daemon_report,
        "pipeline": st.pipeline,
        "asr": {
            "provider": st.eff_asr,
            "model": st.eff_asr_model,
            "api": st.eff_asr_api,
            "ready": st.asr_ready,
            "single_hop": st.asr_is_single_hop,
        },
        "refiner": {
            "configured_provider": st.raw_ref_prov,
            "resolved_provider": st.resolved_ref_prov,
            "model": st.eff_ref_model,
            "bypassed": bool(
                st.asr_is_single_hop and not cfg.refiner.force_on_single_hop and st.raw_ref_prov != "off"
            ),
        },
        "remote": {
            "enabled": cfg.remote.enabled,
            "hosts": [h.name for h in cfg.remote.hosts],
            "timeout_ms": cfg.remote.timeout_ms,
            "ssh_bin": st.resolved_default_ssh or cfg.remote.ssh_bin,
            "ssh_bin_ok": st.remote_ssh_ok,
        },
        "session": (
            {"session_key": st.match.session_key, "matched_by": st.match.matched_by}
            if st.match is not None
            else None
        ),
        "hooks": st.hooks_report,
        "hotwords": st.hotwords_report,
        "archive": format_archive_status_dict(cfg.archive),
        "migration_hint": st.migration_hint,
        "fixes": st.fixes,
        "lines": st.lines_out,
    }
    if st.platform_kind == "linux" and st.linux_host_report:
        report["linux"] = st.linux_host_report
    if include_ping:
        report["ping"] = st.ping_results
    print(_json_dumps_stdout(_redact_json_obj(report), indent=2))


def _format_doctor_next_line(st: _DoctorState) -> str:
    cfg_flag = _format_cli_config_flag(st.config_arg, st.env)
    mac_note = " (from a local macOS GUI terminal)" if st.platform_kind == "darwin" else ""
    if not st.ok_all:
        if st.daemon_running and st.daemon_config_drift:
            reason_txt = st.daemon_config_drift_reason
            suffix = f" ({reason_txt})" if reason_txt else ""
            return (
                f"Next: run 'agent-voice-input restart{cfg_flag}'{mac_note} to apply config changes{suffix}, "
                f"fix the FAIL item(s) above (see Fix:), then re-run 'agent-voice-input doctor{cfg_flag} --ping'"
            )
        if st.daemon_state == "unresponsive":
            return (
                f"Next: daemon is unresponsive; run 'agent-voice-input diagnose' or 'agent-voice-input restart{cfg_flag}', "
                f"fix the FAIL item(s) above (see Fix:), then re-run 'agent-voice-input doctor{cfg_flag} --ping'"
            )
        if st.failed_sections == {"refiner"} and st.asr_ready and not (st.daemon_running and st.daemon_code_drift):
            from .hud import _classify_upstream_error

            ref_ping = st.ping_results.get("refiner")
            ref_detail = str(ref_ping.get("detail") or "") if isinstance(ref_ping, Mapping) else ""
            if not ref_detail:
                ref_info = st.pipeline.get("refiner") if isinstance(st.pipeline.get("refiner"), Mapping) else {}
                ref_detail = str(ref_info.get("reason") or "")
            if st.platform_kind == "linux" and not st.linux_is_desktop:
                return (
                    "Next: fix the Stage 2 refiner FAIL above (see Fix:), or bypass Stage 2 now with "
                    f"'agent-voice-input once{cfg_flag} --file <wav> --dry-run --refiner off' "
                    '(or temporarily set refiner.provider = "off" in config.toml)'
                )
            if _classify_upstream_error(ref_detail) == "timeout":
                return (
                    "Next: fix the Stage 2 refiner FAIL above (see Fix:), or bypass timeout latency now with "
                    f"'agent-voice-input once{cfg_flag} --duration 4 --dry-run --refiner off' "
                    '(or temporarily set refiner.provider = "off" in config.toml)'
                )
            return (
                f"Next: fix the Stage 2 refiner FAIL above (see Fix:), or run 'agent-voice-input start{cfg_flag}' now "
                "(Stage 1 ASR is ready; failed refinement automatically falls back to delivering the raw transcript)"
            )
        if st.daemon_running and st.daemon_shim_ok is False:
            return (
                f"Next: fix the native bridge/permission error above (see Fix:), "
                f"run 'agent-voice-input restart{cfg_flag}'{mac_note}, "
                f"then re-run 'agent-voice-input doctor{cfg_flag} --ping'"
            )
        return f"Next: fix the FAIL item(s) above (see Fix:), then re-run 'agent-voice-input doctor{cfg_flag} --ping'"
    if st.daemon_running and (st.daemon_code_drift or st.daemon_config_drift):
        reasons = [r for r in (st.daemon_drift_reason, st.daemon_config_drift_reason) if r]
        suffix = f" ({'; '.join(reasons)})" if reasons else ""
        return f"Next: run 'agent-voice-input restart{cfg_flag}'{mac_note} to apply changes{suffix}"
    if st.daemon_state == "unresponsive":
        return f"Next: daemon is unresponsive; run 'agent-voice-input diagnose' or 'agent-voice-input restart{cfg_flag}'"
    if st.daemon_running:
        if st.platform_kind == "linux":
            if st.linux_desktop in ("gnome", "kde") and not st.linux_hotkey_configured:
                desk_name = "KDE Plasma" if st.linux_desktop == "kde" else "GNOME"
                return (
                    "Next: daemon is running; run 'agent-voice-input hotkey setup' to register "
                    f"the {desk_name} shortcut, then press it to dictate"
                )
            if st.linux_hotkey_binding:
                return f"Next: Ready — daemon is running; press {st.linux_hotkey_binding} to dictate"
            return (
                "Next: Ready — daemon is running; trigger via your desktop shortcut, "
                "tmux Alt+V, or 'agent-voice-input toggle'"
            )
        hk = (st.cfg.hotkey.key or "RControl").strip() or "RControl"
        if st.macos_hotkey_listen_missing:
            return (
                f"Next: grant macOS Input Monitoring for non-modifier hotkey '{hk}' "
                f"(System Settings -> Privacy & Security -> Input Monitoring), "
                f"then run 'agent-voice-input restart{cfg_flag}'{mac_note}"
            )
        verb = (
            "hold"
            if (st.cfg.hotkey.trigger_mode or "tap_toggle").strip().lower() == "ptt"
            else "tap"
        )
        return f"Next: Ready — daemon is running; {verb} {hk} to dictate"
    if st.platform_kind == "linux":
        if not st.linux_is_desktop:
            return (
                f"Next: {st.linux_session_kind or 'headless'} Linux — run "
                f"'agent-voice-input once{cfg_flag} --file <wav> --dry-run' "
                "(or run 'agent-voice-input start' in a local desktop terminal)"
            )
        if st.linux_desktop in ("gnome", "kde") and not st.linux_hotkey_configured:
            return f"Next: run 'agent-voice-input hotkey setup && agent-voice-input start{cfg_flag}'"
    return f"Next: run 'agent-voice-input start{cfg_flag}' to start the background daemon"


def _cmd_doctor(
    cfg: Config,
    env: dict[str, str],
    *,
    ping: bool = False,
    remote_ping: bool = False,
    no_infer: bool = False,
    as_json: bool = False,
    transport: HttpTransport | None = None,
    config_arg: str | Path | None = None,
) -> int:
    from .config import (
        explain_pipeline_selection,
        format_archive_summary,
        get_runtime_dir,
        resolve_credentials,
    )

    creds = resolve_credentials(cfg, env)
    pipeline = explain_pipeline_selection(cfg, creds, env)
    ph_state = _resolve_placeholder_state(cfg, env, creds, pipeline)
    inv_state = _resolve_invalid_credential_state(cfg, env, creds, pipeline)
    st = _DoctorState(
        cfg=cfg,
        env=env,
        creds=creds,
        rt_dir=get_runtime_dir(env, create=False),
        as_json=as_json,
        all_secrets=tuple(creds.all_secret_values()),
        pipeline=pipeline,
        config_arg=str(config_arg).strip() if config_arg is not None else "",
        placeholder_hits=list(ph_state.hits),
        placeholder_keys=ph_state.keys,
        asr_placeholder_key=ph_state.asr_key,
        ref_placeholder_key=ph_state.refiner_key,
        asr_invalid_key=inv_state.asr_key,
        ref_invalid_key=inv_state.refiner_key,
    )
    _doctor_check_env_and_ffmpeg(st)
    _doctor_check_platform(st)
    _doctor_check_asr(st)
    _doctor_check_hotwords(st)
    _doctor_check_daemon_and_session(st)
    _doctor_check_remote_ssh(st)
    _doctor_check_refiner(st)
    st.emit(f"Archive: {format_archive_summary(st.cfg.archive)}")
    _doctor_run_pings(st, ping=ping, remote_ping=remote_ping, no_infer=no_infer, transport=transport)
    st.emit(_format_doctor_next_line(st))
    if as_json:
        _doctor_emit_json_report(st, include_ping=bool(ping or remote_ping))
    return 0 if st.ok_all else 1


def _run_wav_or_live(
    *,
    wav_file: str | Path | None,
    audio_source: str,
    duration: float,
    dry_run: bool,
    title: str | None,
    cfg: Config,
    env: dict[str, str],
    suppress_stdout_on_paste: bool = False,
    force_print: bool = False,
) -> int:
    from .config import explain_pipeline_selection, get_runtime_dir, redact_secrets, resolve_credentials
    from .control_ipc import append_diag_record, format_local_iso_ts, generate_utterance_id
    from .daemon import create_platform
    from .daemon_pipeline import build_pipeline_summary, run_pipeline_once
    from .platform_common import ForegroundWindow
    from .platform_wsl import is_wsl

    if wav_file is not None and not str(wav_file).strip():
        print("error: --file path cannot be empty", file=sys.stderr)
        return 1

    creds_pre = resolve_credentials(cfg, env)
    pipe_pre = explain_pipeline_selection(cfg, creds_pre, env)
    inv_pre = _resolve_invalid_credential_state(cfg, env, creds_pre, pipe_pre)
    if inv_pre.asr_key is not None:
        inv_var, inv_rsn = inv_pre.asr_key
        env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
        print(
            f"error: {inv_var} {inv_rsn}; fix it in {env_path} or your shell environment using plain ASCII characters before running 'once'",
            file=sys.stderr,
        )
        return 1
    if wav_file is None:
        ph_pre = _resolve_placeholder_state(cfg, env, creds_pre, pipe_pre)
        if ph_pre.asr_key:
            env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
            print(
                f"error: {ph_pre.asr_key} in {env_path} still uses a template placeholder; "
                "replace it with your real API key before recording",
                file=sys.stderr,
            )
            return 1
        if not bool(pipe_pre["asr"]["ready"]):
            env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
            print(
                f"error: no Stage 1 ASR API key configured (add 1 speech key in {env_path} "
                "or run 'agent-voice-input doctor')",
                file=sys.stderr,
            )
            return 1

    is_native_linux = sys.platform == "linux" and not is_wsl(env)
    if is_native_linux and not dry_run:
        from .linux_env import detect_linux_session

        sess_once = detect_linux_session(env)
        if sess_once.kind not in ("wayland", "x11"):
            if wav_file is not None:
                print(
                    f"error: native Linux {sess_once.kind} session has no desktop display for clipboard/paste delivery "
                    "(no cloud API call was made).\n"
                    "Fix: pass '--dry-run' to transcribe without desktop delivery "
                    "(e.g. 'agent-voice-input once --file <wav> --dry-run'), "
                    "or run in a local graphical terminal.",
                    file=sys.stderr,
                )
            else:
                print(
                    f"error: native Linux {sess_once.kind} session has no desktop display for live recording/delivery.\n"
                    "Fix: run 'agent-voice-input once' in a local graphical terminal, "
                    "or transcribe a file with 'agent-voice-input once --file <wav> --dry-run'.",
                    file=sys.stderr,
                )
            return 1

    rt_dir = get_runtime_dir(env, create=True)
    plat = (
        None
        if (wav_file is not None and dry_run and (title is not None or is_native_linux))
        else create_platform(cfg, env=env)
    )
    try:
        if plat is None:
            win = ForegroundWindow(0, "", title or "")
        else:
            standalone_probe = getattr(plat, "probe_standalone_foreground_window", None)
            win = standalone_probe() if callable(standalone_probe) else plat.get_foreground_window()
        if wav_file is not None:
            raw_wav: bytes | str | Path = wav_file
            src = audio_source
        else:
            assert plat is not None
            print(
                "Preparing microphone (grant permission if prompted; wait for 'Speak now')...",
                file=sys.stderr,
                flush=True,
            )
            plat.start_recording(rt_dir)
            print(f"Recording {duration:.1f}s — speak now...", file=sys.stderr, flush=True)
            time.sleep(max(0.2, float(duration)))
            raw_wav, src = plat.stop_recording()
            print("Transcribing...", file=sys.stderr, flush=True)
        try:
            res = run_pipeline_once(
                raw_wav, cfg=cfg, platform=plat, origin_window=win, window_title_override=title,
                audio_source=src, dry_run=dry_run, runtime_dir=rt_dir, env=env,
            )
        except Exception as exc:
            creds_err = resolve_credentials(cfg, env)
            saved_p = str(getattr(exc, "_saved_audio_path", "") or "")
            ds_err = str(
                getattr(exc, "_delivery_status", "")
                or ("undelivered_recoverable" if saved_p else "undelivered_unrecoverable")
            )
            err_rec: dict[str, Any] = {
                "id": generate_utterance_id(),
                "ts": format_local_iso_ts(),
                "seq_id": 1,
                "ok": False,
                "audio_source": src,
                "delivery_status": ds_err,
                "error": redact_secrets(str(exc), env, cfg=cfg, extra_secrets=creds_err.all_secret_values()),
            }
            if sk_err := str(getattr(exc, "_skipped_reason", "") or ""):
                err_rec["skipped_reason"] = sk_err
            if pr_err := str(getattr(exc, "_paste_reason", "") or ""):
                err_rec["paste_reason"] = pr_err
            if saved_p:
                err_rec["saved_audio"] = saved_p
                print(
                    f"[agent-voice-input] saved failed audio: {saved_p} (recover via 'agent-voice-input retry')",
                    file=sys.stderr,
                )
            append_diag_record(rt_dir, err_rec)
            raise
        creds_ok = resolve_credentials(cfg, env)
        summary = build_pipeline_summary(
            res.seq_id,
            res,
            dry_run=dry_run,
            redact_fn=lambda s: redact_secrets(s, env, cfg=cfg, extra_secrets=creds_ok.all_secret_values()),
        )
        append_diag_record(rt_dir, summary)
        if not res.ok:
            msg = f"[agent-voice-input] skipped: {res.skipped_reason}"
            if res.skipped_reason == "too_short":
                msg += " (recording too short; speak a short phrase before stopping, or increase --duration)"
            if res.saved_audio:
                msg += f" (saved: {res.saved_audio}; recover via 'agent-voice-input retry')"
            print(msg, file=sys.stderr)
            if res.final_text and not dry_run:
                print(res.final_text)
            return 1
        if res.asr_missed_chunks > 0:
            miss_msg = (
                f"[agent-voice-input] WARN: {res.asr_missed_chunks} voiced audio chunk(s) returned empty ASR"
            )
            if res.saved_audio:
                miss_msg += f" (saved: {res.saved_audio}; recover via 'agent-voice-input retry')"
            print(miss_msg, file=sys.stderr)
        if dry_run and res.asr:
            from .daemon_pipeline import sanitize_model_display

            fb = f" fallback={res.refined.used_fallback}" if (res.refined and res.refined.used_fallback) else ""
            rsn_tag = ""
            if res.refined and (
                (res.refined.used_fallback and res.refined.used_fallback != "single_hop_passthrough")
                or res.refined.warning
            ):
                safe_rsn = _format_safe_refiner_warning(res.refined.warning)
                if safe_rsn:
                    rsn_tag = f" reason={safe_rsn}"
            tok_tag = ""
            if res.refined and res.refined.input_tokens is not None:
                c_tok = res.refined.cached_input_tokens
                if c_tok is not None and res.refined.input_tokens > 0:
                    pct = 100.0 * c_tok / res.refined.input_tokens
                    tok_tag = f" tokens={res.refined.input_tokens}(cached={c_tok},{pct:.0f}%)"
                else:
                    tok_tag = f" tokens={res.refined.input_tokens}"
            if res.refined:
                safe_mod = sanitize_model_display(
                    res.refined.model,
                    redact_fn=lambda s: redact_secrets(
                        s, env, cfg=cfg, extra_secrets=creds_ok.all_secret_values()
                    ),
                )
                r_tag = f"{res.refined.provider}/{safe_mod} {res.refined.latency_ms}ms{fb}{rsn_tag}{tok_tag}"
            else:
                r_tag = "off"
            ch_tag = f" chunks={res.asr_chunks}" if res.asr_chunks > 1 else ""
            print(
                f"[session] {res.session.session_key if res.session else 'none'}\n"
                f"[stage1]  ({res.asr.provider}/{res.asr.model} {res.asr.latency_ms}ms{ch_tag}): {res.asr.text}\n"
                f"[stage2]  ({r_tag}): {res.final_text}",
                file=sys.stderr,
            )
        if res.paste is not None and res.paste.pasted:
            if suppress_stdout_on_paste:
                print(f"[agent-voice-input] pasted ({len(res.final_text)} chars)", file=sys.stderr)
                if force_print:
                    print(res.final_text)
            else:
                print(res.final_text)
        else:
            if suppress_stdout_on_paste and res.paste is not None and res.paste.clipboard:
                print(
                    f"[agent-voice-input] copied to clipboard ({len(res.final_text)} chars; {res.paste.reason})",
                    file=sys.stderr,
                )
            print(res.final_text)
        return 0
    finally:
        if plat is not None:
            plat.close()


def _cmd_once(args: argparse.Namespace, cfg: Config, env: dict[str, str]) -> int:
    return _run_wav_or_live(
        wav_file=args.wav_file,
        audio_source="file",
        duration=args.duration,
        dry_run=args.dry_run,
        title=args.title,
        cfg=cfg,
        env=env,
    )


def _cmd_retry(args: argparse.Namespace, cfg: Config, env: dict[str, str]) -> int:
    from .audio_proc import get_failed_audio_dir, list_failed_audios, resolve_failed_audio
    from .config import get_runtime_dir

    rt_dir = get_runtime_dir(env, create=False)
    if args.list_only:
        items = list_failed_audios(rt_dir)
        if not items:
            print(f"no saved failed recordings in {get_failed_audio_dir(rt_dir)}")
            return 0
        for idx, p in enumerate(items, 1):
            try:
                st = p.stat()
                ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
                kb = max(1, int(round(st.st_size / 1024.0)))
            except OSError:
                ts_str, kb = "-", 0
            print(f"{idx}. [{ts_str}] {p.name} ({kb} KB) -> {p}")
        return 0
    wav_path = resolve_failed_audio(rt_dir, args.target)
    print(f"[agent-voice-input] retrying failed audio: {wav_path}", file=sys.stderr, flush=True)
    return _run_wav_or_live(
        wav_file=wav_path,
        audio_source="retry",
        duration=0.0,
        dry_run=args.dry_run,
        title=args.title,
        cfg=cfg,
        env=env,
        suppress_stdout_on_paste=True,
        force_print=bool(getattr(args, "print_stdout", False)),
    )


def _sanitize_daemon_tmux_env(env: Mapping[str, str]) -> dict[str, str]:
    """Strip ``TMUX`` / ``TMUX_PANE`` from global daemon env while keeping socket discovery hint."""
    out = dict(env)
    out.pop("TMUX_PANE", None)
    if raw_tmux := out.pop("TMUX", "").strip():
        out.setdefault("AGENT_VOICE_INPUT_TMUX_HINT", raw_tmux)
    return out


_CLI_OVERRIDE_FLAGS: tuple[tuple[str, str], ...] = (
    ("--config", "config"),
    ("--hotkey", "hotkey"),
    ("--asr-provider", "asr"),
    ("--asr-model", "asr_model"),
    ("--asr-api", "asr_api"),
    ("--asr-effort", "asr_effort"),
    ("--refiner-provider", "refiner"),
    ("--refiner-model", "refiner_model"),
    ("--refiner-api", "refiner_api"),
    ("--refiner-effort", "effort"),
)


def _trim_log_file_if_needed(
    log_path: Path, max_bytes: int = 1_048_576, keep_bytes: int = 262_144
) -> None:
    """Atomically retain only the tail of a regular log file once it exceeds ``max_bytes``."""
    try:
        st = os.lstat(log_path)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= max_bytes:
            return
        keep = max(0, int(keep_bytes))
        if keep <= 0:
            tail = b""
        else:
            with open(log_path, "rb") as f:
                if st.st_size > keep:
                    f.seek(st.st_size - keep)
                tail = f.read()
            if st.st_size > keep:
                nl = tail.find(b"\n")
                if 0 <= nl < len(tail) - 1:
                    tail = tail[nl + 1 :]
        tmp_path = log_path.parent / f".{log_path.name}.trim.{os.getpid()}.{time.monotonic_ns()}.tmp"
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        closed_by_file = False
        try:
            os.fchmod(fd, 0o600)
            fobj = os.fdopen(fd, "wb")
            closed_by_file = True
            with fobj as tf:
                tf.write(tail)
                tf.flush()
            os.replace(tmp_path, log_path)
        except Exception:
            if not closed_by_file:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    except Exception:
        pass


def _warn_degraded_shim(st: Mapping[str, Any]) -> None:
    if st.get("shim_ok") is False and (se := str(st.get("shim_error") or "").strip()):
        print(
            f"[agent-voice-input] WARN: native hotkey/HUD helper unavailable ({se}); "
            "CLI 'toggle'/'once' remain available.",
            file=sys.stderr,
            flush=True,
        )


def _format_start_missing_key_warning(cfg: Config, env: Mapping[str, str]) -> str:
    from .config import default_env_file_candidates
    from .hotwords import resolve_personal_hotwords_path

    has_cfg_or_env = bool(cfg.config_path) or any(
        p.is_file()
        for p in default_env_file_candidates(env, config_path=cfg.config_path or None)
    )
    env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
    if not has_cfg_or_env:
        hw_path = resolve_personal_hotwords_path(env)
        hw_note = (
            " (also creates starter hotwords/personal.txt)"
            if (hw_path is not None and not hw_path.exists())
            else ""
        )
        return (
            f"no Stage 1 ASR key configured; run 'agent-voice-input init'{hw_note}, "
            f"add a key in {env_path}, then run 'agent-voice-input restart'"
        )
    return (
        f"no Stage 1 ASR key configured; add a key in {env_path}, "
        "then run 'agent-voice-input restart'"
    )


def _format_start_hotkey_row(
    cfg: Config,
    *,
    hotkey_ready: bool = True,
    warming_up: bool = False,
    linux_hotkey: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    if not hotkey_ready:
        if warming_up:
            return None
        return (
            "Hotkey",
            "unavailable (fix warning above, then run 'agent-voice-input restart')",
        )
    if isinstance(linux_hotkey, Mapping):
        toggle_key = str(linux_hotkey.get("key") or "").strip()
        cancel_key = str(linux_hotkey.get("cancel_key") or "").strip()
        desktop = str(linux_hotkey.get("desktop") or "").strip()
        if linux_hotkey.get("query_failed"):
            return (
                "Hotkey",
                "status query failed (run 'agent-voice-input hotkey status' to inspect, or trigger via 'agent-voice-input toggle')",
            )
        if linux_hotkey.get("configured") and toggle_key:
            cancel_part = f" ({cancel_key} to cancel)" if cancel_key else ""
            if linux_hotkey.get("command_valid") is False:
                return (
                    "Hotkey",
                    f"{toggle_key}{cancel_part} — command invalid (run 'agent-voice-input hotkey setup' to repair)",
                )
            return ("Hotkey", f"press {toggle_key} to start/stop{cancel_part}")
        if linux_hotkey.get("manual_required") or desktop not in ("gnome", "kde"):
            return (
                "Hotkey",
                "bind a desktop shortcut to 'agent-voice-input toggle' (run 'agent-voice-input hotkey status' for commands)",
            )
        return (
            "Hotkey",
            "not configured (run 'agent-voice-input hotkey setup' to register a desktop shortcut, or trigger via 'agent-voice-input toggle')",
        )
    hotkey = (cfg.hotkey.key or "RControl").strip() or "RControl"
    mode = (cfg.hotkey.trigger_mode or "tap_toggle").strip().lower()
    if mode == "ptt":
        return (
            "Hotkey",
            f"hold {hotkey} to speak, release to transcribe (press another key to cancel)",
        )
    hc_ms = cfg.hotkey.effective_hold_cancel_ms()
    if hc_ms > 0:
        sec_str = f"{round(hc_ms / 1000.0, 2):g}s"
        return ("Hotkey", f"tap {hotkey} to start/stop (hold {sec_str} to cancel)")
    return ("Hotkey", f"tap {hotkey} to start/stop")


def _format_start_readiness_row(
    cfg: Config,
    *,
    asr_ready: bool,
    hotkey_ready: bool = True,
    warming_up: bool = False,
) -> tuple[str, str] | None:
    if not asr_ready:
        return (
            "Warning",
            "no Stage 1 ASR key configured; run 'agent-voice-input doctor' before dictating",
        )
    return _format_start_hotkey_row(cfg, hotkey_ready=hotkey_ready, warming_up=warming_up)


def _build_daemon_child_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    src_root = Path(__file__).resolve().parents[1]
    child_env = _sanitize_daemon_tmux_env(os.environ if base_env is None else base_env)
    if (src_root / "agent_voice_input").is_dir():
        prev_pp = child_env.get("PYTHONPATH", "")
        child_env["PYTHONPATH"] = f"{src_root}{os.pathsep}{prev_pp}" if prev_pp else str(src_root)
    return child_env


@dataclasses.dataclass(frozen=True)
class _MacosGuiPreflight:
    checked: bool = False
    shim_bin: Any = None
    compile_err: str = ""
    sc_ok: bool = False
    sc_json: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    sc_err: str = ""
    blocked_non_gui: bool = False
    block_error: str = ""


def _macos_gui_preflight(
    cfg: Config | None,
    env: Mapping[str, str],
    child_env: Mapping[str, str],
) -> _MacosGuiPreflight:
    """Compile mac_shim and run self-check once so ``restart`` and ``start`` share the exact result."""
    if sys.platform != "darwin" or cfg is None:
        return _MacosGuiPreflight(checked=False)
    from .platform_macos import compile_mac_shim, run_mac_shim_self_check

    shim_bin, pre_err = compile_mac_shim(env=env, cfg=cfg, announce=True)
    if shim_bin is None:
        return _MacosGuiPreflight(
            checked=True,
            shim_bin=None,
            compile_err=str(pre_err or ""),
        )
    sc_ok, sc_json, sc_err = run_mac_shim_self_check(shim_bin, dict(child_env), cfg=cfg)
    aud_st = sc_json.get("audio_status") if (sc_ok and isinstance(sc_json, Mapping)) else None
    allow_non_gui = str(
        env.get("AGENT_VOICE_INPUT_ALLOW_NON_GUI_START")
        or child_env.get("AGENT_VOICE_INPUT_ALLOW_NON_GUI_START")
        or ""
    ).strip().lower() in ("1", "true", "yes")
    blocked = bool(
        sc_ok
        and isinstance(aud_st, Mapping)
        and aud_st.get("has_graphic_session") is False
        and not allow_non_gui
    )
    block_error = (
        "error: refusing to start/restart daemon from a macOS non-GUI/SSH session "
        "(has_graphic_session=false); daemons launched outside a local GUI session "
        "cannot capture real microphone audio under macOS TCC.\n"
        "Fix: open a new non-tmux local macOS GUI terminal window (e.g. Ghostty / iTerm2 / Terminal.app) "
        "and run 'agent-voice-input start' (or 'agent-voice-input restart')."
        if blocked
        else ""
    )
    return _MacosGuiPreflight(
        checked=True,
        shim_bin=shim_bin,
        compile_err=str(pre_err or ""),
        sc_ok=bool(sc_ok),
        sc_json=sc_json if isinstance(sc_json, Mapping) else {},
        sc_err=str(sc_err or ""),
        blocked_non_gui=blocked,
        block_error=block_error,
    )


def _cmd_start(
    args: argparse.Namespace,
    env: dict[str, str],
    *,
    cfg: Config | None = None,
    restarted_from_pid: int | None = None,
    ping_transport: HttpTransport | None = None,
    macos_preflight: _MacosGuiPreflight | None = None,
) -> int:
    from .config import (
        compute_config_signature,
        ensure_secure_dir,
        explain_pipeline_selection,
        format_archive_summary,
        get_runtime_dir,
        redact_secrets,
        resolve_config_source_path,
        resolve_credentials,
    )
    from .control_ipc import (
        DIAG_FILENAME,
        _LEGACY_DIAG_FILENAME,
        describe_daemon_drift,
        probe_daemon_status,
        send_control_command,
    )
    from .diagnose import read_redacted_log_tail
    from .platform_macos import classify_macos_mic_permission

    rt_dir_probe = get_runtime_dir(env, create=False)
    if os.path.lexists(rt_dir_probe):
        ensure_secure_dir(rt_dir_probe)
    passed_flags = [f for f, attr in _CLI_OVERRIDE_FLAGS if getattr(args, attr, None)]
    has_overrides = bool(passed_flags)
    creds: ProviderCredentials | None = None
    pipe_info: dict[str, Any] | None = None
    asr_ready: bool | None = None
    ph_state = _PlaceholderState(hits=(), keys=frozenset(), asr_key=None, refiner_key=None)
    inv_state = _InvalidCredState(asr_key=None, refiner_key=None)
    if cfg is not None:
        creds = resolve_credentials(cfg, env)
        pipe_info = explain_pipeline_selection(cfg, creds, env)
        ph_state = _resolve_placeholder_state(cfg, env, creds, pipe_info)
        inv_state = _resolve_invalid_credential_state(cfg, env, creds, pipe_info)
        if ph_state.asr_key or inv_state.asr_key:
            pipe_info["asr"]["ready"] = False
        if ph_state.refiner_key or inv_state.refiner_key:
            pipe_info["refiner"]["ready"] = False
        asr_ready = bool(pipe_info["asr"]["ready"])
    st = probe_daemon_status(rt_dir_probe, timeout_sec=1.0) if rt_dir_probe.is_dir() else {"ok": False, "state": "stopped"}
    if st.get("ok"):
        _warn_degraded_shim(st)
        cfg_arg_for_sig = getattr(args, "config", None) or (cfg.config_path if cfg is not None and cfg.config_path else None)
        cur_cfg_sig = compute_config_signature(cfg_arg_for_sig, env)
        cur_cfg_path = resolve_config_source_path(cfg_arg_for_sig, env)
        drift = describe_daemon_drift(
            st,
            current_config_sig=cur_cfg_sig,
            current_config_path=cur_cfg_path,
        )
        reasons: list[str] = [drift["reason"]] if drift["drifted"] and drift["reason"] else []
        has_config_drift = bool(drift["config_drift"])
        if has_config_drift and drift["config_drift_reason"]:
            reasons.append(drift["config_drift_reason"])
        run_pipe = st.get("pipeline")
        run_asr = run_pipe.get("asr") if isinstance(run_pipe, Mapping) else None
        if not has_config_drift and asr_ready is True and isinstance(run_asr, Mapping) and run_asr.get("ready") is False:
            has_config_drift = True
            reasons.append("running daemon has no Stage 1 ASR key loaded")
        if passed_flags:
            if len(passed_flags) == 1:
                reasons.append(f"new CLI flag passed ({passed_flags[0]})")
            elif len(passed_flags) == 2:
                reasons.append(f"new CLI flags passed ({', '.join(passed_flags)})")
            else:
                reasons.append(f"new CLI flags passed ({len(passed_flags)} overrides)")
        print(_kv_line("Daemon", f"already running (pid={st.get('pid')}, {st.get('state')})"))
        if reasons:
            print(_kv_line("Notice", "; ".join(reasons)))
        shown_pipe: Mapping[str, Any] | None = None
        if isinstance(run_pipe, Mapping) and run_pipe:
            shown_pipe = run_pipe
            for row in _format_pipeline_rows(run_pipe):
                print(row)
        elif pipe_info is not None and not has_overrides:
            shown_pipe = pipe_info
            for row in _format_pipeline_rows(pipe_info, cfg=cfg, creds=creds):
                print(row)
        running_arch = st.get("archive")
        if isinstance(running_arch, Mapping):
            print(_kv_line("Archive", format_archive_summary(running_arch)))
        elif cfg is not None:
            print(_kv_line("Archive", format_archive_summary(cfg.archive)))
        if agy_tip := _format_agy_opt_in_tip(shown_pipe, cfg=cfg, env=env):
            print(_kv_line("Tip", agy_tip))
        cfg_flag = _format_cli_config_flag(getattr(args, "config", None), env)
        if has_config_drift and sys.platform == "darwin":
            next_msg = f"run 'agent-voice-input restart{cfg_flag}' (from a local macOS GUI terminal) to apply changes"
        elif reasons:
            next_msg = f"run 'agent-voice-input restart{cfg_flag}' to apply changes"
        else:
            next_msg = f"run 'agent-voice-input restart{cfg_flag}' to reload config"
        print(_kv_line("Next", next_msg))
        return 0
    if st.get("state") == "unresponsive":
        cfg_flag = _format_cli_config_flag(getattr(args, "config", None), env)
        err_note = redact_secrets(
            str(st.get("error") or "control socket temporarily unresponsive"),
            env,
            cfg=cfg,
        )
        print(_kv_line("Daemon", f"already running (pid={st.get('pid') or '-'}, unresponsive)"))
        print(_kv_line("Detail", err_note))
        print(_kv_line("Next", f"run 'agent-voice-input diagnose' or 'agent-voice-input restart{cfg_flag}'"))
        return 0
    if st.get("state") == "error":
        err_note = redact_secrets(
            str(st.get("error") or "control socket error"),
            env,
            cfg=cfg,
        )
        print(
            f"error: cannot verify daemon state in {rt_dir_probe}: {err_note}",
            file=sys.stderr,
        )
        return 1
    if linux_err := _linux_desktop_preflight(env):
        print(linux_err, file=sys.stderr, flush=True)
        return 1
    rt_dir = get_runtime_dir(env, create=True)
    child_env = _build_daemon_child_env(os.environ)
    from .audio_proc import resolve_ffmpeg_bin

    try:
        ff_found = resolve_ffmpeg_bin(env=env)
    except Exception:
        ff_found = ""
    ff_install = "brew install ffmpeg" if sys.platform == "darwin" else "sudo apt install ffmpeg"
    if not ff_found:
        print(
            f"[agent-voice-input] WARN: ffmpeg not found (required for audio capture/conversion); install via: {ff_install}",
            file=sys.stderr,
            flush=True,
        )
    warned_shim = False
    macos_mic_warn = ""
    macos_ssh_note = ""
    if sys.platform == "darwin" and _is_desktop_ide_integrated_terminal(env):
        print(
            "[agent-voice-input] WARN: starting daemon from a desktop IDE integrated terminal; "
            "macOS TCC permissions (Microphone/Accessibility) will bind to the IDE instead of your standalone "
            "GUI terminal. For best reliability, run 'agent-voice-input restart' in a standalone local GUI terminal "
            "(e.g. Ghostty / Terminal.app).",
            file=sys.stderr,
            flush=True,
        )
    if sandbox_var := _detect_sandbox_env(env):
        print(
            f"[agent-voice-input] WARN: coding-agent sandbox detected ({sandbox_var}); "
            "a daemon started inside a sandbox may lose outbound network access or macOS TCC attribution. "
            "If dictation fails or times out, run 'agent-voice-input restart' in your normal local terminal.",
            file=sys.stderr,
            flush=True,
        )
    if sys.platform == "darwin" and cfg is not None:
        pf = (
            macos_preflight
            if (macos_preflight is not None and macos_preflight.checked)
            else _macos_gui_preflight(cfg, env, child_env)
        )
        if pf.blocked_non_gui:
            print(pf.block_error, file=sys.stderr, flush=True)
            return 1
        shim_bin, pre_err = pf.shim_bin, pf.compile_err
        if shim_bin is None:
            if pre_err:
                warned_shim = True
                print(
                    f"[agent-voice-input] WARN: native hotkey/HUD helper unavailable ({pre_err}); "
                    "daemon will start in CLI-only mode ('toggle'/'once').",
                    file=sys.stderr,
                    flush=True,
                )
            ssh_env = (
                {**child_env, **{k: env[k] for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY") if k in env}}
            )
            if (ssh_warn := classify_macos_mic_permission({"mic_auth": "not_determined"}, ssh_env)) is not None:
                macos_mic_warn = redact_secrets(str(ssh_warn), env, cfg=cfg)
                print(
                    f"[agent-voice-input] WARN: {macos_mic_warn}",
                    file=sys.stderr,
                    flush=True,
                )
        else:
            sc_ok, sc_json = pf.sc_ok, pf.sc_json
            if sc_ok:
                aud_st = sc_json.get("audio_status")
                perm_env = (
                    {**child_env, **{k: env[k] for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY") if k in env}}
                )
                if (
                    isinstance(aud_st, Mapping)
                    and (perm_err := classify_macos_mic_permission(aud_st, perm_env)) is not None
                ):
                    macos_mic_warn = redact_secrets(str(perm_err), env, cfg=cfg)
                    print(
                        f"[agent-voice-input] WARN: {macos_mic_warn}",
                        file=sys.stderr,
                        flush=True,
                    )
                elif isinstance(aud_st, Mapping) and str(aud_st.get("mic_auth") or "").strip().lower() == "authorized":
                    has_ssh_env = any(
                        str(perm_env.get(k) or "").strip() for k in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
                    )
                    has_remote_session = (
                        aud_st.get("has_graphic_session") is False
                        or aud_st.get("is_remote_session") is True
                    )
                    if has_remote_session or has_ssh_env:
                        ssh_label = (
                            "remote/SSH shell detected"
                            if has_remote_session
                            else "SSH environment variable detected"
                        )
                        macos_ssh_note = (
                            f"{ssh_label}; if microphone records silence, "
                            "run 'agent-voice-input restart' from a local macOS GUI terminal"
                        )
                if (
                    sc_json.get("ax_trusted") is False
                    and cfg.hotkey.scope != "terminals"
                ):
                    print(
                        "[agent-voice-input] Tip: macOS Accessibility is not granted for the terminal starting "
                        "the daemon (Ghostty/tmux direct delivery works; grant Accessibility to this terminal "
                        'for auto-paste in other apps: open "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility")',
                        file=sys.stderr,
                        flush=True,
                    )
    cmd = [
        sys.executable,
        "-m",
        "agent_voice_input.cli",
        "daemon",
        *(
            x
            for f, attr in _CLI_OVERRIDE_FLAGS
            if (v := getattr(args, attr, None))
            for x in (f, v)
        ),
    ]
    log_path = rt_dir / "daemon.log"
    _trim_log_file_if_needed(log_path)
    try:
        st_before = os.lstat(log_path)
        start_offset = st_before.st_size if stat.S_ISREG(st_before.st_mode) else 0
    except OSError:
        start_offset = 0
    fd = os.open(str(log_path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log_f:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            env=child_env,
            start_new_session=True,
        )
    from .platform_wsl import (
        WSL_COLD_START_PROGRESS_MSG,
        WSL_SHIM_COLD_TIMEOUT_SEC,
        _WSL_SLOW_START_NOTICE_SEC,
        is_wsl,
    )

    is_wsl_host = sys.platform != "darwin" and is_wsl(env)
    start_wait_sec = WSL_SHIM_COLD_TIMEOUT_SEC if is_wsl_host else MACOS_START_WAIT_SEC
    start_t0 = time.monotonic()
    deadline = start_t0 + start_wait_sec
    wsl_progress_announced = False
    while (now := time.monotonic()) < deadline:
        if proc.poll() is not None:
            print(f"daemon exited early (rc={proc.returncode}); check {log_path}", file=sys.stderr)
            if diag := read_redacted_log_tail(log_path, start_offset, env, cfg=cfg):
                print(diag, file=sys.stderr)
            return 1
        if (
            is_wsl_host
            and not wsl_progress_announced
            and (now - start_t0) >= _WSL_SLOW_START_NOTICE_SEC
        ):
            wsl_progress_announced = True
            print(WSL_COLD_START_PROGRESS_MSG, file=sys.stderr, flush=True)
        try:
            if (st := send_control_command(rt_dir, {"cmd": "status"}, timeout_sec=0.5)).get("ok"):
                if not warned_shim:
                    _warn_degraded_shim(st)
                new_pid = st.get("pid")
                if restarted_from_pid is not None and restarted_from_pid > 0:
                    print(_kv_line("Daemon", f"restarted (pid={restarted_from_pid} -> {new_pid})"))
                else:
                    print(_kv_line("Daemon", f"started (pid={new_pid})"))
                for row in _format_pipeline_rows(pipe_info, cfg=cfg, creds=creds):
                    print(row)
                started_arch = st.get("archive")
                if isinstance(started_arch, Mapping):
                    print(_kv_line("Archive", format_archive_summary(started_arch)))
                elif cfg is not None:
                    print(_kv_line("Archive", format_archive_summary(cfg.archive)))
                if not ff_found:
                    print(
                        _kv_line(
                            "Warning",
                            f"ffmpeg not found (required for audio capture); install via '{ff_install}' then run 'agent-voice-input restart'",
                        )
                    )
                if macos_mic_warn:
                    print(_kv_line("Warning", macos_mic_warn))
                elif macos_ssh_note:
                    print(_kv_line("Note", macos_ssh_note))
                if cfg is not None and asr_ready is not None:
                    hotkey_ok = st.get("shim_ok") is True
                    if not asr_ready:
                        if ph_state.asr_key:
                            env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                            print(
                                _kv_line(
                                    "Warning",
                                    f"{ph_state.asr_key} in {env_path} still uses a template placeholder; "
                                    "replace it with your real API key, then run 'agent-voice-input restart'",
                                )
                            )
                        elif inv_state.asr_key is not None:
                            inv_var, inv_rsn = inv_state.asr_key
                            env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                            print(
                                _kv_line(
                                    "Warning",
                                    f"{inv_var} {inv_rsn}; fix it in {env_path} or your shell environment with plain ASCII characters, "
                                    "then run 'agent-voice-input restart'",
                                )
                            )
                        else:
                            print(_kv_line("Warning", _format_start_missing_key_warning(cfg, env)))
                    if ph_state.refiner_key and ph_state.refiner_key != ph_state.asr_key:
                        env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                        print(
                            _kv_line(
                                "Warning",
                                f"{ph_state.refiner_key} in {env_path} still uses a template placeholder (Stage 2 refiner); "
                                "replace it with your real API key, then run 'agent-voice-input restart'",
                            )
                        )
                    elif inv_state.refiner_key is not None and (
                        inv_state.asr_key is None or inv_state.refiner_key[0] != inv_state.asr_key[0]
                    ):
                        inv_var, inv_rsn = inv_state.refiner_key
                        env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                        print(
                            _kv_line(
                                "Warning",
                                f"{inv_var} {inv_rsn} (Stage 2 refiner); fix it in {env_path} or your shell environment, "
                                "then run 'agent-voice-input restart'",
                            )
                        )
                    linux_hk: Mapping[str, Any] | None = None
                    if sys.platform == "linux" and not is_wsl_host:
                        live_hk = st.get("hotkey")
                        if (
                            isinstance(live_hk, Mapping)
                            and live_hk.get("backend") == "linux_desktop"
                            and live_hk.get("live_queried") is not False
                        ):
                            linux_hk = live_hk
                        else:
                            from .linux_hotkeys import describe_linux_hotkey_status

                            hk_scope = (
                                str(live_hk.get("scope") or "").strip().lower()
                                if isinstance(live_hk, Mapping)
                                else ""
                            ) or cfg.hotkey.scope
                            linux_hk = describe_linux_hotkey_status(env, scope=hk_scope)
                    if hk_row := _format_start_hotkey_row(
                        cfg, hotkey_ready=hotkey_ok, linux_hotkey=linux_hk
                    ):
                        print(_kv_line(hk_row[0], hk_row[1]))
                    if (
                        asr_ready
                        and hotkey_ok
                        and ff_found
                        and not macos_mic_warn
                        and not (rt_dir / DIAG_FILENAME).exists()
                        and not (rt_dir / _LEGACY_DIAG_FILENAME).exists()
                    ):
                        if linux_hk is not None:
                            tkey = str(linux_hk.get("key") or "").strip()
                            if linux_hk.get("query_failed"):
                                tip_msg = "run 'agent-voice-input hotkey status' to check desktop shortcuts, or trigger via 'agent-voice-input toggle'"
                            elif linux_hk.get("configured") and tkey and linux_hk.get("command_valid") is False:
                                tip_msg = "run 'agent-voice-input hotkey setup' to repair the desktop shortcut command, or run 'agent-voice-input toggle'"
                            elif linux_hk.get("configured") and tkey:
                                tip_msg = f"press {tkey} to test live, or run 'agent-voice-input once --duration 4 --dry-run'"
                            elif linux_hk.get("desktop") in ("gnome", "kde"):
                                tip_msg = "run 'agent-voice-input hotkey setup' to register a desktop shortcut, or run 'agent-voice-input toggle'"
                            else:
                                tip_msg = "trigger via your desktop shortcut or 'agent-voice-input toggle', or run 'agent-voice-input once --duration 4 --dry-run'"
                            print(_kv_line("Tip", tip_msg))
                        else:
                            hk = (cfg.hotkey.key or "RControl").strip() or "RControl"
                            verb = (
                                "hold"
                                if (cfg.hotkey.trigger_mode or "tap_toggle").strip().lower() == "ptt"
                                else "tap"
                            )
                            print(
                                _kv_line(
                                    "Tip",
                                    f"{verb} {hk} to test live, or run 'agent-voice-input once --duration 4 --dry-run'",
                                )
                            )
                for tip_line in _format_integrate_tip_lines(env):
                    print(tip_line)
                if agy_tip := _format_agy_opt_in_tip(pipe_info, cfg=cfg, env=env):
                    print(_kv_line("Tip", agy_tip))
                if cfg is not None and creds is not None and pipe_info is not None:
                    try:
                        for lbl, val in _run_startup_preflight_ping(
                            cfg=cfg,
                            creds=creds,
                            env=env,
                            pipe_info=pipe_info,
                            transport=ping_transport,
                            timeout_sec=STARTUP_PREFLIGHT_TIMEOUT_SEC,
                        ):
                            print(_kv_line(lbl, val))
                    except Exception:
                        pass
                return 0
        except Exception:
            time.sleep(0.15)
    if restarted_from_pid is not None and restarted_from_pid > 0:
        print(
            _kv_line(
                "Daemon",
                f"restarting (pid={restarted_from_pid} -> {proc.pid}, socket warming up)",
            )
        )
    else:
        print(_kv_line("Daemon", f"starting (pid={proc.pid}, socket warming up)"))
    for row in _format_pipeline_rows(pipe_info, cfg=cfg, creds=creds):
        print(row)
    if cfg is not None:
        print(_kv_line("Archive", format_archive_summary(cfg.archive)))
    if not ff_found:
        print(
            _kv_line(
                "Warning",
                f"ffmpeg not found (required for audio capture); install via '{ff_install}' then run 'agent-voice-input restart'",
            )
        )
    if macos_mic_warn:
        print(_kv_line("Warning", macos_mic_warn))
    elif macos_ssh_note:
        print(_kv_line("Note", macos_ssh_note))
    if cfg is not None and asr_ready is not None:
        if not asr_ready:
            if ph_state.asr_key:
                env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                print(
                    _kv_line(
                        "Warning",
                        f"{ph_state.asr_key} in {env_path} still uses a template placeholder; "
                        "replace it with your real API key, then run 'agent-voice-input restart'",
                    )
                )
            elif inv_state.asr_key is not None:
                inv_var, inv_rsn = inv_state.asr_key
                env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
                print(
                    _kv_line(
                        "Warning",
                        f"{inv_var} {inv_rsn}; fix it in {env_path} or your shell environment with plain ASCII characters, "
                        "then run 'agent-voice-input restart'",
                    )
                )
            else:
                print(_kv_line("Warning", _format_start_missing_key_warning(cfg, env)))
        if hk_row := _format_start_hotkey_row(cfg, hotkey_ready=False, warming_up=True):
            print(_kv_line(hk_row[0], hk_row[1]))
    if agy_tip := _format_agy_opt_in_tip(pipe_info, cfg=cfg, env=env):
        print(_kv_line("Tip", agy_tip))
    return 0


def _try_open_daemon_lock_fd(rt_dir: Path, *, create: bool = False) -> int | None:
    lock_file = rt_dir / "daemon.lock"
    flags = (
        os.O_RDWR
        | (os.O_CREAT if create else 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(str(lock_file), flags, 0o600)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            return None
        if create:
            os.fchmod(fd, 0o600)
        os.set_inheritable(fd, False)
        return fd
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _wait_daemon_lock_free(rt_dir: Path, timeout_sec: float = 6.0) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    while True:
        if not (rt_dir / "daemon.lock").exists():
            return True
        fd = _try_open_daemon_lock_fd(rt_dir, create=False)
        if fd is None:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno not in (
                errno.EACCES,
                errno.EAGAIN,
                errno.EWOULDBLOCK,
            ):
                return False
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            return True
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _read_pid_file(pid_file: Path) -> int:
    try:
        val = int(pid_file.read_text(encoding="utf-8").strip()) if pid_file.is_file() else 0
        return val if val > 0 else 0
    except (OSError, ValueError):
        return 0


def _probe_pid_liveness(pid: int) -> str:
    """Return ``'gone'``, ``'alive'``, or ``'perm'`` via zero-signal ``os.kill(pid, 0)``."""
    if pid <= 0:
        return "gone"
    try:
        os.kill(pid, 0)
        return "alive"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "perm"
    except OSError:
        return "gone"


def _read_process_cmdline(pid: int) -> list[str] | None:
    """Best-effort read of argv tokens for ``pid`` (Linux ``/proc`` or POSIX ``ps``)."""
    if pid <= 0:
        return None
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    try:
        if proc_cmdline.is_file():
            raw = proc_cmdline.read_bytes()
            if raw:
                return [tok.decode("utf-8", errors="replace") for tok in raw.split(b"\x00") if tok]
    except OSError:
        pass
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    line = (proc.stdout or "").strip()
    if not line:
        return None
    try:
        return shlex.split(line)
    except ValueError:
        return line.split()


def _is_avi_daemon_pid(pid: int) -> bool | None:
    """Return True if ``pid`` is confirmed to be an ``agent-voice-input daemon`` process."""
    if pid <= 0 or pid == os.getpid():
        return False
    tokens = _read_process_cmdline(pid)
    if not tokens:
        return None
    has_avi = any("agent-voice-input" in t or "agent_voice_input" in t for t in tokens)
    has_daemon = any(t == "daemon" for t in tokens)
    return bool(has_avi and has_daemon)


def _resolve_daemon_target_pid(rt_dir: Path) -> int:
    from .control_ipc import _inspect_daemon_lock_holder

    if rt_dir.is_dir():
        locked, holder_pid = _inspect_daemon_lock_holder(rt_dir)
        if locked and holder_pid is not None and holder_pid > 0:
            return holder_pid
    return _read_pid_file(rt_dir / "daemon.pid")


def _try_claim_daemon_lock(rt_dir: Path, deadline: float) -> int | None:
    while True:
        lfd = _try_open_daemon_lock_fd(rt_dir, create=True)
        if lfd is None:
            return None
        try:
            fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lfd
        except (BlockingIOError, OSError) as exc:
            try:
                os.close(lfd)
            except OSError:
                pass
            if isinstance(exc, OSError) and exc.errno not in (
                errno.EACCES,
                errno.EAGAIN,
                errno.EWOULDBLOCK,
            ):
                return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)


def _cmd_stop(
    env: dict[str, str],
    *,
    quiet: bool = False,
    graceful_timeout_sec: float = DAEMON_STOP_GRACEFUL_TIMEOUT_SEC,
    term_timeout_sec: float = DAEMON_STOP_TERM_TIMEOUT_SEC,
) -> int:
    from .config import get_runtime_dir
    from .control_ipc import _inspect_daemon_lock_holder, send_control_command

    rt_dir = get_runtime_dir(env, create=False)
    pid_file = rt_dir / "daemon.pid"
    # Resolves unique lock-holder PID from daemon.lock first, falling back to daemon.pid.
    pid = _resolve_daemon_target_pid(rt_dir)

    shutdown_sent = False
    pid_mismatch_actual: int | None = None
    if pid > 0:
        try:
            resp = send_control_command(
                rt_dir, {"cmd": "shutdown", "expected_pid": pid}, timeout_sec=1.5
            )
            if isinstance(resp, Mapping) and resp.get("ok") is False:
                if str(resp.get("error") or "") == "pid_mismatch":
                    raw_actual = resp.get("pid")
                    pid_mismatch_actual = (
                        raw_actual
                        if (
                            isinstance(raw_actual, int)
                            and not isinstance(raw_actual, bool)
                            and raw_actual > 0
                        )
                        else 0
                    )
            else:
                shutdown_sent = True
        except Exception:
            pass

    if pid_mismatch_actual is not None:
        actual_note = f"pid={pid_mismatch_actual}" if pid_mismatch_actual > 0 else "unknown pid"
        print(
            f"error: daemon instance in {rt_dir} changed before shutdown ({actual_note}, initial pid={pid}); "
            "refusing to stop the new daemon instance",
            file=sys.stderr,
        )
        return 1

    lock_confirmed_free = not rt_dir.is_dir()
    sigterm_sent = False
    lock_owner_changed = False
    lock_holder_for_err: int | None = None
    lfd: int | None = None

    if rt_dir.is_dir():
        # Phase 1: wait for graceful shutdown (or probe lock immediately if IPC failed)
        graceful_dl = time.monotonic() + (max(0.0, float(graceful_timeout_sec)) if shutdown_sent else 0.0)
        lfd = _try_claim_daemon_lock(rt_dir, graceful_dl)
        if lfd is not None:
            lock_confirmed_free = True
        else:
            # Phase 2: escalate to SIGTERM only if initial target pid > 0 was known and
            # daemon.lock is still confirmed held by that exact same pid.
            locked_now, holder_pid = _inspect_daemon_lock_holder(rt_dir)
            if pid > 0 and locked_now and holder_pid == pid:
                if _probe_pid_liveness(pid) == "alive" and _is_avi_daemon_pid(pid) is True:
                    try:
                        os.kill(pid, signal.SIGTERM)
                        sigterm_sent = True
                    except ProcessLookupError:
                        pass
                    except OSError:
                        pass
                term_dl = time.monotonic() + max(0.0, float(term_timeout_sec))
                lfd = _try_claim_daemon_lock(rt_dir, term_dl)
                if lfd is not None:
                    lock_confirmed_free = True
            elif not locked_now:
                lfd = _try_claim_daemon_lock(rt_dir, time.monotonic())
                if lfd is not None:
                    lock_confirmed_free = True
            else:
                lock_owner_changed = True
                lock_holder_for_err = holder_pid

        if lfd is not None:
            try:
                cur_pid = _read_pid_file(pid_file)
                cur_liveness = _probe_pid_liveness(cur_pid)
                init_liveness = _probe_pid_liveness(pid)
                if init_liveness != "perm" and cur_liveness != "perm":
                    for stale in (pid_file, rt_dir / "control.sock"):
                        try:
                            stale.unlink(missing_ok=True)
                        except OSError:
                            pass
            finally:
                try:
                    fcntl.flock(lfd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(lfd)
                except OSError:
                    pass

    pid_liveness = _probe_pid_liveness(pid)
    still_avi_alive = pid_liveness == "alive" and _is_avi_daemon_pid(pid) is True
    if lock_confirmed_free and pid > 0 and still_avi_alive:
        # Daemon releases daemon.lock inside close() just before Python finishes
        # interpreter teardown; allow a short bounded exit grace window.
        exit_dl = time.monotonic() + 2.0
        while time.monotonic() < exit_dl:
            time.sleep(0.02)
            pid_liveness = _probe_pid_liveness(pid)
            still_avi_alive = pid_liveness == "alive" and _is_avi_daemon_pid(pid) is True
            if not still_avi_alive:
                break
    if not lock_confirmed_free or still_avi_alive or (not shutdown_sent and pid_liveness == "perm"):
        if lock_owner_changed:
            holder_note = (
                f"pid={lock_holder_for_err}"
                if (lock_holder_for_err is not None and lock_holder_for_err > 0)
                else "unknown pid"
            )
            if pid > 0:
                print(
                    f"error: daemon.lock in {rt_dir} changed hands ({holder_note}, initial pid={pid}); "
                    "refusing to send SIGTERM to the new daemon instance",
                    file=sys.stderr,
                )
            else:
                print(
                    f"error: daemon.lock in {rt_dir} is held by a concurrently started instance ({holder_note}) "
                    "with no initial target pid; refusing to send SIGTERM",
                    file=sys.stderr,
                )
        else:
            pid_note = f" (pid={pid})" if pid > 0 else ""
            print(
                f"error: could not confirm daemon stop in {rt_dir}{pid_note}; "
                "daemon.lock is still held or daemon process is still running",
                file=sys.stderr,
            )
        return 1
    if not quiet:
        if (shutdown_sent or sigterm_sent) and pid > 0:
            via = ", via SIGTERM" if sigterm_sent else ""
            print(_kv_line("Daemon", f"stopped (pid={pid}{via})"))
        elif shutdown_sent or sigterm_sent:
            print(_kv_line("Daemon", "stopped"))
        else:
            print(_kv_line("Daemon", "stopped (not running)"))
    return 0


def _hotword_selection_report(
    table: Any,
    asr_info: Mapping[str, Any],
    refiner_info: Mapping[str, Any],
    *,
    asr_base_url: str,
) -> dict[str, Any]:
    """Compute Stage 1 (general 100% + agent 70%/30% sim) & Stage 2 selection shared by list/add/check."""
    from .hotwords import (
        _normalize_stage1_candidate,
        budget_hotwords_for_provider,
        budget_stage2_hotwords,
        dedupe_hotwords_ci,
        order_stage2_entries,
        project_stage1_hotwords,
        resolve_hotwords_quota_spec,
        summarize_stage2_hotwords_budget,
    )
    from .llm_common import AsrContext

    eff_asr = str(asr_info["provider"])
    eff_asr_model = str(asr_info["model"])
    eff_asr_api = str(asr_info["api"])
    asr_is_single_hop = bool(asr_info.get("single_hop", False))

    ordered_entries = order_stage2_entries(table.entries)
    stage1_terms = table.stage1_terms

    ctx_general = AsrContext(
        mode="general",
        personal_hotwords=stage1_terms,
        hotwords_bucketed=True,
    )
    active_general = project_stage1_hotwords(
        ctx_general,
        eff_asr,
        model=eff_asr_model,
        api=eff_asr_api,
        base_url=asr_base_url,
    )
    spec = resolve_hotwords_quota_spec(
        eff_asr,
        model=eff_asr_model,
        api=eff_asr_api,
        base_url=asr_base_url,
    )
    dyn_reserve = 0 if spec.max_terms < 3 else (spec.max_terms * 3 + 9) // 10
    p_term_cap = max(0, spec.max_terms - dyn_reserve)
    p_char_cap = int(spec.max_chars * 0.70) if spec.max_chars is not None else None
    active_agent_sim = budget_hotwords_for_provider(
        stage1_terms,
        eff_asr,
        model=eff_asr_model,
        api=eff_asr_api,
        base_url=asr_base_url,
        max_terms=p_term_cap,
        max_chars=p_char_cap,
    )

    stage2_kept, stage2_dropped, _ = budget_stage2_hotwords(ordered_entries)
    stage2_summary = summarize_stage2_hotwords_budget(table)

    ref_prov = str(refiner_info.get("provider", "off") or "off").strip().lower()
    if asr_is_single_hop:
        stage2_status = "single_hop"
    elif ref_prov == "off":
        stage2_status = "off"
    else:
        stage2_status = "active"

    canonical_by_low: dict[str, str] = {}
    if spec.collapse_file_ext:
        for w in dedupe_hotwords_ci(stage1_terms):
            canonical_by_low.setdefault(w.lower(), w)

    entry_rank_by_low = {e.term.lower(): (idx, e) for idx, e in enumerate(ordered_entries, start=1)}
    s1_gen_rank = {w.lower(): idx for idx, w in enumerate(active_general.kept, start=1)}
    s1_ag_rank = {w.lower(): idx for idx, w in enumerate(active_agent_sim.kept, start=1)}
    s2_rank_map = {e.term.lower(): idx for idx, e in enumerate(stage2_kept, start=1)}

    def describe_term(term: str) -> dict[str, Any] | None:
        low = term.strip().lower()
        found = entry_rank_by_low.get(low)
        if found is None:
            return None
        priority_rank, entry = found
        tier = "pinned" if entry.pinned else ("aliased" if entry.aliases else "plain")
        s2_r = s2_rank_map.get(low) if stage2_status != "off" else None
        if stage2_status == "single_hop":
            s1_supported = True
            gen_rank = s2_r
            ag_rank = s2_r
            s1_gen_max = stage2_summary.max_items
            s1_ag_cap = stage2_summary.max_items
            both_dropped = s2_r is None
        else:
            norm_s1 = _normalize_stage1_candidate(entry.term, spec, canonical_by_low)
            norm_key = norm_s1.lower() if norm_s1 else low
            s1_supported = spec.max_terms > 0
            gen_rank = s1_gen_rank.get(norm_key) if s1_supported else None
            ag_rank = s1_ag_rank.get(norm_key) if s1_supported else None
            s1_gen_max = spec.max_terms
            s1_ag_cap = p_term_cap
            both_dropped = (gen_rank is None) and (ag_rank is None) and (s2_r is None)
        return {
            "term": entry.term,
            "tier": tier,
            "priority_rank": priority_rank,
            "total_entries": len(ordered_entries),
            "stage1_supported": s1_supported,
            "stage1_general_selected": gen_rank is not None,
            "stage1_general_rank": gen_rank,
            "stage1_general_max_terms": s1_gen_max,
            "stage1_agent_selected": ag_rank is not None,
            "stage1_agent_rank": ag_rank,
            "stage1_agent_term_cap": s1_ag_cap,
            "stage2_status": stage2_status,
            "stage2_selected": s2_r is not None,
            "stage2_rank": s2_r,
            "stage2_max_items": stage2_summary.max_items,
            "stage2_max_chars": stage2_summary.max_chars,
            "both_dropped": both_dropped,
        }

    return {
        "ordered_entries": ordered_entries,
        "stage1_terms": stage1_terms,
        "spec": spec,
        "active_general": active_general,
        "active_agent_sim": active_agent_sim,
        "dyn_reserve": dyn_reserve,
        "p_term_cap": p_term_cap,
        "p_char_cap": p_char_cap,
        "stage2_kept": stage2_kept,
        "stage2_dropped": stage2_dropped,
        "stage2_summary": stage2_summary,
        "stage2_status": stage2_status,
        "describe_term": describe_term,
    }


def _format_term_selection_summary(sel: Mapping[str, Any], *, asr_label: str) -> str:
    """Format a compact per-term Stage 1 + Stage 2 selection string for CLI output."""
    s2_status = sel["stage2_status"]
    if s2_status == "single_hop":
        if sel["stage2_selected"]:
            s1_txt = f"Stage 1 ({asr_label}, single-hop): IN (#{sel['stage2_rank']}/{sel['stage2_max_items']})"
            s2_txt = f"Stage 2 (shared single-hop): IN (#{sel['stage2_rank']}/{sel['stage2_max_items']})"
        else:
            max_chars = sel.get("stage2_max_chars", 3000)
            s1_txt = (
                f"Stage 1 ({asr_label}, single-hop): OUT "
                f"(rank #{sel['priority_rank']}/{sel['total_entries']}, "
                f"cap {sel['stage2_max_items']} items / {max_chars} chars)"
            )
            s2_txt = (
                f"Stage 2 (shared single-hop): OUT "
                f"(rank #{sel['priority_rank']}/{sel['total_entries']}, cap {sel['stage2_max_items']})"
            )
        return f"{sel['term']} [{sel['tier']} #{sel['priority_rank']}]: {s1_txt} | {s2_txt}"

    if not sel["stage1_supported"]:
        s1_txt = f"Stage 1 ({asr_label}): n/a"
    elif sel["stage1_general_selected"] and sel["stage1_agent_selected"]:
        s1_txt = (
            f"Stage 1 ({asr_label}): IN "
            f"(#{sel['stage1_general_rank']}/{sel['stage1_general_max_terms']} general, "
            f"#{sel['stage1_agent_rank']}/{sel['stage1_agent_term_cap']} agent 70%)"
        )
    elif sel["stage1_general_selected"]:
        s1_txt = (
            f"Stage 1 ({asr_label}): IN general "
            f"(#{sel['stage1_general_rank']}/{sel['stage1_general_max_terms']}; "
            f"agent 70% overflow, backfill-eligible)"
        )
    elif sel["stage1_agent_selected"]:
        s1_txt = (
            f"Stage 1 ({asr_label}): IN agent 70% "
            f"(#{sel['stage1_agent_rank']}/{sel['stage1_agent_term_cap']}; "
            f"general 100% overflow)"
        )
    else:
        s1_txt = (
            f"Stage 1 ({asr_label}): OUT "
            f"(rank #{sel['priority_rank']}/{sel['total_entries']}, cap {sel['stage1_general_max_terms']})"
        )

    if s2_status == "off":
        s2_txt = "Stage 2: n/a (refiner off)"
    else:
        if sel["stage2_selected"]:
            s2_txt = f"Stage 2: IN (#{sel['stage2_rank']}/{sel['stage2_max_items']})"
        else:
            s2_txt = (
                f"Stage 2: OUT "
                f"(rank #{sel['priority_rank']}/{sel['total_entries']}, cap {sel['stage2_max_items']})"
            )

    return f"{sel['term']} [{sel['tier']} #{sel['priority_rank']}]: {s1_txt} | {s2_txt}"


def _cmd_hotwords(args: argparse.Namespace, cfg: Config, env: dict[str, str]) -> int:
    from .config import ConfigError, explain_pipeline_selection, resolve_credentials
    from .hotwords import (
        MAINSTREAM_QUOTA_PROVIDERS,
        MAX_HOTWORD_ALIASES,
        add_hotwords,
        budget_hotwords_for_provider,
        check_hotwords_file,
        format_budget_line,
        format_stage2_budget_line,
        load_hotwords_table,
        remove_hotwords,
        resolve_personal_hotwords_path,
    )

    action = str(getattr(args, "hotwords_action", "") or "").strip().lower()
    as_json = bool(getattr(args, "as_json", False))
    hw_path = resolve_personal_hotwords_path(env=env)
    if hw_path is None:
        raise ConfigError(
            "cannot resolve personal hotwords path: HOME and AGENT_VOICE_INPUT_HOME are unset"
        )

    if action == "path":
        path_info = _inspect_hotwords_path_info(hw_path)
        if as_json:
            print(_json_dumps_stdout(path_info, indent=2))
            return 0
        print(path_info["path"])
        if path_info["dir_is_symlink"]:
            print(f"hotwords/ symlink -> {path_info['dir_realpath']}")
        elif path_info["realpath"] != path_info["path"]:
            print(f"realpath -> {path_info['realpath']}")
        return 0

    creds = resolve_credentials(cfg, env)
    pipe_sel = explain_pipeline_selection(cfg, creds, env)
    asr_info = pipe_sel["asr"]
    refiner_info = pipe_sel["refiner"]
    eff_asr = str(asr_info["provider"])
    eff_asr_model = str(asr_info["model"])
    eff_asr_api = str(asr_info["api"])
    eff_asr_url = cfg.asr.effective_base_url(eff_asr)

    if action == "list":
        path_info = _inspect_hotwords_path_info(hw_path)
        table = load_hotwords_table(hw_path, env=env, use_cache=False, strict_encoding=True)
        report = _hotword_selection_report(table, asr_info, refiner_info, asr_base_url=eff_asr_url)
        ordered_entries = report["ordered_entries"]
        stage1_terms = report["stage1_terms"]
        pinned_count = sum(1 for e in ordered_entries if e.pinned)
        aliased_count = sum(1 for e in ordered_entries if e.aliases)
        active_general = report["active_general"]
        active_agent_sim = report["active_agent_sim"]
        dyn_reserve = report["dyn_reserve"]
        p_term_cap = report["p_term_cap"]
        p_char_cap = report["p_char_cap"]
        provider_budgets = {
            prov: budget_hotwords_for_provider(stage1_terms, prov)
            for prov in MAINSTREAM_QUOTA_PROVIDERS
        }
        stage2_summary = report["stage2_summary"]
        diag_warnings = table.diagnostic_warnings()

        if as_json:
            payload: dict[str, Any] = {
                "path": path_info["path"],
                "realpath": path_info["realpath"],
                "exists": table.exists,
                "dir_is_symlink": path_info["dir_is_symlink"],
                "dir_realpath": path_info["dir_realpath"],
                "active_asr": {
                    "provider": eff_asr,
                    "model": eff_asr_model,
                    "api": eff_asr_api,
                },
                "counts": {
                    "total": len(ordered_entries),
                    "pinned": pinned_count,
                    "with_aliases": aliased_count,
                    "warnings": table.warnings_count,
                },
                "terms": [e.term for e in ordered_entries],
                "stage1_terms": list(stage1_terms),
                "entries": [
                    {"term": e.term, "aliases": list(e.aliases), "pinned": e.pinned}
                    for e in ordered_entries
                ],
                "stage1_budgets": {
                    "active_general": active_general.as_dict(),
                    "active_agent_70_30": {
                        **active_agent_sim.as_dict(),
                        "dynamic_reserve_terms": dyn_reserve,
                        "personal_term_cap": p_term_cap,
                        "personal_char_cap": p_char_cap,
                    },
                    "providers": {prov: res.as_dict() for prov, res in provider_budgets.items()},
                },
                "stage2_budget": stage2_summary.as_dict(),
                "diagnostics": {
                    "warnings_count": table.warnings_count,
                    "warnings": diag_warnings,
                    "conflict_lines": list(table.conflict_lines),
                    "legacy_sections": list(table.legacy_sections),
                    "ambiguous_aliases": [a.as_dict() for a in table.ambiguous_aliases],
                    "invalid_lines": [i.as_dict() for i in table.invalid_lines],
                    "alias_warnings": list(table.alias_warnings),
                    "file_warnings": list(table.file_warnings),
                    "size_limit_exceeded": table.size_limit_exceeded,
                    "entry_limit_exceeded": table.entry_limit_exceeded,
                    "total_valid_entries": table.total_valid_entries,
                },
            }
            print(_json_dumps_stdout(payload, indent=2))
            return 0

        status_lbl = "exists" if table.exists else "not created yet"
        print(f"Hotwords file: {path_info['path']} ({status_lbl})")
        if path_info["dir_is_symlink"]:
            print(f"Hotwords dir:  {path_info['dir']} -> {path_info['dir_realpath']}")
        elif path_info["realpath"] != path_info["path"]:
            print(f"Resolved path: {path_info['realpath']}")
        print(f"Active ASR:    {eff_asr}/{eff_asr_model} (api={eff_asr_api})")
        print(
            f"\nPersonal hotwords ({len(ordered_entries)} total, "
            f"{pinned_count} pinned, {aliased_count} with aliases):"
        )
        if ordered_entries:
            for entry in ordered_entries:
                print(f"  {entry.format_line()}")
        else:
            print("  (empty)")

        print(f"\nStage 1 ASR quotas (active route: {eff_asr}/{eff_asr_model}, api={eff_asr_api}):")
        print(f"  [general 100% personal] {format_budget_line(active_general, name=eff_asr)}")
        print(
            f"  [agent 70%/30% sim]     {format_budget_line(active_agent_sim, name=eff_asr)} "
            f"(dynamic reserve={dyn_reserve} terms; unused slots backfill personal)"
        )
        print(f"  Mainstream reference ({len(stage1_terms)} personal terms):")
        for prov in MAINSTREAM_QUOTA_PROVIDERS:
            print(f"    {format_budget_line(provider_budgets[prov], name=prov)}")

        print("\nStage 2 / Single-hop wide vocabulary budget (includes '<-' aliases):")
        print(f"  {format_stage2_budget_line(stage2_summary)}")

        if diag_warnings:
            print(f"\n[Diagnostics] ({len(diag_warnings)} warning(s)):")
            for warn_msg in diag_warnings:
                print(f"  WARN {warn_msg}")

        print()
        if not table.exists:
            print(
                "Tip: run 'agent-voice-input hotwords add <term> [--pin] [--alias a1,a2]' to create it."
            )
        if not ordered_entries:
            print(
                "Agent tip: paste into Claude Code / Codex / AGY -> "
                '"Read my recent projects & README/specs, draft a clean hotwords list for '
                f'{path_info["path"]}, show the diff first, and write after I confirm."'
            )
        else:
            print(
                "Tip: ask your coding agent to bootstrap, pin (!), add aliases (<-), or tidy your hotwords (see README -> Hotwords)."
            )
        return 0

    if action == "check":
        path_info = _inspect_hotwords_path_info(hw_path)
        query_terms = [t for t in (getattr(args, "terms", ()) or ()) if str(t).strip()]
        chk = check_hotwords_file(hw_path, env=env)
        table = chk.table
        report = _hotword_selection_report(table, asr_info, refiner_info, asr_base_url=eff_asr_url)
        ordered_entries = report["ordered_entries"]
        pinned_count = sum(1 for e in ordered_entries if e.pinned)
        aliased_count = sum(1 for e in ordered_entries if e.aliases)
        active_general = report["active_general"]
        active_agent_sim = report["active_agent_sim"]
        stage2_summary = report["stage2_summary"]
        suppress_block: dict[str, Any] = {
            "path": str(chk.suppress_path) if chk.suppress_path is not None else None,
            "exists": chk.suppress_exists,
            "warnings": list(chk.suppress_warnings),
            "conflicts": [c.as_dict() for c in chk.suppress_conflicts],
        }

        if not query_terms:
            if as_json:
                chk_payload: dict[str, Any] = {
                    "action": "check",
                    "ok": chk.ok,
                    "path": path_info["path"],
                    "realpath": path_info["realpath"],
                    "exists": table.exists,
                    "active_asr": {
                        "provider": eff_asr,
                        "model": eff_asr_model,
                        "api": eff_asr_api,
                    },
                    "stage2_status": report["stage2_status"],
                    "counts": {
                        "total": len(ordered_entries),
                        "pinned": pinned_count,
                        "with_aliases": aliased_count,
                        "parser_warnings": len(chk.parser_warnings),
                        "write_errors": len(chk.write_errors),
                        "write_warnings": len(chk.write_warnings),
                    },
                    "parser_warnings": list(chk.parser_warnings),
                    "write_errors": list(chk.write_errors),
                    "write_warnings": list(chk.write_warnings),
                    "suppress": suppress_block,
                    "stage1_budgets": {
                        "active_general": active_general.as_dict(),
                        "active_agent_70_30": {
                            **active_agent_sim.as_dict(),
                            "dynamic_reserve_terms": report["dyn_reserve"],
                            "personal_term_cap": report["p_term_cap"],
                            "personal_char_cap": report["p_char_cap"],
                        },
                    },
                    "stage2_budget": stage2_summary.as_dict(),
                }
                print(_json_dumps_stdout(chk_payload, indent=2))
                return 0 if chk.ok else 1

            status_badge = "OK" if chk.ok else "FAIL"
            exists_lbl = "exists" if table.exists else "not created yet"
            print(f"[{status_badge}] Hotwords check: {path_info['path']} ({exists_lbl})")
            print(
                f"Entries: {len(ordered_entries)} total ({pinned_count} pinned, {aliased_count} with aliases) | "
                f"parser_warnings={len(chk.parser_warnings)}, "
                f"write_errors={len(chk.write_errors)}, "
                f"write_warnings={len(chk.write_warnings)}"
            )
            for msg in chk.parser_warnings:
                print(f"  [PARSER WARN] {msg}")
            for msg in chk.write_errors:
                print(f"  [WRITE ERROR] {msg}")
            for msg in chk.write_warnings:
                print(f"  [WRITE WARN]  {msg}")
            for msg in chk.suppress_warnings:
                print(f"  [SUPPRESS WARN] {msg}")
            for sc in chk.suppress_conflicts:
                print(f"  [SUPPRESS WARN] {sc.message}")
            print(f"Active ASR quota (general 100%): {format_budget_line(active_general, name=eff_asr)}")
            print(
                f"Active ASR quota (agent 70%):    {format_budget_line(active_agent_sim, name=eff_asr)} "
                f"(dynamic reserve={report['dyn_reserve']} terms)"
            )
            s2_suffix = " (refiner off)" if report["stage2_status"] == "off" else ""
            print(f"Stage 2 budget: {format_stage2_budget_line(stage2_summary)}{s2_suffix}")
            return 0 if chk.ok else 1

        entries_by_low = {e.term.lower(): e for e in table.entries}
        amb_by_low = {a.alias.lower(): a.terms for a in table.ambiguous_aliases}
        invalid_lines_by_no = {issue.line_no: issue.reason for issue in table.invalid_lines}
        queries_out: list[dict[str, Any]] = []

        def _add_conflict(bucket: list[str], msg: str) -> None:
            if msg and msg not in bucket:
                bucket.append(msg)

        for raw_q in query_terms:
            q_clean = str(raw_q).strip()
            q_low = q_clean.lower()
            canon_entry = entries_by_low.get(q_low)
            canon_lines = list(chk.term_lines.get(q_low, ()))
            has_canon_hit = (canon_entry is not None) or bool(canon_lines)
            canon_term_disp = (
                canon_entry.term
                if canon_entry is not None
                else chk.canonical_display.get(q_low, q_clean)
            )
            alias_hits = chk.alias_lines.get(q_low, ())
            owners = sorted({owner for owner, _ in alias_hits}, key=lambda s: (s.lower(), s))
            conflicts: list[str] = []

            if has_canon_hit and alias_hits:
                _add_conflict(
                    conflicts,
                    f"canonical term {canon_term_disp!r} is also declared as an alias on: {', '.join(owners)}",
                )
            if len(canon_lines) > 1:
                _add_conflict(
                    conflicts,
                    f"duplicate canonical definition on lines {', '.join(str(ln) for ln in canon_lines)}",
                )
            if has_canon_hit:
                for ln in canon_lines:
                    if ln in invalid_lines_by_no:
                        _add_conflict(conflicts, f"line {ln} skipped by parser: {invalid_lines_by_no[ln]}")
                for t_err in chk.term_errors.get(q_low, ()):
                    _add_conflict(conflicts, t_err)
                if canon_entry is None and table.entry_limit_exceeded and not any(
                    ln in invalid_lines_by_no for ln in canon_lines
                ):
                    _add_conflict(conflicts, "entry ignored on read side (exceeds 2000-entry limit)")
            if canon_entry is not None:
                raw_als = chk.raw_aliases_by_term.get(q_low, ())
                if len(raw_als) > MAX_HOTWORD_ALIASES:
                    _add_conflict(
                        conflicts,
                        f"entry declares {len(raw_als)} aliases (exceeds max {MAX_HOTWORD_ALIASES}; trailing aliases hidden)",
                    )
                for al in raw_als:
                    al_low = al.lower()
                    if al_low in amb_by_low:
                        _add_conflict(
                            conflicts,
                            f"alias {al!r} is ambiguous across: {', '.join(amb_by_low[al_low])}",
                        )
                    elif al_low in entries_by_low and al_low != q_low:
                        _add_conflict(
                            conflicts,
                            f"alias {al!r} conflicts with canonical term {entries_by_low[al_low].term!r}",
                        )
            if len(owners) >= 2:
                _add_conflict(
                    conflicts,
                    f"ambiguous alias {q_clean!r} claimed by multiple terms: {', '.join(owners)}",
                )
            alias_matches: list[dict[str, Any]] = []
            for owner in owners:
                o_low = owner.lower()
                o_lines = [ln for o, ln in alias_hits if o.lower() == o_low]
                o_entry = entries_by_low.get(o_low)
                is_eff = bool(o_entry is not None and any(a.lower() == q_low for a in o_entry.aliases))
                if not is_eff and len(owners) < 2 and not has_canon_hit:
                    line_errs = [
                        f"line {ln} skipped by parser: {invalid_lines_by_no[ln]}"
                        for ln in o_lines
                        if ln in invalid_lines_by_no
                    ]
                    if line_errs:
                        for le in line_errs:
                            _add_conflict(conflicts, le)
                    elif o_entry is None:
                        o_errs = chk.term_errors.get(o_low, ())
                        if o_errs:
                            for oe in o_errs:
                                _add_conflict(conflicts, oe)
                        elif table.entry_limit_exceeded:
                            _add_conflict(
                                conflicts,
                                f"alias {q_clean!r} on {owner!r} is hidden (owner exceeds 2000-entry limit)",
                            )
                        else:  # pragma: no cover - defensive fallback
                            _add_conflict(
                                conflicts,
                                f"alias {q_clean!r} on {owner!r} is hidden (owner inactive on read side)",
                            )
                    elif (
                        len(o_entry.aliases) >= MAX_HOTWORD_ALIASES
                        and len(chk.raw_aliases_by_term.get(o_low, ())) > MAX_HOTWORD_ALIASES
                    ):
                        _add_conflict(
                            conflicts,
                            f"alias {q_clean!r} on {owner!r} is hidden on read side (exceeds max {MAX_HOTWORD_ALIASES} aliases)",
                        )
                    else:  # pragma: no cover - defensive fallback
                        for oe in chk.term_errors.get(o_low, ()) or (
                            f"alias {q_clean!r} on {owner!r} is hidden on read side",
                        ):
                            _add_conflict(conflicts, oe)
                alias_matches.append(
                    {
                        "owner": owner,
                        "lines": o_lines,
                        "effective": is_eff,
                        "selection": report["describe_term"](owner),
                    }
                )

            if has_canon_hit and alias_hits:
                match_type = "canonical+alias"
            elif has_canon_hit:
                match_type = "canonical"
            elif alias_hits:
                match_type = "alias"
            else:
                match_type = "none"

            sup_table = chk.suppress_table
            suppressed_whole = bool(sup_table is not None and sup_table.is_whole_suppressed(q_clean))
            suppressed_aliases = (
                list(sup_table.suppressed_aliases_for(q_clean)) if sup_table is not None else []
            )
            queries_out.append(
                {
                    "query": q_clean,
                    "found": match_type != "none",
                    "match_type": match_type,
                    "canonical": (
                        {
                            "term": canon_term_disp,
                            "lines": canon_lines,
                            "active": canon_entry is not None,
                            "pinned": canon_entry.pinned if canon_entry is not None else False,
                            "aliases": list(canon_entry.aliases) if canon_entry is not None else [],
                            "raw_aliases": list(chk.raw_aliases_by_term.get(q_low, ())),
                            "selection": (
                                report["describe_term"](canon_entry.term)
                                if canon_entry is not None
                                else None
                            ),
                        }
                        if has_canon_hit
                        else None
                    ),
                    "alias_matches": alias_matches,
                    "has_conflict": bool(conflicts),
                    "conflicts": conflicts,
                    "suppressed_whole": suppressed_whole,
                    "suppressed_aliases": suppressed_aliases,
                }
            )

        if as_json:
            q_payload: dict[str, Any] = {
                "action": "check",
                "ok": not chk.has_read_error,
                "file_ok": chk.ok,
                "path": path_info["path"],
                "realpath": path_info["realpath"],
                "exists": table.exists,
                "active_asr": {
                    "provider": eff_asr,
                    "model": eff_asr_model,
                    "api": eff_asr_api,
                },
                "stage2_status": report["stage2_status"],
                "parser_warnings": list(chk.parser_warnings) if chk.has_read_error else [],
                "suppress": suppress_block,
                "queries": queries_out,
            }
            print(_json_dumps_stdout(q_payload, indent=2))
            return 1 if chk.has_read_error else 0

        print(f"Hotwords lookup: {path_info['path']} (active ASR: {eff_asr}/{eff_asr_model})")
        if chk.has_read_error:
            for msg in chk.parser_warnings:
                print(f"  [READ ERROR] {msg}")
        for msg in chk.suppress_warnings:
            print(f"  [SUPPRESS WARN] {msg}")
        for q_item in queries_out:
            if not q_item["found"]:
                print(f"  {q_item['query']}: not found")
            else:
                c_info = q_item["canonical"]
                if c_info is not None:
                    lines_s = ", ".join(str(ln) for ln in c_info["lines"]) or "?"
                    if c_info["active"]:
                        pin_s = "pinned" if c_info["pinned"] else "unpinned"
                        al_s = f", aliases={', '.join(c_info['aliases'])}" if c_info["aliases"] else ""
                        print(f"  {q_item['query']} -> canonical {c_info['term']!r} (line {lines_s}, {pin_s}{al_s})")
                        if c_info["selection"] is not None:
                            print(f"    {_format_term_selection_summary(c_info['selection'], asr_label=eff_asr)}")
                    else:
                        print(f"  {q_item['query']} -> canonical {c_info['term']!r} (line {lines_s}, inactive on read side)")
                for am in q_item["alias_matches"]:
                    lines_s = ", ".join(str(ln) for ln in am["lines"]) or "?"
                    eff_s = "effective" if am["effective"] else "hidden"
                    print(f"  {q_item['query']} -> alias of {am['owner']!r} (line {lines_s}, {eff_s})")
                    if am["selection"] is not None:
                        print(f"    {_format_term_selection_summary(am['selection'], asr_label=eff_asr)}")
                for c_msg in q_item["conflicts"]:
                    print(f"    [CONFLICT] {c_msg}")
            if q_item["suppressed_whole"]:
                print("    [SUPPRESS WARN] suppressed as a whole term in suppress.txt")
            if q_item["suppressed_aliases"]:
                print(
                    f"    [SUPPRESS WARN] suppressed aliases in suppress.txt: "
                    f"{', '.join(q_item['suppressed_aliases'])}"
                )
        return 1 if chk.has_read_error else 0

    raw_terms = list(getattr(args, "terms", ()) or ())
    raw_aliases = list(getattr(args, "alias", ()) or ())
    pin = bool(getattr(args, "pin", False))
    top = bool(getattr(args, "top", False))
    if action == "add" and raw_aliases and len(raw_terms) != 1:
        raise ConfigError(
            "--alias can only be used when adding a single canonical hotword term "
            f"(got {len(raw_terms)} terms)"
        )
    if action == "remove" and raw_aliases and len(raw_terms) != 1:
        raise ConfigError(
            "--alias can only be used when removing aliases from a single canonical hotword term "
            f"(got {len(raw_terms)} terms)"
        )
    try:
        if action == "add":
            edit_res = add_hotwords(hw_path, raw_terms, aliases=raw_aliases, pin=pin, top=top, env=env)
        elif action == "remove":
            edit_res = remove_hotwords(hw_path, raw_terms, pin=pin, aliases=raw_aliases, env=env)
        else:  # pragma: no cover - guarded by argparse required subparser
            raise ConfigError(f"unsupported hotwords action: {action!r}")
    except ValueError as exc:
        raise ConfigError(str(exc)) from None

    table_after = load_hotwords_table(hw_path, env=env, use_cache=False)
    report_after = _hotword_selection_report(table_after, asr_info, refiner_info, asr_base_url=eff_asr_url)
    active_budget = budget_hotwords_for_provider(
        table_after.stage1_terms,
        eff_asr,
        model=eff_asr_model,
        api=eff_asr_api,
        base_url=eff_asr_url,
    )
    stage2_after = report_after["stage2_summary"]

    selection_items: list[dict[str, Any]] = []
    if action == "add":
        seen_sel_low: set[str] = set()
        for status_lbl, group in (
            ("added", edit_res.added),
            ("updated", edit_res.updated),
            ("skipped", edit_res.skipped),
        ):
            for term in group:
                t_low = term.lower()
                if t_low in seen_sel_low:
                    continue
                seen_sel_low.add(t_low)
                sel = report_after["describe_term"](term)
                if sel is not None:
                    selection_items.append({"status": status_lbl, **sel})

    display_edit_path = _recover_utf8_surrogates(str(edit_res.path))
    if as_json:
        out_obj: dict[str, Any] = {
            "action": action,
            "path": display_edit_path,
            "changed": edit_res.changed,
            "added": list(edit_res.added),
            "updated": list(edit_res.updated),
            "pinned": list(edit_res.pinned),
            "aliases_added": list(edit_res.aliases_added),
            "skipped": list(edit_res.skipped),
            "removed": list(edit_res.removed),
            "not_found": list(edit_res.not_found),
            "warnings": list(edit_res.warnings),
            "active_asr": {
                "provider": eff_asr,
                "model": eff_asr_model,
                "api": eff_asr_api,
                "budget": active_budget.as_dict(),
            },
            "stage2_budget": stage2_after.as_dict(),
        }
        if action == "remove":
            out_obj["unpinned"] = list(edit_res.unpinned)
            out_obj["aliases_removed"] = list(edit_res.aliases_removed)
        if action == "add":
            out_obj["selection"] = {
                "stage2_status": report_after["stage2_status"],
                "terms": selection_items,
            }
        print(_json_dumps_stdout(out_obj, indent=2))
        return 0

    print(f"Hotwords file: {display_edit_path}")
    if action == "add":
        if edit_res.added:
            pin_tag = " (pinned)" if pin else ""
            if edit_res.aliases_added:
                print(
                    f"Added ({len(edit_res.added)}):   {', '.join(edit_res.added)} "
                    f"<- {', '.join(edit_res.aliases_added)}{pin_tag}"
                )
            else:
                print(f"Added ({len(edit_res.added)}):   {', '.join(edit_res.added)}{pin_tag}")
        if edit_res.updated:
            upd_parts: list[str] = []
            if edit_res.pinned:
                upd_parts.append("+pinned")
            if edit_res.aliases_added:
                upd_parts.append(f"+aliases: {', '.join(edit_res.aliases_added)}")
            upd_note = f" ({', '.join(upd_parts)})" if upd_parts else ""
            print(f"Updated ({len(edit_res.updated)}): {', '.join(edit_res.updated)}{upd_note}")
        if edit_res.skipped:
            print(f"Skipped ({len(edit_res.skipped)}): {', '.join(edit_res.skipped)} (already present)")
        if top and (edit_res.updated or edit_res.skipped):
            existing_kept = list(edit_res.updated) + [t for t in edit_res.skipped if t not in edit_res.updated]
            print(
                f"Note: --top only inserts newly added entries; existing entries kept their current position "
                f"(edit {display_edit_path} directly to reorder): {', '.join(existing_kept)}"
            )
        for warn in edit_res.warnings:
            print(f"Warning: {warn}")
        if selection_items:
            print(f"Selection (active route: {eff_asr}/{eff_asr_model}):")
            both_dropped_terms: list[str] = []
            for sel in selection_items:
                print(f"  {_format_term_selection_summary(sel, asr_label=eff_asr)}")
                if sel["both_dropped"]:
                    both_dropped_terms.append(sel["term"])
            if both_dropped_terms:
                print(
                    f"Notice: {', '.join(both_dropped_terms)} currently dropped by both Stage 1 and Stage 2 "
                    "budgets; consider adding with --top or --pin (or trimming earlier entries)."
                )
    else:
        if edit_res.removed:
            print(f"Removed ({len(edit_res.removed)}):   {', '.join(edit_res.removed)}")
        if edit_res.updated:
            rm_parts: list[str] = []
            if edit_res.unpinned:
                rm_parts.append("-pinned")
            if edit_res.aliases_removed:
                rm_parts.append(f"-aliases: {', '.join(edit_res.aliases_removed)}")
            rm_note = f" ({', '.join(rm_parts)})" if rm_parts else ""
            print(f"Updated ({len(edit_res.updated)}): {', '.join(edit_res.updated)}{rm_note}")
        if edit_res.skipped:
            print(
                f"Skipped ({len(edit_res.skipped)}): {', '.join(edit_res.skipped)} "
                "(no matching pin/alias to remove)"
            )
        if edit_res.not_found:
            print(f"Not found ({len(edit_res.not_found)}): {', '.join(edit_res.not_found)}")
    print(f"Active ASR quota (general 100%): {format_budget_line(active_budget, name=eff_asr)}")
    print(f"Stage 2 budget: {format_stage2_budget_line(stage2_after)}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-voice-input",
        description="Context-aware voice input for CLI coding agents and desktop apps.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    _add_common_flags(parser)
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p_init = sub.add_parser(
        "init",
        help="Initialize app home (default: ~/.agent-voice-input/, override via AGENT_VOICE_INPUT_HOME) with 0600 config.toml, commented .env, and whitelist .gitignore",
    )
    p_init.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="Target config.toml path (default: ~/.agent-voice-input/config.toml; override via AGENT_VOICE_INPUT_CONFIG / AGENT_VOICE_INPUT_HOME)",
    )
    p_init.add_argument(
        "--asr",
        "--asr-provider",
        dest="asr",
        default=argparse.SUPPRESS,
        help="Initial Stage 1 ASR provider to write into config.toml (default: auto)",
    )
    p_init.add_argument(
        "--refiner",
        "--refiner-provider",
        dest="refiner",
        default=argparse.SUPPRESS,
        help="Initial Stage 2 refiner provider to write into config.toml (default: auto)",
    )
    p_init.add_argument(
        "--hotkey",
        dest="hotkey",
        default=argparse.SUPPRESS,
        help="Initial global hotkey for macOS & Windows/WSL2 in config.toml (auto-selects RCommand on MacBook, else RControl; native Linux desktop uses 'hotkey setup', default F9)",
    )
    p_init.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Atomically overwrite existing config.toml (preserves existing .env and .gitignore)",
    )
    p_init_hk = p_init.add_mutually_exclusive_group()
    p_init_hk.add_argument(
        "--setup-hotkey",
        action="store_true",
        dest="setup_hotkey",
        default=None,
        help="On native Linux GNOME / KDE Plasma, register desktop global shortcuts without prompting",
    )
    p_init_hk.add_argument(
        "--no-setup-hotkey",
        action="store_false",
        dest="setup_hotkey",
        help="Skip native Linux GNOME/KDE/tmux shortcut setup prompts during init",
    )
    p_hk = sub.add_parser(
        "hotkey",
        help="Manage native Linux desktop global shortcuts (GNOME gsettings & KDE Plasma kglobalaccel)",
    )
    hk_sub = p_hk.add_subparsers(dest="hotkey_action", required=True)
    p_hk_setup = hk_sub.add_parser(
        "setup",
        help="Register GNOME or KDE Plasma global shortcuts (default F9 shadows in-app F9 e.g. Dolphin sidebar)",
    )
    p_hk_setup.add_argument(
        "--binding",
        default=None,
        help="Desktop toggle accelerator (default: F9; note: shadows Dolphin in-app F9 on KDE)",
    )
    p_hk_setup.add_argument(
        "--cancel-binding",
        default=None,
        help="Desktop cancel accelerator (default: <Shift>F9 on GNOME / Shift+F9 on KDE)",
    )
    p_hk_setup.add_argument(
        "--no-cancel",
        action="store_true",
        default=False,
        help="Register only the toggle shortcut without a separate cancel shortcut",
    )
    p_hk_setup.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Register GNOME shortcuts even if a conflict is detected (KDE always refuses external conflicts)",
    )
    p_hk_setup.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_hk_status = hk_sub.add_parser(
        "status",
        help="Inspect current native Linux desktop shortcut registration and conflicts",
    )
    p_hk_status.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_hk_remove = hk_sub.add_parser(
        "remove",
        help="Remove only agent-voice-input GNOME/KDE shortcuts (preserves user shortcuts)",
    )
    p_hk_remove.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_int = sub.add_parser(
        "integrate",
        help="Safely inspect, install, or uninstall optional Claude Code / Codex / AGY session hooks",
    )
    p_int.add_argument(
        "--status",
        action="store_true",
        help="Read-only check of detected CLIs, current hook state, and platform necessity",
    )
    p_int.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview exact changes without modifying any files",
    )
    p_int.add_argument(
        "--cli",
        action="append",
        default=None,
        help="Target CLI(s): all, or claude/codex/agy (comma-separated or repeatable; default: all)",
    )
    p_int.add_argument(
        "--uninstall",
        action="store_true",
        help="Idempotently remove only agent-voice-input managed hooks",
    )
    p_int.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    for name, help_text in (
        ("daemon", "Run the voice input daemon in the foreground"),
        ("start", "Start the background daemon (idempotent if already running)"),
        ("restart", "Stop and restart the background daemon"),
        ("stop", "Stop the background daemon"),
    ):
        _add_common_flags(sub.add_parser(name, help=help_text), is_sub=True)
    p_toggle = sub.add_parser("toggle", help="Toggle recording start/stop on the running daemon")
    _add_common_flags(p_toggle, is_sub=True)
    p_toggle.add_argument(
        "--desktop-hotkey",
        action="store_true",
        default=False,
        help="Mark trigger as coming from a desktop global shortcut (enables debounce & hotkey preflight)",
    )
    p_toggle.add_argument(
        "--tmux-socket",
        default="",
        help="Explicit tmux server socket path for targeted pane context and delivery",
    )
    p_toggle.add_argument(
        "--tmux-pane",
        default="",
        help="Explicit tmux pane ID (e.g. %%1) for targeted pane context and delivery",
    )
    p_toggle.add_argument(
        "--tmux-client-tty",
        default="",
        help="Explicit tmux client TTY path paired with --tmux-pane",
    )
    p_toggle.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_doc = sub.add_parser("doctor", help="Check audio bridge, native shim, credentials, and session binding")
    _add_common_flags(p_doc, is_sub=True)
    p_doc.add_argument(
        "--ping",
        action="store_true",
        help="Run online connectivity, auth, and short live-inference checks for active endpoints (30s timeout; pass --no-infer to skip live inference)",
    )
    p_doc.add_argument(
        "--no-infer",
        action="store_true",
        dest="no_infer",
        help="With --ping, verify connectivity/credentials only without sending a live inference probe",
    )
    p_doc.add_argument(
        "--remote",
        action="store_true",
        dest="remote_ping",
        help="Probe SSH connectivity and python3 readiness for configured [remote] hosts",
    )
    p_doc.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit redacted diagnostic report as JSON",
    )
    p_diag = sub.add_parser(
        "diagnose",
        help="Run read-only live diagnostics on daemon health, latency, cache hits, and logs",
    )
    _add_common_flags(p_diag, is_sub=True)
    p_diag.add_argument(
        "--last",
        type=int,
        default=10,
        help="Number of recent utterances to inspect (default: 10)",
    )
    p_diag.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable redacted JSON instead of Markdown",
    )
    p_diag.add_argument(
        "--runtime-dir",
        default="",
        help="Override runtime directory path",
    )
    p_diag.add_argument(
        "--window-title",
        default="",
        help="Optional window title hint for session matching check",
    )
    p_cancel = sub.add_parser("cancel", help="Cancel active recording or in-flight voice tasks")
    _add_common_flags(p_cancel, is_sub=True)
    p_cancel.add_argument(
        "--seq",
        dest="seq_id",
        type=int,
        default=None,
        help="Cancel only the task matching seq_id",
    )
    p_cancel.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_status = sub.add_parser(
        "status",
        help="Show running daemon status, active pipeline, and optional recent history",
    )
    _add_common_flags(p_status, is_sub=True)
    p_status.add_argument(
        "--history",
        nargs="?",
        const=10,
        type=int,
        default=None,
        help="Include last N redacted numeric records (default: 10)",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output",
    )
    p_once = sub.add_parser(
        "once",
        help="Run a single recording or audio file through the transcription pipeline",
    )
    _add_common_flags(p_once, is_sub=True)
    p_once.add_argument("--file", "--wav", dest="wav_file", help="Input audio/WAV file instead of live mic")
    p_once.add_argument("--duration", type=float, default=4.0, help="Live capture seconds when --file is omitted")
    p_once.add_argument("--dry-run", action="store_true", help="Print Stage 1 & Stage 2 output without clipboard/paste")
    p_once.add_argument("--title", help="Optional window title override for session matching")
    p_retry = sub.add_parser(
        "retry",
        help="List or re-run saved failed voice recordings (default: paste to active window; use --dry-run to view only)",
        description=(
            "List or re-run saved failed voice recordings. By default, re-running a clip calls your "
            "configured cloud provider and attempts to paste into the current foreground window; "
            "--print also prints recovered text to stdout; use --dry-run to view without clipboard/paste."
        ),
    )
    _add_common_flags(p_retry, is_sub=True)
    p_retry.add_argument("target", nargs="?", default="", help="Optional 1-based index (1=newest), filename, substring, or path")
    p_retry.add_argument("-l", "--list", action="store_true", dest="list_only", help="List saved failed recordings without running")
    p_retry.add_argument("--dry-run", action="store_true", help="Print Stage 1 & Stage 2 output without clipboard/paste")
    p_retry.add_argument(
        "--print",
        action="store_true",
        dest="print_stdout",
        help="Print recovered text to stdout even when automatically pasted",
    )
    p_retry.add_argument("--title", help="Optional window title override for session matching")
    p_hw = sub.add_parser(
        "hotwords",
        help="Manage personal hotwords & '<-' mishearing aliases (path, list, add [--pin] [--top] [--alias], remove [--pin] [--alias], check) and inspect Stage 1/2 budgets",
        description=(
            "Manage flat personal hotwords (default: ~/.agent-voice-input/hotwords/personal.txt; "
            "override via AGENT_VOICE_INPUT_HOME) with optional "
            "'!' pinning and 'CanonicalTerm <- mishearing1, mishearing2' aliases (add/remove --pin --alias), "
            "strict validation & lookup (check), and Stage 1/2 budget inspection."
        ),
    )
    _add_common_flags(p_hw, is_sub=True)
    hw_sub = p_hw.add_subparsers(dest="hotwords_action", required=True)
    p_hw_path = hw_sub.add_parser(
        "path",
        help="Print personal.txt absolute path and hotwords/ symlink realpath info",
    )
    _add_common_flags(p_hw_path, is_sub=True)
    p_hw_path.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    p_hw_list = hw_sub.add_parser(
        "list",
        help="Show personal hotwords (with '!' pins and '<-' aliases), Stage 1/2 budgets, and diagnostics",
    )
    _add_common_flags(p_hw_list, is_sub=True)
    p_hw_list.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    p_hw_add = hw_sub.add_parser(
        "add",
        help="Add or update personal hotword(s), optionally pinned (--pin), top-inserted (--top), or with '<-' mishearing aliases (--alias)",
    )
    _add_common_flags(p_hw_add, is_sub=True)
    p_hw_add.add_argument(
        "terms",
        nargs="+",
        help="One or more canonical hotwords or phrases to add (pass a single term when using --alias)",
    )
    p_hw_add.add_argument(
        "--pin",
        action="store_true",
        default=False,
        help="Pin hotword(s) with '!' prefix for top Stage 1/2 priority (upgrades existing entries in place)",
    )
    p_hw_add.add_argument(
        "--top",
        action="store_true",
        default=False,
        help="Insert newly added hotword(s) at the top of their priority tier (existing entries are not moved)",
    )
    p_hw_add.add_argument(
        "--alias",
        action="append",
        default=[],
        help="Comma-separated ASR mishearing alias(es) for a single canonical term (repeatable, max 5 total; e.g. --alias '哈尼斯,哈尼思')",
    )
    p_hw_add.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    p_hw_rm = hw_sub.add_parser(
        "remove",
        help="Remove hotword(s), or use --pin / --alias to unpin or delete specific aliases in place",
        description=(
            "Remove personal hotwords or modify pins/aliases in place:\n"
            "  - Whole-entry removal:   agent-voice-input hotwords remove TERM...\n"
            "  - Unpin only:            agent-voice-input hotwords remove TERM... --pin\n"
            "  - Remove alias(es) only: agent-voice-input hotwords remove TERM --alias a1,a2 [--pin]"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_common_flags(p_hw_rm, is_sub=True)
    p_hw_rm.add_argument("terms", nargs="+", help="One or more hotwords or phrases to remove (single term when using --alias)")
    p_hw_rm.add_argument(
        "--pin",
        action="store_true",
        default=False,
        help="Keep the hotword entry and remove only its leading '!' pin prefix",
    )
    p_hw_rm.add_argument(
        "--alias",
        action="append",
        default=[],
        help="Keep the hotword entry and remove only the specified comma-separated alias(es) (single term only; repeatable)",
    )
    p_hw_rm.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    p_hw_check = hw_sub.add_parser(
        "check",
        help="Strictly validate personal.txt (non-zero exit on parser/write errors or warnings), or look up term(s)/alias(es)",
    )
    _add_common_flags(p_hw_check, is_sub=True)
    p_hw_check.add_argument(
        "terms",
        nargs="*",
        default=[],
        help="Optional canonical term(s) or mishearing alias(es) to inspect (line numbers, conflicts, and Stage 1/2 rank)",
    )
    p_hw_check.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )
    p_kt = sub.add_parser(
        "key-test",
        help="Test global hotkey capture and display raw key/modifier events",
    )
    _add_common_flags(p_kt, is_sub=True)
    p_kt.add_argument("--seconds", type=int, default=10, help="Probe duration in seconds (Esc exits early)")
    p_kt.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output (native Linux)",
    )
    p_hook = sub.add_parser("session-hook", help="Update terminal OSC 2 title and session registry from Agent hook stdin")
    p_hook.add_argument("--cli", choices=("auto", "claude", "agy", "gemini"), default="auto", help="Source Agent CLI type")
    p_hook.add_argument("--quiet", action="store_true", help="Suppress JSON '{}' stdout (e.g. when called from statusline)")
    p_rctx = sub.add_parser("remote-ctx", help="Execute local read-only remote session probe from stdin JSON")
    p_rctx.add_argument("--raw-json", action="store_true", help="Emit plain UTF-8 JSON instead of framed gzip")
    return parser


_ASCII_STREAM_ENCODINGS = frozenset({"ascii", "ansi-x3.4-1968", "us-ascii", "646", "c", "posix"})


def _normalize_enc_name(raw: str | None) -> str:
    return str(raw or "").strip().lower().replace("_", "-")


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
    out_enc = _normalize_enc_name(getattr(sys.stdout, "encoding", ""))
    use_ascii = bool(out_enc) and out_enc not in ("utf-8", "utf8")
    return json.dumps(obj, ensure_ascii=use_ascii, indent=indent)


def _load_env_for_redaction(
    env: Mapping[str, str] | None,
    *,
    load_env_files_fn: Any,
    config_error_cls: type[Exception],
) -> Mapping[str, str]:
    """Return an env mapping for error redaction without re-raising ConfigError/OSError."""
    if env is not None:
        return env
    try:
        return load_env_files_fn()
    except (OSError, config_error_cls):
        return dict(os.environ)


def _configure_posix_ascii_stdio(env: Mapping[str, str] | None = None) -> None:
    """Upgrade stdio to UTF-8 only under POSIX ASCII locales when ``PYTHONIOENCODING`` is unset."""
    eff_env = os.environ if env is None else env
    if (eff_env.get("PYTHONIOENCODING") or "").strip():
        return
    if _normalize_enc_name(locale.getpreferredencoding(False)) not in _ASCII_STREAM_ENCODINGS:
        return
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if _normalize_enc_name(getattr(stream, "encoding", "")) in _ASCII_STREAM_ENCODINGS and callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def _recover_parsed_text_args(args: argparse.Namespace) -> None:
    """Recover UTF-8 text business arguments without mutating OS filesystem path arguments."""
    if getattr(args, "subcmd", None) == "hotwords":
        if isinstance(getattr(args, "terms", None), list):
            args.terms = [_recover_utf8_surrogates(str(tok)) for tok in args.terms]
        if isinstance(getattr(args, "alias", None), list):
            args.alias = [_recover_utf8_surrogates(str(tok)) for tok in args.alias]
    for attr in ("window_title", "title"):
        val = getattr(args, attr, None)
        if isinstance(val, str) and val:
            setattr(args, attr, _recover_utf8_surrogates(val))


_SAFE_HTTP_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "unauthorized",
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
            return f"HTTP {status_code} ({cat})"
    low = txt.lower()
    if "protocol block" in low or "echoed protocol" in low:
        return "protocol_echo"
    from .hud import _classify_upstream_error

    kind = _classify_upstream_error(txt)
    return _SAFE_REFINER_REASON_MAP.get(kind, "refiner_error")


def _format_last_result_brief(rec: Mapping[str, Any]) -> str:
    """Render a strictly text-free, single-line numeric/status summary for a local diagnostic record."""
    from .daemon_pipeline import sanitize_model_display

    seq = rec.get("seq_id")
    prefix = f"#{seq}" if seq is not None else "#-"
    ok_lbl = (
        "ok"
        if rec.get("ok")
        else (str(rec.get("skipped_reason") or rec.get("paste_reason") or "failed").strip() or "failed")
    )
    deliv = str(rec.get("delivery_status") or "").strip()
    if not deliv and rec.get("ok"):
        if rec.get("pasted"):
            deliv = "pasted"
        elif rec.get("clipboard"):
            deliv = "copied"
    parts: list[str] = [prefix, ok_lbl]
    if deliv:
        parts.append(deliv)
    tot_ms = rec.get("total_ms")
    if isinstance(tot_ms, (int, float)) and not isinstance(tot_ms, bool):
        parts.append(f"{int(round(tot_ms))}ms")
    fb = str(rec.get("refiner_fallback") or "").strip()
    raw_warn = str(rec.get("refiner_warning") or "").strip()
    if (fb and fb != "single_hop_passthrough") or raw_warn:
        if fb and fb != "single_hop_passthrough":
            parts.append(f"fallback={fb}")
        safe_mod = sanitize_model_display(rec.get("refiner_model"))
        if safe_mod:
            parts.append(f"model={safe_mod}")
        if safe_rsn := _format_safe_refiner_warning(raw_warn):
            parts.append(f"reason={safe_rsn}")
    return " ".join(parts)


def _format_status_human(
    resp: Mapping[str, Any],
    *,
    cfg: Config | None = None,
    creds: ProviderCredentials | None = None,
    show_history: bool = False,
    cfg_warn: str = "",
    cfg_flag: str = "",
    cfg_fix: str = "",
) -> list[str]:
    """Render ``status`` response as aligned human-readable rows (never emits spoken prose)."""
    from .config import format_archive_summary

    lines: list[str] = []
    if resp.get("ok"):
        pid = resp.get("pid") or "-"
        state = str(resp.get("state") or "idle")
        ver = str(resp.get("version") or "").strip()
        pending = int(resp.get("pending_count") or 0)
        bits = [f"pid={pid}", f"state={state}"]
        if ver:
            bits.append(f"v{ver}")
        if pending > 0:
            bits.append(f"pending={pending}")
        lines.append(_kv_line("Daemon", f"running ({', '.join(bits)})"))

        pipe = resp.get("pipeline")
        if isinstance(pipe, Mapping) and pipe:
            lines.extend(_format_pipeline_rows(pipe, cfg=cfg, creds=creds, include_effort=True))

        live_hk = resp.get("hotkey")
        if isinstance(live_hk, Mapping) and live_hk.get("backend") == "linux_desktop":
            desktop = str(live_hk.get("desktop") or "").strip()
            desk_lbl = (
                "KDE Plasma"
                if desktop == "kde"
                else ("GNOME" if desktop == "gnome" else (desktop or "Linux desktop"))
            )
            scope = (
                str(live_hk.get("scope") or "").strip().lower()
                or ((cfg.hotkey.scope or "").strip().lower() if cfg is not None else "")
                or "all"
            )
            toggle_key = str(live_hk.get("key") or "").strip()
            cancel_key = str(live_hk.get("cancel_key") or "").strip()
            if live_hk.get("query_failed"):
                lines.append(
                    _kv_line(
                        "Hotkey",
                        f"query failed ({desk_lbl}, scope={scope}; run 'agent-voice-input hotkey status' to inspect)",
                    )
                )
            elif live_hk.get("configured") and toggle_key:
                cancel_part = f", cancel={cancel_key}" if cancel_key else ""
                if live_hk.get("command_valid") is False:
                    lines.append(
                        _kv_line(
                            "Hotkey",
                            f"{toggle_key} ({desk_lbl} shortcut{cancel_part}, command invalid — run 'agent-voice-input hotkey setup')",
                        )
                    )
                else:
                    lines.append(
                        _kv_line("Hotkey", f"{toggle_key} ({desk_lbl} shortcut{cancel_part}, scope={scope})")
                    )
            elif live_hk.get("manual_required") or desktop not in ("gnome", "kde"):
                lines.append(
                    _kv_line(
                        "Hotkey",
                        f"desktop shortcut / CLI 'toggle' ({desk_lbl}, scope={scope}; run 'agent-voice-input hotkey status' for commands)",
                    )
                )
            elif live_hk.get("live_queried") is False:
                lines.append(
                    _kv_line(
                        "Hotkey",
                        f"desktop shortcut ({desk_lbl}, scope={scope}; run 'agent-voice-input hotkey status' to inspect)",
                    )
                )
            else:
                lines.append(
                    _kv_line(
                        "Hotkey",
                        f"not configured ({desk_lbl}; run 'agent-voice-input hotkey setup')",
                    )
                )
        elif isinstance(live_hk, Mapping) and live_hk:
            hk = (
                str(live_hk.get("key") or "").strip()
                or ((cfg.hotkey.key or "").strip() if cfg is not None else "")
                or "RControl"
            )
            mode = (
                str(live_hk.get("trigger_mode") or "").strip().lower()
                or ((cfg.hotkey.trigger_mode or "").strip().lower() if cfg is not None else "")
                or "tap_toggle"
            )
            scope = (
                str(live_hk.get("scope") or "").strip().lower()
                or ((cfg.hotkey.scope or "").strip().lower() if cfg is not None else "")
                or "all"
            )
            lines.append(_kv_line("Hotkey", f"{hk} ({mode}, scope={scope})"))
        elif isinstance(live_hk, str) and live_hk.strip():
            hk = live_hk.strip()
            mode = ((cfg.hotkey.trigger_mode or "").strip().lower() if cfg is not None else "") or "tap_toggle"
            scope = ((cfg.hotkey.scope or "").strip().lower() if cfg is not None else "") or "all"
            lines.append(_kv_line("Hotkey", f"{hk} ({mode}, scope={scope})"))
        elif cfg is not None:
            hk = (cfg.hotkey.key or "RControl").strip() or "RControl"
            mode = (cfg.hotkey.trigger_mode or "tap_toggle").strip().lower()
            scope = (cfg.hotkey.scope or "all").strip().lower()
            lines.append(_kv_line("Hotkey", f"{hk} ({mode}, scope={scope})"))

        shim_ok = resp.get("shim_ok")
        if shim_ok is True:
            lines.append(_kv_line("Bridge", "OK"))
        elif shim_ok is False:
            se = str(resp.get("shim_error") or "unavailable").strip()
            lines.append(_kv_line("Bridge", f"degraded ({se})"))

        hw = resp.get("hotwords")
        if isinstance(hw, Mapping) and hw:
            total = hw.get("total", 0)
            kept = hw.get("kept", 0)
            dropped = hw.get("dropped_count", 0)
            warns = hw.get("warnings_count", 0)
            max_items = hw.get("max_items")
            hw_bits = [f"{kept}/{total} active"]
            if max_items is not None:
                hw_bits[0] += f" (cap {max_items})"
            if dropped:
                hw_bits.append(f"dropped={dropped}")
            if warns:
                hw_bits.append(f"warnings={warns}")
            lines.append(_kv_line("Hotwords", ", ".join(hw_bits)))

        arch = resp.get("archive")
        if isinstance(arch, Mapping):
            lines.append(_kv_line("Archive", format_archive_summary(arch)))
        elif cfg is not None:
            lines.append(_kv_line("Archive", format_archive_summary(cfg.archive)))

        last_res = resp.get("last_result")
        if isinstance(last_res, Mapping) and last_res:
            lines.append(_kv_line("Last", _format_last_result_brief(last_res)))

        if show_history and isinstance(recs := resp.get("recent_results"), list):
            if not recs:
                lines.append(_kv_line("History", "0 recent records"))
            else:
                shown = recs[-5:]
                lines.append(
                    _kv_line("History", f"{len(recs)} record(s) (latest {len(shown)}):")
                )
                pad = " " * _KV_LABEL_WIDTH
                for rec in shown:
                    if isinstance(rec, Mapping):
                        lines.append(f"{pad}{_format_last_result_brief(rec)}")

        drift_notices: list[str] = []
        if resp.get("code_drift"):
            drift_notices.append(
                str(resp.get("drift_warning") or "code or version drifted").strip()
            )
        if resp.get("config_drift"):
            cfg_rsn = str(
                resp.get("config_drift_reason") or "config.toml/.env changed since daemon start"
            ).strip()
            drift_notices.append(cfg_rsn)
        if drift_notices:
            lines.append(_kv_line("Notice", "; ".join(drift_notices)))
            mac_hint = (
                " (from a local macOS GUI terminal)"
                if (resp.get("config_drift") and sys.platform == "darwin")
                else ""
            )
            lines.append(_kv_line("Fix:", f"run 'agent-voice-input restart{cfg_flag}'{mac_hint}"))
        return lines

    state = str(resp.get("state") or "stopped").strip() or "stopped"
    pid = resp.get("pid")
    err = str(resp.get("error") or "").strip()
    if state == "stopped":
        lines.append(_kv_line("Daemon", "not running (stopped)"))
        if cfg_warn:
            lines.append(_kv_line("Config", f"WARN ({cfg_warn})"))
            fix_msg = cfg_fix or (
                f"fix the config error above (or run 'agent-voice-input init{cfg_flag} --force' to reset config.toml; .env and hotwords/personal.txt are preserved), then run 'agent-voice-input start'"
            )
            lines.append(_kv_line("Fix:", fix_msg))
        else:
            lines.append(_kv_line("Fix:", "run 'agent-voice-input start'"))
    elif state == "unresponsive":
        lines.append(_kv_line("Daemon", f"unresponsive (pid={pid or '-'})"))
        if err:
            lines.append(_kv_line("Detail", err))
        if cfg_warn:
            lines.append(_kv_line("Config", f"WARN ({cfg_warn})"))
        lines.append(_kv_line("Fix:", "run 'agent-voice-input diagnose' or 'agent-voice-input restart'"))
    else:
        lines.append(_kv_line("Daemon", f"error ({err or 'control socket error'})"))
        if cfg_warn:
            lines.append(_kv_line("Config", f"WARN ({cfg_warn})"))
        lines.append(_kv_line("Fix:", "run 'agent-voice-input doctor' or 'agent-voice-input restart'"))

    arch_off = resp.get("archive")
    if isinstance(arch_off, Mapping):
        lines.append(_kv_line("Archive", format_archive_summary(arch_off)))
    elif cfg is not None:
        lines.append(_kv_line("Archive", format_archive_summary(cfg.archive)))

    if show_history and isinstance(recs := resp.get("recent_results"), list):
        if not recs:
            lines.append(_kv_line("History", "0 recent records"))
        else:
            shown = recs[-5:]
            lines.append(_kv_line("History", f"{len(recs)} record(s) (latest {len(shown)}):"))
            pad = " " * _KV_LABEL_WIDTH
            for rec in shown:
                if isinstance(rec, Mapping):
                    lines.append(f"{pad}{_format_last_result_brief(rec)}")
    return lines


def _format_control_action_human(cmd: str, resp: Mapping[str, Any]) -> str:
    """Render ``toggle`` or ``cancel`` control response as a concise single-line summary."""
    state = str(resp.get("state") or "").strip()
    if cmd == "toggle":
        if resp.get("ok"):
            seq = resp.get("seq_id")
            st_lbl = state or "ok"
            return _kv_line("Daemon", f"{st_lbl} (seq={seq})" if seq is not None else st_lbl)
        ignored = str(resp.get("ignored") or "").strip()
        if ignored == "queue_full" and not resp.get("error"):
            return _kv_line("Daemon", "ignored (queue_full; wait for pending utterances to finish)")
        if ignored and not resp.get("error"):
            return _kv_line("Daemon", f"ignored ({ignored})")
        err = str(resp.get("error") or resp.get("skipped_reason") or "failed").strip()
        return _kv_line("Daemon", f"toggle failed ({err})")

    if resp.get("ok"):
        ids = resp.get("cancelled_ids")
        if isinstance(ids, list) and ids:
            id_csv = ",".join(str(x) for x in ids)
            st_sfx = f", state={state}" if state else ""
            return _kv_line("Daemon", f"cancelled (seq={id_csv}{st_sfx})")
        reason = str(resp.get("reason") or "nothing active").strip()
        st_sfx = f", state={state}" if state else ""
        return _kv_line("Daemon", f"not cancelled ({reason}{st_sfx})")
    ignored = str(resp.get("ignored") or "").strip()
    if ignored and not resp.get("error"):
        return _kv_line("Daemon", f"cancel ignored ({ignored})")
    err = str(resp.get("error") or resp.get("skipped_reason") or "failed").strip()
    return _kv_line("Daemon", f"cancel failed ({err})")


def _format_python_version_error() -> str:
    ver = "{0}.{1}.{2}".format(
        sys.version_info[0], sys.version_info[1], sys.version_info[2]
    )
    return (
        "agent-voice-input requires Python 3.10+ (found {0} at {1}).\n"
        "Fix: install Python 3.10+ (macOS: 'brew install python'), "
        "or install with uv (auto-manages Python): 'uv tool install agent-voice-input'.\n".format(
            ver, sys.executable
        )
    )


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


def _format_config_error_recovery_hint(
    exc: Any,
    *,
    config_arg: str = "",
    env: Mapping[str, str] | None = None,
    for_offline_status: bool = False,
) -> str:
    """Build a targeted recovery hint for ConfigError without suggesting unsafe init --force resets."""
    from .config import expand_user_path

    raw_err = str(exc)
    src_kind = str(getattr(exc, "source_kind", "") or "").strip()
    src_path_str = str(getattr(exc, "source_path", "") or "").strip()
    src_env = os.environ if env is None else env

    if raw_err.startswith(("AGENT_VOICE_INPUT_HOME ", "AGENT_VOICE_INPUT_RUNTIME_DIR ")):
        return (
            "fix the environment path error above, then run 'agent-voice-input start'"
            if for_offline_status
            else ""
        )

    if src_kind == "env_encoding" or raw_err.startswith("cannot decode env file "):
        env_lbl = src_path_str or ".env"
        if for_offline_status:
            return f"re-save {env_lbl} as UTF-8, then run 'agent-voice-input start'"
        return f"Hint: re-save {env_lbl} as UTF-8 (plain UTF-8 encoding) and retry."

    eff_cfg_str = config_arg.strip() or str(src_env.get("AGENT_VOICE_INPUT_CONFIG") or "").strip()
    target_path: Path | None = None
    if src_path_str:
        target_path = Path(src_path_str)
    elif eff_cfg_str:
        target_path = expand_user_path(eff_cfg_str, env=src_env)

    if _is_personal_hotwords_target(target_path, src_env):
        if for_offline_status:
            return (
                "pass a config.toml path (or omit --config) instead of hotwords/personal.txt, "
                "then run 'agent-voice-input start'"
            )
        return (
            "Hint: hotwords/personal.txt is your personal hotwords file, not a config file; "
            "pass a config.toml path or omit --config."
        )

    if src_kind == "json" or (target_path is not None and target_path.suffix.lower() == ".json"):
        json_lbl = src_path_str or eff_cfg_str or "the JSON config file"
        if for_offline_status:
            return f"fix the JSON syntax/values in {json_lbl}, then run 'agent-voice-input start'"
        return (
            f"Hint: fix the JSON syntax/values in {json_lbl} and retry "
            "('init' only generates TOML configs)."
        )

    if target_path is not None and target_path.name.lower() in (".env", ".gitignore"):
        if for_offline_status:
            return (
                f"pass a config.toml path (or omit --config) instead of {target_path.name}, "
                "then run 'agent-voice-input start'"
            )
        return (
            f"Hint: {target_path.name} is not a TOML config file; "
            "pass a config.toml path or omit --config."
        )

    is_explicit_toml = (
        src_kind == "toml"
        and (target_path is None or target_path.suffix.lower() == ".toml")
    )
    if is_explicit_toml:
        cfg_flag = f" --config {shlex.quote(config_arg.strip())}" if config_arg.strip() else ""
        if for_offline_status:
            return (
                f"fix the config error above (or run 'agent-voice-input init{cfg_flag} --force' "
                "to reset config.toml; .env and hotwords/personal.txt are preserved), "
                "then run 'agent-voice-input start'"
            )
        return (
            f"Hint: check your config file syntax/values above, or run "
            f"'agent-voice-input init{cfg_flag} --force' to reset config.toml "
            "(.env and hotwords/personal.txt are preserved)."
        )

    if src_kind == "other" or (
        target_path is not None and target_path.suffix.lower() not in ("", ".toml", ".json")
    ):
        other_lbl = src_path_str or eff_cfg_str or "the target file"
        if for_offline_status:
            return (
                f"check your --config path ({other_lbl}) or fix the file directly, "
                "then run 'agent-voice-input start'"
            )
        return (
            f"Hint: check your --config path ({other_lbl}) or fix the file directly "
            "(pass a .toml config file or omit --config)."
        )

    return (
        "fix the config error above, then run 'agent-voice-input start'"
        if for_offline_status
        else ""
    )


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 10):
        sys.stderr.write(_format_python_version_error())
        return 1
    _configure_posix_ascii_stdio()
    args = _build_parser().parse_args(argv)
    _recover_parsed_text_args(args)
    if args.subcmd == "session-hook":
        from .session_title import run_session_hook

        return run_session_hook(cli_mode=args.cli, quiet_stdout=args.quiet)
    if args.subcmd == "remote-ctx":
        from ._remote_probe import pack_probe_stdout, run_probe

        raw_in = sys.stdin.buffer.read(131072)
        req_obj = json.loads(raw_in.decode("utf-8")) if raw_in.strip() else {}
        resp_obj = run_probe(req_obj if isinstance(req_obj, Mapping) else {})
        if args.raw_json or (isinstance(req_obj, Mapping) and req_obj.get("raw_json")):
            sys.stdout.buffer.write(
                json.dumps(resp_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
            )
        else:
            sys.stdout.buffer.write(pack_probe_stdout(resp_obj))
        sys.stdout.buffer.flush()
        return 0

    from .config import ConfigError, get_runtime_dir, load_config, load_env_files, redact_secrets
    from .control_ipc import DaemonAlreadyRunningError

    if args.subcmd == "integrate":
        return _cmd_integrate(
            status=bool(getattr(args, "status", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
            cli_targets=getattr(args, "cli", None),
            uninstall=bool(getattr(args, "uninstall", False)),
            as_json=bool(getattr(args, "as_json", False)),
            env=dict(os.environ),
        )
    if args.subcmd == "hotkey":
        return _cmd_hotkey(
            action=str(getattr(args, "hotkey_action", "") or ""),
            binding=getattr(args, "binding", None),
            cancel_binding=getattr(args, "cancel_binding", None),
            no_cancel=bool(getattr(args, "no_cancel", False)),
            force=bool(getattr(args, "force", False)),
            as_json=bool(getattr(args, "as_json", False)),
            env=dict(os.environ),
        )
    if args.subcmd == "init":
        try:
            return _cmd_init(
                config_path=getattr(args, "config", None),
                force=bool(args.force),
                asr_provider=getattr(args, "asr", None),
                refiner_provider=getattr(args, "refiner", None),
                hotkey=getattr(args, "hotkey", None),
                setup_hotkey=getattr(args, "setup_hotkey", None),
            )
        except ConfigError as exc:
            eff_env = _load_env_for_redaction(None, load_env_files_fn=load_env_files, config_error_cls=ConfigError)
            print(f"config error: {redact_secrets(str(exc), eff_env)}", file=sys.stderr)
            return 2
        except Exception as exc:
            eff_env = _load_env_for_redaction(None, load_env_files_fn=load_env_files, config_error_cls=ConfigError)
            print(f"error: {redact_secrets(str(exc), eff_env)}", file=sys.stderr)
            return 1
    ov = {
        k: getattr(args, a)
        for a, k in (
            ("hotkey", "hotkey.key"),
            ("asr", "asr.provider"),
            ("asr_model", "asr.model"),
            ("asr_api", "asr.api"),
            ("asr_effort", "asr.effort"),
            ("refiner", "refiner.provider"),
            ("refiner_model", "refiner.model"),
            ("refiner_api", "refiner.api"),
            ("effort", "refiner.effort"),
        )
        if getattr(args, a, None)
    }
    cfg: Config | None = None
    env: dict[str, str] | None = None
    try:
        if args.subcmd == "stop":
            try:
                env = load_env_files(None)
            except (OSError, ConfigError):
                env = dict(os.environ)
            return _cmd_stop(env)
        if args.subcmd == "status":
            from .config import format_archive_status_dict, resolve_credentials
            from .control_ipc import (
                describe_daemon_drift,
                probe_daemon_status,
                read_diag_history,
            )

            try:
                env = load_env_files(None, config_path=getattr(args, "config", None))
            except (OSError, ConfigError):
                env = dict(os.environ)
            rt_dir_st = get_runtime_dir(env, create=False)
            cfg_warn = ""
            cfg_exc: ConfigError | None = None
            try:
                cfg, env = load_config(
                    config_path=getattr(args, "config", None),
                    cli_overrides=ov,
                    is_macbook=_is_macbook_laptop(),
                )
            except ConfigError as exc:
                cfg = None
                cfg_exc = exc
                cfg_warn = str(exc)

            as_json = bool(getattr(args, "as_json", False))
            raw_hist = getattr(args, "history", None)
            hist_limit = max(0, min(500, int(raw_hist))) if raw_hist is not None else None
            resp = probe_daemon_status(rt_dir_st, timeout_sec=8.0, history=hist_limit)
            if resp.get("ok"):
                from .config import compute_config_signature, resolve_config_source_path

                if "archive" not in resp and cfg is not None:
                    resp["archive"] = format_archive_status_dict(cfg.archive)
                cfg_arg_st = getattr(args, "config", None)
                cfg_arg_for_sig = cfg_arg_st or (
                    cfg.config_path if cfg is not None and cfg.config_path else None
                )
                cur_cfg_sig = compute_config_signature(cfg_arg_for_sig, env)
                cur_cfg_path = resolve_config_source_path(cfg_arg_for_sig, env)
                cfg_flag_st = _format_cli_config_flag(cfg_arg_st, env)
                drift = describe_daemon_drift(
                    resp,
                    current_config_sig=cur_cfg_sig,
                    current_config_path=cur_cfg_path,
                )
                resp["code_drift"] = bool(drift["drifted"])
                resp["config_drift"] = bool(drift["config_drift"])
                resp["config_drift_reason"] = str(drift["config_drift_reason"] or "")
                if drift["drifted"]:
                    resp["current_version"] = drift["current_version"]
                    resp["current_build_id"] = drift["current_build_id"]
                    resp["drift_warning"] = f"{drift['reason']}; run 'agent-voice-input restart{cfg_flag_st}'"
                if as_json:
                    print(_json_dumps_stdout(resp, indent=2))
                else:
                    status_view: dict[str, Any] = dict(resp)
                    live_hk = status_view.get("hotkey")
                    if (
                        isinstance(live_hk, Mapping)
                        and live_hk.get("backend") == "linux_desktop"
                        and live_hk.get("live_queried") is False
                    ):
                        from .linux_hotkeys import describe_linux_hotkey_status

                        hk_scope = (
                            str(live_hk.get("scope") or "").strip().lower()
                            or ((cfg.hotkey.scope or "").strip().lower() if cfg is not None else "")
                            or "all"
                        )
                        status_view["hotkey"] = describe_linux_hotkey_status(env, scope=hk_scope)
                    creds_st = resolve_credentials(cfg, env) if cfg is not None else None
                    for line in _format_status_human(
                        status_view,
                        cfg=cfg,
                        creds=creds_st,
                        show_history=(hist_limit is not None),
                        cfg_flag=cfg_flag_st,
                    ):
                        print(line)
                    if cfg_warn:
                        print(_kv_line("Config", f"WARN ({redact_secrets(cfg_warn, env)})"))
                return 0
            if resp.get("error"):
                resp["error"] = redact_secrets(str(resp["error"]), env, cfg=cfg)
            if "archive" not in resp and cfg is not None:
                resp["archive"] = format_archive_status_dict(cfg.archive)
            if hist_limit is not None:
                disk_hist = read_diag_history(rt_dir_st, limit=hist_limit)
                resp["last_result"] = dict(disk_hist[-1]) if disk_hist else {}
                resp["recent_results"] = disk_hist
            if as_json:
                print(_json_dumps_stdout(resp, indent=2))
            else:
                cfg_arg_st = str(getattr(args, "config", "") or "").strip()
                cfg_flag_st = f" --config {shlex.quote(cfg_arg_st)}" if cfg_arg_st else ""
                cfg_fix_st = (
                    redact_secrets(
                        _format_config_error_recovery_hint(
                            cfg_exc,
                            config_arg=cfg_arg_st,
                            env=env,
                            for_offline_status=True,
                        ),
                        env,
                    )
                    if cfg_exc is not None
                    else ""
                )
                for line in _format_status_human(
                    resp,
                    cfg=cfg,
                    creds=None,
                    show_history=(hist_limit is not None),
                    cfg_warn=(redact_secrets(cfg_warn, env) if cfg_warn else ""),
                    cfg_flag=cfg_flag_st,
                    cfg_fix=cfg_fix_st,
                ):
                    print(line)
            return 1

        raw_cfg_arg = getattr(args, "config", None)
        pre_load_cfg_sig = ""
        pre_load_cfg_source = ""
        if args.subcmd == "daemon":
            from .config import compute_config_signature, resolve_config_source_path

            pre_load_cfg_sig = compute_config_signature(raw_cfg_arg, os.environ)
            pre_load_cfg_source = resolve_config_source_path(raw_cfg_arg, os.environ)
        cfg, env = load_config(
            config_path=raw_cfg_arg,
            cli_overrides=ov,
            is_macbook=_is_macbook_laptop(),
        )
        if args.subcmd == "daemon":
            from .daemon import VoiceInputDaemon

            VoiceInputDaemon(
                cfg,
                env=_sanitize_daemon_tmux_env(env),
                config_sig=pre_load_cfg_sig,
                config_path=pre_load_cfg_source,
            ).serve_forever()
            return 0
        if args.subcmd == "start":
            return _cmd_start(args, env, cfg=cfg)
        if args.subcmd == "restart":
            mac_preflight = _macos_gui_preflight(cfg, env, _build_daemon_child_env(os.environ))
            if mac_preflight.blocked_non_gui:
                print(mac_preflight.block_error, file=sys.stderr, flush=True)
                return 1
            if linux_err := _linux_desktop_preflight(env, require_verified_x11=True):
                print(linux_err, file=sys.stderr, flush=True)
                return 1
            rt_dir_rst = get_runtime_dir(env, create=False)
            prev_pid: int | None = None
            if rt_dir_rst.is_dir():
                from .control_ipc import _inspect_daemon_lock_holder

                locked, holder_pid = _inspect_daemon_lock_holder(rt_dir_rst)
                if locked and holder_pid is not None and holder_pid > 0:
                    prev_pid = holder_pid
                else:
                    cand_pid = _read_pid_file(rt_dir_rst / "daemon.pid")
                    if cand_pid > 0 and _probe_pid_liveness(cand_pid) == "alive":
                        prev_pid = cand_pid
            rc_stop = _cmd_stop(env, quiet=True)
            if rc_stop != 0:
                return rc_stop
            if not _wait_daemon_lock_free(rt_dir_rst, timeout_sec=2.0):
                print(
                    "error: previous daemon still holds daemon.lock; run 'agent-voice-input stop' and retry",
                    file=sys.stderr,
                )
                return 1
            return _cmd_start(
                args,
                env,
                cfg=cfg,
                restarted_from_pid=prev_pid,
                macos_preflight=mac_preflight,
            )
        if args.subcmd in ("toggle", "cancel"):
            from .control_ipc import send_control_command

            as_json = bool(getattr(args, "as_json", False))
            ctrl_timeout = FAST_IPC_TIMEOUTS[args.subcmd]
            rt_dir_st = get_runtime_dir(env, create=False)
            ctrl_req: dict[str, Any] = {"cmd": args.subcmd}
            if args.subcmd == "toggle":
                if bool(getattr(args, "desktop_hotkey", False)):
                    ctrl_req["desktop_hotkey"] = True
                if tmux_sock := str(getattr(args, "tmux_socket", "") or "").strip():
                    ctrl_req["tmux_socket"] = tmux_sock
                if tmux_pane := str(getattr(args, "tmux_pane", "") or "").strip():
                    ctrl_req["tmux_pane"] = tmux_pane
                if tmux_tty := str(getattr(args, "tmux_client_tty", "") or "").strip():
                    ctrl_req["tmux_client_tty"] = tmux_tty
            elif getattr(args, "seq_id", None) is not None:
                ctrl_req["seq_id"] = int(args.seq_id)
            try:
                resp = send_control_command(
                    rt_dir_st,
                    ctrl_req,
                    timeout_sec=ctrl_timeout,
                )
                if as_json:
                    print(_json_dumps_stdout(resp, indent=2))
                else:
                    print(_format_control_action_human(args.subcmd, resp))
                return 0 if resp.get("ok") else 1
            except Exception as exc:
                msg = (
                    "agent-voice-input daemon control request timed out"
                    if isinstance(exc, (TimeoutError, socket.timeout))
                    else "agent-voice-input daemon is not running (run 'agent-voice-input start' first)"
                )
                print(msg, file=sys.stderr)
                return 1
        if args.subcmd == "once":
            return _cmd_once(args, cfg, env)
        if args.subcmd == "retry":
            return _cmd_retry(args, cfg, env)
        if args.subcmd == "hotwords":
            return _cmd_hotwords(args, cfg, env)
        if args.subcmd == "doctor":
            return _cmd_doctor(
                cfg,
                env,
                ping=bool(getattr(args, "ping", False)),
                remote_ping=bool(getattr(args, "remote_ping", False)),
                no_infer=bool(getattr(args, "no_infer", False)),
                as_json=bool(getattr(args, "as_json", False)),
                config_arg=getattr(args, "config", None),
            )
        if args.subcmd == "diagnose":
            from .diagnose import run_diagnose_command

            return run_diagnose_command(
                cfg,
                env,
                runtime_dir=str(getattr(args, "runtime_dir", "") or ""),
                window_title=str(getattr(args, "window_title", "") or ""),
                last=int(getattr(args, "last", 10)),
                as_json=bool(getattr(args, "as_json", False)),
            )
        if args.subcmd == "key-test":
            if sys.platform == "darwin":
                from .platform_macos import run_macos_key_test

                return run_macos_key_test(cfg, seconds=args.seconds, env=env)
            from .platform_wsl import is_wsl

            if is_wsl(env):
                from .platform_wsl import run_key_test

                return run_key_test(cfg, seconds=args.seconds)
            return _cmd_linux_key_test(env, as_json=bool(getattr(args, "as_json", False)))
    except DaemonAlreadyRunningError as exc:
        pid_tag = f" (pid={exc.pid})" if exc.pid else ""
        print(
            f"agent-voice-input daemon is already running{pid_tag}; "
            "run 'agent-voice-input restart' or 'agent-voice-input stop'",
            file=sys.stderr,
        )
        return 1
    except ConfigError as exc:
        eff_env = _load_env_for_redaction(env, load_env_files_fn=load_env_files, config_error_cls=ConfigError)
        raw_err = str(exc)
        print(f"config error: {redact_secrets(raw_err, eff_env, cfg=cfg)}", file=sys.stderr)
        if cfg is None and getattr(args, "subcmd", None) != "init":
            cfg_arg = str(getattr(args, "config", "") or "").strip()
            hint = _format_config_error_recovery_hint(
                exc,
                config_arg=cfg_arg,
                env=eff_env,
                for_offline_status=False,
            )
            if hint:
                print(redact_secrets(hint, eff_env, cfg=cfg), file=sys.stderr)
        return 2
    except Exception as exc:
        eff_env = _load_env_for_redaction(env, load_env_files_fn=load_env_files, config_error_cls=ConfigError)
        print(f"error: {redact_secrets(str(exc), eff_env, cfg=cfg)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
