"""CLI setup commands (init, integrate, hotkey) and Linux/tmux shortcut installers."""
from __future__ import annotations

import json, os, shlex, stat, sys, time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import _os_compat
from .cli_common import (
    _KV_LABEL_WIDTH,
    _chatgpt_status_category,
    _format_agy_opt_in_tip,
    _format_auth_login_cmd,
    _format_codex_cli_audio_opt_in_tip,
    _format_codex_cli_audio_quota_notice,
    _format_codex_cli_upgrade_tip,
    _format_pipeline_rows,
    _is_personal_hotwords_target,
    _json_dumps_stdout,
    _kv_line,
    _resolve_invalid_credential_state,
    _resolve_placeholder_state,
    _stage2_only_key_labels,
    _which_from_env,
)

if TYPE_CHECKING:
    from .config import Config, ProviderCredentials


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
        '# "auto" prefers the owning provider when an explicit `model` unambiguously matches a configured key; otherwise selects the first configured API key: openrouter -> dashscope -> doubao -> deepseek -> openai -> gemini -> groq -> siliconflow\n'
        '# Optional zero-API-key single-hop opt-in (excluded from "auto" for agy): provider = "agy" (fast, default gemini-helium, requires agy >= 1.6.7) or provider = "codex-cli" (ChatGPT subscription; two-stage ASR+refiner remains recommended for heavy dictation)\n'
        f'provider = "{asr_provider}"\n\n'
        '# Thinking budget: "" (recommended low-latency default: "none") | "default" | "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max"\n'
        '# effort = ""\n\n'
        "[refiner]\n"
        '# "auto" prefers signed-in ChatGPT OAuth (`agent-voice-input auth login`), then a ChatGPT-signed-in local Codex CLI (`codex-cli`), then configured API keys (openrouter -> deepseek -> dashscope -> gemini -> ...), or falls back to "off"\n'
        '# To reuse a local Antigravity CLI (`agy >= 1.6.7`) login instead, set provider = "agy" explicitly (excluded from "auto" because OS-keyring login/billing mode cannot be verified offline; verify with `agent-voice-input doctor --ping`)\n'
        f'provider = "{refiner_provider}"\n\n'
        '# Thinking budget: "" (recommended default: "low" for chatgpt, codex-cli, openai, agy, and openrouter; "none" for explicit gpt-6-luna on chatgpt/official openai and other providers) | "default" | "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max"\n'
        '# effort = ""\n\n'
        "[archive]\n"
        "# Optional local dictation history under ~/.agent-voice-input/ (0700 dirs, 0600 files; both off by default)\n"
        "# save_transcripts = false    # Monthly 16-field JSONL in transcripts/YYYY-MM.jsonl\n"
        "# save_audio = false          # 16 kHz 64 kbps MP3 in audio/<id>.mp3 (audio_max_count = 1000; 0 = unlimited)\n"
    )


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

# OpenRouter [Global] (aggregator: Stage 1 microsoft/mai-transcribe-2.5 + Stage 2 google/gemini-3.8-flash)
# Console: https://openrouter.ai/keys
# OPENROUTER_API_KEY="sk-or-..."

# OpenAI [Global] (Stage 1 gpt-transcribe or single-hop gpt-audio-1.5/gpt-audio-mini + Stage 2 gpt-6.1-terra)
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
# Official ChatGPT OAuth (`agent-voice-input auth login`, auto-preferred once signed in),
# a ChatGPT-signed-in local Codex CLI (`codex-cli`, auto-detected when OAuth is not set),
# or Antigravity CLI (`refiner.provider = "agy"`) can also drive Stage 2 refinement when
# paired with Stage 1 ASR.

# Volcengine Ark (Stage 2 Refiner: doubao-seed-2-0-mini-260428)
# ARK_API_KEY="..."

# Proxy (optional): HTTPS_PROXY / HTTP_PROXY / NO_PROXY can be exported in your shell or set here (shell env takes precedence; HTTP/HTTPS proxies only, SOCKS5 not supported).
"""


_INIT_GITIGNORE_CONTENT = "/*\n!/.gitignore\n!/hotwords/\n"


def _write_init_file_0600(cfg_dir: Path, target: Path, content: str, *, force: bool) -> str:
    from .config import ConfigError

    try:
        st = os.lstat(target)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        raise ConfigError(f"cannot inspect {target}: {exc}") from None

    if st is not None and stat.S_ISDIR(st.st_mode):
        raise ConfigError(f"cannot overwrite directory: {target}")

    raw_bytes = content.encode("utf-8")
    if not force:
        if st is not None:
            return "kept"
        try:
            fd = _os_compat.create_private_exclusive_fd(target, 0o600)
        except FileExistsError:
            return "kept"
        except OSError as exc:
            raise ConfigError(f"cannot create {target}: {exc}") from None
        closed = False
        try:
            fobj = os.fdopen(fd, "wb")
            closed = True
            with fobj as f:
                f.write(raw_bytes)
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

    if st is not None and _os_compat.is_reparse_link(st):
        # Deliberate exception: `init --force` replaces a symlink target entry itself
        # (never following it to overwrite the pointed-to victim), whereas
        # `atomic_write_private_bytes` refuses symlink targets.
        tmp_path = cfg_dir / f".{target.name}.init.{os.getpid()}.{time.monotonic_ns()}.tmp"
        fd = _os_compat.create_private_exclusive_fd(tmp_path, 0o600)
        closed = False
        try:
            fobj = os.fdopen(fd, "wb")
            closed = True
            with fobj as f:
                f.write(raw_bytes)
                f.flush()
            _os_compat.replace_file(tmp_path, target)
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
        return "overwritten"

    _os_compat.atomic_write_private_bytes(target, raw_bytes, mode=0o600, dir_sync=False)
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
    binary = getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(
            str(target),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow | binary,
            0o644,
        )
    except FileExistsError:
        return "kept"
    except OSError as exc:
        raise ConfigError(f"cannot create {target}: {exc}") from None

    closed = False
    try:
        if hasattr(os, "fchmod"):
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
        if _os_compat.is_reparse_link(dir_st) or not stat.S_ISDIR(dir_st.st_mode):
            raise ConfigError(f"unsafe config parent directory (not a real directory): {cfg_dir}")
        return
    ensure_secure_dir(cfg_dir)


def _format_init_unready_refiner_row(
    pipe: Mapping[str, Any],
    *,
    cfg: Config,
    creds: ProviderCredentials,
    env: Mapping[str, str] | None = None,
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
        unsafe_err = str(ref_info.get("unsafe_cli_error") or "").strip()
        unsafe_var = str(ref_info.get("unsafe_cli_var") or "").strip()
        if unsafe_err:
            from .config import redact_secrets

            extra_secrets = creds.all_secret_values() if creds is not None else ()
            unsafe_err = redact_secrets(unsafe_err, env, cfg=cfg, extra_secrets=extra_secrets)
        if r_prov == "agy":
            if unsafe_err:
                return _kv_line("Refiner", f"{base} (unsafe {unsafe_var or 'AGY_BIN'}: {unsafe_err})")
            return _kv_line("Refiner", f"{base} (agy CLI not found)")
        if r_prov == "codex-cli":
            c_st = str(ref_info.get("codex_cli_state") or "").strip().lower()
            if unsafe_err:
                detail = f"unsafe {unsafe_var or 'CODEX_BIN'}: {unsafe_err}"
            elif c_st == "missing_cli":
                detail = "codex CLI not found; install Codex CLI, run 'agent-voice-input auth login', or switch [refiner].provider"
            elif c_st == "not_logged_in":
                detail = "not logged in; run 'codex login' (ChatGPT subscription) or 'agent-voice-input auth login'"
            elif c_st == "other_auth":
                detail = "Codex CLI uses API key, not ChatGPT subscription; run 'codex login' (ChatGPT) or 'agent-voice-input auth login'"
            elif c_st == "skipped":
                detail = "probe skipped in isolated env"
            else:
                detail = "status probe failed; check 'codex login status' or run 'agent-voice-input auth login'"
            return _kv_line("Refiner", f"{base} ({detail})")
        if r_prov == "chatgpt":
            status_cat = _chatgpt_status_category(ref_info)
            login_cmd = _format_auth_login_cmd(str(ref_info.get("auth_profile") or ""))
            if status_cat == "config_conflict":
                detail = "config conflict; clear [refiner].base_url / api_key_env or switch [refiner].provider"
            elif status_cat == "corrupted":
                detail = (
                    "auth store error; check chatgpt.json storage permissions and integrity "
                    f"before running '{login_cmd}', or switch [refiner].provider"
                )
            elif status_cat == "permissions_error":
                from .openai_oauth import open_permissions_fix_hint

                perm_hint = open_permissions_fix_hint()
                detail = (
                    f"auth permissions {perm_hint}; or re-run '{login_cmd}'"
                    if perm_hint.startswith("too open")
                    else f"auth permissions too open ({perm_hint}); or re-run '{login_cmd}'"
                )
            elif status_cat == "missing_scope":
                detail = f"missing direct scope; run '{login_cmd}' or switch [refiner].provider"
            elif status_cat == "reauth_required":
                detail = f"re-login required; run '{login_cmd}' or switch [refiner].provider"
            elif status_cat == "logged_out":
                detail = f"logged out; run '{login_cmd}' or switch [refiner].provider"
            else:
                detail = f"not logged in; run '{login_cmd}' or switch [refiner].provider"
            return _kv_line("Refiner", f"{base} ({detail})")
        return _kv_line("Refiner", f"{base} (missing API key)")
    if r_prov == "chatgpt":
        return _kv_line(
            "Refiner",
            f"{base} (ChatGPT OAuth signed in — uses official ChatGPT subscription quota; "
            "add 1 Stage 1 speech key, or switch [refiner].provider if quota is unavailable)",
        )
    src_note = ""
    if r_prov == "agy":
        src_note = "local agy CLI login"
    elif r_prov == "codex-cli":
        src_note = "local codex CLI login"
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
        from .integrate import ALL_CLIS

        raise ValueError(f"--cli must specify 'all' or one or more of: {', '.join(ALL_CLIS)}")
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
        is_all, selected = _normalize_targets(parsed_targets, platform=platform, env=env)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    eff_which = which_fn if which_fn is not None else _which_from_env(env)
    if status:
        statuses = inspect_integrations(
            home_dir=home_dir,
            env=env,
            platform=platform,
            which_fn=eff_which,
            targets=(None if is_all else selected),
        )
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


_TMUX_SHORTCUT_MARKER: str = "# agent-voice-input: tmux pane voice toggle"


def _render_tmux_pane_shortcut_line(env: Mapping[str, str]) -> str:
    """Build a 1-line ~/.tmux.conf binding that passes exact socket/pane/tty to ``toggle``."""
    from .linux_hotkeys_gnome import build_gnome_hotkey_command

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
    if sys.platform != "linux" or is_wsl(src_env):
        plat_tag = "darwin" if sys.platform == "darwin" else ("wsl2" if sys.platform == "linux" else sys.platform)
        msg = (
            f"'hotkey {act}' manages native Linux desktop shortcuts (GNOME gsettings / KDE Plasma kglobalaccel). "
            "On macOS, Windows, and WSL2, configure [hotkey].key in config.toml "
            "(~/.agent-voice-input/config.toml on macOS/WSL2 or %LOCALAPPDATA%\\agent-voice-input\\config.toml on Windows) "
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
        get_linux_hotkey_status,
        remove_linux_hotkeys,
        setup_linux_hotkeys,
    )
    from .linux_hotkeys_gnome import build_gnome_hotkey_command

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
    from .cli_common import _format_integrate_tip_lines, _is_macbook_laptop
    from .config import (
        VALID_ASR_PROVIDERS,
        VALID_REFINER_PROVIDERS,
        Config,
        ConfigError,
        detect_legacy_config_migration_hint,
        ensure_app_dir,
        load_config,
        load_env_files,
        normalize_asr_provider,
        normalize_refiner_provider,
        redact_secrets,
        resolve_app_home_dir,
        resolve_target_config_paths,
        validate_hotkey_for_platform,
    )
    from .platform_windows import is_native_windows
    from .platform_wsl import is_wsl

    src_env = os.environ if env is None else env
    plat_tag = (
        "darwin"
        if sys.platform == "darwin"
        else ("windows" if is_native_windows() else ("wsl" if is_wsl(src_env) else "linux"))
    )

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
        print(
            _kv_line(
                "Voice",
                'say "add <term> to hotwords" or "change <term> to lowercase in hotwords" during Stage 2 dictation to update personal.txt by voice',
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
        if plat_tag == "windows":
            print(
                _kv_line(
                    "Note",
                    "ffmpeg not installed (optional on Windows: WASAPI records 16 kHz WAV natively "
                    "and ASR falls back to WAV upload; install via 'winget install Gyan.FFmpeg' "
                    "for smaller MP3 uploads)",
                )
            )
        else:
            host_dep_missing = True
            ff_cmd = "brew install ffmpeg" if plat_tag == "darwin" else "sudo apt install ffmpeg"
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

    from .refiner import resolve_pipeline_snapshot

    pipe_snap = resolve_pipeline_snapshot(eff_cfg, env=eff_env)
    creds = pipe_snap.creds
    pipe = pipe_snap.explain(eff_cfg, eff_env)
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
    codex_tip = _format_codex_cli_upgrade_tip(pipe, cfg=eff_cfg, env=eff_env)
    agy_tip = _format_agy_opt_in_tip(pipe, cfg=eff_cfg, env=eff_env)
    codex_audio_quota = _format_codex_cli_audio_quota_notice(pipe)
    codex_audio_opt_tip = _format_codex_cli_audio_opt_in_tip(
        pipe, cfg=eff_cfg, env=eff_env, codex_cli_status=pipe_snap.codex_cli_status
    )

    if cli_cfg_str:
        if plat_tag == "windows":
            quoted_cfg = f'"{cli_cfg_str}"' if any(ch.isspace() for ch in cli_cfg_str) else cli_cfg_str
            cfg_flag = f" --config {quoted_cfg}"
        else:
            cfg_flag = f" --config {shlex.quote(cli_cfg_str)}"
    else:
        cfg_flag = ""
    doc_cmd = f"agent-voice-input doctor{cfg_flag} --ping"
    start_cmd = f"agent-voice-input start{cfg_flag}"
    verify_and_start_cmd = (
        f"{doc_cmd}; if ($LASTEXITCODE -eq 0) {{ {start_cmd} }}"
        if plat_tag == "windows"
        else f"{doc_cmd} && {start_cmd}"
    )
    asr_info = pipe.get("asr") if isinstance(pipe.get("asr"), Mapping) else {}
    asr_prov_low = str(asr_info.get("provider") or "").strip().lower()
    asr_is_codex_cli = asr_prov_low == "codex-cli"
    asr_is_agy = asr_prov_low == "agy"
    asr_is_local_cli = asr_prov_low in ("codex-cli", "agy")
    ref_info = pipe.get("refiner") if isinstance(pipe.get("refiner"), Mapping) else {}
    ref_unsafe_err = str(ref_info.get("unsafe_cli_error") or "").strip()
    ref_unsafe_var = str(ref_info.get("unsafe_cli_var") or "").strip()
    if str(ref_info.get("provider") or "") != "agy" and not asr_is_agy:
        from .config import inspect_agy_bin

        _, agy_env_err = inspect_agy_bin(eff_env)
        if agy_env_err:
            print(
                _kv_line(
                    "Warning",
                    f'AGY_BIN is unsafe ({agy_env_err}); fix or unset AGY_BIN before enabling provider = "agy"',
                )
            )
    print()
    if asr_ready:
        if ref_unsafe_err:
            unsafe_var = ref_unsafe_var or ("AGY_BIN" if str(ref_info.get("provider") or "") == "agy" else "CODEX_BIN")
            print(
                _kv_line(
                    "Status",
                    f"Stage 1 key found, but Stage 2 {unsafe_var} path is unsafe (fix before starting)",
                )
            )
        elif host_dep_missing:
            asr_ready_lbl = "Stage 1 ASR ready" if asr_is_local_cli else "Stage 1 key found"
            print(_kv_line("Status", f"{asr_ready_lbl}, but host dependency missing (see Warning above)"))
        else:
            print(_kv_line("Status", "ready out of the box (local check; run 'doctor --ping' to verify connectivity)"))
        for row in _format_pipeline_rows(pipe, cfg=eff_cfg, creds=creds, env=eff_env, show_auto_source=True):
            print(row)
        if codex_audio_quota:
            print(_kv_line("Quota", codex_audio_quota))
        if ref_unsafe_err:
            unsafe_var = ref_unsafe_var or ("AGY_BIN" if str(ref_info.get("provider") or "") == "agy" else "CODEX_BIN")
            print(
                _kv_line(
                    "Note",
                    f"Fix unsafe {unsafe_var} (use a safe absolute executable path) or switch [refiner].provider before starting.",
                )
            )
        elif (
            str(ref_info.get("configured_provider") or "") == "auto"
            and str(ref_info.get("provider") or "") == "off"
            and not bool(ref_info.get("bypassed"))
        ):
            agy_tail = (
                ""
                if agy_tip
                else ' (for Antigravity CLI, set refiner.provider = "agy" explicitly)'
            )
            print(
                _kv_line(
                    "Note",
                    "Stage 1 ASR can dictate raw transcripts right away. "
                    "For Stage 2 refinement, run 'agent-voice-input auth login' or add an LLM key "
                    f"(e.g. DEEPSEEK_API_KEY / DASHSCOPE_API_KEY / OPENROUTER_API_KEY){agy_tail}.",
                )
            )
        else:
            print(
                _kv_line(
                    "Note",
                    f"No need to edit {cred_target_label} unless you want a different provider.",
                )
            )
        if codex_tip:
            print(_kv_line("Tip", codex_tip))
        if agy_tip:
            print(_kv_line("Tip", agy_tip))
        if ref_unsafe_err:
            unsafe_var = "AGY_BIN" if str(ref_info.get("provider") or "") == "agy" else "CODEX_BIN"
            print(
                _kv_line(
                    "Next",
                    f"fix {unsafe_var} (or switch [refiner].provider), then run '{doc_cmd}'",
                )
            )
        else:
            print(
                _kv_line(
                    "Next",
                    verify_and_start_cmd,
                )
            )
    elif asr_is_codex_cli:
        asr_unsafe_err = str(asr_info.get("unsafe_cli_error") or "").strip()
        asr_unsafe_var = str(asr_info.get("unsafe_cli_var") or "").strip() or "CODEX_BIN"
        c_state = str(asr_info.get("codex_cli_state") or "").strip().lower()
        c_reason = str(asr_info.get("reason") or "").strip()
        if asr_unsafe_err:
            print(
                _kv_line(
                    "Status",
                    f"Stage 1 {asr_unsafe_var} path is unsafe (fix before starting)",
                )
            )
            next_codex = f"fix {asr_unsafe_var} (or switch [asr].provider), then run '{doc_cmd}'"
        elif c_state == "not_logged_in":
            print(_kv_line("Status", 'asr.provider = "codex-cli" configured, but Codex CLI is not logged in'))
            next_codex = f"run 'codex login' (with a ChatGPT subscription), then run '{verify_and_start_cmd}'"
        elif c_state == "missing_cli":
            print(_kv_line("Status", 'asr.provider = "codex-cli" configured, but \'codex\' CLI not found in PATH'))
            next_codex = f"install Codex CLI ('codex') or set CODEX_BIN (or switch [asr].provider), then run '{doc_cmd}'"
        elif c_state == "other_auth":
            print(_kv_line("Status", 'asr.provider = "codex-cli" requires a ChatGPT subscription login'))
            next_codex = f"re-login via 'codex login' with a ChatGPT subscription (or switch [asr].provider), then run '{doc_cmd}'"
        else:
            detail_txt = c_reason or "status probe failed"
            print(_kv_line("Status", f'asr.provider = "codex-cli" is not ready ({detail_txt})'))
            next_codex = f"verify 'codex login status' works (or switch [asr].provider), then run '{doc_cmd}'"
        for row in _format_pipeline_rows(pipe, cfg=eff_cfg, creds=creds, env=eff_env, show_auto_source=True):
            print(row)
        print(_kv_line("Next", next_codex))
    elif asr_is_agy:
        asr_unsafe_err = str(asr_info.get("unsafe_cli_error") or "").strip()
        asr_unsafe_var = str(asr_info.get("unsafe_cli_var") or "").strip() or "AGY_BIN"
        if asr_unsafe_err:
            print(
                _kv_line(
                    "Status",
                    f"Stage 1 {asr_unsafe_var} path is unsafe (fix before starting)",
                )
            )
            next_agy = f"fix {asr_unsafe_var} (or switch [asr].provider), then run '{doc_cmd}'"
        else:
            print(_kv_line("Status", 'asr.provider = "agy" configured, but \'agy\' CLI not found in PATH'))
            next_agy = f"install Antigravity CLI ('agy' >= 1.6.7) or set AGY_BIN (or switch [asr].provider), then run '{doc_cmd}'"
        for row in _format_pipeline_rows(pipe, cfg=eff_cfg, creds=creds, env=eff_env, show_auto_source=True):
            print(row)
        print(_kv_line("Next", next_agy))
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
        if ref_row := _format_init_unready_refiner_row(pipe, cfg=eff_cfg, creds=creds, env=eff_env):
            print(ref_row)
        if codex_tip:
            print(_kv_line("Tip", codex_tip))
        if codex_audio_opt_tip:
            print(_kv_line("Tip", codex_audio_opt_tip))
        if agy_tip:
            print(_kv_line("Tip", agy_tip))
        pad = " " * _KV_LABEL_WIDTH
        if plat_tag == "windows":
            open_line = f'{pad}   Open: notepad "{cred_target_label}"  (or: code "{cred_target_label}")'
        else:
            quoted_env = shlex.quote(cred_target_label)
            mac_edit_note = (
                f"\n{pad}   (macOS: avoid TextEdit smart quotes; use nano, vim, or VS Code)"
                if plat_tag == "darwin"
                else ""
            )
            open_line = f"{pad}   Open: nano {quoted_env}  (or: code {quoted_env}){mac_edit_note}"
        print(
            f"{_kv_line('Next', f'1. Edit {cred_target_label} — remove leading # and add 1 Stage 1 speech key:')}\n"
            f"{open_line}\n"
            f"{pad}   - Mainland China: DASHSCOPE_API_KEY (https://bailian.console.aliyun.com/) or DEEPSEEK_API_KEY\n"
            f"{pad}   - Global:         OPENROUTER_API_KEY (https://openrouter.ai/keys), OPENAI_API_KEY, or GEMINI_API_KEY\n"
            f'{pad}   - Zero-API-key:   set [asr] provider = "agy" (fast, agy >= 1.6.7) or "codex-cli" (ChatGPT)\n'
            f"{pad}2. Verify & start: {verify_and_start_cmd}"
        )

    if plat_tag != "windows":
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
