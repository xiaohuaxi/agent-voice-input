"""Zero-UAC native Windows login autostart management via ``HKCU\\...\\Run``."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any

from . import _os_compat
from ._vendor.py_zerokit.atomic_io import atomic_write_text
from .cli_common import _json_dumps_stdout, _kv_line
from .config import ensure_app_dir, expand_user_path, redact_secrets, resolve_app_home_dir
from .platform_windows import is_native_windows

WINDOWS_RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
WINDOWS_AUTOSTART_VALUE_NAME = "AgentVoiceInput"
WINDOWS_RUN_VALUE_MAX_CHARS = 260
WINDOWS_AUTOSTART_LAUNCHER_FILENAME = "autostart_launch.pyw"
WINDOWS_AUTOSTART_LAUNCHER_PREFIX = "agent_voice_input_launch_"
_MANAGED_LAUNCHER_NAME_RE = re.compile(r"^agent_voice_input_launch_[0-9a-f]{8}\.pyw$", re.IGNORECASE)
_LAUNCHER_MARKER = "# agent-voice-input managed autostart launcher"
_LEGACY_LAUNCHER_MARKERS = (
    _LAUNCHER_MARKER,
    "# Managed by agent-voice-input (windows-autostart-launcher)",
)
_HKCU_DISPLAY_PATH = f"HKCU\\{WINDOWS_RUN_KEY_PATH}"


def _load_winreg() -> Any:  # pragma: no cover - Windows-only stdlib module
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("Python stdlib 'winreg' module is only available on Windows") from exc
    return winreg


def _env_ci(env: Mapping[str, str], name: str) -> str:
    direct = env.get(name)
    if direct is not None:
        return direct.strip()
    low = name.lower()
    for k, v in env.items():
        if k.lower() == low:
            return (v or "").strip()
    return ""


def _is_windows_abs_path(text: str) -> bool:
    return (
        len(text) >= 3 and text[0].isalpha() and text[1] == ":" and text[2] in ("\\", "/")
    ) or text.startswith("\\\\")


def _resolve_path_str(raw: str, env: Mapping[str, str]) -> str:
    text = raw.strip()
    if not text:
        return ""
    if text.startswith("~"):
        return str(expand_user_path(text, env=env))
    # Preserve Windows drive/UNC strings when tested cross-platform on POSIX.
    if _is_windows_abs_path(text):
        return text
    return str(Path(text).resolve())


def _resolve_explicit_app_home(raw_home: str, env: Mapping[str, str]) -> str:
    """Validate and resolve explicit ``AGENT_VOICE_INPUT_HOME`` aligned with ``config.py``."""
    text = raw_home.strip()
    if not text:
        return ""
    if _is_windows_abs_path(text):
        return text
    # Delegate to resolve_app_home_dir so relative paths and invalid ~user paths raise ConfigError.
    norm_env = dict(env)
    norm_env["AGENT_VOICE_INPUT_HOME"] = text
    resolved = resolve_app_home_dir(norm_env)
    return str(resolved) if resolved is not None else ""


def _detect_source_pythonpath(
    env: Mapping[str, str],
    *,
    package_file: Path | None = None,
) -> Path | None:
    """Return source import root when running from a source checkout via ``PYTHONPATH``."""
    pkg_file = Path(__file__).resolve() if package_file is None else package_file.resolve()
    import_root = pkg_file.parent.parent
    in_site = any(part.lower() in ("site-packages", "dist-packages") for part in import_root.parts)
    if not in_site and import_root.name.lower() == "src" and (import_root.parent / "pyproject.toml").is_file():
        return import_root

    raw_pp = _env_ci(env, "PYTHONPATH")
    if not raw_pp:
        return None
    sep = ";" if (";" in raw_pp and os.pathsep != ";") else os.pathsep
    norm_root = os.path.normcase(str(import_root))
    for entry in raw_pp.split(sep):
        cleaned = entry.strip()
        if not cleaned:
            continue
        try:
            cand = os.path.normcase(str(Path(cleaned).resolve()))
        except OSError:
            cand = os.path.normcase(cleaned)
        if cand == norm_root:
            return import_root
    return None


def _extract_command_executable(command: str) -> str:
    """Extract the leading executable path from a Windows Run command string."""
    raw = (command or "").strip()
    if not raw:
        return ""
    if raw.startswith('"'):
        end = raw.find('"', 1)
        return raw[1:end] if end > 1 else raw[1:]
    return raw.split(None, 1)[0]


def _is_managed_launcher_filename(leaf: str) -> bool:
    low = (leaf or "").strip().lower()
    return low == WINDOWS_AUTOSTART_LAUNCHER_FILENAME.lower() or bool(_MANAGED_LAUNCHER_NAME_RE.match(low))


def _has_managed_launcher_marker(raw: bytes) -> bool:
    for marker in _LEGACY_LAUNCHER_MARKERS:
        if raw.startswith(marker.encode("utf-8")):
            return True
    return False


def _extract_launcher_path_from_command(command: str) -> str:
    """Extract the managed ``.pyw`` launcher path from a Run command, or ``""``."""
    raw = (command or "").strip()
    if not raw:
        return ""
    if raw.startswith('"'):
        end = raw.find('"', 1)
        if end < 0:
            return ""
        rest = raw[end + 1 :].strip()
    else:
        parts = raw.split(None, 1)
        if len(parts) < 2:
            return ""
        rest = parts[1].strip()
    if not rest:
        return ""
    if rest.startswith('"'):
        end2 = rest.find('"', 1)
        arg1 = rest[1:end2] if end2 > 1 else rest[1:]
    else:
        arg1 = rest.split(None, 1)[0]
    leaf = arg1.replace("\\", "/").rsplit("/", 1)[-1]
    return arg1 if _is_managed_launcher_filename(leaf) else ""


def _quote_windows_cmdline(argv: list[str]) -> str:
    """Quote ``argv`` for Windows ``CreateProcess`` / ``HKCU\\...\\Run``."""
    return subprocess.list2cmdline(argv)


def _resolve_launcher_dir_str(resolved_home: str, env: Mapping[str, str]) -> str:
    if resolved_home:
        return resolved_home
    app_home = resolve_app_home_dir(env)
    if app_home is not None:
        return str(app_home)
    for var, leaf in (("LOCALAPPDATA", "agent-voice-input"), ("USERPROFILE", ".agent-voice-input")):
        val = _env_ci(env, var)
        if val and _is_windows_abs_path(val):
            return val.rstrip("\\/") + "\\" + leaf
    raise ValueError("Cannot resolve application home directory for Windows autostart launcher")


def _launcher_filename_for_script(script_text: str) -> str:
    digest = hashlib.sha256(script_text.encode("utf-8")).hexdigest()[:8]
    return f"{WINDOWS_AUTOSTART_LAUNCHER_PREFIX}{digest}.pyw"


def _join_launcher_path(launcher_dir: str, filename: str) -> str:
    if _is_windows_abs_path(launcher_dir):
        return launcher_dir.rstrip("\\/") + "\\" + filename
    return str(Path(launcher_dir) / filename)


def _render_autostart_launcher(*, source_dir: str, app_home: str, config_path: str) -> str:
    """Render a minimal managed ``.pyw`` launcher with explicit Python literals (no shell)."""
    lines = [
        _LAUNCHER_MARKER,
        "import os",
        "import sys",
    ]
    if source_dir:
        lines.append(f"sys.path.insert(0, {source_dir!r})")
    if app_home:
        lines.append(f"os.environ['AGENT_VOICE_INPUT_HOME'] = {app_home!r}")
    lines.append("from agent_voice_input.cli import main")
    cli_argv = ["daemon"]
    if config_path:
        cli_argv.extend(["--config", config_path])
    lines.append(f"raise SystemExit(main({cli_argv!r}))")
    return "\n".join(lines) + "\n"


def _write_managed_launcher(launcher_path: Path, script_text: str) -> tuple[bool, bool]:
    """Atomically write a managed ``.pyw`` launcher with private permissions.

    Refuses to overwrite an existing non-managed file, symlink/reparse point, or
    non-regular file. Returns ``(changed, created_new)``.
    """
    ensure_app_dir(launcher_path.parent, create=True)
    existed = False
    unchanged = False
    try:
        st = os.lstat(launcher_path)
    except FileNotFoundError:
        st = None
    if st is not None:
        existed = True
        if _os_compat.is_reparse_link(st) or not stat.S_ISREG(st.st_mode):
            raise RuntimeError(
                f"Refusing to overwrite non-regular or reparse-point launcher path: {launcher_path.name}"
            )
        existing_bytes = launcher_path.read_bytes()
        if not _has_managed_launcher_marker(existing_bytes):
            raise RuntimeError(
                f"Refusing to overwrite non-managed file at autostart launcher path: {launcher_path.name}"
            )
        unchanged = existing_bytes == script_text.encode("utf-8")
    if not unchanged:
        atomic_write_text(launcher_path, script_text, mode=0o600)
    try:
        _os_compat.chmod_private(launcher_path, 0o600, is_dir=False)
    except Exception:
        if not existed:
            _remove_managed_launcher_file(launcher_path)
        raise
    return (not unchanged), (not existed)


def _remove_managed_launcher_file(path: Path) -> bool:
    """Best-effort delete a verified managed autostart launcher file."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if _os_compat.is_reparse_link(st) or not stat.S_ISREG(st.st_mode):
        return False
    try:
        with open(path, "rb") as fh:
            head = fh.read(256)
        if not _has_managed_launcher_marker(head):
            return False
        path.unlink()
        return True
    except OSError:
        return False


def _iter_managed_launcher_files(directory: Path) -> list[Path]:
    """List candidate managed launcher files inside ``directory`` without recursing."""
    found: list[Path] = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return found
    for item in entries:
        if _is_managed_launcher_filename(item.name):
            found.append(item)
    return found


def _cleanup_stale_managed_launchers(
    *,
    keep_path: str,
    prev_cmd: str,
    dirs: list[Path],
) -> bool:
    """Best-effort remove superseded or legacy managed launcher files after registry commit."""
    norm_keep = os.path.normcase(os.path.abspath(keep_path)) if keep_path else ""
    candidates: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        norm = os.path.normcase(os.path.abspath(str(p)))
        if norm_keep and norm == norm_keep:
            return
        if norm not in seen:
            seen.add(norm)
            candidates.append(p)

    prev_launcher = _extract_launcher_path_from_command(prev_cmd)
    if prev_launcher:
        _add(Path(prev_launcher))
    for d in dirs:
        for item in _iter_managed_launcher_files(d):
            _add(item)

    removed_any = False
    for cand in candidates:
        if _remove_managed_launcher_file(cand):
            removed_any = True
    return removed_any


def _resolve_autostart_parts(
    *,
    python_executable: str | None = None,
    config_path: str | None = None,
    env: Mapping[str, str] | None = None,
    source_dir: Path | str | None = None,
    package_file: Path | None = None,
) -> tuple[str, str, str, str, Mapping[str, str]]:
    eff_env = os.environ if env is None else env
    raw_exe = (python_executable if python_executable is not None else sys.executable).strip()
    if not raw_exe:
        raise ValueError("Python executable path cannot be empty")
    py_exe = _os_compat.resolve_detached_python_executable(raw_exe)

    raw_cfg = (config_path or "").strip() or _env_ci(eff_env, "AGENT_VOICE_INPUT_CONFIG")
    resolved_cfg = _resolve_path_str(raw_cfg, eff_env) if raw_cfg else ""

    raw_home = _env_ci(eff_env, "AGENT_VOICE_INPUT_HOME")
    resolved_home = _resolve_explicit_app_home(raw_home, eff_env) if raw_home else ""

    if source_dir is not None:
        src_str = str(source_dir).strip()
    else:
        detected = _detect_source_pythonpath(eff_env, package_file=package_file)
        src_str = str(detected) if detected is not None else ""
    return py_exe, resolved_cfg, resolved_home, src_str, eff_env


def build_windows_autostart_command(
    *,
    python_executable: str | None = None,
    config_path: str | None = None,
    env: Mapping[str, str] | None = None,
    source_dir: Path | str | None = None,
    package_file: Path | None = None,
) -> tuple[str, list[str]]:
    """Build the direct ``HKCU\\...\\Run`` command line and argv list for the daemon.

    Prefers sibling ``pythonw.exe`` via ``_os_compat.resolve_detached_python_executable``
    so Windows login never flashes a console window. When running from a source checkout
    or with an explicit ``AGENT_VOICE_INPUT_HOME``, embeds a tiny ``pythonw.exe -c``
    bootstrap while keeping ``daemon`` as a standalone argv token.
    """
    py_exe, resolved_cfg, resolved_home, src_str, _eff_env = _resolve_autostart_parts(
        python_executable=python_executable,
        config_path=config_path,
        env=env,
        source_dir=source_dir,
        package_file=package_file,
    )

    if src_str or resolved_home:
        stmts = ["import os, sys"]
        if src_str:
            stmts.append(f"sys.path.insert(0, {src_str!r})")
        if resolved_home:
            stmts.append(f"os.environ['AGENT_VOICE_INPUT_HOME'] = {resolved_home!r}")
        stmts.append("from agent_voice_input.cli import main")
        stmts.append("raise SystemExit(main(sys.argv[1:]))")
        argv = [py_exe, "-c", "; ".join(stmts), "daemon"]
    else:
        argv = [py_exe, "-m", "agent_voice_input.cli", "daemon"]

    if resolved_cfg:
        argv.extend(["--config", resolved_cfg])
    return _quote_windows_cmdline(argv), argv


def _plan_windows_autostart(
    *,
    python_executable: str | None = None,
    config_path: str | None = None,
    env: Mapping[str, str] | None = None,
    source_dir: Path | str | None = None,
    package_file: Path | None = None,
) -> dict[str, Any]:
    """Plan Run command: direct when <= 260 chars, else managed ``autostart_launch.pyw``."""
    py_exe, resolved_cfg, resolved_home, src_str, eff_env = _resolve_autostart_parts(
        python_executable=python_executable,
        config_path=config_path,
        env=env,
        source_dir=source_dir,
        package_file=package_file,
    )
    direct_cmd, direct_argv = build_windows_autostart_command(
        python_executable=py_exe,
        config_path=config_path,
        env=eff_env,
        source_dir=src_str,
        package_file=package_file,
    )
    if len(direct_cmd) <= WINDOWS_RUN_VALUE_MAX_CHARS:
        return {
            "command": direct_cmd,
            "argv": direct_argv,
            "uses_launcher": False,
            "launcher_path": "",
            "launcher_script": "",
        }

    launcher_script = _render_autostart_launcher(
        source_dir=src_str,
        app_home=resolved_home,
        config_path=resolved_cfg,
    )
    launcher_dir = _resolve_launcher_dir_str(resolved_home, eff_env)
    launcher_filename = _launcher_filename_for_script(launcher_script)
    launcher_path = _join_launcher_path(launcher_dir, launcher_filename)
    # Keep standalone "daemon" token and "agent_voice_input" in launcher filename so
    # cli_run._is_avi_daemon_pid() recognizes the detached process cleanly.
    launcher_argv = [py_exe, launcher_path, "daemon"]
    launcher_cmd = _quote_windows_cmdline(launcher_argv)
    if len(launcher_cmd) > WINDOWS_RUN_VALUE_MAX_CHARS:
        raise ValueError(
            f"Windows Run autostart command exceeds the {WINDOWS_RUN_VALUE_MAX_CHARS}-character limit "
            f"even with managed launcher ({len(launcher_cmd)} chars); use a shorter Python or app home path."
        )
    return {
        "command": launcher_cmd,
        "argv": launcher_argv,
        "uses_launcher": True,
        "launcher_path": launcher_path,
        "launcher_script": launcher_script,
    }


def _query_reg_string(winreg_mod: Any, key: Any, value_name: str) -> str | None:
    try:
        val, _reg_type = winreg_mod.QueryValueEx(key, value_name)
    except FileNotFoundError:
        return None
    if isinstance(val, str):
        return val
    return str(val) if val is not None else ""


def install_windows_autostart(
    *,
    config_path: str | None = None,
    env: Mapping[str, str] | None = None,
    value_name: str = WINDOWS_AUTOSTART_VALUE_NAME,
    python_executable: str | None = None,
    source_dir: Path | str | None = None,
    package_file: Path | None = None,
    winreg_mod: Any = None,
) -> dict[str, Any]:
    """Register or update the zero-UAC ``HKCU\\...\\Run`` autostart entry."""
    reg = _load_winreg() if winreg_mod is None else winreg_mod
    plan = _plan_windows_autostart(
        python_executable=python_executable,
        config_path=config_path,
        env=env,
        source_dir=source_dir,
        package_file=package_file,
    )
    cmd: str = plan["command"]
    argv: list[str] = plan["argv"]
    uses_launcher: bool = bool(plan["uses_launcher"])
    launcher_path_str: str = str(plan["launcher_path"])
    if len(cmd) > WINDOWS_RUN_VALUE_MAX_CHARS:  # pragma: no cover - defensive hard guard
        raise ValueError(
            f"Windows Run autostart command exceeds the {WINDOWS_RUN_VALUE_MAX_CHARS}-character limit ({len(cmd)} chars)."
        )

    launcher_changed = False
    launcher_created = False
    new_launcher_path = Path(launcher_path_str) if uses_launcher else None
    if uses_launcher and new_launcher_path is not None:
        launcher_changed, launcher_created = _write_managed_launcher(
            new_launcher_path, str(plan["launcher_script"])
        )

    access = reg.KEY_SET_VALUE | reg.KEY_QUERY_VALUE
    try:
        key = reg.CreateKeyEx(reg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY_PATH, 0, access)
        try:
            prev_cmd = _query_reg_string(reg, key, value_name)
            reg_changed = prev_cmd != cmd
            if reg_changed:
                reg.SetValueEx(key, value_name, 0, reg.REG_SZ, cmd)
        finally:
            reg.CloseKey(key)
    except Exception:
        # Roll back newly created launcher file so existing Run entry + old launcher stay intact.
        if launcher_created and new_launcher_path is not None:
            _remove_managed_launcher_file(new_launcher_path)
        raise

    # Best-effort cleanup of superseded managed launcher files now that the registry points to cmd.
    cleanup_dirs: list[Path] = []
    if new_launcher_path is not None:
        cleanup_dirs.append(new_launcher_path.parent)
    eff_env = os.environ if env is None else env
    try:
        app_home_dir = resolve_app_home_dir(eff_env)
    except Exception:
        app_home_dir = None
    if app_home_dir is not None and app_home_dir not in cleanup_dirs:
        cleanup_dirs.append(app_home_dir)
    _cleanup_stale_managed_launchers(
        keep_path=launcher_path_str if uses_launcher else "",
        prev_cmd=prev_cmd or "",
        dirs=cleanup_dirs,
    )

    changed = reg_changed or launcher_changed
    exe_name = Path(argv[0].replace("\\", "/")).name.lower()
    safe_prev = redact_secrets(prev_cmd or "", env)
    safe_cmd = redact_secrets(cmd, env)
    safe_exe = redact_secrets(argv[0], env)
    return {
        "ok": True,
        "supported": True,
        "platform": "windows",
        "scope": "HKCU",
        "registry_key": _HKCU_DISPLAY_PATH,
        "value_name": value_name,
        "installed": True,
        "changed": changed,
        "previous_command": safe_prev,
        "command": safe_cmd,
        "executable": safe_exe,
        "uses_pythonw": exe_name == "pythonw.exe",
        "uses_launcher": uses_launcher,
        "launcher_path": redact_secrets(launcher_path_str, env),
    }


def uninstall_windows_autostart(
    *,
    env: Mapping[str, str] | None = None,
    value_name: str = WINDOWS_AUTOSTART_VALUE_NAME,
    winreg_mod: Any = None,
) -> dict[str, Any]:
    """Idempotently remove the zero-UAC ``HKCU\\...\\Run`` autostart entry and managed launcher."""
    reg = _load_winreg() if winreg_mod is None else winreg_mod
    access = reg.KEY_SET_VALUE | reg.KEY_QUERY_VALUE
    prev_cmd = ""
    removed = False
    try:
        key = reg.OpenKey(reg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY_PATH, 0, access)
    except FileNotFoundError:
        key = None
    if key is not None:
        try:
            existing = _query_reg_string(reg, key, value_name)
            if existing is not None:
                prev_cmd = existing
                try:
                    reg.DeleteValue(key, value_name)
                    removed = True
                except FileNotFoundError:
                    removed = False
        finally:
            reg.CloseKey(key)

    # Best-effort cleanup of current and legacy managed launcher files after removing registry entry.
    cleanup_dirs: list[Path] = []
    eff_env = os.environ if env is None else env
    try:
        app_home = resolve_app_home_dir(eff_env)
    except Exception:
        app_home = None
    if app_home is not None:
        cleanup_dirs.append(app_home)
    launcher_removed = _cleanup_stale_managed_launchers(
        keep_path="",
        prev_cmd=prev_cmd,
        dirs=cleanup_dirs,
    )

    return {
        "ok": True,
        "supported": True,
        "platform": "windows",
        "scope": "HKCU",
        "registry_key": _HKCU_DISPLAY_PATH,
        "value_name": value_name,
        "installed": False,
        "removed": removed,
        "launcher_removed": launcher_removed,
        "previous_command": redact_secrets(prev_cmd, env),
    }


def get_windows_autostart_status(
    *,
    config_path: str | None = None,
    env: Mapping[str, str] | None = None,
    value_name: str = WINDOWS_AUTOSTART_VALUE_NAME,
    python_executable: str | None = None,
    source_dir: Path | str | None = None,
    package_file: Path | None = None,
    winreg_mod: Any = None,
) -> dict[str, Any]:
    """Read-only inspection of the ``HKCU\\...\\Run`` autostart entry."""
    reg = _load_winreg() if winreg_mod is None else winreg_mod
    expected_cmd = ""
    expected_uses_launcher = False
    expected_launcher_path = ""
    expected_launcher_script = ""
    try:
        plan = _plan_windows_autostart(
            python_executable=python_executable,
            config_path=config_path,
            env=env,
            source_dir=source_dir,
            package_file=package_file,
        )
        expected_cmd = str(plan["command"])
        expected_uses_launcher = bool(plan["uses_launcher"])
        expected_launcher_path = str(plan["launcher_path"])
        expected_launcher_script = str(plan["launcher_script"])
    except ValueError:
        expected_cmd = ""

    registered_cmd: str | None = None
    try:
        key = reg.OpenKey(reg.HKEY_CURRENT_USER, WINDOWS_RUN_KEY_PATH, 0, reg.KEY_QUERY_VALUE)
    except FileNotFoundError:
        key = None
    if key is not None:
        try:
            registered_cmd = _query_reg_string(reg, key, value_name)
        finally:
            reg.CloseKey(key)

    installed = bool(registered_cmd and registered_cmd.strip())
    reg_exe = _extract_command_executable(registered_cmd or "")
    exe_exists = bool(reg_exe and Path(reg_exe).is_file()) if installed else False
    registered_launcher = _extract_launcher_path_from_command(registered_cmd or "") if installed else ""
    matches_current = bool(installed and expected_cmd and registered_cmd == expected_cmd)
    if matches_current and expected_uses_launcher:
        try:
            lp = Path(expected_launcher_path)
            st = os.lstat(lp)
            matches_current = (
                not _os_compat.is_reparse_link(st)
                and stat.S_ISREG(st.st_mode)
                and lp.read_text(encoding="utf-8") == expected_launcher_script
            )
        except OSError:
            matches_current = False
    return {
        "ok": True,
        "supported": True,
        "platform": "windows",
        "scope": "HKCU",
        "registry_key": _HKCU_DISPLAY_PATH,
        "value_name": value_name,
        "installed": installed,
        "command": redact_secrets(registered_cmd or "", env),
        "expected_command": redact_secrets(expected_cmd, env),
        "matches_current": matches_current,
        "executable": redact_secrets(reg_exe, env),
        "executable_exists": exe_exists,
        "uses_launcher": bool(registered_launcher),
        "launcher_path": redact_secrets(registered_launcher, env),
    }


def _unsupported_platform_payload(action: str) -> dict[str, Any]:
    plat = sys.platform
    if plat == "darwin":
        msg = (
            f"'{action}' is only supported on native Windows ({_HKCU_DISPLAY_PATH}); "
            "on macOS start the daemon from a local GUI terminal (not launchd) so Microphone TCC binds properly."
        )
    else:
        msg = f"'{action}' is only supported on native Windows ({_HKCU_DISPLAY_PATH})."
    return {
        "ok": False,
        "supported": False,
        "platform": plat,
        "action": action,
        "error": msg,
    }


def _cmd_install_service(
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,
    *,
    winreg_mod: Any = None,
) -> int:
    as_json = bool(getattr(args, "as_json", False))
    if not is_native_windows():
        payload = _unsupported_platform_payload("install-service")
        if as_json:
            print(_json_dumps_stdout(payload, indent=2))
        else:
            print(payload["error"], file=sys.stderr)
        return 1
    try:
        res = install_windows_autostart(
            config_path=getattr(args, "config", None),
            env=env,
            winreg_mod=winreg_mod,
        )
    except Exception as exc:
        safe_err = redact_secrets(str(exc), env)
        err_payload = {
            "ok": False,
            "supported": True,
            "platform": "windows",
            "registry_key": _HKCU_DISPLAY_PATH,
            "value_name": WINDOWS_AUTOSTART_VALUE_NAME,
            "error": safe_err,
        }
        if as_json:
            print(_json_dumps_stdout(err_payload, indent=2))
        else:
            print(f"error: failed to register Windows autostart: {safe_err}", file=sys.stderr)
        return 1

    if as_json:
        print(_json_dumps_stdout(res, indent=2))
    else:
        state_lbl = "registered" if res["changed"] else "already up to date"
        print(_kv_line("Autostart", f"{state_lbl} ({res['registry_key']}\\{res['value_name']})"))
        print(_kv_line("Command", res["command"]))
        if not res["uses_pythonw"]:
            print(_kv_line("Note", "pythonw.exe not found next to Python; fell back to current executable"))
    return 0


def _cmd_uninstall_service(
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,  # noqa: ARG001 - uniform CLI signature
    *,
    winreg_mod: Any = None,
) -> int:
    as_json = bool(getattr(args, "as_json", False))
    if not is_native_windows():
        payload = _unsupported_platform_payload("uninstall-service")
        if as_json:
            print(_json_dumps_stdout(payload, indent=2))
        else:
            print(payload["error"], file=sys.stderr)
        return 1
    try:
        res = uninstall_windows_autostart(env=env, winreg_mod=winreg_mod)
    except Exception as exc:
        safe_err = redact_secrets(str(exc), env)
        err_payload = {
            "ok": False,
            "supported": True,
            "platform": "windows",
            "registry_key": _HKCU_DISPLAY_PATH,
            "value_name": WINDOWS_AUTOSTART_VALUE_NAME,
            "error": safe_err,
        }
        if as_json:
            print(_json_dumps_stdout(err_payload, indent=2))
        else:
            print(f"error: failed to remove Windows autostart: {safe_err}", file=sys.stderr)
        return 1

    if as_json:
        print(_json_dumps_stdout(res, indent=2))
    else:
        state_lbl = "removed" if res["removed"] else "not installed (nothing to remove)"
        print(_kv_line("Autostart", f"{state_lbl} ({res['registry_key']}\\{res['value_name']})"))
    return 0


def _cmd_service_status(
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,
    *,
    winreg_mod: Any = None,
) -> int:
    as_json = bool(getattr(args, "as_json", False))
    if not is_native_windows():
        payload = _unsupported_platform_payload("service-status")
        if as_json:
            print(_json_dumps_stdout(payload, indent=2))
        else:
            print(payload["error"], file=sys.stderr)
        return 1
    try:
        res = get_windows_autostart_status(
            config_path=getattr(args, "config", None),
            env=env,
            winreg_mod=winreg_mod,
        )
    except Exception as exc:
        safe_err = redact_secrets(str(exc), env)
        err_payload = {
            "ok": False,
            "supported": True,
            "platform": "windows",
            "registry_key": _HKCU_DISPLAY_PATH,
            "value_name": WINDOWS_AUTOSTART_VALUE_NAME,
            "error": safe_err,
        }
        if as_json:
            print(_json_dumps_stdout(err_payload, indent=2))
        else:
            print(f"error: failed to query Windows autostart: {safe_err}", file=sys.stderr)
        return 1

    if as_json:
        print(_json_dumps_stdout(res, indent=2))
    else:
        if res["installed"]:
            match_note = "matches current install" if res["matches_current"] else "differs from current install"
            print(_kv_line("Autostart", f"installed ({res['registry_key']}\\{res['value_name']}, {match_note})"))
            print(_kv_line("Command", res["command"]))
        else:
            print(_kv_line("Autostart", f"not installed ({res['registry_key']}\\{res['value_name']})"))
            print(_kv_line("Next", "run 'agent-voice-input install-service' to enable login autostart"))
    return 0


__all__ = [
    "WINDOWS_AUTOSTART_LAUNCHER_FILENAME",
    "WINDOWS_AUTOSTART_VALUE_NAME",
    "WINDOWS_RUN_KEY_PATH",
    "WINDOWS_RUN_VALUE_MAX_CHARS",
    "build_windows_autostart_command",
    "get_windows_autostart_status",
    "install_windows_autostart",
    "uninstall_windows_autostart",
]
