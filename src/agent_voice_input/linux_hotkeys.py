"""GNOME custom keybinding executor (``gsettings``) for native Linux desktop hosts.

Tier 3 platform helper: manages deterministic relocatable custom keybinding paths
for ``agent-voice-input`` without touching user-defined ``custom0``/``custom1`` slots.
"""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence

from .config import redact_secrets
from .linux_env import (
    AVI_GNOME_CANCEL_PATH,
    AVI_GNOME_TOGGLE_PATH,
    DEFAULT_GNOME_CANCEL_BINDING,
    DEFAULT_GNOME_TOGGLE_BINDING,
    GNOME_CUSTOM_KEYBINDING_SCHEMA,
    GNOME_MEDIA_KEYS_SCHEMA,
    escape_gvariant_string,
    find_gnome_binding_conflicts,
    format_gsettings_str_list,
    merge_gnome_custom_keybinding_paths,
    normalize_gnome_accel,
    parse_gsettings_str_list,
    remove_gnome_custom_keybinding_paths,
)

GNOME_CONFLICT_SCHEMAS: tuple[str, ...] = (
    "org.gnome.desktop.wm.keybindings",
    "org.gnome.shell.keybindings",
    "org.gnome.mutter.keybindings",
    GNOME_MEDIA_KEYS_SCHEMA,
)

_OWNED_KEYBINDING_PATHS: tuple[str, str] = (
    AVI_GNOME_TOGGLE_PATH,
    AVI_GNOME_CANCEL_PATH,
)
_PASSTHROUGH_ENV_KEYS: tuple[str, ...] = (
    "AGENT_VOICE_INPUT_HOME",
    "AGENT_VOICE_INPUT_CONFIG",
    "AGENT_VOICE_INPUT_RUNTIME_DIR",
)
_DEFAULT_GSETTINGS_BUDGET_SEC: float = 4.0


def _step_timeout(
    cap_sec: float,
    deadline: float | None,
    *,
    min_sec: float = 0.05,
) -> float | None:
    if deadline is None:
        return max(min_sec, float(cap_sec))
    rem = deadline - time.monotonic()
    if rem < min_sec:
        return None
    return min(float(cap_sec), rem)


def _resolve_gsettings_bin(env: Mapping[str, str]) -> str:
    found = shutil.which("gsettings", path=env.get("PATH"))
    if found:
        return found
    if "PATH" not in env:
        for cand in ("/usr/bin/gsettings", "/usr/local/bin/gsettings"):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return ""


def _run_gsettings(
    gsettings_bin: str,
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    deadline: float | None = None,
    cap_sec: float = 1.0,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    timeout = _step_timeout(cap_sec, deadline)
    if timeout is None:
        return None
    runner = subprocess.run if run_fn is None else run_fn
    try:
        return runner(
            [gsettings_bin, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=dict(env),
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _unquote_gvariant_str(raw: str) -> str:
    s = (raw or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        inner = s[1:-1]
        out: list[str] = []
        i = 0
        n = len(inner)
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt == "n":
                    out.append("\n")
                elif nxt == "r":
                    out.append("\r")
                elif nxt == "t":
                    out.append("\t")
                else:
                    out.append(nxt)
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    return s


def resolve_cli_executable(
    env: Mapping[str, str] | None = None,
    *,
    cli_path: str | Path | None = None,
) -> str:
    """Resolve an absolute executable path for ``agent-voice-input`` safe for GNOME non-interactive PATH."""
    src_env = os.environ if env is None else env
    if cli_path is not None and str(cli_path).strip():
        return os.path.abspath(os.path.expanduser(str(cli_path).strip()))

    if found := shutil.which("agent-voice-input", path=src_env.get("PATH")):
        return os.path.abspath(found)

    argv0 = (sys.argv[0] if sys.argv else "").strip()
    if argv0 and Path(argv0).name == "agent-voice-input":
        abs_argv0 = os.path.abspath(os.path.expanduser(argv0))
        if os.path.isfile(abs_argv0) and os.access(abs_argv0, os.X_OK):
            return abs_argv0

    home = (src_env.get("HOME") or os.path.expanduser("~") or "").strip()
    if home:
        local_bin = os.path.join(os.path.expanduser(home), ".local", "bin", "agent-voice-input")
        if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK):
            return os.path.abspath(local_bin)

    py_exe = os.path.abspath(sys.executable or "/usr/bin/python3")
    return py_exe


def build_gnome_hotkey_command(
    subcommand_args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cli_path: str | Path | None = None,
) -> str:
    """Build a shell-safe absolute command string for ``gsd-media-keys`` (preserving custom AVI env vars)."""
    src_env = os.environ if env is None else env
    exe = resolve_cli_executable(src_env, cli_path=cli_path)
    cmd_parts: list[str] = []

    env_overrides: list[str] = []
    for key in _PASSTHROUGH_ENV_KEYS:
        val = (src_env.get(key) or "").strip()
        if val:
            env_overrides.append(f"{key}={val}")
    if env_overrides:
        env_bin = shutil.which("env", path=src_env.get("PATH")) or "/usr/bin/env"
        cmd_parts.append(env_bin)
        cmd_parts.extend(env_overrides)

    if Path(exe).name.startswith("python"):
        cmd_parts.extend([exe, "-m", "agent_voice_input"])
    else:
        cmd_parts.append(exe)
    cmd_parts.extend(str(a) for a in subcommand_args)
    return " ".join(shlex.quote(tok) for tok in cmd_parts)


def _is_command_executable_valid(command: str) -> bool:
    cmd = (command or "").strip()
    if not cmd:
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    idx = 0
    if tokens and Path(tokens[0]).name == "env":
        idx = 1
        while idx < len(tokens) and ("=" in tokens[idx] or tokens[idx].startswith("-")):
            idx += 1
    if idx >= len(tokens):
        return False
    exe = tokens[idx]
    return os.path.isabs(exe) and os.path.isfile(exe) and os.access(exe, os.X_OK)


def _read_custom_keybinding_paths(
    gsettings_bin: str,
    *,
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> tuple[bool, list[str], str]:
    proc = _run_gsettings(
        gsettings_bin,
        ["get", GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings"],
        env=env,
        deadline=deadline,
        cap_sec=0.8,
        run_fn=run_fn,
    )
    if proc is None:
        return False, [], "gsettings timed out or failed to execute"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
        return False, [], redact_secrets(err, env)
    return True, parse_gsettings_str_list(proc.stdout or ""), ""


def _read_custom_slot(
    gsettings_bin: str,
    path: str,
    *,
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> tuple[bool, dict[str, str]]:
    schema_ref = f"{GNOME_CUSTOM_KEYBINDING_SCHEMA}:{path}"
    out: dict[str, str] = {"name": "", "command": "", "binding": ""}
    for key in ("name", "command", "binding"):
        proc = _run_gsettings(
            gsettings_bin,
            ["get", schema_ref, key],
            env=env,
            deadline=deadline,
            cap_sec=0.4,
            run_fn=run_fn,
        )
        if proc is None:
            return False, out
        if proc.returncode == 0:
            out[key] = _unquote_gvariant_str(proc.stdout or "")
    return True, out


def _collect_gnome_existing_bindings(
    gsettings_bin: str,
    existing_custom_paths: Sequence[str],
    *,
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> dict[str, list[str]]:
    bindings: dict[str, list[str]] = {}
    for schema in GNOME_CONFLICT_SCHEMAS:
        proc = _run_gsettings(
            gsettings_bin,
            ["list-recursively", schema],
            env=env,
            deadline=deadline,
            cap_sec=0.6,
            run_fn=run_fn,
        )
        if proc is None or proc.returncode != 0:
            continue
        for raw_ln in (proc.stdout or "").splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            parts = ln.split(None, 2)
            if len(parts) < 3:
                continue
            sc_name, key_name, val = parts[0], parts[1], parts[2].strip()
            if key_name == "custom-keybindings":
                continue
            src_id = f"{sc_name}.{key_name}"
            if val.startswith(("[", "@as")):
                parsed = [x for x in parse_gsettings_str_list(val) if normalize_gnome_accel(x)]
                if parsed:
                    bindings[src_id] = parsed
            elif val.startswith(("'", '"')):
                single = _unquote_gvariant_str(val)
                if normalize_gnome_accel(single):
                    bindings[src_id] = [single]

    owned_norm = {p if p.endswith("/") else f"{p}/" for p in _OWNED_KEYBINDING_PATHS}
    for raw_p in existing_custom_paths:
        p = raw_p.strip()
        if not p:
            continue
        p_norm = p if p.endswith("/") else f"{p}/"
        if p_norm in owned_norm:
            continue
        proc = _run_gsettings(
            gsettings_bin,
            ["get", f"{GNOME_CUSTOM_KEYBINDING_SCHEMA}:{p_norm}", "binding"],
            env=env,
            deadline=deadline,
            cap_sec=0.3,
            run_fn=run_fn,
        )
        if proc is not None and proc.returncode == 0:
            b_val = _unquote_gvariant_str(proc.stdout or "")
            if normalize_gnome_accel(b_val):
                bindings[f"custom:{p_norm}"] = [b_val]
    return bindings


def get_gnome_hotkey_status(
    env: Mapping[str, str] | None = None,
    *,
    deadline: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> dict[str, Any]:
    """Inspect current GNOME custom keybinding registration and conflicts (read-only)."""
    src_env = os.environ if env is None else env
    eff_deadline = (
        deadline if deadline is not None else (time.monotonic() + _DEFAULT_GSETTINGS_BUDGET_SEC)
    )
    gs_bin = _resolve_gsettings_bin(src_env)
    empty_slot = lambda p: {
        "registered": False,
        "path": p,
        "name": "",
        "command": "",
        "binding": "",
        "command_valid": False,
    }
    if not gs_bin:
        return {
            "ok": False,
            "gsettings_available": False,
            "gsettings_bin": "",
            "configured": False,
            "toggle": empty_slot(AVI_GNOME_TOGGLE_PATH),
            "cancel": empty_slot(AVI_GNOME_CANCEL_PATH),
            "conflicts": [],
            "existing_paths": [],
            "error": "gsettings not found (install libglib2.0-bin)",
        }

    ok_list, existing_paths, err_list = _read_custom_keybinding_paths(
        gs_bin, env=src_env, deadline=eff_deadline, run_fn=run_fn
    )
    if not ok_list:
        return {
            "ok": False,
            "gsettings_available": True,
            "gsettings_bin": gs_bin,
            "configured": False,
            "toggle": empty_slot(AVI_GNOME_TOGGLE_PATH),
            "cancel": empty_slot(AVI_GNOME_CANCEL_PATH),
            "conflicts": [],
            "existing_paths": [],
            "error": err_list,
        }

    norm_existing = {p if p.endswith("/") else f"{p}/" for p in existing_paths if p.strip()}
    toggle_ok, toggle_data = _read_custom_slot(
        gs_bin, AVI_GNOME_TOGGLE_PATH, env=src_env, deadline=eff_deadline, run_fn=run_fn
    )
    cancel_ok = False
    cancel_data: dict[str, str] = {"name": "", "command": "", "binding": ""}
    if toggle_ok:
        cancel_ok, cancel_data = _read_custom_slot(
            gs_bin, AVI_GNOME_CANCEL_PATH, env=src_env, deadline=eff_deadline, run_fn=run_fn
        )
    if not toggle_ok or not cancel_ok:
        return {
            "ok": False,
            "gsettings_available": True,
            "gsettings_bin": gs_bin,
            "configured": False,
            "toggle": empty_slot(AVI_GNOME_TOGGLE_PATH),
            "cancel": empty_slot(AVI_GNOME_CANCEL_PATH),
            "conflicts": [],
            "existing_paths": existing_paths,
            "error": "gsettings timed out or failed to execute",
        }
    toggle_slot = {
        "registered": AVI_GNOME_TOGGLE_PATH in norm_existing,
        "path": AVI_GNOME_TOGGLE_PATH,
        "name": toggle_data["name"],
        "command": toggle_data["command"],
        "binding": toggle_data["binding"],
        "command_valid": _is_command_executable_valid(toggle_data["command"]),
    }
    cancel_slot = {
        "registered": AVI_GNOME_CANCEL_PATH in norm_existing,
        "path": AVI_GNOME_CANCEL_PATH,
        "name": cancel_data["name"],
        "command": cancel_data["command"],
        "binding": cancel_data["binding"],
        "command_valid": _is_command_executable_valid(cancel_data["command"]),
    }

    conflicts: list[dict[str, str]] = []
    if (toggle_slot["registered"] and toggle_slot["binding"]) or (
        cancel_slot["registered"] and cancel_slot["binding"]
    ):
        existing_bindings = _collect_gnome_existing_bindings(
            gs_bin, existing_paths, env=src_env, deadline=eff_deadline, run_fn=run_fn
        )
        if toggle_slot["registered"] and toggle_slot["binding"]:
            for src_name, raw_b in find_gnome_binding_conflicts(
                toggle_slot["binding"], existing_bindings
            ):
                conflicts.append({"slot": "toggle", "source": src_name, "binding": raw_b})
        if cancel_slot["registered"] and cancel_slot["binding"]:
            for src_name, raw_b in find_gnome_binding_conflicts(
                cancel_slot["binding"], existing_bindings
            ):
                conflicts.append({"slot": "cancel", "source": src_name, "binding": raw_b})
        if (
            toggle_slot["registered"]
            and cancel_slot["registered"]
            and toggle_slot["binding"]
            and cancel_slot["binding"]
            and normalize_gnome_accel(toggle_slot["binding"])
            == normalize_gnome_accel(cancel_slot["binding"])
        ):
            conflicts.append(
                {"slot": "cancel", "source": "agent-voice-input-toggle", "binding": cancel_slot["binding"]}
            )

    configured = bool(
        toggle_slot["registered"]
        and toggle_slot["binding"]
        and toggle_slot["command"]
    )
    return {
        "ok": True,
        "gsettings_available": True,
        "gsettings_bin": gs_bin,
        "configured": configured,
        "toggle": toggle_slot,
        "cancel": cancel_slot,
        "conflicts": conflicts,
        "existing_paths": existing_paths,
        "error": "",
    }


def setup_gnome_hotkeys(
    *,
    binding: str = DEFAULT_GNOME_TOGGLE_BINDING,
    cancel_binding: str | None = DEFAULT_GNOME_CANCEL_BINDING,
    cli_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    force: bool = False,
    deadline: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> dict[str, Any]:
    """Idempotently register GNOME custom keybindings for toggle (and optional cancel)."""
    src_env = os.environ if env is None else env
    eff_deadline = (
        deadline if deadline is not None else (time.monotonic() + _DEFAULT_GSETTINGS_BUDGET_SEC)
    )
    gs_bin = _resolve_gsettings_bin(src_env)
    if not gs_bin:
        return {
            "ok": False,
            "error": "gsettings not found (install libglib2.0-bin)",
            "conflicts": [],
            "paths": [],
        }

    clean_toggle = (binding or "").strip()
    if not normalize_gnome_accel(clean_toggle):
        return {
            "ok": False,
            "error": f"invalid GNOME accelerator binding: {binding!r}",
            "conflicts": [],
            "paths": [],
        }

    clean_cancel = (cancel_binding or "").strip()
    if clean_cancel and not normalize_gnome_accel(clean_cancel):
        return {
            "ok": False,
            "error": f"invalid GNOME cancel accelerator binding: {cancel_binding!r}",
            "conflicts": [],
            "paths": [],
        }

    ok_list, existing_paths, err_list = _read_custom_keybinding_paths(
        gs_bin, env=src_env, deadline=eff_deadline, run_fn=run_fn
    )
    if not ok_list:
        return {
            "ok": False,
            "error": err_list,
            "conflicts": [],
            "paths": [],
        }

    existing_bindings = _collect_gnome_existing_bindings(
        gs_bin, existing_paths, env=src_env, deadline=eff_deadline, run_fn=run_fn
    )
    conflicts: list[dict[str, str]] = []
    for src_name, raw_b in find_gnome_binding_conflicts(clean_toggle, existing_bindings):
        conflicts.append({"slot": "toggle", "source": src_name, "binding": raw_b})
    if clean_cancel:
        for src_name, raw_b in find_gnome_binding_conflicts(clean_cancel, existing_bindings):
            conflicts.append({"slot": "cancel", "source": src_name, "binding": raw_b})
        if normalize_gnome_accel(clean_toggle) == normalize_gnome_accel(clean_cancel):
            conflicts.append(
                {"slot": "cancel", "source": "agent-voice-input-toggle", "binding": clean_cancel}
            )

    if conflicts and not force:
        return {
            "ok": False,
            "error": "hotkey_conflict",
            "conflicts": conflicts,
            "paths": existing_paths,
        }

    toggle_cmd = build_gnome_hotkey_command(
        ["toggle", "--desktop-hotkey"], env=src_env, cli_path=cli_path
    )
    cancel_cmd = build_gnome_hotkey_command(["cancel"], env=src_env, cli_path=cli_path)

    # Write child relocatable schema values BEFORE updating parent custom-keybindings list.
    slots_to_write: list[tuple[str, str, str, str]] = [
        (AVI_GNOME_TOGGLE_PATH, "Agent Voice Input (Toggle)", toggle_cmd, clean_toggle)
    ]
    owned_paths: list[str] = [AVI_GNOME_TOGGLE_PATH]
    if clean_cancel:
        slots_to_write.append(
            (AVI_GNOME_CANCEL_PATH, "Agent Voice Input (Cancel)", cancel_cmd, clean_cancel)
        )
        owned_paths.append(AVI_GNOME_CANCEL_PATH)

    for slot_path, slot_name, slot_cmd, slot_binding in slots_to_write:
        schema_ref = f"{GNOME_CUSTOM_KEYBINDING_SCHEMA}:{slot_path}"
        for key, val in (
            ("name", slot_name),
            ("command", slot_cmd),
            ("binding", slot_binding),
        ):
            proc = _run_gsettings(
                gs_bin,
                ["set", schema_ref, key, escape_gvariant_string(val)],
                env=src_env,
                deadline=eff_deadline,
                cap_sec=0.6,
                run_fn=run_fn,
            )
            if proc is None or proc.returncode != 0:
                err_txt = (
                    (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
                    if proc is not None
                    else "gsettings set timed out"
                )
                return {
                    "ok": False,
                    "error": redact_secrets(f"failed setting {slot_path} {key}: {err_txt}", src_env),
                    "conflicts": conflicts,
                    "paths": existing_paths,
                }

    base_paths = (
        remove_gnome_custom_keybinding_paths(existing_paths, [AVI_GNOME_CANCEL_PATH])
        if not clean_cancel
        else existing_paths
    )
    merged_paths = merge_gnome_custom_keybinding_paths(base_paths, owned_paths)
    proc_set = _run_gsettings(
        gs_bin,
        [
            "set",
            GNOME_MEDIA_KEYS_SCHEMA,
            "custom-keybindings",
            format_gsettings_str_list(merged_paths),
        ],
        env=src_env,
        deadline=eff_deadline,
        cap_sec=0.8,
        run_fn=run_fn,
    )
    if proc_set is None or proc_set.returncode != 0:
        err_txt = (
            (proc_set.stderr or proc_set.stdout or f"rc={proc_set.returncode}").strip()
            if proc_set is not None
            else "gsettings set custom-keybindings timed out"
        )
        return {
            "ok": False,
            "error": redact_secrets(f"failed updating custom-keybindings: {err_txt}", src_env),
            "conflicts": conflicts,
            "paths": existing_paths,
        }

    return {
        "ok": True,
        "toggle_binding": clean_toggle,
        "cancel_binding": clean_cancel,
        "toggle_command": toggle_cmd,
        "cancel_command": cancel_cmd if clean_cancel else "",
        "paths": merged_paths,
        "conflicts": conflicts,
        "error": "",
    }


def remove_gnome_hotkeys(
    *,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> dict[str, Any]:
    """Remove only ``agent-voice-input`` GNOME custom keybindings while preserving all other custom slots."""
    src_env = os.environ if env is None else env
    eff_deadline = (
        deadline if deadline is not None else (time.monotonic() + _DEFAULT_GSETTINGS_BUDGET_SEC)
    )
    gs_bin = _resolve_gsettings_bin(src_env)
    if not gs_bin:
        return {
            "ok": False,
            "removed_paths": [],
            "remaining_paths": [],
            "error": "gsettings not found (install libglib2.0-bin)",
        }

    ok_list, existing_paths, err_list = _read_custom_keybinding_paths(
        gs_bin, env=src_env, deadline=eff_deadline, run_fn=run_fn
    )
    if not ok_list:
        return {
            "ok": False,
            "removed_paths": [],
            "remaining_paths": [],
            "error": err_list,
        }

    remaining = remove_gnome_custom_keybinding_paths(existing_paths, _OWNED_KEYBINDING_PATHS)
    norm_existing = {p if p.endswith("/") else f"{p}/" for p in existing_paths if p.strip()}
    removed = [p for p in _OWNED_KEYBINDING_PATHS if p in norm_existing]

    # Step 1: Atomically detach owned paths from parent array FIRST.
    proc_set = _run_gsettings(
        gs_bin,
        [
            "set",
            GNOME_MEDIA_KEYS_SCHEMA,
            "custom-keybindings",
            format_gsettings_str_list(remaining),
        ],
        env=src_env,
        deadline=eff_deadline,
        cap_sec=0.8,
        run_fn=run_fn,
    )
    if proc_set is None or proc_set.returncode != 0:
        err_txt = (
            (proc_set.stderr or proc_set.stdout or f"rc={proc_set.returncode}").strip()
            if proc_set is not None
            else "gsettings set custom-keybindings timed out"
        )
        return {
            "ok": False,
            "removed_paths": [],
            "remaining_paths": existing_paths,
            "error": redact_secrets(f"failed updating custom-keybindings: {err_txt}", src_env),
        }

    # Step 2: Best-effort reset owned child relocatable schema keys.
    for slot_path in _OWNED_KEYBINDING_PATHS:
        schema_ref = f"{GNOME_CUSTOM_KEYBINDING_SCHEMA}:{slot_path}"
        for key in ("name", "command", "binding"):
            _run_gsettings(
                gs_bin,
                ["reset", schema_ref, key],
                env=src_env,
                deadline=eff_deadline,
                cap_sec=0.4,
                run_fn=run_fn,
            )

    return {
        "ok": True,
        "removed_paths": removed,
        "remaining_paths": remaining,
        "error": "",
    }


__all__ = [
    "GNOME_CONFLICT_SCHEMAS",
    "build_gnome_hotkey_command",
    "get_gnome_hotkey_status",
    "remove_gnome_hotkeys",
    "resolve_cli_executable",
    "setup_gnome_hotkeys",
]
