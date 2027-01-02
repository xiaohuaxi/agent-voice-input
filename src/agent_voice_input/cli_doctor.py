"""CLI doctor diagnostics command and host/pipeline/hotwords/session health checks."""
from __future__ import annotations

import dataclasses, json, os, stat, sys
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__, _os_compat
from .cli_common import (
    _display_env_file_path,
    _format_agy_opt_in_tip,
    _format_auth_login_cmd,
    _format_cli_config_flag,
    _format_codex_cli_audio_opt_in_tip,
    _format_codex_cli_audio_quota_notice,
    _format_codex_cli_upgrade_tip,
    _inspect_hotwords_path_info,
    _is_doubao_single_header_auth,
    _json_dumps_stdout,
    _resolve_asr_effective_key,
    _resolve_invalid_credential_state,
    _resolve_placeholder_state,
    _stage2_only_key_labels,
    _stage_invalid_credential,
    _stage_placeholder_key,
    _which_from_env,
)

if TYPE_CHECKING:
    from .config import Config, ProviderCredentials
    from .http_transport import HttpTransport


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


def _is_macos_modifier_hotkey(raw_key: str) -> bool:
    k = (raw_key or "RControl").strip().lower() or "rcontrol"
    return k in _MACOS_MODIFIER_HOTKEYS


def _command_matches_voice_hook(val: Any, *, managed_script_path: Path | None = None) -> bool:
    from .integrate import _is_any_voice_hook

    return _is_any_voice_hook(val, managed_script_path=managed_script_path)


def _event_entries_have_voice_hook(
    entries: Any, *, managed_script_path: Path | None = None
) -> bool:
    if not isinstance(entries, list):
        return False
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        if _command_matches_voice_hook(item.get("command"), managed_script_path=managed_script_path):
            return True
        nested = item.get("hooks")
        if isinstance(nested, list):
            for sub in nested:
                if isinstance(sub, Mapping) and _command_matches_voice_hook(
                    sub.get("command"), managed_script_path=managed_script_path
                ):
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


def _hook_map_has_voice_hook(obj: Any, *, managed_script_path: Path | None = None) -> bool:
    if not isinstance(obj, Mapping):
        return False
    for key, val in obj.items():
        if key in _KNOWN_HOOK_EVENT_NAMES and _event_entries_have_voice_hook(
            val, managed_script_path=managed_script_path
        ):
            return True
        if isinstance(val, Mapping):
            for sub_key, sub_val in val.items():
                if sub_key in _KNOWN_HOOK_EVENT_NAMES and _event_entries_have_voice_hook(
                    sub_val, managed_script_path=managed_script_path
                ):
                    return True
    return False


def _json_has_voice_hook_command(
    data: Any, *, is_hooks_file: bool, managed_script_path: Path | None = None
) -> bool:
    if not isinstance(data, Mapping):
        return False
    if "hooks" in data and _hook_map_has_voice_hook(
        data.get("hooks"), managed_script_path=managed_script_path
    ):
        return True
    if is_hooks_file:
        return _hook_map_has_voice_hook(data, managed_script_path=managed_script_path)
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
        st = os.lstat(sdir)
        if not _os_compat.is_reparse_link(st) and stat.S_ISDIR(st.st_mode):
            return sum(
                1
                for e in sdir.iterdir()
                if e.name.endswith(".json") and not e.name.startswith(".")
            )
    except OSError:
        return 0
    return 0


def _inspect_hook_summary(
    env: Mapping[str, str], rt_dir: Path, *, platform_kind: str | None = None
) -> str:
    from .config import ConfigError, expand_user_path

    eff_plat = platform_kind if platform_kind is not None else _os_compat.host_platform_tag(env)
    win_hook_script: Path | None = None
    if eff_plat == "windows":
        from .integrate import _resolve_home, _windows_hook_script_path

        try:
            win_hook_script = _windows_hook_script_path(
                _resolve_home(None, env), env, home_explicit=False
            )
        except ConfigError:
            win_hook_script = None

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
                            parsed_json,
                            is_hooks_file=(p.name.lower() == "hooks.json"),
                            managed_script_path=win_hook_script,
                        )
                    else:
                        matched = _toml_has_codex_voice_hook(hook_txt)
                    if matched:
                        configured.append(label)
                        break
            except OSError:
                continue
    if eff_plat == "windows":
        from .integrate import inspect_integrations

        ps_statuses = inspect_integrations(
            env=env,
            platform="windows",
            targets=("powershell",),
            which_fn=_which_from_env(env),
        )
        if ps_statuses:
            ps_st = ps_statuses[0]
            if ps_st.configured:
                configured.append("powershell")
            elif ps_st.detected_via and not ps_st.error:
                configured.append(f"powershell (partial: {ps_st.detected_via})")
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
    windows_bridge_conflicts: list[dict[str, Any]] = dataclasses.field(default_factory=list)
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
    asr_unsafe_cli_error: str = ""
    refiner_unsafe_cli_error: str = ""
    oauth_status: Mapping[str, Any] | None = None
    codex_cli_status: Mapping[str, Any] | None = None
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


def _doctor_check_env_and_ffmpeg(st: _DoctorState) -> None:
    from .audio_proc import resolve_ffmpeg_bin
    from .config import default_env_file_candidates, detect_legacy_config_migration_hint
    from .platform_windows import is_native_windows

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
        if _os_compat.has_open_posix_mode(st_env):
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
        if is_native_windows():
            st.ffmpeg_ok = False
            st.emit(
                "[ffmpeg]    INFO not installed (optional on Windows: WASAPI records 16 kHz WAV natively "
                "and ASR falls back to WAV upload; install via 'winget install Gyan.FFmpeg' for smaller MP3 uploads)"
            )
        else:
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
    from .cli_common import _is_macbook_laptop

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


def _doctor_check_windows_host(st: _DoctorState) -> None:
    from .config import ConfigError, validate_hotkey_for_platform
    from .control_ipc import _inspect_daemon_lock_holder
    from .platform_windows import format_bridge_conflict_warning, probe_windows_host

    st.platform_kind = "windows"
    try:
        validate_hotkey_for_platform(st.cfg.hotkey.key, "windows")
    except ConfigError as exc:
        st.mark_failed("host")
        st.emit(f"[hotkey]    FAIL {exc}")
    ignore_ppids: list[int] = []
    if st.rt_dir.is_dir():
        locked, holder_pid = _inspect_daemon_lock_holder(st.rt_dir)
        if locked and holder_pid is not None and holder_pid > 0:
            ignore_ppids.append(holder_pid)
    w = probe_windows_host(
        st.cfg, st.env, announce_slow=(not st.as_json), ignore_ppids=ignore_ppids
    )
    st.fg_title = str(w.get("fg_title") or "")
    st.fg_process = str(w.get("fg_process") or "")
    ps_ok = bool(w.get("powershell_ok"))
    winmm_n = int(w.get("winmm_devs") or 0)
    has_wasapi_key = "wasapi_ok" in w
    wasapi_ok = bool(w.get("wasapi_ok")) if has_wasapi_key else (winmm_n > 0)
    wasapi_state = str(w.get("wasapi_state") or "").strip()
    ui_info = f" ui_lang={w.get('ui_lang')}" if w.get("ui_lang") else ""
    wasapi_lbl = "OK" if wasapi_ok else "FAIL"
    wasapi_detail = f" ({wasapi_state})" if (not wasapi_ok and wasapi_state) else ""
    st.emit(f"[win-audio] WASAPI={wasapi_lbl}{wasapi_detail}, winmm waveIn devs={winmm_n}")
    st.emit(
        f"[win-shim]  PowerShell 5.1={'OK (' + str(w.get('ps_version')) + ')' if ps_ok else 'FAIL'} "
        f"fg={w.get('fg_process')!r}{ui_info}"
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
        st.emit_fix(
            r"ensure Windows PowerShell 5.1 (%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe) is available"
        )
    elif not wasapi_ok:
        st.mark_failed("host")
        low_ws = wasapi_state.lower()
        if "no_default" in low_ws or "inactive" in low_ws:
            st.emit_fix(
                "select a default microphone in Windows Settings -> System -> Sound -> Input (start ms-settings:sound)"
            )
        else:
            st.emit_fix(
                "enable microphone access in Windows Settings -> Privacy & security -> Microphone "
                "(start ms-settings:privacy-microphone)"
            )
    conflicts = w.get("bridge_conflicts")
    if isinstance(conflicts, list) and conflicts:
        st.windows_bridge_conflicts = [dict(c) for c in conflicts if isinstance(c, Mapping)]
        if warn_txt := format_bridge_conflict_warning(st.cfg.hotkey.key, st.windows_bridge_conflicts):
            st.emit(f"[hotkey]    WARN {warn_txt}")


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
    from .platform_windows import is_native_windows
    from .platform_wsl import is_wsl

    if sys.platform == "darwin":
        _doctor_check_macos_host(st)
    elif is_native_windows():
        _doctor_check_windows_host(st)
    elif is_wsl(st.env):
        _doctor_check_wsl_host(st)
    else:
        _doctor_check_linux_host(st)


def _is_alternative_provider_placeholder(
    stage: str,
    provider: str,
    cfg: Config,
    creds: ProviderCredentials,
    env: Mapping[str, str],
    placeholder_keys: frozenset[str],
) -> bool:
    """Return True when an alternative provider's effective credentials rely on a .env template placeholder."""
    _ = env
    if not placeholder_keys:
        return False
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
        if raw_ref_reason.startswith("auto priority ("):
            ref_info["reason"] = f"placeholder key in .env: {st.ref_placeholder_key}"
        elif "placeholder key" not in raw_ref_reason:
            ref_info["reason"] = f"{raw_ref_reason}; placeholder key in .env: {st.ref_placeholder_key}"
    elif st.ref_invalid_key is not None:
        ref_info["ready"] = False
        raw_ref_reason = str(ref_info.get("reason") or "")
        if raw_ref_reason.startswith("auto priority ("):
            ref_info["reason"] = f"invalid key: {st.ref_invalid_key[0]}"
        elif "invalid key" not in raw_ref_reason:
            ref_info["reason"] = f"{raw_ref_reason}; invalid key: {st.ref_invalid_key[0]}"


def _emit_doctor_pipeline(st: _DoctorState) -> None:
    _sync_doctor_pipeline_placeholders(st)
    if codex_tip := _format_codex_cli_upgrade_tip(st.pipeline, cfg=st.cfg, env=st.env):
        st.emit(f"[refiner]   NOTE {codex_tip}")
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
    if st.eff_asr == "agy":
        eff_asr_effort = _format_effort_display(
            str(asr_info.get("effort") or cfg.asr.effective_effort("agy")),
            cfg.asr.has_explicit_effort("agy"),
        )
        agy_bin = str(asr_info.get("agy_bin") or "").strip()
        asr_unsafe_var = str(asr_info.get("unsafe_cli_var") or "").strip()
        asr_unsafe_err = st.clean(str(asr_info.get("unsafe_cli_error") or "").strip())
        if asr_unsafe_err:
            st.asr_unsafe_cli_error = asr_unsafe_err
        if st.asr_ready and agy_bin and not asr_unsafe_err:
            st.emit(
                f"[asr]       selected=agy (model={st.eff_asr_model}, api={st.eff_asr_api}, "
                f"effort={eff_asr_effort}, bin={agy_bin}) -> OK "
                "(requires agy >= 1.6.7 — run 'doctor --ping' to verify audio capability, isolation flags, and auth)"
            )
        else:
            asr_info["ready"] = False
            st.asr_ready = False
            st.mark_failed("asr")
            detail = (
                f"{asr_unsafe_var or 'AGY_BIN'}: {asr_unsafe_err}"
                if asr_unsafe_err
                else "agy CLI not found in PATH"
            )
            st.emit(
                f"[asr]       selected=agy (model={st.eff_asr_model}, api={st.eff_asr_api}, "
                f"effort={eff_asr_effort}) -> FAIL ({detail})"
            )
            if asr_unsafe_err:
                st.emit_fix(
                    "set AGY_BIN to a safe absolute executable path (.exe/.com or npm .cmd), "
                    "unset AGY_BIN, or switch asr.provider"
                )
            else:
                st.emit_fix("install Antigravity CLI ('agy'), set AGY_BIN, or switch asr.provider")
        st.emit(f"[keys]      {', '.join(configured_keys) if configured_keys else 'none configured'}")
        return
    if st.eff_asr == "codex-cli":
        eff_asr_effort = _format_effort_display(
            str(asr_info.get("effort") or cfg.asr.effective_effort("codex-cli")),
            cfg.asr.has_explicit_effort("codex-cli"),
        )
        prov_disp = (
            "auto -> codex-cli"
            if str(asr_info.get("configured_provider") or "") == "auto"
            else "codex-cli"
        )
        c_st = st.codex_cli_status or {}
        c_state = str(asr_info.get("codex_cli_state") or c_st.get("state") or "").strip().lower()
        c_bin = str(asr_info.get("codex_cli_bin") or c_st.get("bin") or "").strip()
        c_reason = str(c_st.get("reason") or asr_info.get("reason") or "").strip()
        asr_unsafe_var = str(asr_info.get("unsafe_cli_var") or "").strip()
        asr_unsafe_err = st.clean(str(asr_info.get("unsafe_cli_error") or "").strip())
        if asr_unsafe_err:
            st.asr_unsafe_cli_error = asr_unsafe_err
        if st.asr_ready and not asr_unsafe_err:
            bin_tag = f", bin={c_bin}" if c_bin else ""
            st.emit(
                f"[asr]       selected={prov_disp} (model={st.eff_asr_model}, api={st.eff_asr_api}, "
                f"effort={eff_asr_effort}, auth=codex-cli/chatgpt{bin_tag}) -> OK"
            )
            if quota_notice := _format_codex_cli_audio_quota_notice(st.pipeline):
                st.emit(f"[asr]       INFO {quota_notice}")
        else:
            asr_info["ready"] = False
            st.asr_ready = False
            st.mark_failed("asr")
            if asr_unsafe_err:
                detail = f"{asr_unsafe_var or 'CODEX_BIN'}: {asr_unsafe_err}"
                fix = (
                    "set CODEX_BIN to a safe absolute executable path (.exe/.com or npm .cmd), "
                    "unset CODEX_BIN, or switch asr.provider"
                )
            elif c_state == "missing_cli":
                detail, fix = _format_missing_codex_cli_detail_and_fix(
                    platform_kind=st.platform_kind, env=st.env, stage="asr"
                )
            elif c_state == "not_logged_in":
                detail = "Codex CLI is not logged in"
                fix = (
                    "run 'codex login' (with a ChatGPT subscription), "
                    "or switch [asr].provider (e.g. openrouter / dashscope) and configure its API key"
                )
            elif c_state == "other_auth":
                detail = "Codex CLI is authenticated via API key rather than ChatGPT subscription"
                fix = (
                    "re-login via 'codex login' with a ChatGPT subscription, "
                    "or switch [asr].provider (e.g. openrouter / dashscope) and configure its API key"
                )
            elif c_state == "skipped":
                detail = "codex CLI probe skipped in isolated environment"
                fix = "set CODEX_BIN or switch asr.provider"
            else:
                detail = c_reason or "codex login status probe failed"
                fix = (
                    "verify 'codex login status' works, "
                    "or switch [asr].provider (e.g. openrouter / dashscope) and configure its API key"
                )
            st.emit(
                f"[asr]       selected={prov_disp} (model={st.eff_asr_model}, api={st.eff_asr_api}, "
                f"effort={eff_asr_effort}) -> FAIL ({detail})"
            )
            st.emit_fix(fix)
        st.emit(f"[keys]      {', '.join(configured_keys) if configured_keys else 'none configured'}")
        return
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
        if audio_opt_tip := _format_codex_cli_audio_opt_in_tip(
            st.pipeline, cfg=cfg, env=st.env, codex_cli_status=st.codex_cli_status
        ):
            st.emit(f"[asr]       NOTE {audio_opt_tip}")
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
        load_hotwords_table,
        resolve_personal_hotwords_path,
    )
    from .hotwords_budget import (
        STAGE2_HOTWORDS_MAX_CHARS,
        STAGE2_HOTWORDS_MAX_ITEMS,
        resolve_hotwords_quota_spec,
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
        run_asr_prov = (
            str(run_asr.get("provider") or "").strip().lower()
            if isinstance(run_asr, Mapping)
            else ""
        )
        if (
            not st.daemon_config_drift
            and st.asr_ready
            and isinstance(run_asr, Mapping)
            and run_asr.get("ready") is False
            and run_asr_prov not in ("codex-cli", "agy")
        ):
            st.daemon_config_drift = True
            st.daemon_config_drift_reason = "running daemon has no Stage 1 ASR key loaded"
        ver_tag = f", version={st.daemon_version}" if st.daemon_version else ""
        st.emit(f"[daemon]    running (pid={st.daemon_pid}, state={st.daemon_state}{ver_tag})")
        mac_hint = " (from a local macOS GUI terminal)" if st.platform_kind == "darwin" else ""
        has_unsafe_cli = bool(st.asr_unsafe_cli_error or st.refiner_unsafe_cli_error)
        unsafe_cli_lbl = (
            "unsafe local CLI refiner path"
            if st.refiner_unsafe_cli_error
            else "unsafe local CLI path"
        )
        if st.daemon_shim_ok is False:
            st.mark_failed("daemon")
            shim_err_txt = st.daemon_shim_error or "native hotkey/HUD bridge unavailable"
            st.emit(f"[daemon]    FAIL native hotkey/HUD bridge unavailable ({shim_err_txt})")
            if has_unsafe_cli:
                st.emit_fix(
                    f"fix the native bridge/permission error and the {unsafe_cli_lbl} above before restarting"
                )
            else:
                st.emit_fix(
                    f"fix the native bridge/permission error above, then run 'agent-voice-input restart{cfg_flag}'{mac_hint}"
                )
        for drifted, reason, action in (
            (st.daemon_code_drift, st.daemon_drift_reason, "update"),
            (st.daemon_config_drift, st.daemon_config_drift_reason, "reload"),
        ):
            if not drifted:
                continue
            if has_unsafe_cli:
                st.emit(
                    f"[daemon]    WARN {reason}; fix the {unsafe_cli_lbl} below before restarting to {action}"
                )
            else:
                st.emit(
                    f"[daemon]    WARN {reason}; run 'agent-voice-input restart{cfg_flag}'{mac_hint} to {action}"
                )
    elif dst.get("state") == "unresponsive":
        st.daemon_running = False
        st.daemon_pid = int(dst.get("pid") or 0) or None
        st.daemon_state = "unresponsive"
        st.daemon_error = str(dst.get("error") or "control socket unresponsive")
        if st.asr_unsafe_cli_error or st.refiner_unsafe_cli_error:
            unsafe_cli_lbl = (
                "unsafe local CLI refiner path"
                if st.refiner_unsafe_cli_error
                else "unsafe local CLI path"
            )
            st.emit(
                f"[daemon]    WARN unresponsive (pid={st.daemon_pid or '-'}, {st.daemon_error}; "
                f"run 'agent-voice-input diagnose' and fix the {unsafe_cli_lbl} below)"
            )
        else:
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
        if st.asr_unsafe_cli_error or st.refiner_unsafe_cli_error:
            unsafe_cli_lbl = (
                "unsafe local CLI refiner path"
                if st.refiner_unsafe_cli_error
                else "unsafe local CLI path"
            )
            st.emit(f"[daemon]    stopped (fix the {unsafe_cli_lbl} below before starting)")
        else:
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
    st.emit(f"[hooks]     {_inspect_hook_summary(st.env, st.rt_dir, platform_kind=st.platform_kind)}")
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
    from .config import (
        classify_chatgpt_status,
        inspect_chatgpt_oauth_status,
    )
    from .llm_common import _missing_key_hint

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
    ref_unsafe_var = str(ref_info.get("unsafe_cli_var") or "").strip()
    ref_unsafe_err = str(ref_info.get("unsafe_cli_error") or "").strip() or st.refiner_unsafe_cli_error
    st.refiner_unsafe_cli_error = st.clean(ref_unsafe_err)
    if ref_info["bypassed"] and not ref_unsafe_err:
        if st.eff_asr in ("codex-cli", "agy"):
            st.emit(
                f"[refiner]   bypassed (single-hop {st.eff_asr} audio passthrough{extra_tag}; inline voice hotwords disabled)"
            )
        else:
            target_lbl = st.resolved_ref_prov if raw_ref_prov != "auto" else "Stage 2"
            st.emit(
                f"[refiner]   bypassed (single-hop ASR passthrough{extra_tag}; inline voice hotwords disabled; set refiner.force_on_single_hop=true to run {target_lbl})"
            )
        _emit_doctor_pipeline(st)
        return
    if raw_ref_prov == "auto" and st.resolved_ref_prov == "off":
        c_st = st.codex_cli_status or {}
        c_state = str(c_st.get("state") or "").strip().lower()
        if c_state == "not_logged_in":
            st.emit(
                "[refiner]   WARN auto -> off (no Stage 2 credentials set; raw Stage 1 ASR draft will be delivered. "
                "Optional fix: run 'agent-voice-input auth login' (or 'codex login' with a ChatGPT subscription) "
                "or set DEEPSEEK_API_KEY / DASHSCOPE_API_KEY)"
            )
        else:
            st.emit(
                "[refiner]   WARN auto -> off (no Stage 2 credentials set; raw Stage 1 ASR draft will be delivered. "
                "Optional fix: run 'agent-voice-input auth login' or set DEEPSEEK_API_KEY / DASHSCOPE_API_KEY)"
            )
            if c_state == "other_auth":
                st.emit(
                    "[refiner]   NOTE local 'codex' CLI is authenticated via API key rather than ChatGPT subscription "
                    "(skipped by auto; run 'codex login' with ChatGPT or 'agent-voice-input auth login')"
                )
        _emit_doctor_pipeline(st)
        return
    if st.resolved_ref_prov == "chatgpt":
        eff_ref_api = str(ref_info["api"])
        eff_ref_effort = _format_effort_display(
            str(ref_info["effort"]), cfg.refiner.has_explicit_effort("chatgpt")
        )
        st.eff_ref_model = str(ref_info["model"])
        st.eff_ref_url = cfg.refiner.effective_base_url("chatgpt")
        prov_disp = "auto -> chatgpt" if raw_ref_prov == "auto" else "chatgpt"
        oauth_st = (
            st.oauth_status
            if st.oauth_status is not None
            else inspect_chatgpt_oauth_status(st.env)
        )
        auth_status = str(oauth_st.get("status") or "not_configured")
        prof_name = str(oauth_st.get("active_profile") or "default")
        acct_masked = str(oauth_st.get("account_email_masked") or "")
        perms_ok = bool(oauth_st.get("permissions_ok", True))
        has_scope = bool(oauth_st.get("has_required_scope"))
        storage_err = str(oauth_st.get("storage_error") or "")
        auth_dir_str = str(oauth_st.get("auth_dir") or "~/.agent-voice-input/auth")
        oauth_ready = bool(oauth_st.get("connected")) and perms_ok and not storage_err

        codex_api_hint = (
            ' (if you previously used OPENAI_API_KEY with provider = "codex", '
            'switch to refiner.provider = "openai")'
            if cfg.refiner._configured_as_codex
            else ""
        )
        if oauth_ready:
            st.ref_ping_needed = True
            acct_tag = f", account={acct_masked}" if acct_masked else ""
            prof_tag = f", profile={prof_name}" if prof_name != "default" else ""
            st.emit(
                f"[refiner]   OK {prov_disp} (model={st.eff_ref_model}, api={eff_ref_api}, "
                f"effort={eff_ref_effort}, auth=oauth/connected{prof_tag}{acct_tag}{extra_tag})"
            )
        else:
            ref_info["ready"] = False
            st.mark_failed("refiner")
            login_cmd = _format_auth_login_cmd(prof_name)
            oauth_cat = classify_chatgpt_status(
                auth_status=auth_status,
                ready=False,
                corrupted=bool(oauth_st.get("corrupted") or storage_err),
                permissions_ok=perms_ok,
                has_required_scope=has_scope,
            )
            if oauth_cat == "corrupted":
                detail = f"auth store error ({storage_err})" if storage_err else "auth store error"
                fix = f"fix auth store permissions/integrity under {auth_dir_str}, then run '{login_cmd}'{codex_api_hint}"
            elif oauth_cat == "permissions_error":
                from .openai_oauth import open_permissions_fix_hint

                detail = f"auth permissions too open under {auth_dir_str}"
                if os.name != "posix":
                    fix = (
                        f"{open_permissions_fix_hint()} under {auth_dir_str} "
                        f"(or re-run '{login_cmd}'){codex_api_hint}"
                    )
                else:
                    fix = f"chmod 700 {auth_dir_str} && chmod 600 {auth_dir_str}/chatgpt.json (or re-run '{login_cmd}'){codex_api_hint}"
            elif oauth_cat == "missing_scope":
                detail = "missing required scope 'chatgpt.tokens.use.direct'"
                fix = f"run '{login_cmd}' to re-authorize with direct API scope{codex_api_hint}"
            elif oauth_cat == "reauth_required":
                last_err = str(oauth_st.get("last_error") or "").strip()
                detail = f"re-login required ({last_err})" if last_err else "re-login required"
                fix = f"run '{login_cmd}'{codex_api_hint}"
            elif oauth_cat == "logged_out":
                detail = "logged out"
                fix = f"run '{login_cmd}'{codex_api_hint}"
            else:
                detail = "not logged in"
                fix = f"run '{login_cmd}'{codex_api_hint}"
            ref_info["reason"] = st.clean(detail)
            st.emit(
                f"[refiner]   FAIL {prov_disp} (model={st.eff_ref_model}, api={eff_ref_api}, "
                f"effort={eff_ref_effort}{extra_tag}) -> {detail}"
            )
            st.emit_fix(fix)
        _emit_doctor_pipeline(st)
        return
    if st.resolved_ref_prov == "codex-cli":
        eff_ref_api = str(ref_info["api"])
        eff_ref_effort = _format_effort_display(
            str(ref_info["effort"]), cfg.refiner.has_explicit_effort("codex-cli")
        )
        st.eff_ref_model = str(ref_info["model"])
        prov_disp = "auto -> codex-cli" if raw_ref_prov == "auto" else "codex-cli"
        c_st = st.codex_cli_status or {}
        c_state = str(ref_info.get("codex_cli_state") or c_st.get("state") or "").strip().lower()
        c_bin = str(ref_info.get("codex_cli_bin") or c_st.get("bin") or "").strip()
        c_reason = str(c_st.get("reason") or ref_info.get("reason") or "").strip()
        if bool(ref_info.get("ready")) and not ref_unsafe_err:
            st.ref_ping_needed = True
            bin_tag = f", bin={c_bin}" if c_bin else ""
            st.emit(
                f"[refiner]   OK {prov_disp} (model={st.eff_ref_model}, api={eff_ref_api}, "
                f"effort={eff_ref_effort}, auth=codex-cli/chatgpt{bin_tag}{extra_tag})"
            )
        else:
            ref_info["ready"] = False
            st.mark_failed("refiner")
            if ref_unsafe_err:
                detail = f"{ref_unsafe_var or 'CODEX_BIN'}: {ref_unsafe_err}"
                fix = (
                    "set CODEX_BIN to a safe absolute executable path (.exe/.com or npm .cmd), "
                    "unset CODEX_BIN, or switch refiner.provider"
                )
            elif c_state == "missing_cli":
                detail, fix = _format_missing_codex_cli_detail_and_fix(
                    platform_kind=st.platform_kind, env=st.env, stage="refiner"
                )
            elif c_state == "not_logged_in":
                detail = "Codex CLI is not logged in"
                fix = (
                    "run 'codex login' (with a ChatGPT subscription), or run "
                    "'agent-voice-input auth login' for direct official OAuth"
                )
            elif c_state == "other_auth":
                detail = "Codex CLI is authenticated via API key rather than ChatGPT subscription"
                fix = (
                    "re-login via 'codex login' with a ChatGPT subscription, run "
                    '\'agent-voice-input auth login\', or set refiner.provider = "openai"'
                )
            elif c_state == "skipped":
                detail = "codex CLI probe skipped in isolated environment"
                fix = "set CODEX_BIN or switch refiner.provider"
            else:
                detail = c_reason or "codex login status probe failed"
                fix = (
                    "verify 'codex login status' works, or run 'agent-voice-input auth login' "
                    "for direct official OAuth"
                )
            st.emit(
                f"[refiner]   FAIL {prov_disp} (model={st.eff_ref_model}, api={eff_ref_api}, "
                f"effort={eff_ref_effort}{extra_tag}) -> {detail}"
            )
            st.emit_fix(fix)
        _emit_doctor_pipeline(st)
        return
    if st.resolved_ref_prov == "agy":
        eff_ref_api = str(ref_info["api"])
        eff_ref_effort = _format_effort_display(
            str(ref_info["effort"]), cfg.refiner.has_explicit_effort("agy")
        )
        st.eff_ref_model = str(ref_info["model"])
        agy_bin = str(ref_info.get("agy_bin") or "").strip()
        if bool(ref_info.get("ready")) and agy_bin and not ref_unsafe_err:
            st.ref_ping_needed = True
            st.emit(
                f"[refiner]   OK agy (model={st.eff_ref_model}, api={eff_ref_api}, "
                f"effort={eff_ref_effort}, bin={agy_bin}{extra_tag}; "
                "requires agy >= 1.6.7 — run 'doctor --ping' to verify isolation flag compatibility, auth, and live inference)"
            )
        else:
            detail = (
                f"{ref_unsafe_var or 'AGY_BIN'}: {ref_unsafe_err}"
                if ref_unsafe_err
                else "agy CLI not found in PATH"
            )
            st.emit(
                f"[refiner]   FAIL agy (model={st.eff_ref_model}, api={eff_ref_api}, "
                f"effort={eff_ref_effort}{extra_tag}) -> {detail}"
            )
            if ref_unsafe_err:
                st.emit_fix(
                    "set AGY_BIN to a safe absolute executable path (.exe/.com or npm .cmd), "
                    "unset AGY_BIN, or switch refiner.provider"
                )
            else:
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


def _format_missing_codex_cli_detail_and_fix(
    *,
    platform_kind: str,
    env: Mapping[str, str],
    stage: str,
) -> tuple[str, str]:
    """Return ``(detail, fix)`` for missing ``codex`` CLI, honoring ``CODEX_BIN`` precedence."""
    explicit_codex_bin = bool((_os_compat.env_lookup_ci(env, "CODEX_BIN") or "").strip())
    is_win = platform_kind == "windows"
    fallback = (
        "or switch [asr].provider (e.g. openrouter / dashscope) and configure its API key"
        if stage == "asr"
        else "run 'agent-voice-input auth login', or switch refiner.provider"
    )
    if explicit_codex_bin:
        if is_win:
            detail = (
                "CODEX_BIN not found (Microsoft Store ChatGPT/Codex desktop app "
                "auto-discovery is skipped while CODEX_BIN is set)"
            )
            fix = (
                "check or unset CODEX_BIN (auto-discovery of Microsoft Store ChatGPT/Codex "
                f"desktop app bundled codex.exe requires CODEX_BIN to be unset), {fallback}"
            )
        else:
            detail = "CODEX_BIN not found and codex CLI not found in PATH"
            fix = f"check or unset CODEX_BIN, install Codex CLI ('codex'), {fallback}"
        return detail, fix
    if is_win:
        detail = "codex CLI not found in PATH or Microsoft Store ChatGPT/Codex desktop app"
        fix = (
            "install Codex CLI ('codex') or Microsoft Store ChatGPT/Codex desktop app "
            "(bundled codex.exe is auto-detected when CODEX_BIN is unset), set CODEX_BIN, "
            f"{fallback}"
        )
        return detail, fix
    return (
        "codex CLI not found in PATH",
        f"install Codex CLI ('codex'), set CODEX_BIN, {fallback}",
    )


def _ping_failure_fix_hint(
    detail: str,
    *,
    provider: str,
    env: Mapping[str, str],
    cfg: Config,
    stage: str = "refiner",
) -> str | None:
    """Return an actionable Fix: hint for classified ping timeout/quota/auth/model failures."""
    from .hud import _classify_upstream_error

    eff_stage = (stage or "refiner").strip().lower()
    kind = _classify_upstream_error(detail)
    if kind == "timeout":
        env_path = _display_env_file_path(env, config_path=cfg.config_path or None)
        return (
            f"network/timeout error — if behind a proxy, set HTTPS_PROXY=http://127.0.0.1:<port> "
            f"in {env_path} (HTTP proxy, not socks5) and retry, or switch to a Mainland China provider "
            "(e.g. dashscope / deepseek)"
        )
    low_detail = (detail or "").lower()
    if provider == "codex-cli":
        if eff_stage == "asr":
            if "openai_base_url" in low_detail:
                return (
                    "clear openai_base_url in ~/.codex/config.toml, or configure a dedicated "
                    "[asr] provider (e.g. openrouter / dashscope)"
                )
            if "multiple audio-capable models" in low_detail:
                return (
                    'explicitly set provider = "codex-cli" and model = "<audio-model>" under [asr] '
                    "in config.toml (using one of the available audio-capable Codex CLI models), "
                    "or configure a dedicated [asr] provider (e.g. openrouter / dashscope) with its API key"
                )
            if "does not accept effort" in low_detail:
                return (
                    "update [asr].effort in config.toml to a value supported by the audio model "
                    "(or unset [asr].effort to use the default), or configure a dedicated "
                    "[asr] provider (e.g. openrouter / dashscope)"
                )
            if (
                "no audio" in low_detail
                or "no_audio_model" in low_detail
                or "rejected audio input" in low_detail
            ):
                return (
                    "upgrade Codex CLI / verify an audio-capable model is available, "
                    "or configure a dedicated [asr] provider (e.g. openrouter / dashscope)"
                )
            if kind in ("quota", "billing"):
                return (
                    "ChatGPT subscription quota/limit reached — check usage at "
                    "https://chatgpt.com/settings/usage, or configure a dedicated "
                    "[asr] provider (e.g. openrouter / dashscope)"
                )
            if kind == "model":
                return (
                    "update [asr].model in config.toml to an audio-capable Codex CLI model "
                    "(or unset [asr].model to auto-select), or configure a dedicated "
                    "[asr] provider (e.g. openrouter / dashscope)"
                )
            if kind == "missing_cli":
                _, fix = _format_missing_codex_cli_detail_and_fix(
                    platform_kind=_os_compat.host_platform_tag(env),
                    env=env,
                    stage="asr",
                )
                return fix
            if kind == "auth" or "not logged in" in low_detail or "api key" in low_detail or "apikey" in low_detail:
                return (
                    "run 'codex login' (with a ChatGPT subscription) and verify 'codex login status', "
                    "or configure a dedicated [asr] provider (e.g. openrouter / dashscope)"
                )
            return (
                "verify 'codex login status' and an audio-capable model/quota are available, "
                "or configure a dedicated [asr] provider (e.g. openrouter / dashscope)"
            )
        if "openai_base_url" in low_detail:
            return (
                "clear openai_base_url in ~/.codex/config.toml, run 'agent-voice-input auth login', "
                'or set refiner.provider = "openai"'
            )
        if "no audio" in low_detail or "does not support audio" in low_detail or "no_audio_model" in low_detail:
            return (
                "upgrade Codex CLI / verify an audio-capable model is available, "
                "or configure a dedicated Stage 1 ASR API key"
            )
        if kind in ("quota", "billing"):
            return (
                "ChatGPT subscription quota/limit reached — check usage at "
                "https://chatgpt.com/settings/usage or switch [refiner].provider"
            )
        if kind == "auth" or "not logged in" in low_detail or "api key" in low_detail or "apikey" in low_detail:
            return "run 'codex login' (with a ChatGPT subscription) or 'agent-voice-input auth login'"
    if provider == "agy":
        if eff_stage == "asr":
            if kind == "upgrade" or "agy >= 1.6.7" in low_detail or "promptcapabilities.audio" in low_detail:
                return (
                    "upgrade Antigravity CLI to agy >= 1.6.7 "
                    "(native ACP audio and isolated per-instance storage require agy >= 1.6.7), "
                    "or configure a dedicated [asr] provider (e.g. openrouter / dashscope)"
                )
            if kind == "model":
                return (
                    "update [asr].model in config.toml to a supported Gemini model "
                    "(or unset [asr].model to use default 'gemini-helium'), "
                    "or configure a dedicated [asr] provider (e.g. openrouter / dashscope)"
                )
            if kind == "missing_cli":
                return (
                    "install Antigravity CLI ('agy'), set AGY_BIN, "
                    "or switch [asr].provider (e.g. openrouter / dashscope)"
                )
            if kind == "auth" or "agy login" in low_detail:
                return (
                    "run 'agy login' to authenticate Antigravity CLI, "
                    "or configure a dedicated [asr] provider (e.g. openrouter / dashscope)"
                )
            return None
        if kind == "upgrade" or "agy >= 1.6.7" in low_detail:
            return (
                "upgrade Antigravity CLI to agy >= 1.6.7 "
                "(isolated per-instance storage requires --gemini-dir/--app-data-dir/--disable-telemetry)"
            )
        if kind == "auth" or "agy login" in low_detail:
            return "run 'agy login' to authenticate Antigravity CLI, or switch [refiner].provider"
    if kind in ("quota", "billing"):
        if provider == "chatgpt":
            return (
                "ChatGPT subscription quota/limit reached — check usage at "
                "https://chatgpt.com/settings/usage or switch [refiner].provider"
            )
        if kind == "billing":
            return (
                f"quota/billing error for '{provider}' — account balance/credits exhausted; "
                "top up or check billing in provider console"
            )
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
    from .cli_ping import DOCTOR_PING_TIMEOUT_SEC, _probe_stage_ping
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
                    msg_asr, provider=st.eff_asr, env=st.env, cfg=st.cfg, stage="asr"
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
                    msg_ref, provider=st.resolved_ref_prov, env=st.env, cfg=st.cfg, stage="refiner"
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
                st.asr_is_single_hop
                and not cfg.refiner.force_on_single_hop
                and st.raw_ref_prov != "off"
                and not st.refiner_unsafe_cli_error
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
    if st.platform_kind == "windows" and st.windows_bridge_conflicts:
        report["windows"] = {"bridge_conflicts": st.windows_bridge_conflicts}
    if include_ping:
        report["ping"] = st.ping_results
    print(_json_dumps_stdout(_redact_json_obj(report), indent=2))


def _format_doctor_next_line(st: _DoctorState) -> str:
    cfg_flag = _format_cli_config_flag(st.config_arg, st.env)
    mac_note = " (from a local macOS GUI terminal)" if st.platform_kind == "darwin" else ""
    if not st.ok_all:
        if st.asr_unsafe_cli_error or st.refiner_unsafe_cli_error:
            unsafe_cli_lbl = (
                "unsafe local CLI refiner path"
                if st.refiner_unsafe_cli_error
                else "unsafe local CLI path"
            )
            return (
                f"Next: fix the {unsafe_cli_lbl} above (see Fix:), "
                f"then re-run 'agent-voice-input doctor{cfg_flag} --ping'"
            )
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
        format_archive_summary,
        get_runtime_dir,
    )
    from .refiner import resolve_pipeline_snapshot

    pipe_snap = resolve_pipeline_snapshot(cfg, env=env)
    creds = pipe_snap.creds
    pipeline = pipe_snap.explain(cfg, env)
    ph_state = _resolve_placeholder_state(cfg, env, creds, pipeline)
    inv_state = _resolve_invalid_credential_state(cfg, env, creds, pipeline)
    ref_section = pipeline.get("refiner")
    asr_section = pipeline.get("asr")
    init_ref_unsafe_cli_err = (
        str(ref_section.get("unsafe_cli_error") or "").strip()
        if isinstance(ref_section, Mapping)
        else ""
    )
    init_asr_unsafe_cli_err = (
        str(asr_section.get("unsafe_cli_error") or "").strip()
        if isinstance(asr_section, Mapping)
        else ""
    )
    st = _DoctorState(
        cfg=cfg,
        env=env,
        creds=creds,
        rt_dir=get_runtime_dir(env, create=False),
        as_json=as_json,
        all_secrets=tuple(creds.all_secret_values()),
        oauth_status=pipe_snap.oauth_status,
        codex_cli_status=pipe_snap.codex_cli_status,
        pipeline=pipeline,
        asr_unsafe_cli_error=init_asr_unsafe_cli_err,
        refiner_unsafe_cli_error=init_ref_unsafe_cli_err,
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
