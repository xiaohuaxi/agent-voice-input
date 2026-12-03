"""Unified native Linux desktop hotkey dispatcher (GNOME ``gsettings`` & KDE Plasma ``kglobalaccel``)."""
from __future__ import annotations

from pathlib import Path
import subprocess
import time
from typing import Any, Callable, Mapping

from .linux_env import (
    DEFAULT_GNOME_CANCEL_BINDING,
    DEFAULT_GNOME_TOGGLE_BINDING,
    DEFAULT_KDE_CANCEL_BINDING,
    DEFAULT_KDE_TOGGLE_BINDING,
    detect_linux_desktop,
    detect_linux_session,
)
from .linux_hotkeys_common import _UNSET_BINDING
from .linux_hotkeys_gnome import (
    get_gnome_hotkey_status,
    remove_gnome_hotkeys,
    setup_gnome_hotkeys,
)
from .linux_hotkeys_kde import (
    get_kde_hotkey_status,
    remove_kde_hotkeys,
    setup_kde_hotkeys,
)


def get_linux_hotkey_status(
    env: Mapping[str, str] | None = None,
    *,
    deadline: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    include_conflicts: bool = True,
) -> dict[str, Any]:
    """Dispatch read-only hotkey status inspection by detected Linux desktop (GNOME vs KDE)."""
    desktop = detect_linux_desktop(env)
    if desktop == "gnome":
        return get_gnome_hotkey_status(
            env=env,
            deadline=deadline,
            run_fn=run_fn,
            include_conflicts=include_conflicts,
        )
    if desktop == "kde":
        return get_kde_hotkey_status(env=env, deadline=deadline, run_fn=run_fn)
    return {
        "ok": False,
        "skipped": True,
        "configured": False,
        "error": f"automatic hotkey status not supported for desktop={desktop!r}",
    }


def setup_linux_hotkeys(
    *,
    binding: str | None = None,
    cancel_binding: str | None | object = _UNSET_BINDING,
    cli_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    force: bool = False,
    deadline: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> dict[str, Any]:
    """Dispatch desktop hotkey registration by detected Linux desktop (GNOME vs KDE)."""
    desktop = detect_linux_desktop(env)
    if desktop == "gnome":
        eff_binding = (binding or "").strip() or DEFAULT_GNOME_TOGGLE_BINDING
        eff_cancel = (
            DEFAULT_GNOME_CANCEL_BINDING
            if cancel_binding is _UNSET_BINDING
            else (str(cancel_binding) if cancel_binding is not None else None)
        )
        return setup_gnome_hotkeys(
            binding=eff_binding,
            cancel_binding=eff_cancel,
            cli_path=cli_path,
            env=env,
            force=force,
            deadline=deadline,
            run_fn=run_fn,
        )
    if desktop == "kde":
        eff_binding = (binding or "").strip() or DEFAULT_KDE_TOGGLE_BINDING
        eff_cancel = (
            DEFAULT_KDE_CANCEL_BINDING
            if cancel_binding is _UNSET_BINDING
            else (str(cancel_binding) if cancel_binding is not None else None)
        )
        return setup_kde_hotkeys(
            binding=eff_binding,
            cancel_binding=eff_cancel,
            cli_path=cli_path,
            env=env,
            force=force,
            deadline=deadline,
            run_fn=run_fn,
        )
    return {
        "ok": False,
        "error": f"automatic hotkey setup not supported for desktop={desktop!r}",
        "conflicts": [],
        "paths": [],
    }


def remove_linux_hotkeys(
    *,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> dict[str, Any]:
    """Dispatch desktop hotkey removal by detected Linux desktop (GNOME vs KDE)."""
    desktop = detect_linux_desktop(env)
    if desktop == "gnome":
        return remove_gnome_hotkeys(env=env, deadline=deadline, run_fn=run_fn)
    if desktop == "kde":
        return remove_kde_hotkeys(env=env, deadline=deadline, run_fn=run_fn)
    return {
        "ok": False,
        "removed_paths": [],
        "remaining_paths": [],
        "error": f"automatic hotkey removal not supported for desktop={desktop!r}",
    }


def describe_linux_hotkey_status(
    env: Mapping[str, str] | None = None,
    *,
    scope: str = "all",
    deadline: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> dict[str, Any]:
    """Return a structured status payload describing the active native Linux desktop shortcut."""
    sess = detect_linux_session(env)
    eff_scope = (scope or "all").strip().lower() or "all"
    base: dict[str, Any] = {
        "backend": "linux_desktop",
        "desktop": sess.desktop,
        "session_kind": sess.kind,
        "configured": False,
        "key": "",
        "cancel_key": "",
        "command_valid": True,
        "cancel_command_valid": True,
        "query_failed": False,
        "trigger_mode": "desktop_shortcut",
        "scope": eff_scope,
    }
    if sess.kind not in ("wayland", "x11") or sess.desktop not in ("gnome", "kde"):
        base["manual_required"] = True
        return base
    eff_deadline = deadline if deadline is not None else (time.monotonic() + 1.5)
    try:
        res = get_linux_hotkey_status(
            env=env,
            deadline=eff_deadline,
            run_fn=run_fn,
            include_conflicts=False,
        )
    except Exception as exc:
        base["query_failed"] = True
        base["error"] = str(exc).strip() or "hotkey query failed"
        return base
    if not res.get("ok"):
        base["query_failed"] = True
        err_msg = str(res.get("error") or "").strip()
        if err_msg:
            base["error"] = err_msg
        return base
    t_slot = res.get("toggle") if isinstance(res.get("toggle"), Mapping) else {}
    c_slot = res.get("cancel") if isinstance(res.get("cancel"), Mapping) else {}
    toggle_key = str(t_slot.get("binding") or "").strip() if t_slot.get("registered") else ""
    cancel_key = str(c_slot.get("binding") or "").strip() if c_slot.get("registered") else ""
    toggle_cmd_valid = bool(t_slot.get("command_valid", True)) if toggle_key else True
    cancel_cmd_valid = bool(c_slot.get("command_valid", True)) if cancel_key else True
    base["configured"] = bool(res.get("configured") and toggle_key)
    base["key"] = toggle_key
    base["cancel_key"] = cancel_key
    base["command_valid"] = toggle_cmd_valid and cancel_cmd_valid
    base["cancel_command_valid"] = cancel_cmd_valid
    return base


__all__ = [
    "describe_linux_hotkey_status",
    "get_linux_hotkey_status",
    "remove_linux_hotkeys",
    "setup_linux_hotkeys",
]
