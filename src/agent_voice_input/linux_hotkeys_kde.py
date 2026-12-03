"""KDE Plasma ``kglobalaccel`` desktop hotkey executor (Plasma 5/6, Wayland & X11; Tier 3)."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence

from .config import redact_secrets
from .linux_env import (
    DEFAULT_KDE_CANCEL_BINDING,
    DEFAULT_KDE_TOGGLE_BINDING,
    KDE_CANCEL_COMPONENT,
    KDE_CANCEL_FRIENDLY_NAME,
    KDE_FALLBACK_BINDING_CANDIDATES,
    KDE_TOGGLE_COMPONENT,
    KDE_TOGGLE_FRIENDLY_NAME,
    escape_gvariant_string,
    format_gsettings_str_list,
    format_kde_desktop_entry,
    format_kde_exec_line,
    format_kde_key_sequence_tuple,
    format_kde_key_tuple,
    is_kde_no_such_component_error,
    is_managed_kde_desktop_entry,
    normalize_kde_accel,
    parse_accel_to_qt_key,
    parse_desktop_exec_line,
    parse_kde_action_list,
    parse_kde_shortcut_sequences,
    qt_key_sequence_to_display_label,
)
from .linux_hotkeys_common import (
    _is_command_executable_valid,
    _step_timeout,
    build_hotkey_argv,
)

_OWNED_KDE_COMPONENTS: tuple[str, str] = (
    KDE_TOGGLE_COMPONENT,
    KDE_CANCEL_COMPONENT,
)
_DEFAULT_KDE_STATUS_BUDGET_SEC: float = 4.0
_DEFAULT_KDE_SETUP_BUDGET_SEC: float = 8.0
_KDE_ROLLBACK_BUDGET_SEC: float = 2.0
_KDE_UNLOAD_POLL_TIMEOUT_SEC: float = 2.0
_KDE_UNLOAD_POLL_INTERVAL_SEC: float = 0.08
_KDE_DBUS_DEST = "org.kde.kglobalaccel"
_KDE_DBUS_PATH = "/kglobalaccel"
_KDE_DBUS_IFACE = "org.kde.KGlobalAccel"


def _resolve_gdbus_bin(env: Mapping[str, str]) -> str:
    found = shutil.which("gdbus", path=env.get("PATH"))
    if found:
        return found
    if "PATH" not in env:
        for cand in ("/usr/bin/gdbus", "/usr/local/bin/gdbus"):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return ""


def _run_gdbus(
    gdbus_bin: str,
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
            [gdbus_bin, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=dict(env),
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _kde_kglobalaccel_call(
    gdbus_bin: str,
    method: str,
    *gvariant_args: str,
    env: Mapping[str, str],
    deadline: float | None = None,
    cap_sec: float = 1.0,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    return _run_gdbus(
        gdbus_bin,
        [
            "call",
            "--session",
            "--dest",
            _KDE_DBUS_DEST,
            "--object-path",
            _KDE_DBUS_PATH,
            "--method",
            f"{_KDE_DBUS_IFACE}.{method}",
            *gvariant_args,
        ],
        env=env,
        deadline=deadline,
        cap_sec=cap_sec,
        run_fn=run_fn,
    )


def _resolve_kde_kglobalaccel_dir(env: Mapping[str, str]) -> Path:
    xdg_data = (env.get("XDG_DATA_HOME") or "").strip()
    if xdg_data:
        return Path(os.path.expanduser(xdg_data)) / "kglobalaccel"
    home = (env.get("HOME") or os.path.expanduser("~") or "").strip()
    return Path(os.path.expanduser(home)) / ".local" / "share" / "kglobalaccel"


def _inspect_kde_desktop_file_with_content(path: Path) -> tuple[bool, bool, str, str, str]:
    """Safely inspect a KDE ``.desktop`` file without following symlinks.

    Returns ``(exists, is_managed, exec_line, raw_content, error)``.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, False, "", "", ""
    except OSError as exc:
        return False, False, "", "", f"cannot inspect {path}: {exc}"
    if stat.S_ISLNK(st.st_mode):
        return True, False, "", "", f"refusing symlink desktop entry: {path}"
    if not stat.S_ISREG(st.st_mode):
        return True, False, "", "", f"refusing non-regular file: {path}"
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return True, False, "", "", f"cannot read {path}: {exc}"
    managed = is_managed_kde_desktop_entry(content)
    return True, managed, parse_desktop_exec_line(content), content, ""


def _inspect_kde_desktop_file(path: Path) -> tuple[bool, bool, str, str]:
    """Safely inspect a KDE ``.desktop`` file without following symlinks.

    Returns ``(exists, is_managed, exec_line, error)``.
    """
    exists, managed, exec_line, _content, err = _inspect_kde_desktop_file_with_content(path)
    return exists, managed, exec_line, err


def _atomic_write_kde_desktop_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _kde_query_action_list(
    gdbus_bin: str,
    qt_key: int,
    *,
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> tuple[bool, tuple[str, str, str, str] | None, str]:
    """Query ``org.kde.KGlobalAccel.actionList(([qt_key, 0, 0, 0],))`` (KF5.92/5.115/KF6 safe)."""
    proc = _kde_kglobalaccel_call(
        gdbus_bin,
        "actionList",
        format_kde_key_tuple(qt_key),
        env=env,
        deadline=deadline,
        cap_sec=0.8,
        run_fn=run_fn,
    )
    if proc is None:
        return False, None, "gdbus actionList timed out or failed to execute"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
        return False, None, redact_secrets(err, env)
    return True, parse_kde_action_list(proc.stdout or ""), ""


def _kde_query_shortcut_sequences(
    gdbus_bin: str,
    component: str,
    friendly_name: str,
    *,
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> tuple[bool, list[tuple[int, ...]], str]:
    action_id = format_gsettings_str_list([component, "_launch", friendly_name, friendly_name])
    proc = _kde_kglobalaccel_call(
        gdbus_bin,
        "shortcutKeys",
        action_id,
        env=env,
        deadline=deadline,
        cap_sec=0.8,
        run_fn=run_fn,
    )
    if proc is None:
        return False, [], "gdbus shortcutKeys timed out or failed to execute"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
        return False, [], redact_secrets(err, env)
    return True, parse_kde_shortcut_sequences(proc.stdout or ""), ""


def _parse_kde_unregister_bool(stdout: str) -> bool | None:
    s = (stdout or "").strip().lower()
    if s in ("(true,)", "(true)", "true"):
        return True
    if s in ("(false,)", "(false)", "false"):
        return False
    return None


def _kde_unregister_action(
    gdbus_bin: str,
    component: str,
    action: str,
    *,
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> tuple[bool, bool, str]:
    """Call ``org.kde.KGlobalAccel.unregister(component, action)`` with explicit boolean parsing.

    Returns ``(ok, removed_true, error)``. Both ``NoSuchComponent`` and ``(false,)`` are
    treated as idempotently absent (``ok=True, removed_true=False``).
    """
    proc = _kde_kglobalaccel_call(
        gdbus_bin,
        "unregister",
        escape_gvariant_string(component),
        escape_gvariant_string(action),
        env=env,
        deadline=deadline,
        cap_sec=0.8,
        run_fn=run_fn,
    )
    if proc is None:
        return False, False, f"gdbus unregister timed out for {component}"
    if proc.returncode != 0:
        if is_kde_no_such_component_error(proc.stderr or ""):
            return True, False, ""
        err_txt = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
        return False, False, redact_secrets(err_txt, env)
    parsed = _parse_kde_unregister_bool(proc.stdout or "")
    if parsed is None:
        raw_out = (proc.stdout or "").strip()
        return False, False, redact_secrets(f"unexpected unregister reply: {raw_out!r}", env)
    return True, parsed, ""


def _kde_key_sequences_conflict(a: tuple[int, ...], b: tuple[int, ...]) -> bool:
    return bool(a and b) and (a[: len(b)] == b or b[: len(a)] == a)


def _kde_wait_component_unloaded(
    gdbus_bin: str,
    component: str,
    *,
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
    poll_interval: float = _KDE_UNLOAD_POLL_INTERVAL_SEC,
) -> bool:
    """Wait until ``getComponent(component)`` returns ``NoSuchComponent`` (~0.6s KF5 delay)."""
    now = time.monotonic()
    wait_until = now + _KDE_UNLOAD_POLL_TIMEOUT_SEC
    if deadline is not None:
        wait_until = min(wait_until, deadline)
    comp_arg = escape_gvariant_string(component)
    while True:
        proc = _kde_kglobalaccel_call(
            gdbus_bin,
            "getComponent",
            comp_arg,
            env=env,
            deadline=wait_until,
            cap_sec=0.5,
            run_fn=run_fn,
        )
        if proc is None:
            return False
        if proc.returncode != 0 and is_kde_no_such_component_error(proc.stderr or ""):
            return True
        rem = wait_until - time.monotonic()
        if rem <= 0.0:
            return False
        time.sleep(min(poll_interval, rem))


def _kde_get_component_presence(
    gdbus_bin: str,
    component: str,
    *,
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> tuple[str, str]:
    """Check whether ``component`` currently exists in ``kglobalaccel``: 'present' | 'absent' | 'error'."""
    proc = _kde_kglobalaccel_call(
        gdbus_bin,
        "getComponent",
        escape_gvariant_string(component),
        env=env,
        deadline=deadline,
        cap_sec=0.5,
        run_fn=run_fn,
    )
    if proc is None:
        return "error", f"gdbus getComponent timed out for {component}"
    if proc.returncode == 0:
        return "present", ""
    if is_kde_no_such_component_error(proc.stderr or ""):
        return "absent", ""
    err_txt = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
    return "error", redact_secrets(err_txt, env)


def _kde_set_and_verify_keys(
    gdbus_bin: str,
    *,
    comp: str,
    friendly: str,
    seqs: list[tuple[int, ...]],
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> tuple[bool, str]:
    """Write ``seqs`` to ``comp``'s ``_launch`` action and confirm via ``shortcutKeys`` readback."""
    launch_id = format_gsettings_str_list([comp, "_launch", friendly, friendly])
    keys_gv = (
        "@a(ai) []"
        if not seqs
        else "[" + ", ".join(format_kde_key_sequence_tuple(s) for s in seqs) + "]"
    )
    p_set = _kde_kglobalaccel_call(
        gdbus_bin,
        "setForeignShortcutKeys",
        launch_id,
        keys_gv,
        env=env,
        deadline=deadline,
        cap_sec=0.8,
        run_fn=run_fn,
    )
    if p_set is None or p_set.returncode != 0:
        return False, f"restore keys for {comp} failed"
    ok_rb, actual_seqs, err_rb = _kde_query_shortcut_sequences(
        gdbus_bin, comp, friendly, env=env, deadline=deadline, run_fn=run_fn
    )
    if not ok_rb:
        return False, f"readback keys for {comp} failed: {err_rb}"
    if actual_seqs != seqs:
        return False, f"restored keys mismatch for {comp}: expected {seqs!r}, got {actual_seqs!r}"
    return True, ""


def _kde_rebuild_and_restore_keys(
    gdbus_bin: str,
    *,
    comp: str,
    friendly: str,
    old_seqs: list[tuple[int, ...]],
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> tuple[bool, str]:
    """Re-register an unloaded KDE component from its restored ``.desktop`` and restore ``old_seqs``."""
    reg_id = format_gsettings_str_list([comp, "", friendly, ""])
    p_reg = _kde_kglobalaccel_call(
        gdbus_bin,
        "doRegister",
        reg_id,
        env=env,
        deadline=deadline,
        cap_sec=0.8,
        run_fn=run_fn,
    )
    if p_reg is None or p_reg.returncode != 0:
        return False, f"doRegister {comp} failed"
    _kde_unregister_action(gdbus_bin, comp, "", env=env, deadline=deadline, run_fn=run_fn)
    return _kde_set_and_verify_keys(
        gdbus_bin,
        comp=comp,
        friendly=friendly,
        seqs=old_seqs,
        env=env,
        deadline=deadline,
        run_fn=run_fn,
    )


def _kde_restore_slot(
    gdbus_bin: str,
    *,
    comp: str,
    friendly: str,
    dpath: Path,
    existed: bool,
    old_content: str,
    old_seqs: list[tuple[int, ...]],
    file_changed: bool,
    reloaded_new_exec: bool,
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> tuple[bool, str]:
    """State-driven best-effort rollback of a single KDE shortcut slot.

    Returns ``(ok, error_detail)``. For brand-new slots (``existed=False``), strictly
    unregisters ``_launch`` first and only unlinks the managed ``.desktop`` when that
    unregister call explicitly succeeds (or reports ``NoSuchComponent``). For existing
    slots, inspects live ``kglobalaccel`` state (``getComponent`` / ``shortcutKeys``) to
    clear unexpected bindings or wait out KF5 half-unloaded components before rebuilding.
    """
    if not existed:
        un_ok, _un_true, un_err = _kde_unregister_action(
            gdbus_bin, comp, "_launch", env=env, deadline=deadline, run_fn=run_fn
        )
        if not un_ok:
            return (
                False,
                f"unregister {comp} failed (kept {dpath.name} for cleanup): {un_err}",
            )
        if file_changed:
            try:
                dpath.unlink(missing_ok=True)
            except OSError as exc:
                return False, f"unlink {dpath.name}: {exc}"
        return True, ""

    errors: list[str] = []
    if reloaded_new_exec:
        un_ok, _un_true, un_err = _kde_unregister_action(
            gdbus_bin, comp, "_launch", env=env, deadline=deadline, run_fn=run_fn
        )
        if un_ok:
            if not _kde_wait_component_unloaded(
                gdbus_bin, comp, env=env, deadline=deadline, run_fn=run_fn
            ):
                errors.append(f"component {comp} did not unload during rollback")
        else:
            errors.append(f"unregister {comp}: {un_err}")

    if file_changed and old_content:
        try:
            _atomic_write_kde_desktop_file(dpath, old_content)
        except OSError as exc:
            errors.append(f"restore {dpath.name}: {exc}")

    if not old_seqs:
        # Existing managed .desktop that was previously disabled: check live bindings
        # directly regardless of prior unregister attempts, and clear if any remain.
        ok_cur, cur_seqs, err_cur = _kde_query_shortcut_sequences(
            gdbus_bin, comp, friendly, env=env, deadline=deadline, run_fn=run_fn
        )
        if not ok_cur:
            errors.append(f"query keys for {comp} failed: {err_cur}")
        elif cur_seqs:
            ok_clr, err_clr = _kde_set_and_verify_keys(
                gdbus_bin,
                comp=comp,
                friendly=friendly,
                seqs=[],
                env=env,
                deadline=deadline,
                run_fn=run_fn,
            )
            if not ok_clr:
                errors.append(err_clr)
        return (not errors), "; ".join(errors)

    comp_state, comp_err = _kde_get_component_presence(
        gdbus_bin, comp, env=env, deadline=deadline, run_fn=run_fn
    )
    if comp_state == "error":
        errors.append(comp_err)
        return False, "; ".join(errors)

    if comp_state == "absent":
        ok_rb, err_rb = _kde_rebuild_and_restore_keys(
            gdbus_bin,
            comp=comp,
            friendly=friendly,
            old_seqs=old_seqs,
            env=env,
            deadline=deadline,
            run_fn=run_fn,
        )
        if not ok_rb:
            errors.append(err_rb)
        return (not errors), "; ".join(errors)

    # Component is present: inspect current _launch sequences.
    ok_cur, cur_seqs, _err_cur = _kde_query_shortcut_sequences(
        gdbus_bin, comp, friendly, env=env, deadline=deadline, run_fn=run_fn
    )
    if ok_cur and cur_seqs == old_seqs:
        return (not errors), "; ".join(errors)

    # Fast path when _launch still exists (e.g. key change or [0,0,0,0] prefix-conflict rejection).
    ok_set, _err_set = _kde_set_and_verify_keys(
        gdbus_bin,
        comp=comp,
        friendly=friendly,
        seqs=old_seqs,
        env=env,
        deadline=deadline,
        run_fn=run_fn,
    )
    if ok_set:
        return (not errors), "; ".join(errors)

    # Direct write did not stick (e.g. KF5 half-unloaded state: component still present awaiting
    # GC while _launch was already unregistered). Ensure _launch is unregistered, wait for
    # NoSuchComponent within deadline, then rebuild & verify full old_seqs readback.
    un_ok, _un_true, un_err = _kde_unregister_action(
        gdbus_bin, comp, "_launch", env=env, deadline=deadline, run_fn=run_fn
    )
    if not un_ok:
        errors.append(f"unregister {comp} before rebuild failed: {un_err}")
        return False, "; ".join(errors)
    if not _kde_wait_component_unloaded(
        gdbus_bin, comp, env=env, deadline=deadline, run_fn=run_fn
    ):
        errors.append(f"component {comp} did not unload before restoring keys")
        return False, "; ".join(errors)
    ok_rb, err_rb = _kde_rebuild_and_restore_keys(
        gdbus_bin,
        comp=comp,
        friendly=friendly,
        old_seqs=old_seqs,
        env=env,
        deadline=deadline,
        run_fn=run_fn,
    )
    if not ok_rb:
        errors.append(err_rb)
    return (not errors), "; ".join(errors)


def _kde_find_free_suggestion(
    gdbus_bin: str,
    *,
    exclude_qt_keys: set[int],
    env: Mapping[str, str],
    deadline: float | None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None,
) -> str:
    for cand in KDE_FALLBACK_BINDING_CANDIDATES:
        qt_key = parse_accel_to_qt_key(cand)
        if qt_key is None or qt_key in exclude_qt_keys:
            continue
        ok_q, owner, _err = _kde_query_action_list(
            gdbus_bin, qt_key, env=env, deadline=deadline, run_fn=run_fn
        )
        if ok_q and owner is None:
            return normalize_kde_accel(cand)
    return ""


def get_kde_hotkey_status(
    env: Mapping[str, str] | None = None,
    *,
    deadline: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> dict[str, Any]:
    """Inspect current KDE Plasma ``kglobalaccel`` registration and desktop entry validity (read-only)."""
    src_env = os.environ if env is None else env
    eff_deadline = (
        deadline if deadline is not None else (time.monotonic() + _DEFAULT_KDE_STATUS_BUDGET_SEC)
    )
    kga_dir = _resolve_kde_kglobalaccel_dir(src_env)
    toggle_path = kga_dir / KDE_TOGGLE_COMPONENT
    cancel_path = kga_dir / KDE_CANCEL_COMPONENT

    def _empty_slot(comp: str, p: Path, friendly: str) -> dict[str, Any]:
        return {
            "registered": False,
            "component": comp,
            "path": str(p),
            "name": friendly,
            "command": "",
            "binding": "",
            "bindings": [],
            "command_valid": False,
            "managed": False,
        }

    gdbus_bin = _resolve_gdbus_bin(src_env)
    if not gdbus_bin:
        return {
            "ok": False,
            "gdbus_available": False,
            "gdbus_bin": "",
            "configured": False,
            "toggle": _empty_slot(KDE_TOGGLE_COMPONENT, toggle_path, KDE_TOGGLE_FRIENDLY_NAME),
            "cancel": _empty_slot(KDE_CANCEL_COMPONENT, cancel_path, KDE_CANCEL_FRIENDLY_NAME),
            "conflicts": [],
            "existing_paths": [],
            "error": "gdbus not found (install libglib2.0-bin)",
        }

    ok_t, t_seqs, err_t = _kde_query_shortcut_sequences(
        gdbus_bin,
        KDE_TOGGLE_COMPONENT,
        KDE_TOGGLE_FRIENDLY_NAME,
        env=src_env,
        deadline=eff_deadline,
        run_fn=run_fn,
    )
    if not ok_t:
        return {
            "ok": False,
            "gdbus_available": True,
            "gdbus_bin": gdbus_bin,
            "configured": False,
            "toggle": _empty_slot(KDE_TOGGLE_COMPONENT, toggle_path, KDE_TOGGLE_FRIENDLY_NAME),
            "cancel": _empty_slot(KDE_CANCEL_COMPONENT, cancel_path, KDE_CANCEL_FRIENDLY_NAME),
            "conflicts": [],
            "existing_paths": [],
            "error": err_t,
        }

    ok_c, c_seqs, err_c = _kde_query_shortcut_sequences(
        gdbus_bin,
        KDE_CANCEL_COMPONENT,
        KDE_CANCEL_FRIENDLY_NAME,
        env=src_env,
        deadline=eff_deadline,
        run_fn=run_fn,
    )
    if not ok_c:
        return {
            "ok": False,
            "gdbus_available": True,
            "gdbus_bin": gdbus_bin,
            "configured": False,
            "toggle": _empty_slot(KDE_TOGGLE_COMPONENT, toggle_path, KDE_TOGGLE_FRIENDLY_NAME),
            "cancel": _empty_slot(KDE_CANCEL_COMPONENT, cancel_path, KDE_CANCEL_FRIENDLY_NAME),
            "conflicts": [],
            "existing_paths": [],
            "error": err_c,
        }

    def _build_slot(
        comp: str, p: Path, friendly: str, seqs: list[tuple[int, ...]]
    ) -> dict[str, Any]:
        exists, managed, exec_line, _err = _inspect_kde_desktop_file(p)
        valid_seqs = [s for s in seqs if any(k > 0 for k in s)]
        labels = [lbl for s in valid_seqs if (lbl := qt_key_sequence_to_display_label(s))]
        cmd = exec_line if (exists and managed) else ""
        return {
            "registered": bool(valid_seqs),
            "component": comp,
            "path": str(p),
            "name": friendly,
            "command": cmd,
            "binding": labels[0] if labels else "",
            "bindings": labels,
            "command_valid": bool(exists and managed and _is_command_executable_valid(cmd)),
            "managed": bool(exists and managed),
        }

    toggle_slot = _build_slot(KDE_TOGGLE_COMPONENT, toggle_path, KDE_TOGGLE_FRIENDLY_NAME, t_seqs)
    cancel_slot = _build_slot(KDE_CANCEL_COMPONENT, cancel_path, KDE_CANCEL_FRIENDLY_NAME, c_seqs)
    existing_paths = [
        slot["path"] for slot in (toggle_slot, cancel_slot) if slot["managed"]
    ]
    conflicts: list[dict[str, str]] = []
    if t_seqs and c_seqs and any(_kde_key_sequences_conflict(ts, cs) for ts in t_seqs for cs in c_seqs):
        conflicts.append(
            {
                "slot": "cancel",
                "source": KDE_TOGGLE_COMPONENT,
                "binding": cancel_slot["binding"],
            }
        )

    configured = bool(
        toggle_slot["registered"] and toggle_slot["binding"] and toggle_slot["command"]
    )
    return {
        "ok": True,
        "gdbus_available": True,
        "gdbus_bin": gdbus_bin,
        "configured": configured,
        "toggle": toggle_slot,
        "cancel": cancel_slot,
        "conflicts": conflicts,
        "existing_paths": existing_paths,
        "error": "",
    }


def setup_kde_hotkeys(
    *,
    binding: str = DEFAULT_KDE_TOGGLE_BINDING,
    cancel_binding: str | None = DEFAULT_KDE_CANCEL_BINDING,
    cli_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    force: bool = False,
    deadline: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> dict[str, Any]:
    """Idempotently register KDE Plasma global shortcuts via ``.desktop`` + ``org.kde.kglobalaccel``."""
    src_env = os.environ if env is None else env
    now_mono = time.monotonic()
    eff_deadline = (
        deadline if deadline is not None else (now_mono + _DEFAULT_KDE_SETUP_BUDGET_SEC)
    )
    # Reserve rollback headroom inside the caller's absolute deadline so rollback never extends it.
    total_budget = max(0.0, eff_deadline - now_mono)
    rollback_reserve = min(_KDE_ROLLBACK_BUDGET_SEC, total_budget * 0.25)
    forward_deadline = eff_deadline - rollback_reserve
    gdbus_bin = _resolve_gdbus_bin(src_env)
    if not gdbus_bin:
        return {
            "ok": False,
            "error": "gdbus not found (install libglib2.0-bin)",
            "conflicts": [],
            "paths": [],
        }

    clean_toggle = (binding or "").strip()
    toggle_qt = parse_accel_to_qt_key(clean_toggle)
    if toggle_qt is None:
        return {
            "ok": False,
            "error": f"invalid KDE accelerator binding: {binding!r}",
            "conflicts": [],
            "paths": [],
        }
    toggle_norm = normalize_kde_accel(clean_toggle)

    clean_cancel = (cancel_binding or "").strip()
    cancel_qt: int | None = None
    cancel_norm = ""
    if clean_cancel:
        cancel_qt = parse_accel_to_qt_key(clean_cancel)
        if cancel_qt is None:
            return {
                "ok": False,
                "error": f"invalid KDE cancel accelerator binding: {cancel_binding!r}",
                "conflicts": [],
                "paths": [],
            }
        cancel_norm = normalize_kde_accel(clean_cancel)
        if cancel_qt == toggle_qt:
            return {
                "ok": False,
                "error": "hotkey_conflict",
                "conflicts": [
                    {
                        "slot": "cancel",
                        "source": KDE_TOGGLE_COMPONENT,
                        "binding": cancel_norm,
                    }
                ],
                "paths": [],
            }

    try:
        toggle_exec = format_kde_exec_line(
            build_hotkey_argv(["toggle", "--desktop-hotkey"], env=src_env, cli_path=cli_path)
        )
        cancel_exec = (
            format_kde_exec_line(build_hotkey_argv(["cancel"], env=src_env, cli_path=cli_path))
            if clean_cancel
            else ""
        )
    except ValueError as exc:
        return {
            "ok": False,
            "error": redact_secrets(str(exc), src_env),
            "conflicts": [],
            "paths": [],
        }

    kga_dir = _resolve_kde_kglobalaccel_dir(src_env)
    toggle_path = kga_dir / KDE_TOGGLE_COMPONENT
    cancel_path = kga_dir / KDE_CANCEL_COMPONENT

    slots_plan: list[tuple[str, str, str, int, str, str, Path]] = [
        (
            "toggle",
            KDE_TOGGLE_COMPONENT,
            KDE_TOGGLE_FRIENDLY_NAME,
            toggle_qt,
            toggle_norm,
            toggle_exec,
            toggle_path,
        )
    ]
    if clean_cancel and cancel_qt is not None:
        slots_plan.append(
            (
                "cancel",
                KDE_CANCEL_COMPONENT,
                KDE_CANCEL_FRIENDLY_NAME,
                cancel_qt,
                cancel_norm,
                cancel_exec,
                cancel_path,
            )
        )

    # 1. Inspect existing .desktop files (refuse symlinks or unmanaged files BEFORE any D-Bus call).
    slot_snapshots: dict[str, dict[str, Any]] = {}
    for _slot_name, comp, friendly, _qt, _norm, new_exec, dpath in slots_plan:
        exists, managed, old_exec, old_content, inspect_err = _inspect_kde_desktop_file_with_content(
            dpath
        )
        if inspect_err:
            return {"ok": False, "error": inspect_err, "conflicts": [], "paths": []}
        if exists and not managed:
            return {
                "ok": False,
                "error": f"refusing to overwrite unmanaged KDE desktop entry: {dpath}",
                "conflicts": [],
                "paths": [],
            }
        slot_snapshots[comp] = {
            "friendly": friendly,
            "dpath": dpath,
            "existed": exists,
            "old_content": old_content,
            "exec_changed": bool(exists and old_exec != new_exec),
            "old_seqs": [],
        }

    cancel_no_cancel_exists = False
    cancel_no_cancel_managed = False
    cancel_no_cancel_content = ""
    if not clean_cancel:
        c_exists, c_managed, _c_exec, c_content, c_err = _inspect_kde_desktop_file_with_content(
            cancel_path
        )
        if c_err:
            return {"ok": False, "error": c_err, "conflicts": [], "paths": []}
        if c_exists and not c_managed:
            return {
                "ok": False,
                "error": f"refusing to unregister unmanaged KDE desktop entry: {cancel_path}",
                "conflicts": [],
                "paths": [],
            }
        cancel_no_cancel_exists = c_exists
        cancel_no_cancel_managed = c_managed
        cancel_no_cancel_content = c_content

    # 2. Snapshot current owned bindings and check external conflicts via actionList
    #    (NEVER globalShortcutsByKey).
    for _slot_name, comp, friendly, _qt, _norm, _exec, _dpath in slots_plan:
        ok_sk, old_seqs, err_sk = _kde_query_shortcut_sequences(
            gdbus_bin, comp, friendly, env=src_env, deadline=forward_deadline, run_fn=run_fn
        )
        if not ok_sk:
            return {"ok": False, "error": err_sk, "conflicts": [], "paths": []}
        slot_snapshots[comp]["old_seqs"] = old_seqs

    conflicts: list[dict[str, str]] = []
    need_swap_unload: list[str] = []
    for slot_name, comp, _friendly, qt_key, norm_b, _exec, _dpath in slots_plan:
        ok_al, owner, err_al = _kde_query_action_list(
            gdbus_bin, qt_key, env=src_env, deadline=forward_deadline, run_fn=run_fn
        )
        if not ok_al:
            return {"ok": False, "error": err_al, "conflicts": [], "paths": []}
        if owner is not None:
            owner_comp, owner_act, owner_friendly, _act_friendly = owner
            if owner_comp not in _OWNED_KDE_COMPONENTS:
                conflicts.append(
                    {
                        "slot": slot_name,
                        "source": owner_friendly or owner_comp,
                        "component": owner_comp,
                        "action": owner_act,
                        "binding": norm_b,
                    }
                )
            elif owner_comp != comp and owner_comp not in need_swap_unload:
                # Key is held by our other owned component (e.g. swapping toggle/cancel): unload first.
                need_swap_unload.append(owner_comp)

    if conflicts:
        # REDLINE: Even with force=True, refuse to overwrite external KDE component bindings.
        exclude = {toggle_qt} | ({cancel_qt} if cancel_qt is not None else set())
        suggested = _kde_find_free_suggestion(
            gdbus_bin,
            exclude_qt_keys=exclude,
            env=src_env,
            deadline=eff_deadline,
            run_fn=run_fn,
        )
        conflict_slots = {c.get("slot") for c in conflicts}
        suggested_cancel = ""
        if "toggle" in conflict_slots and "cancel" in conflict_slots and suggested:
            sug_qt = parse_accel_to_qt_key(suggested)
            suggested_cancel = _kde_find_free_suggestion(
                gdbus_bin,
                exclude_qt_keys=exclude | ({sug_qt} if sug_qt is not None else set()),
                env=src_env,
                deadline=eff_deadline,
                run_fn=run_fn,
            )
        res_conf: dict[str, Any] = {
            "ok": False,
            "error": "hotkey_conflict",
            "conflicts": conflicts,
            "suggested_binding": suggested,
            "force_rejected": bool(force),
            "paths": [],
        }
        if suggested_cancel:
            res_conf["suggested_cancel_binding"] = suggested_cancel
        return res_conf

    # Snapshot cancel component too if toggle steals its key under --no-cancel.
    if KDE_CANCEL_COMPONENT in need_swap_unload and KDE_CANCEL_COMPONENT not in slot_snapshots:
        ok_sk_c, old_seqs_c, err_sk_c = _kde_query_shortcut_sequences(
            gdbus_bin,
            KDE_CANCEL_COMPONENT,
            KDE_CANCEL_FRIENDLY_NAME,
            env=src_env,
            deadline=forward_deadline,
            run_fn=run_fn,
        )
        if not ok_sk_c:
            return {"ok": False, "error": err_sk_c, "conflicts": [], "paths": []}
        slot_snapshots[KDE_CANCEL_COMPONENT] = {
            "friendly": KDE_CANCEL_FRIENDLY_NAME,
            "dpath": cancel_path,
            "existed": cancel_no_cancel_exists,
            "old_content": cancel_no_cancel_content,
            "exec_changed": False,
            "old_seqs": old_seqs_c,
        }

    def _with_rb_err(base_err: str, rb_err: str) -> str:
        return f"{base_err} (rollback incomplete: {rb_err})" if rb_err else base_err

    def _restore_pre_unloaded(comps: Sequence[str]) -> str:
        errs: list[str] = []
        for done_comp in comps:
            snap = slot_snapshots[done_comp]
            rb_ok, rb_detail = _kde_restore_slot(
                gdbus_bin,
                comp=done_comp,
                friendly=snap["friendly"],
                dpath=snap["dpath"],
                existed=snap["existed"],
                old_content=snap["old_content"],
                old_seqs=snap["old_seqs"],
                file_changed=False,
                reloaded_new_exec=False,
                env=src_env,
                deadline=eff_deadline,
                run_fn=run_fn,
            )
            if not rb_ok and rb_detail:
                errs.append(rb_detail)
        return "; ".join(errs)

    # 3. Only for cross-slot key swaps/steals, unload the conflicting owned component(s) first.
    pre_unloaded: set[str] = set()
    for comp in need_swap_unload:
        un_ok, _un_true, un_err = _kde_unregister_action(
            gdbus_bin, comp, "_launch", env=src_env, deadline=forward_deadline, run_fn=run_fn
        )
        if not un_ok:
            to_restore = list(dict.fromkeys([*pre_unloaded, comp]))
            rb_err = _restore_pre_unloaded(to_restore)
            return {
                "ok": False,
                "error": redact_secrets(
                    _with_rb_err(f"failed unregistering {comp}: {un_err}", rb_err), src_env
                ),
                "conflicts": [],
                "paths": [],
            }
        pre_unloaded.add(comp)
        if not _kde_wait_component_unloaded(
            gdbus_bin, comp, env=src_env, deadline=forward_deadline, run_fn=run_fn
        ):
            rb_err = _restore_pre_unloaded(list(pre_unloaded))
            return {
                "ok": False,
                "error": _with_rb_err(
                    f"KDE kglobalaccel component {comp} did not unload in time; "
                    "retry or log out and back in",
                    rb_err,
                ),
                "conflicts": [],
                "paths": [],
            }

    # 4. Process each slot sequentially: unload if Exec= changed -> write .desktop ->
    #    doRegister -> unregister('') -> setForeignShortcutKeys -> verify readback.
    #    On failure, best-effort restore the failed slot (and any swap peers) from snapshots.
    written_paths: list[str] = []
    completed_swap_comps: list[str] = []
    is_swap_mode = bool(pre_unloaded)

    def _rollback_failed_slot(
        comp: str,
        *,
        file_changed: bool,
        reloaded_new_exec: bool,
    ) -> str:
        rb_errs: list[str] = []
        if is_swap_mode:
            # Release any already-completed swap peer first so original keys can be restored cleanly.
            already_restored: set[str] = set()
            released_unloaded: set[str] = set()
            for done_comp in completed_swap_comps:
                snap_done = slot_snapshots[done_comp]
                if not snap_done["existed"]:
                    # Brand-new slot: let state-driven _kde_restore_slot unregister and only
                    # unlink its managed .desktop if unregister explicitly succeeds.
                    rb_ok_d, rb_detail_d = _kde_restore_slot(
                        gdbus_bin,
                        comp=done_comp,
                        friendly=snap_done["friendly"],
                        dpath=snap_done["dpath"],
                        existed=False,
                        old_content="",
                        old_seqs=[],
                        file_changed=True,
                        reloaded_new_exec=False,
                        env=src_env,
                        deadline=eff_deadline,
                        run_fn=run_fn,
                    )
                    already_restored.add(done_comp)
                    if not rb_ok_d and rb_detail_d:
                        rb_errs.append(rb_detail_d)
                else:
                    un_ok_d, _un_t_d, _un_err_d = _kde_unregister_action(
                        gdbus_bin,
                        done_comp,
                        "_launch",
                        env=src_env,
                        deadline=eff_deadline,
                        run_fn=run_fn,
                    )
                    if un_ok_d and _kde_wait_component_unloaded(
                        gdbus_bin, done_comp, env=src_env, deadline=eff_deadline, run_fn=run_fn
                    ):
                        released_unloaded.add(done_comp)
            snap_cur = slot_snapshots[comp]
            rb_ok, rb_detail = _kde_restore_slot(
                gdbus_bin,
                comp=comp,
                friendly=snap_cur["friendly"],
                dpath=snap_cur["dpath"],
                existed=snap_cur["existed"],
                old_content=snap_cur["old_content"],
                old_seqs=snap_cur["old_seqs"],
                file_changed=file_changed,
                reloaded_new_exec=reloaded_new_exec,
                env=src_env,
                deadline=eff_deadline,
                run_fn=run_fn,
            )
            if not rb_ok and rb_detail:
                rb_errs.append(rb_detail)
            for other_comp in dict.fromkeys([*pre_unloaded, *completed_swap_comps]):
                if other_comp == comp or other_comp in already_restored:
                    continue
                snap_o = slot_snapshots[other_comp]
                was_done = other_comp in completed_swap_comps
                rb_ok_o, rb_detail_o = _kde_restore_slot(
                    gdbus_bin,
                    comp=other_comp,
                    friendly=snap_o["friendly"],
                    dpath=snap_o["dpath"],
                    existed=snap_o["existed"],
                    old_content=snap_o["old_content"],
                    old_seqs=snap_o["old_seqs"],
                    file_changed=was_done,
                    reloaded_new_exec=bool(
                        was_done and snap_o["exec_changed"] and other_comp not in released_unloaded
                    ),
                    env=src_env,
                    deadline=eff_deadline,
                    run_fn=run_fn,
                )
                if not rb_ok_o and rb_detail_o:
                    rb_errs.append(rb_detail_o)
            return "; ".join(rb_errs)

        snap = slot_snapshots[comp]
        rb_ok, rb_detail = _kde_restore_slot(
            gdbus_bin,
            comp=comp,
            friendly=snap["friendly"],
            dpath=snap["dpath"],
            existed=snap["existed"],
            old_content=snap["old_content"],
            old_seqs=snap["old_seqs"],
            file_changed=file_changed,
            reloaded_new_exec=reloaded_new_exec,
            env=src_env,
            deadline=eff_deadline,
            run_fn=run_fn,
        )
        return "" if rb_ok else rb_detail

    for _slot_name, comp, friendly, qt_key, _norm_b, exec_line, dpath in slots_plan:
        snap = slot_snapshots[comp]
        exec_changed = bool(snap["exec_changed"])
        file_changed = False
        reloaded_new_exec = False

        if exec_changed and comp not in pre_unloaded:
            un_ok, _un_true, un_err = _kde_unregister_action(
                gdbus_bin, comp, "_launch", env=src_env, deadline=forward_deadline, run_fn=run_fn
            )
            if not un_ok:
                rb_err = _rollback_failed_slot(
                    comp,
                    file_changed=False,
                    reloaded_new_exec=False,
                )
                return {
                    "ok": False,
                    "error": redact_secrets(
                        _with_rb_err(f"failed unregistering {comp}: {un_err}", rb_err), src_env
                    ),
                    "conflicts": [],
                    "paths": written_paths,
                }
            if not _kde_wait_component_unloaded(
                gdbus_bin, comp, env=src_env, deadline=forward_deadline, run_fn=run_fn
            ):
                rb_err = _rollback_failed_slot(
                    comp,
                    file_changed=False,
                    reloaded_new_exec=False,
                )
                return {
                    "ok": False,
                    "error": _with_rb_err(
                        f"KDE kglobalaccel component {comp} did not unload in time after Exec= update; "
                        "retry or log out and back in",
                        rb_err,
                    ),
                    "conflicts": [],
                    "paths": written_paths,
                }

        new_content = format_kde_desktop_entry(name=friendly, exec_line=exec_line)
        try:
            _atomic_write_kde_desktop_file(dpath, new_content)
        except OSError as exc:
            rb_err = _rollback_failed_slot(
                comp,
                file_changed=False,
                reloaded_new_exec=False,
            )
            return {
                "ok": False,
                "error": redact_secrets(
                    _with_rb_err(f"failed writing {dpath}: {exc}", rb_err), src_env
                ),
                "conflicts": [],
                "paths": written_paths,
            }
        file_changed = (not snap["existed"]) or (snap["old_content"] != new_content)
        written_paths.append(str(dpath))

        reg_id = format_gsettings_str_list([comp, "", friendly, ""])
        p_reg = _kde_kglobalaccel_call(
            gdbus_bin,
            "doRegister",
            reg_id,
            env=src_env,
            deadline=forward_deadline,
            cap_sec=0.8,
            run_fn=run_fn,
        )
        if p_reg is None or p_reg.returncode != 0:
            err_txt = (
                (p_reg.stderr or p_reg.stdout or f"rc={p_reg.returncode}").strip()
                if p_reg is not None
                else "gdbus doRegister timed out"
            )
            rb_err = _rollback_failed_slot(
                comp,
                file_changed=file_changed,
                reloaded_new_exec=False,
            )
            return {
                "ok": False,
                "error": redact_secrets(
                    _with_rb_err(f"failed doRegister for {comp}: {err_txt}", rb_err), src_env
                ),
                "conflicts": [],
                "paths": written_paths,
            }
        reloaded_new_exec = exec_changed

        clr_ok, _clr_true, clr_err = _kde_unregister_action(
            gdbus_bin, comp, "", env=src_env, deadline=forward_deadline, run_fn=run_fn
        )
        if not clr_ok:
            rb_err = _rollback_failed_slot(
                comp,
                file_changed=file_changed,
                reloaded_new_exec=reloaded_new_exec,
            )
            return {
                "ok": False,
                "error": redact_secrets(
                    _with_rb_err(f"failed clearing placeholder for {comp}: {clr_err}", rb_err),
                    src_env,
                ),
                "conflicts": [],
                "paths": written_paths,
            }

        launch_id = format_gsettings_str_list([comp, "_launch", friendly, friendly])
        keys_gv = f"[{format_kde_key_tuple(qt_key)}]"
        p_set = _kde_kglobalaccel_call(
            gdbus_bin,
            "setForeignShortcutKeys",
            launch_id,
            keys_gv,
            env=src_env,
            deadline=forward_deadline,
            cap_sec=0.8,
            run_fn=run_fn,
        )
        if p_set is None or p_set.returncode != 0:
            err_txt = (
                (p_set.stderr or p_set.stdout or f"rc={p_set.returncode}").strip()
                if p_set is not None
                else "gdbus setForeignShortcutKeys timed out"
            )
            rb_err = _rollback_failed_slot(
                comp,
                file_changed=file_changed,
                reloaded_new_exec=reloaded_new_exec,
            )
            return {
                "ok": False,
                "error": redact_secrets(
                    _with_rb_err(f"failed setting KDE shortcut for {comp}: {err_txt}", rb_err),
                    src_env,
                ),
                "conflicts": [],
                "paths": written_paths,
            }

        # Mandatory readback verification (catches silent zero-key [0, 0, 0, 0] rejection
        # such as external multi-chord prefix conflicts).
        ok_rb, actual_seqs, err_rb = _kde_query_shortcut_sequences(
            gdbus_bin, comp, friendly, env=src_env, deadline=forward_deadline, run_fn=run_fn
        )
        if not ok_rb or (qt_key,) not in actual_seqs:
            rb_err = _rollback_failed_slot(
                comp,
                file_changed=file_changed,
                reloaded_new_exec=reloaded_new_exec,
            )
            detail = err_rb or f"expected Qt key {qt_key}, got {actual_seqs!r}"
            return {
                "ok": False,
                "error": redact_secrets(
                    _with_rb_err(
                        f"KDE shortcut readback verification failed for {comp}: {detail}", rb_err
                    ),
                    src_env,
                ),
                "conflicts": [],
                "paths": written_paths,
            }

        if is_swap_mode:
            completed_swap_comps.append(comp)

    # 5. If --no-cancel, cleanly unregister and delete managed cancel entry (never swallow errors).
    if not clean_cancel:
        un_c_ok, _un_c_true, un_c_err = _kde_unregister_action(
            gdbus_bin,
            KDE_CANCEL_COMPONENT,
            "_launch",
            env=src_env,
            deadline=eff_deadline,
            run_fn=run_fn,
        )
        if not un_c_ok:
            return {
                "ok": False,
                "error": redact_secrets(
                    f"failed unregistering cancel shortcut {KDE_CANCEL_COMPONENT}: {un_c_err}",
                    src_env,
                ),
                "conflicts": [],
                "paths": written_paths,
            }
        if cancel_no_cancel_exists and cancel_no_cancel_managed:
            try:
                cancel_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                return {
                    "ok": False,
                    "error": redact_secrets(f"failed removing {cancel_path}: {exc}", src_env),
                    "conflicts": [],
                    "paths": written_paths,
                }

    return {
        "ok": True,
        "toggle_binding": toggle_norm,
        "cancel_binding": cancel_norm if clean_cancel else "",
        "toggle_command": toggle_exec,
        "cancel_command": cancel_exec if clean_cancel else "",
        "paths": written_paths,
        "conflicts": [],
        "error": "",
    }


def remove_kde_hotkeys(
    *,
    env: Mapping[str, str] | None = None,
    deadline: float | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> dict[str, Any]:
    """Remove only managed ``agent-voice-input`` KDE shortcuts: check ownership BEFORE ``unregister``."""
    src_env = os.environ if env is None else env
    eff_deadline = (
        deadline if deadline is not None else (time.monotonic() + _DEFAULT_KDE_STATUS_BUDGET_SEC)
    )
    gdbus_bin = _resolve_gdbus_bin(src_env)
    if not gdbus_bin:
        return {
            "ok": False,
            "removed_paths": [],
            "remaining_paths": [],
            "error": "gdbus not found (install libglib2.0-bin)",
        }

    kga_dir = _resolve_kde_kglobalaccel_dir(src_env)
    removed_paths: list[str] = []
    remaining_paths: list[str] = []
    errors: list[str] = []

    for comp in _OWNED_KDE_COMPONENTS:
        dpath = kga_dir / comp
        exists, managed, _exec, inspect_err = _inspect_kde_desktop_file(dpath)
        if inspect_err:
            errors.append(inspect_err)
            remaining_paths.append(str(dpath))
            continue
        if exists and not managed:
            # Never unregister or delete unmanaged user/external desktop entries.
            remaining_paths.append(str(dpath))
            continue

        un_ok, unreg_true, un_err = _kde_unregister_action(
            gdbus_bin, comp, "_launch", env=src_env, deadline=eff_deadline, run_fn=run_fn
        )
        if not un_ok:
            errors.append(redact_secrets(f"unregister {comp}: {un_err}", src_env))
            if exists:
                remaining_paths.append(str(dpath))
            continue

        if exists and managed:
            try:
                dpath.unlink()
                removed_paths.append(str(dpath))
            except OSError as exc:
                errors.append(f"failed removing {dpath}: {exc}")
                remaining_paths.append(str(dpath))
        elif unreg_true:
            removed_paths.append(comp)

    if errors:
        return {
            "ok": False,
            "removed_paths": removed_paths,
            "remaining_paths": remaining_paths,
            "error": "; ".join(errors),
        }
    return {
        "ok": True,
        "removed_paths": removed_paths,
        "remaining_paths": remaining_paths,
        "error": "",
    }


__all__ = [
    "get_kde_hotkey_status",
    "remove_kde_hotkeys",
    "setup_kde_hotkeys",
]
