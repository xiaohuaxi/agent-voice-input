"""Runtime session registry persistence, validation, pruning, and non-/proc fallback lookup."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any, Callable, Collection, Iterator, Mapping, Sequence

from . import _os_compat
from ._vendor.py_zerokit import file_lock as _zerokit_file_lock

from ._remote_probe import (
    PROC_START_TOLERANCE_SEC,
    REGISTRY_CLIS,
    _HEX_PREFIX_RE,
    _classify_interactive_cli,
    _classify_proc_cli,
    _classify_proc_cli_with_status,
    _extract_claude_cmdline_sid,
    _is_proc_gone_oserror,
    _is_unc_or_device_path_str,
    _load_codex_thread_names,
    _normalize_cwd,
    _ordered_clis,
    _read_claude_root_meta,
    _read_codex_root_meta,
    _readlink_clean,
    _resolve_agy_transcript_path,
    _safe_mtime,
    _safe_realpath,
)
from ._tmux import (
    _MAX_TMUX_SOCKET_TARGETS,
    _TMUX_PANE_ID_RE,
    _is_live_owned_socket,
    preferred_tmux_socket_arg,
)
from .cancel import CancelToken, OperationCancelled
from .config import ensure_secure_dir
from .session_discovery import (
    _build_agy_match,
    _build_agy_match_with_status,
    _ci_hex_glob,
    _collect_claude_storage_matches,
    _collect_codex_storage_matches,
    _default_agy_expected_transcript_path,
    _find_storage_session_for_cli,
    _inspect_agy_root_meta,
    _iter_numeric_proc_dirs,
    _list_tty_processes_detailed,
    _pick_unique_leaf_cli,
    _query_pid_agy_lock_cids,
    _query_pids_open_files_and_cwds,
    _read_proc_cwd,
    _read_proc_tty_path,
    _safe_wsl_glob_files,
    _tty_matches,
    _upgrade_agy_transcript_path,
    normalize_tty_path,
    ps_proc_info,
)
from .session_model import (
    RouteEvidence,
    TitleHint,
)
from .workspace_ctx import (
    SessionMatch,
    _effective_is_wsl,
)

_REG_SID_RE = re.compile(r"^[0-9a-f]{8}[0-9a-f-]{0,56}$")
_LOOKUP_TOKEN_RE = re.compile(r"^[0-9a-f]{6}[0-9a-f-]{0,58}$")
_CTRL_STRIP_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


# ---------------------------------------------------------------------------
# Runtime registry & directory lookup helpers
# ---------------------------------------------------------------------------

def _clean_pos_int(val: Any) -> int:
    return int(val) if isinstance(val, int) and not isinstance(val, bool) and val > 0 else 0


def _extract_record_pid(rec: Mapping[str, Any]) -> int:
    return _clean_pos_int(rec.get("agent_pid")) or _clean_pos_int(rec.get("pid"))


def _is_trusted_local_runtime_dir(rt_dir: Path) -> bool:
    """Verify ``rt_dir`` is a local non-reparse directory owned by the current user (0700 on POSIX)."""
    if _is_unc_or_device_path_str(str(rt_dir)):
        return False
    try:
        st = os.lstat(rt_dir)
    except OSError:
        return False
    if _os_compat.is_reparse_link(st) or not stat.S_ISDIR(st.st_mode):
        return False
    posix_uid = _os_compat.current_posix_uid()
    if posix_uid is not None:
        if (st.st_mode & 0o077) != 0 or (st.st_mode & 0o700) != 0o700:
            return False
    return _os_compat.is_owned_by_current_user(st, expected_uid=posix_uid, path=rt_dir)


def _read_trusted_local_registry_json_with_status(
    reg_file: Path,
) -> tuple[str, dict[str, Any] | None]:
    """Read a trusted local registry JSON and classify outcome: ``'ok'``, ``'corrupt'``, or ``'unreadable'``."""
    if _is_unc_or_device_path_str(str(reg_file)):
        return "unreadable", None
    if not _is_trusted_local_runtime_dir(reg_file.parent) or not _is_trusted_local_runtime_dir(
        reg_file.parent.parent
    ):
        return "unreadable", None
    try:
        lst = os.lstat(reg_file)
    except OSError:
        return "unreadable", None
    if _os_compat.is_reparse_link(lst) or not stat.S_ISREG(lst.st_mode):
        return "unreadable", None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = _os_compat.open_readonly_file(reg_file, flags)
    except OSError:
        return "unreadable", None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or not _os_compat.is_owned_by_current_user(st, path=reg_file)
            or _os_compat.has_open_posix_mode(st)
        ):
            return "unreadable", None
        if st.st_size > 262144:
            return "corrupt", None
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = os.read(fd, 16384)
            if not buf:
                break
            total += len(buf)
            if total > 262144:
                return "corrupt", None
            chunks.append(buf)
    except OSError:
        return "unreadable", None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        obj = json.loads(b"".join(chunks).decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return "corrupt", None
    if not isinstance(obj, dict):
        return "corrupt", None
    return "ok", obj


def _read_trusted_local_registry_json(reg_file: Path) -> dict[str, Any] | None:
    """Verify parent dirs, non-reparse regular file, owner & mode, and bounded-read JSON (<= 256 KiB)."""
    _, rec = _read_trusted_local_registry_json_with_status(reg_file)
    return rec


_read_trusted_registry_json = _read_trusted_local_registry_json


def _iter_trusted_sessions_dirs(runtime_dirs: Sequence[Path]) -> list[tuple[int, Path]]:
    out: list[tuple[int, Path]] = []
    for dir_idx, rt_dir in enumerate(runtime_dirs):
        if _is_trusted_local_runtime_dir(rt_dir):
            sdir = rt_dir / "sessions"
            if _is_trusted_local_runtime_dir(sdir):
                out.append((dir_idx, sdir))
    return out


SESSION_REGISTRY_TTL_SEC: float = 7 * 86400.0
SESSION_REGISTRY_PRUNE_INTERVAL_SEC: float = 3600.0
_SESSION_REGISTRY_TMP_STALE_SEC: float = 600.0
_SESSION_REGISTRY_PRUNE_SCAN_LIMIT: int = 512
_SESSION_REGISTRY_PRUNE_BUDGET_SEC: float = 0.5
_REGISTRY_LOCK_FILENAME: str = ".registry.lock"
_REGISTRY_PRUNE_STAMP_FILENAME: str = ".prune.stamp"


def _is_same_user_pid_alive(pid: int) -> bool:
    return _os_compat.pid_is_alive(pid, treat_perm_as_alive=False)


def _acquire_registry_flock(
    sessions_dir: Path, *, exclusive: bool, blocking: bool
) -> _zerokit_file_lock.FileLock | None:
    lock_path = sessions_dir / _REGISTRY_LOCK_FILENAME
    try:
        return _zerokit_file_lock.acquire(
            lock_path,
            blocking=blocking,
            mode=0o600,
            shared=not exclusive,
        )
    except (_zerokit_file_lock.LockBusyError, OSError):
        return None


def _release_registry_flock(lock: _zerokit_file_lock.FileLock | None) -> None:
    if lock is None:
        return
    try:
        lock.release()
    except OSError:
        pass


def _touch_prune_stamp_locked(sessions_dir: Path, ts: float) -> None:
    stamp_path = sessions_dir / _REGISTRY_PRUNE_STAMP_FILENAME
    try:
        lst = os.lstat(stamp_path)
        if _os_compat.is_reparse_link(lst) or not stat.S_ISREG(lst.st_mode):
            return
    except FileNotFoundError:
        pass
    except OSError:
        return
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_TRUNC
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        sfd = os.open(str(stamp_path), flags, 0o600)
    except OSError:
        return
    need_path_utime = False
    try:
        st = os.fstat(sfd)
        if stat.S_ISREG(st.st_mode) and _os_compat.is_owned_by_current_user(st):
            _os_compat.fchmod_private(sfd, 0o600)
            if os.utime in os.supports_fd:
                os.utime(sfd, (ts, ts))
            else:
                need_path_utime = True
    except OSError:
        pass
    finally:
        try:
            os.close(sfd)
        except OSError:
            pass
    if need_path_utime:
        try:
            os.utime(stamp_path, (ts, ts))
        except OSError:
            pass


def _is_prune_throttled(sessions_dir: Path, now_wall: float) -> bool:
    stamp_path = sessions_dir / _REGISTRY_PRUNE_STAMP_FILENAME
    try:
        st = os.lstat(stamp_path)
    except OSError:
        return False
    if (
        _os_compat.is_reparse_link(st)
        or not stat.S_ISREG(st.st_mode)
        or not _os_compat.is_owned_by_current_user(st)
    ):
        return False
    elapsed = now_wall - st.st_mtime
    return 0.0 <= elapsed < SESSION_REGISTRY_PRUNE_INTERVAL_SEC


def _try_claim_prune_slot(sessions_dir: Path, now_wall: float) -> bool:
    if _is_prune_throttled(sessions_dir, now_wall):
        return False
    lfd = _acquire_registry_flock(sessions_dir, exclusive=True, blocking=False)
    if lfd is None:
        return False
    try:
        locked_now = time.time()
        if _is_prune_throttled(sessions_dir, locked_now):
            return False
        _touch_prune_stamp_locked(sessions_dir, locked_now)
        return True
    finally:
        _release_registry_flock(lfd)


def _is_windows_record_pid_live(rec: Mapping[str, Any], cli: str) -> bool:
    pid = _extract_record_pid(rec)
    if pid <= 0:
        return False
    created_at = _clean_pos_int(rec.get("pid_created_at"))
    if created_at <= 0:
        return False
    return _os_compat.verify_windows_cli_process(pid, cli, expected_created_at=created_at)


def _probe_proc_cli_pid_state(
    proc_root: Path,
    pid: int,
    expected_cli: str,
    *,
    expected_uid: int | None,
) -> str:
    """Return ``'alive'``, ``'dead'``, or ``'indeterminate'`` for a Linux ``/proc/<pid>`` entry."""
    if not expected_cli:
        return "dead"
    pdir = proc_root / str(pid)
    try:
        pst = os.stat(pdir)
    except OSError as exc:
        return "dead" if _is_proc_gone_oserror(exc) else "indeterminate"
    if not stat.S_ISDIR(pst.st_mode):
        return "dead"
    if expected_uid is not None and pst.st_uid != expected_uid:
        return "dead"
    status, cli = _classify_proc_cli_with_status(pdir)
    if status == "error":
        return "indeterminate"
    if status == "gone":
        return "dead"
    return "alive" if cli == expected_cli else "dead"


def _probe_nonproc_cli_pid_state(
    pid: int,
    expected_cli: str,
    *,
    pid_created_at: int = 0,
    timeout_sec: float | None = None,
) -> str:
    """Return ``'alive'``, ``'dead'``, or ``'indeterminate'`` for a non-``/proc`` PID."""
    if not expected_cli:
        return "dead"
    if not _os_compat.is_wsl_or_posix_host():
        return _os_compat.probe_windows_cli_process(
            pid, expected_cli, expected_created_at=pid_created_at
        )
    if not _is_same_user_pid_alive(pid):
        return "dead"
    if timeout_sec is not None:
        if timeout_sec <= 0.0:
            return "indeterminate"
        pinfo = ps_proc_info(pid, timeout_sec=min(1.0, float(timeout_sec)))
    else:
        pinfo = ps_proc_info(pid)
    if pinfo is None:
        # `ps` timed out or failed transiently: preserve record if the same-user PID is still alive
        return "indeterminate" if _is_same_user_pid_alive(pid) else "dead"
    return "alive" if _classify_interactive_cli(pinfo[0], pinfo[3]) == expected_cli else "dead"


def _probe_posix_registry_pid_state(
    pid: int,
    expected_cli: str,
    proc_root: Path,
    *,
    known_cli_by_pid: Mapping[int, str] | None = None,
    known_cli_provider: Callable[[], Mapping[int, str] | None] | None = None,
    pid_state_cache: dict[tuple[int, str], str] | None = None,
) -> str:
    """Return ``'alive'``, ``'dead'``, or ``'indeterminate'`` for a POSIX registry PID."""
    cache_key = (pid, expected_cli)
    if proc_root.is_dir():
        if pid_state_cache is not None and cache_key in pid_state_cache:
            cached = pid_state_cache[cache_key]
            if cached != "alive":
                return cached
        state = _probe_proc_cli_pid_state(
            proc_root, pid, expected_cli, expected_uid=_os_compat.current_posix_uid()
        )
        if pid_state_cache is not None:
            pid_state_cache[cache_key] = state
        return state
    if known_cli_by_pid is not None and pid in known_cli_by_pid:
        return (
            "alive"
            if (known_cli_by_pid[pid] == expected_cli and _is_same_user_pid_alive(pid))
            else "dead"
        )
    if pid_state_cache is not None and cache_key in pid_state_cache:
        cached = pid_state_cache[cache_key]
        if cached != "alive":
            return cached
        if _is_same_user_pid_alive(pid):
            return "alive"
        pid_state_cache[cache_key] = "dead"
        return "dead"
    if not _is_same_user_pid_alive(pid):
        if pid_state_cache is not None:
            pid_state_cache[cache_key] = "dead"
        return "dead"
    if known_cli_by_pid is None and known_cli_provider is not None:
        provided = known_cli_provider()
        if provided is not None and pid in provided:
            state = "alive" if provided[pid] == expected_cli else "dead"
            if pid_state_cache is not None:
                pid_state_cache[cache_key] = state
            return state
    state = _probe_nonproc_cli_pid_state(pid, expected_cli)
    if pid_state_cache is not None:
        pid_state_cache[cache_key] = state
    return state


def _unlink_if_same_inode(path: str, expected_id: tuple[int, int], cutoff_mtime: float) -> bool:
    try:
        st_cur = os.lstat(path)
        if (
            _os_compat.is_reparse_link(st_cur)
            or not stat.S_ISREG(st_cur.st_mode)
            or (st_cur.st_dev, st_cur.st_ino) != expected_id
            or st_cur.st_mtime > cutoff_mtime
        ):
            return False
        os.unlink(path)
        return True
    except OSError:
        return False


def prune_stale_session_registry(
    runtime_dir: str | Path,
    *,
    now_ts: float | None = None,
    max_age_sec: float = SESSION_REGISTRY_TTL_SEC,
    proc_root: Path | None = Path("/proc"),
    prune_budget_sec: float = _SESSION_REGISTRY_PRUNE_BUDGET_SEC,
    _stamp_already_touched: bool = False,
) -> int:
    """Prune expired (>7d) dead-PID session registry JSONs and stale (>10m) ``.tmp`` files."""
    rt_path = Path(runtime_dir)
    sdir = rt_path / "sessions"
    if not _is_trusted_local_runtime_dir(rt_path) or not _is_trusted_local_runtime_dir(sdir):
        return 0

    now = float(time.time() if now_ts is None else now_ts)
    eff_max_age = max(0.0, float(max_age_sec))
    deadline_mono = time.monotonic() + max(0.0, float(prune_budget_sec))
    my_uid = _os_compat.current_posix_uid()
    use_proc = _os_compat.is_wsl_or_posix_host() and proc_root is not None and proc_root.is_dir()
    candidates: list[tuple[str, tuple[int, int], float]] = []
    scanned = 0

    try:
        it = os.scandir(sdir)
    except OSError:
        return 0

    with it:
        for entry in it:
            if scanned >= _SESSION_REGISTRY_PRUNE_SCAN_LIMIT or time.monotonic() >= deadline_mono:
                break
            scanned += 1
            try:
                # Use os.lstat() (not DirEntry.stat()) so Windows returns real NTFS (st_dev, st_ino)
                # matching _unlink_if_same_inode() instead of FindFirstFile's synthetic (0, 0).
                st = os.lstat(entry.path)
            except OSError:
                continue
            if (
                _os_compat.is_reparse_link(st)
                or not stat.S_ISREG(st.st_mode)
                or not _os_compat.is_owned_by_current_user(st, expected_uid=my_uid, path=entry.path)
            ):
                continue
            name = entry.name
            age = now - st.st_mtime
            inode_id = (st.st_dev, st.st_ino)

            if name.startswith(".") and name.endswith(".tmp"):
                if age > _SESSION_REGISTRY_TMP_STALE_SEC:
                    candidates.append((entry.path, inode_id, now - _SESSION_REGISTRY_TMP_STALE_SEC))
                continue

            if name.startswith(".") or not name.endswith(".json"):
                continue
            if age <= eff_max_age:
                continue

            status, rec = _read_trusted_local_registry_json_with_status(Path(entry.path))
            if status == "unreadable":
                continue
            if status == "corrupt" or rec is None:
                candidates.append((entry.path, inode_id, now - eff_max_age))
                continue

            agent_pid = _extract_record_pid(rec)
            cli = str(rec.get("cli") or "").strip().lower()
            pid_created_at = _clean_pos_int(rec.get("pid_created_at"))
            if agent_pid > 0:
                if use_proc and proc_root is not None:
                    pid_state = _probe_proc_cli_pid_state(
                        proc_root, agent_pid, cli, expected_uid=my_uid
                    )
                else:
                    pid_state = _probe_nonproc_cli_pid_state(
                        agent_pid, cli, pid_created_at=pid_created_at
                    )
                if pid_state != "dead":
                    continue

            candidates.append((entry.path, inode_id, now - eff_max_age))

    if not candidates and _stamp_already_touched:
        return 0

    lfd = _acquire_registry_flock(sdir, exclusive=True, blocking=False)
    if lfd is None:
        return 0
    removed = 0
    try:
        if not _stamp_already_touched:
            _touch_prune_stamp_locked(sdir, now)
        for path_str, inode_id, cutoff_mtime in candidates:
            if _unlink_if_same_inode(path_str, inode_id, cutoff_mtime):
                removed += 1
    finally:
        _release_registry_flock(lfd)

    return removed


def write_session_registry_entry(
    runtime_dir: str | Path,
    *,
    cli: str,
    session_id: str,
    jsonl_path: str,
    cwd: str = "",
    tmux_pane: str = "",
    tmux_socket: str = "",
    tty: str = "",
    agent_pid: int = 0,
    pid: int = 0,
    pid_created_at: int = 0,
) -> Path:
    """Atomically write ``${runtime_dir}/sessions/<cli>-<sid[:8]>.json`` (0700 dirs, 0600 file)."""
    cli_low = cli.strip().lower()
    if cli_low not in REGISTRY_CLIS:
        raise ValueError(f"unsupported cli for session registry: {cli!r}")
    sid_low = session_id.strip().lower()
    if not _REG_SID_RE.match(sid_low):
        raise ValueError(f"invalid session_id for session registry: {session_id!r}")

    if _is_unc_or_device_path_str(str(runtime_dir)):
        raise ValueError(f"refusing UNC/device runtime_dir for session registry: {runtime_dir!r}")
    if jsonl_path and _is_unc_or_device_path_str(jsonl_path):
        raise ValueError(f"refusing UNC/device jsonl_path for session registry: {jsonl_path!r}")

    is_native_win = not _os_compat.is_wsl_or_posix_host()
    eff_pid = _clean_pos_int(agent_pid) or _clean_pos_int(pid)
    eff_created_at = _clean_pos_int(pid_created_at)
    if is_native_win:
        if eff_pid <= 0:
            raise ValueError(f"native Windows {cli_low} session registry entry requires positive agent_pid")
        if eff_created_at <= 0:
            eff_created_at = _clean_pos_int(_os_compat.get_windows_process_creation_time(eff_pid))
        if eff_created_at <= 0:
            raise ValueError(
                f"native Windows {cli_low} session registry entry requires positive pid_created_at"
            )

    rt_path = ensure_secure_dir(runtime_dir)
    sessions_dir = ensure_secure_dir(rt_path / "sessions")

    prefix8 = sid_low[:8]
    target = sessions_dir / f"{cli_low}-{prefix8}.json"
    tty_clean = _CTRL_STRIP_RE.sub("", (tty or "").strip())
    eff_tty = normalize_tty_path(tty_clean) or tty_clean
    payload: dict[str, Any] = {
        "cli": cli_low,
        "session_id": sid_low,
        "cwd": _normalize_cwd(cwd, wsl=_effective_is_wsl()),
        "tty": eff_tty,
        "jsonl_path": jsonl_path,
        "transcript_path": jsonl_path,
        "updated_at": time.time(),
    }
    pane_clean = _CTRL_STRIP_RE.sub("", (tmux_pane or "").strip())
    if _TMUX_PANE_ID_RE.match(pane_clean):
        payload["tmux_pane"] = pane_clean
        sock_clean = _CTRL_STRIP_RE.sub("", (tmux_socket or "").strip())
        if sock_clean:
            payload["tmux_socket"] = sock_clean
    if eff_pid > 0:
        payload["agent_pid"] = eff_pid
        payload["pid"] = eff_pid
    if eff_created_at > 0:
        payload["pid_created_at"] = eff_created_at
    lfd = _acquire_registry_flock(sessions_dir, exclusive=False, blocking=True)
    if lfd is None:
        raise OSError(f"cannot acquire session registry lock in {sessions_dir}")
    try:
        _os_compat.atomic_write_private_bytes(
            target,
            (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"),
            mode=0o600,
            dir_sync=False,
        )
    finally:
        _release_registry_flock(lfd)

    try:
        if _try_claim_prune_slot(sessions_dir, time.time()):
            prune_stale_session_registry(rt_path, _stamp_already_touched=True)
    except Exception:
        pass
    return target


def _iter_trusted_registry_records(
    runtime_dirs: Sequence[Path],
    pattern: str = "*.json",
) -> Iterator[tuple[int, Path, dict[str, Any]]]:
    for dir_idx, sdir in _iter_trusted_sessions_dirs(runtime_dirs):
        for reg_file in sdir.glob(pattern):
            rec = _read_trusted_local_registry_json(reg_file)
            if rec is not None:
                yield dir_idx, reg_file, rec


@dataclass(frozen=True, slots=True)
class RegistryVerdict:
    """Immutable verdict / negative-evidence flags from local session registry checks."""

    stale_exited: bool = False
    pid_unverified: bool = False
    agy_switch_unresolved: bool = False
    agy_owner_unverified: bool = False
    agy_lock_released: bool = False
    agy_reg_rejected: bool = False
    ambiguous: bool = False

    @property
    def blocks_agy_global_lock_fallback(self) -> bool:
        """Whether negative evidence forbids falling back to global ``agy`` lock scanning."""
        return (
            self.agy_switch_unresolved
            or self.agy_owner_unverified
            or self.agy_lock_released
            or self.agy_reg_rejected
            or self.ambiguous
        )

    def merge(self, other: RegistryVerdict) -> RegistryVerdict:
        """Return a combined verdict whose flags are the logical OR of ``self`` and ``other``."""
        return RegistryVerdict(
            stale_exited=self.stale_exited or other.stale_exited,
            pid_unverified=self.pid_unverified or other.pid_unverified,
            agy_switch_unresolved=self.agy_switch_unresolved or other.agy_switch_unresolved,
            agy_owner_unverified=self.agy_owner_unverified or other.agy_owner_unverified,
            agy_lock_released=self.agy_lock_released or other.agy_lock_released,
            agy_reg_rejected=self.agy_reg_rejected or other.agy_reg_rejected,
            ambiguous=self.ambiguous or other.ambiguous,
        )


EMPTY_REGISTRY_VERDICT = RegistryVerdict()


def _validate_registry_record(
    rec: Mapping[str, Any],
    *,
    expected_cli: str,
    home: Path,
    proc_root: Path | None,
    matched_by: str = "registry",
    fallback_cwd: str = "",
    codex_names: Mapping[str, str] | None = None,
    known_cli_by_pid: Mapping[int, str] | None = None,
    known_cli_provider: Callable[[], Mapping[int, str] | None] | None = None,
    pid_verified: bool = False,
    pid_state_cache: dict[tuple[int, str], str] | None = None,
) -> tuple[tuple[SessionMatch, float, int] | None, RegistryVerdict]:
    sid = str(rec.get("session_id") or "").strip().lower()
    if not sid:
        return None, EMPTY_REGISTRY_VERDICT
    agent_pid = _extract_record_pid(rec)
    pid_created_at = _clean_pos_int(rec.get("pid_created_at"))
    is_native_win = not _os_compat.is_wsl_or_posix_host()
    if is_native_win:
        if agent_pid <= 0 or pid_created_at <= 0:
            return None, (
                RegistryVerdict(agy_owner_unverified=True)
                if expected_cli == "agy"
                else EMPTY_REGISTRY_VERDICT
            )
        if expected_cli != "agy" and not _is_windows_record_pid_live(rec, expected_cli):
            return None, EMPTY_REGISTRY_VERDICT
    elif not pid_verified and agent_pid > 0 and proc_root is not None:
        pid_state = _probe_posix_registry_pid_state(
            agent_pid,
            expected_cli,
            proc_root,
            known_cli_by_pid=known_cli_by_pid,
            known_cli_provider=known_cli_provider,
            pid_state_cache=pid_state_cache,
        )
        if pid_state != "alive":
            return None, (
                RegistryVerdict(
                    pid_unverified=True,
                    agy_owner_unverified=(expected_cli == "agy"),
                )
                if pid_state == "indeterminate"
                else EMPTY_REGISTRY_VERDICT
            )

    eff_wsl = _effective_is_wsl()
    raw_path = str(rec.get("jsonl_path") or rec.get("transcript_path") or "").strip()
    if raw_path and _is_unc_or_device_path_str(raw_path):
        return None, EMPTY_REGISTRY_VERDICT
    if raw_path and not _os_compat.is_wsl_or_posix_host():
        try:
            rp_lst = os.lstat(raw_path)
            if _os_compat.is_reparse_link(rp_lst):
                return None, EMPTY_REGISTRY_VERDICT
        except FileNotFoundError:
            pass
        except OSError:
            return None, EMPTY_REGISTRY_VERDICT
    if eff_wsl and raw_path:
        safe_raw = _safe_realpath(raw_path, wsl=True)
        if not safe_raw:
            return None, EMPTY_REGISTRY_VERDICT
        raw_path = safe_raw
    reg_cwd = _normalize_cwd(str(rec.get("cwd") or ""), wsl=eff_wsl)
    try:
        updated_at = float(rec.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        updated_at = 0.0

    if expected_cli == "agy":
        agy_status, live_cwd, _ = _inspect_agy_root_meta(
            sid, home, proc_root, owner_pid=agent_pid, owner_created_at=pid_created_at
        )
        if agy_status != "valid":
            if agy_status == "lock_released":
                return None, RegistryVerdict(agy_lock_released=True)
            if agy_status == "owner_unverified":
                return None, RegistryVerdict(agy_owner_unverified=True)
            return None, EMPTY_REGISTRY_VERDICT
        tp = _resolve_agy_transcript_path(home, sid, wsl=eff_wsl)
        if tp is not None:
            raw_path = str(tp)
        elif raw_path:
            raw_path = _upgrade_agy_transcript_path(raw_path)
        else:
            raw_path = str(_default_agy_expected_transcript_path(home, sid))
        if not reg_cwd and live_cwd:
            reg_cwd = live_cwd

    elif expected_cli == "codex":
        if not raw_path:
            return None, EMPTY_REGISTRY_VERDICT
        if os.path.isfile(raw_path) and os.path.getsize(raw_path) > 0:
            is_cli, meta_sid, meta_cwd = _read_codex_root_meta(raw_path, wsl=eff_wsl)
            if not is_cli or not meta_sid:
                return None, EMPTY_REGISTRY_VERDICT
            if sid and meta_sid.lower() != sid:
                return None, EMPTY_REGISTRY_VERDICT
            sid = sid or meta_sid
            if not reg_cwd and meta_cwd:
                reg_cwd = meta_cwd

    elif expected_cli == "claude":
        if not raw_path:
            return None, EMPTY_REGISTRY_VERDICT
        if os.path.isfile(raw_path) and os.path.getsize(raw_path) > 0:
            is_root, meta_sid, meta_cwd = _read_claude_root_meta(
                raw_path, allow_empty_or_meta_only=True, wsl=eff_wsl
            )
            if not is_root:
                return None, EMPTY_REGISTRY_VERDICT
            if meta_sid and sid and meta_sid.lower() != sid:
                return None, EMPTY_REGISTRY_VERDICT
            sid = sid or meta_sid
            if not reg_cwd and meta_cwd:
                reg_cwd = meta_cwd
    else:
        return None, EMPTY_REGISTRY_VERDICT

    return (
        (
            SessionMatch(
                cli=expected_cli,
                session_id=sid,
                jsonl_path=raw_path,
                cwd=reg_cwd or _normalize_cwd(fallback_cwd, wsl=eff_wsl),
                matched_by=matched_by,
                pts_mtime=updated_at,
                jsonl_mtime=_safe_mtime(raw_path),
                thread_name=(
                    codex_names.get(sid, "") if (expected_cli == "codex" and codex_names) else ""
                ),
            ),
            updated_at,
            agent_pid,
        ),
        EMPTY_REGISTRY_VERDICT,
    )


@dataclass(frozen=True)
class _RegistryHit:
    match: SessionMatch
    agent_pid: int = 0
    tty: str = ""
    tmux_pane: str = ""
    tmux_socket: str = ""


def _follow_live_agy_pid_switch(
    rec_pid: int,
    rec: Mapping[str, Any],
    *,
    home: Path,
    proc_root: Path,
) -> tuple[str, tuple[SessionMatch, float] | None]:
    """Resolve the new session of a live non-tmux ``agy`` PID after in-process ``/resume``.

    Returns ``("switched", (match, updated_at))`` when ``rec_pid`` stays on ``rec.tty`` and
    holds exactly one valid non-subagent ``presence/<cid>.lock``; ``("tty_drifted", None)``
    when ``rec_pid`` moved to a different TTY; or ``("unresolved", None)`` when it holds 0 or
    >=2 valid root locks (fail-closed).
    """
    pid_dir = proc_root / str(rec_pid)
    rec_tty = normalize_tty_path(str(rec.get("tty") or ""))
    if rec_tty:
        pid_tty = _read_proc_tty_path(pid_dir) or _readlink_clean(pid_dir / "fd" / "0")
        if pid_tty and not _tty_matches(pid_tty, rec_tty):
            return "tty_drifted", None
    cids = _query_pid_agy_lock_cids(rec_pid, proc_root)
    if not cids:
        return "unresolved", None
    valid: list[SessionMatch] = []
    for cid in cids:
        cand = _build_agy_match(
            cid,
            home=home,
            proc_root=proc_root,
            matched_by="proc_scan",
            owner_pid=rec_pid,
        )
        if cand is not None:
            valid.append(cand)
            if len(valid) > 1:
                return "unresolved", None
    if len(valid) != 1:
        return "unresolved", None
    try:
        updated_at = float(rec.get("updated_at") or 0.0)
    except (TypeError, ValueError):
        updated_at = 0.0
    return "switched", (valid[0], updated_at)


def _iter_matching_registry_files(sdir: Path, cli: str, prefix: str) -> list[Path]:
    if len(prefix) == 8:
        return [sdir / f"{cli}-{prefix}.json"]
    file_prefix = f"{cli}-{prefix}"
    cli_dash_len = len(cli) + 1
    matched: list[Path] = []
    try:
        with os.scandir(sdir) as it:
            for entry in it:
                name = entry.name
                if not (name.startswith(file_prefix) and name.endswith(".json")):
                    continue
                if _HEX_PREFIX_RE.match(name[cli_dash_len:-5]):
                    matched.append(Path(entry.path))
    except OSError:
        return []
    matched.sort(key=lambda p: p.name)
    return matched


def _candidate_clis_for_hint(hint: TitleHint) -> tuple[str, ...]:
    if hint.explicit_cli and hint.cli:
        return (hint.cli,)
    ordered = _ordered_clis(hint.cli)
    if (
        (hint.is_full_uuid or hint.is_truncated_uuid)
        and hint.structured_cli_prefix
        and hint.cli in ("claude", "agy")
    ):
        return tuple(c for c in ordered if c != "codex")
    return ordered


def _lookup_in_registry_detailed(
    hint: TitleHint,
    runtime_dirs: Sequence[Path],
    home: Path,
    proc_root: Path | None,
    *,
    matched_by: str = "registry",
    follow_live_agy_pid: bool = False,
    excluded_pids: Collection[int] | None = None,
    known_cli_by_pid: Mapping[int, str] | None = None,
    known_cli_provider: Callable[[], Mapping[int, str] | None] | None = None,
    pid_state_cache: dict[tuple[int, str], str] | None = None,
) -> tuple[_RegistryHit | None, RegistryVerdict]:
    """Return ``(best_registry_hit, verdict)``."""
    token = (hint.session_token or "").strip().lower()
    if not _LOOKUP_TOKEN_RE.match(token):
        return None, EMPTY_REGISTRY_VERDICT
    prefix = token[:8]
    if not _HEX_PREFIX_RE.match(prefix):
        return None, EMPTY_REGISTRY_VERDICT
    clis = _candidate_clis_for_hint(hint)
    hits: list[tuple[int, int, int, float, _RegistryHit]] = []
    saw_stale_exited = False
    saw_pid_unverified = False
    saw_agy_owner_unverified = False
    saw_agy_lock_released = False
    saw_agy_switch_unresolved = False
    saw_agy_rejected = False
    is_native_win = not _os_compat.is_wsl_or_posix_host()
    has_proc = (not is_native_win) and (proc_root is not None and proc_root.is_dir())

    matched_records: list[tuple[int, int, str, dict[str, Any]]] = []
    distinct_sessions: set[tuple[str, str]] = set()
    for dir_idx, sdir in _iter_trusted_sessions_dirs(runtime_dirs):
        for cli_rank, cli in enumerate(clis):
            if cli not in REGISTRY_CLIS:
                continue
            for reg_file in _iter_matching_registry_files(sdir, cli, prefix):
                rec = _read_trusted_local_registry_json(reg_file)
                if rec is None:
                    continue
                rec_cli = str(rec.get("cli") or "").strip().lower()
                if rec_cli and rec_cli != cli:
                    continue
                sid = str(rec.get("session_id") or "").strip().lower()
                if not sid or not sid.startswith(token):
                    continue
                matched_records.append((dir_idx, cli_rank, cli, rec))
                distinct_sessions.add((cli, sid))

    if (len(token) < 8 or hint.is_truncated_uuid) and len(distinct_sessions) > 1:
        return (
            None,
            RegistryVerdict(
                agy_reg_rejected=any(c == "agy" for c, _ in distinct_sessions),
                ambiguous=True,
            ),
        )

    for dir_idx, cli_rank, cli, rec in matched_records:
        rec_pid = _extract_record_pid(rec)
        rec_created_at = _clean_pos_int(rec.get("pid_created_at"))
        if is_native_win:
            if rec_pid <= 0 or rec_created_at <= 0:
                saw_stale_exited = True
                if cli == "agy":
                    saw_agy_owner_unverified = True
                    saw_agy_rejected = True
                continue
            if cli != "agy" and not _is_windows_record_pid_live(rec, cli):
                saw_stale_exited = True
                continue
        elif rec_pid > 0 and proc_root is not None:
            pid_state = _probe_posix_registry_pid_state(
                rec_pid,
                cli,
                proc_root,
                known_cli_by_pid=known_cli_by_pid,
                known_cli_provider=known_cli_provider,
                pid_state_cache=pid_state_cache,
            )
            if pid_state != "alive":
                if pid_state == "indeterminate":
                    saw_pid_unverified = True
                    if cli == "agy":
                        saw_agy_owner_unverified = True
                        saw_agy_rejected = True
                else:
                    saw_stale_exited = True
                    if cli == "agy":
                        saw_agy_rejected = True
                continue
        validated, rec_verdict = _validate_registry_record(
            rec,
            expected_cli=cli,
            home=home,
            proc_root=proc_root,
            matched_by=matched_by,
            known_cli_by_pid=known_cli_by_pid,
            pid_verified=(not is_native_win and rec_pid > 0 and proc_root is not None),
            pid_state_cache=pid_state_cache,
        )
        if validated is None:
            track_agy_lock_status = (
                cli == "agy" and rec_pid > 0 and (is_native_win or proc_root is not None)
            )
            if cli == "agy" and rec_verdict.agy_owner_unverified:
                saw_agy_owner_unverified = True
                saw_agy_rejected = True
            elif track_agy_lock_status and rec_verdict.agy_lock_released:
                saw_agy_lock_released = True
                rec_pane = str(rec.get("tmux_pane") or "").strip()
                if (
                    follow_live_agy_pid
                    and has_proc
                    and proc_root is not None
                    and not rec_pane
                    and (excluded_pids is None or rec_pid not in excluded_pids)
                ):
                    sw_status, switched = _follow_live_agy_pid_switch(
                        rec_pid,
                        rec,
                        home=home,
                        proc_root=proc_root,
                    )
                    if sw_status == "switched" and switched is not None:
                        cand_b, updated_at_b = switched
                        rec_tty = normalize_tty_path(str(rec.get("tty") or ""))
                        hits.append(
                            (
                                0,
                                -dir_idx,
                                -cli_rank,
                                updated_at_b,
                                _RegistryHit(
                                    match=cand_b,
                                    agent_pid=rec_pid,
                                    tty=rec_tty,
                                    tmux_pane="",
                                    tmux_socket="",
                                ),
                            )
                        )
                    elif sw_status == "tty_drifted":
                        saw_stale_exited = True
                        saw_agy_rejected = True
                    else:
                        saw_agy_switch_unresolved = True
                        saw_agy_rejected = True
                else:
                    saw_stale_exited = True
                    saw_agy_rejected = True
            elif cli == "agy":
                saw_agy_rejected = True
            continue
        cand, updated_at, agent_pid = validated
        rec_tty = normalize_tty_path(str(rec.get("tty") or ""))
        rec_pane = str(rec.get("tmux_pane") or "").strip()
        rec_sock = str(rec.get("tmux_socket") or "").strip()
        hits.append(
            (
                1,
                -dir_idx,
                -cli_rank,
                updated_at,
                _RegistryHit(
                    match=cand,
                    agent_pid=agent_pid,
                    tty=rec_tty,
                    tmux_pane=rec_pane if _TMUX_PANE_ID_RE.match(rec_pane) else "",
                    tmux_socket=rec_sock,
                ),
            )
        )

    if not hits:
        return (
            None,
            RegistryVerdict(
                stale_exited=saw_stale_exited,
                pid_unverified=saw_pid_unverified,
                agy_switch_unresolved=saw_agy_switch_unresolved,
                agy_owner_unverified=saw_agy_owner_unverified,
                agy_lock_released=saw_agy_lock_released,
                agy_reg_rejected=saw_agy_rejected,
            ),
        )
    hits.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    return hits[0][4], RegistryVerdict(agy_reg_rejected=saw_agy_rejected)


def _collect_stale_registry_ttys(
    hint: TitleHint,
    runtime_dirs: Sequence[Path],
) -> set[str]:
    """Collect exact TTY identifiers recorded on dead local registry entries matching ``hint``."""
    token = (hint.session_token or "").strip().lower()
    if not _LOOKUP_TOKEN_RE.match(token):
        return set()
    prefix = token[:8]
    if not _HEX_PREFIX_RE.match(prefix):
        return set()
    clis = (hint.cli,) if (hint.explicit_cli and hint.cli) else _ordered_clis(hint.cli)
    ttys: set[str] = set()
    for _dir_idx, sdir in _iter_trusted_sessions_dirs(runtime_dirs):
        for cli in clis:
            if cli not in REGISTRY_CLIS:
                continue
            for reg_file in _iter_matching_registry_files(sdir, cli, prefix):
                rec = _read_trusted_local_registry_json(reg_file)
                if rec is None:
                    continue
                rec_cli = str(rec.get("cli") or "").strip().lower()
                if rec_cli and rec_cli != cli:
                    continue
                sid = str(rec.get("session_id") or "").strip().lower()
                if not sid or not sid.startswith(token):
                    continue
                raw_tty = str(rec.get("tty") or "").strip()
                if raw_tty and raw_tty not in ("?", "??", "-", "/dev/tty", "/dev/null"):
                    ttys.add(raw_tty)
                    norm_t = normalize_tty_path(raw_tty)
                    if norm_t:
                        ttys.add(norm_t)
    return ttys


def _raise_if_cancelled(cancel_token: Any) -> None:
    if isinstance(cancel_token, CancelToken):
        cancel_token.checkpoint()
    elif callable(cancel_token) and cancel_token():
        raise OperationCancelled("cancelled")


def _collect_live_claimed_claude_sids(
    runtime_dirs: Sequence[Path],
    proc_root: Path | None,
    *,
    known_cli_by_pid: Mapping[int, str] | None = None,
    known_cli_provider: Callable[[], Mapping[int, str] | None] | None = None,
    pid_state_cache: dict[tuple[int, str], str] | None = None,
    deadline: float | None = None,
    cancel_token: Any = None,
    budget_exhausted_out: list[bool] | None = None,
) -> dict[str, int]:
    """Return ``{session_id: agent_pid}`` for Claude sessions owned by a live or indeterminate PID.

    Exclusive-claim protection preserves ``'indeterminate'`` probes (unlike forward routing)
    so transient probe failures never let another window heuristically steal an active session.
    """
    claimed: dict[str, int] = {}
    is_native_win = not _os_compat.is_wsl_or_posix_host()
    if not is_native_win and proc_root is None:
        return claimed
    has_proc = (not is_native_win) and proc_root is not None and proc_root.is_dir()
    posix_uid = _os_compat.current_posix_uid() if has_proc else None
    cache = pid_state_cache if pid_state_cache is not None else {}
    eff_known = known_cli_by_pid
    provider_called = False
    for _, _, rec in _iter_trusted_registry_records(runtime_dirs, "claude-*.json"):
        _raise_if_cancelled(cancel_token)
        if deadline is not None and time.monotonic() >= float(deadline):
            if budget_exhausted_out is not None:
                budget_exhausted_out.append(True)
            return claimed
        sid = str(rec.get("session_id") or "").strip().lower()
        agent_pid = _extract_record_pid(rec)
        if not sid or agent_pid <= 0 or sid in claimed:
            continue
        if is_native_win:
            created_at = _clean_pos_int(rec.get("pid_created_at"))
            if created_at <= 0:
                continue
            state = _os_compat.probe_windows_cli_process(
                agent_pid, "claude", expected_created_at=created_at
            )
        elif has_proc and proc_root is not None:
            cache_key = (agent_pid, "claude")
            state = cache.get(cache_key, "")
            if not state:
                state = _probe_proc_cli_pid_state(
                    proc_root, agent_pid, "claude", expected_uid=posix_uid
                )
                cache[cache_key] = state
        else:
            cache_key = (agent_pid, "claude")
            state = cache.get(cache_key, "")
            if not state:
                if eff_known is not None and agent_pid in eff_known:
                    if eff_known[agent_pid] == "claude" and _is_same_user_pid_alive(agent_pid):
                        state = "alive"
                    else:
                        state = "dead"
                elif not _is_same_user_pid_alive(agent_pid):
                    state = "dead"
                else:
                    if eff_known is None and known_cli_provider is not None and not provider_called:
                        provider_called = True
                        eff_known = known_cli_provider()
                        _raise_if_cancelled(cancel_token)
                    if eff_known is not None and agent_pid in eff_known:
                        state = "alive" if eff_known[agent_pid] == "claude" else "dead"
                    else:
                        rem_sec: float | None = None
                        if deadline is not None:
                            rem_sec = float(deadline) - time.monotonic()
                            if rem_sec <= 0.0:
                                if budget_exhausted_out is not None:
                                    budget_exhausted_out.append(True)
                                return claimed
                        state = _probe_nonproc_cli_pid_state(
                            agent_pid, "claude", timeout_sec=rem_sec
                        )
                cache[cache_key] = state
        _raise_if_cancelled(cancel_token)
        if state != "dead":
            claimed[sid] = agent_pid
    if has_proc and proc_root is not None:
        for pdir in _iter_numeric_proc_dirs(proc_root):
            _raise_if_cancelled(cancel_token)
            if deadline is not None and time.monotonic() >= float(deadline):
                if budget_exhausted_out is not None:
                    budget_exhausted_out.append(True)
                return claimed
            if _classify_proc_cli(pdir) != "claude":
                continue
            pinned = _extract_claude_cmdline_sid(pdir)
            if pinned and pinned not in claimed:
                claimed[pinned] = int(pdir.name)
    return claimed


def _collect_registry_tmux_sockets(runtime_dirs: Sequence[Path]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for _, _, rec in _iter_trusted_registry_records(runtime_dirs):
        raw_sock = str(rec.get("tmux_socket") or "").strip()
        if not raw_sock or not _is_live_owned_socket(raw_sock):
            continue
        real_sock = os.path.realpath(raw_sock)
        if real_sock not in seen:
            seen.add(real_sock)
            found.append(preferred_tmux_socket_arg(raw_sock))
            if len(found) >= _MAX_TMUX_SOCKET_TARGETS:
                break
    return found


def _collect_tmux_bound_session_keys(runtime_dirs: Sequence[Path]) -> set[str]:
    bound: set[str] = set()
    for _, _, rec in _iter_trusted_registry_records(runtime_dirs):
        if not str(rec.get("tmux_pane") or "").strip():
            continue
        cli = str(rec.get("cli") or "").strip().lower()
        sid = str(rec.get("session_id") or "").strip().lower()
        if cli in REGISTRY_CLIS and sid:
            bound.add(f"{cli}:{sid}")
    return bound


# ---------------------------------------------------------------------------
# Title token, TTY & non-/proc fallback resolution
# ---------------------------------------------------------------------------

def _lookup_by_full_uuid(
    hint: TitleHint,
    home: Path,
    proc_root: Path | None,
) -> SessionMatch | None:
    uid = hint.session_token.lower()
    clis = _candidate_clis_for_hint(hint)

    uid_glob = _ci_hex_glob(uid)
    for cli in clis:
        if cli == "codex":
            hits = _collect_codex_storage_matches(
                home,
                matched_by="title_uuid",
                file_glob=f"rollout-*-{uid_glob}.jsonl",
                exact_sid=uid,
                codex_names={},
            )
            if hits:
                return hits[0]
        elif cli == "agy":
            agy_hit = _build_agy_match(
                uid, home=home, proc_root=proc_root, matched_by="title_uuid"
            )
            if agy_hit is not None:
                return agy_hit
        elif cli == "claude":
            hits = _collect_claude_storage_matches(
                home,
                matched_by="title_uuid",
                file_glob=f"{uid_glob}.jsonl",
                fallback_sid=uid,
                allow_empty_global=True,
            )
            if hits:
                return hits[0]
    return None


def _lookup_by_short_prefix(
    hint: TitleHint,
    home: Path,
    proc_root: Path | None,
    proc_candidates: Sequence[SessionMatch],
) -> tuple[SessionMatch | None, RegistryVerdict]:
    prefix = hint.session_token.lower()
    is_short_tag = len(prefix) < 8
    require_unique = is_short_tag or hint.is_truncated_uuid
    clis = _candidate_clis_for_hint(hint)

    # 1. Prefer live /proc foreground root sessions matching the prefix
    proc_hits = [
        c for c in proc_candidates if c.session_id.lower().startswith(prefix) and c.cli in clis
    ]
    if proc_hits:
        if require_unique and len({(c.cli, c.session_id.lower()) for c in proc_hits}) > 1:
            return None, RegistryVerdict(ambiguous=True)
        proc_hits.sort(
            key=lambda c: (
                1 if c.cli == hint.cli else 0,
                max(c.pts_mtime, c.jsonl_mtime),
                c.jsonl_mtime,
            ),
            reverse=True,
        )
        return replace(proc_hits[0], matched_by="title_prefix"), EMPTY_REGISTRY_VERDICT

    # 2. Prefix match in session storage directories (strictly active/root sessions only)
    dir_hits: list[SessionMatch] = []
    saw_unverified_agy_lock = False
    prefix_glob = _ci_hex_glob(prefix)
    for cli in clis:
        if cli == "codex":
            dir_hits.extend(
                _collect_codex_storage_matches(
                    home,
                    matched_by="title_prefix",
                    file_glob=f"rollout-*-{prefix_glob}*.jsonl",
                    sid_prefix=prefix,
                    codex_names={},
                )
            )
        elif cli == "agy":
            eff_wsl = _effective_is_wsl()
            presence_dir = home / ".gemini" / "antigravity-cli" / "presence"
            if eff_wsl:
                real_presence = _safe_realpath(str(presence_dir), wsl=True)
                scan_dir: Path | None = Path(real_presence) if real_presence else None
            else:
                scan_dir = presence_dir
            if scan_dir is not None:
                lock_names: list[str] = []
                try:
                    with os.scandir(scan_dir) as it:
                        for entry in it:
                            name = entry.name
                            if name.startswith("."):
                                continue
                            name_low = name.lower()
                            if name_low.endswith(".lock") and name_low[:-5].startswith(prefix):
                                lock_names.append(name)
                except (FileNotFoundError, NotADirectoryError):
                    lock_names = []
                except OSError:
                    saw_unverified_agy_lock = True
                    lock_names = []
                for name in sorted(lock_names):
                    cid = name[:-5].lower()
                    agy_hit, agy_status = _build_agy_match_with_status(
                        cid, home=home, proc_root=proc_root, matched_by="title_prefix"
                    )
                    if agy_hit is not None:
                        dir_hits.append(agy_hit)
                    elif agy_status == "owner_unverified":
                        saw_unverified_agy_lock = True
        elif cli == "claude":
            dir_hits.extend(
                _collect_claude_storage_matches(
                    home,
                    matched_by="title_prefix",
                    file_glob=f"{prefix_glob}*.jsonl",
                    sid_prefix=prefix,
                    allow_empty_global=True,
                )
            )

    if not dir_hits:
        return None, (
            RegistryVerdict(agy_owner_unverified=True)
            if saw_unverified_agy_lock
            else EMPTY_REGISTRY_VERDICT
        )
    if require_unique and saw_unverified_agy_lock:
        return None, RegistryVerdict(ambiguous=True, agy_owner_unverified=True)
    if require_unique and len({(c.cli, c.session_id.lower()) for c in dir_hits}) > 1:
        return None, RegistryVerdict(ambiguous=True)
    dir_hits.sort(key=lambda c: (1 if c.cli == hint.cli else 0, c.jsonl_mtime), reverse=True)
    return dir_hits[0], EMPTY_REGISTRY_VERDICT


def _lookup_tty_in_registry(
    norm_tty: str,
    live_pids: set[int],
    active_cli_set: set[str],
    runtime_dirs: Sequence[Path],
    home: Path,
    proc_root: Path | None,
    fallback_cwd: str = "",
    *,
    known_cli_by_pid: Mapping[int, str] | None = None,
    pid_state_cache: dict[tuple[int, str], str] | None = None,
) -> tuple[SessionMatch | None, RegistryVerdict]:
    codex_names = _load_codex_thread_names(home, wsl=_effective_is_wsl())
    hits: list[tuple[int, int, float, SessionMatch]] = []
    neg_verdict = EMPTY_REGISTRY_VERDICT
    has_proc_root = proc_root is not None and proc_root.is_dir()
    eff_known_cli_by_pid = None if has_proc_root else known_cli_by_pid
    for dir_idx, _, rec in _iter_trusted_registry_records(runtime_dirs):
        reg_tty = normalize_tty_path(str(rec.get("tty") or ""))
        reg_pid = _extract_record_pid(rec)
        cli = str(rec.get("cli") or "").strip().lower()
        if cli not in REGISTRY_CLIS:
            continue

        if reg_pid > 0 and reg_pid in live_pids:
            if eff_known_cli_by_pid is not None and eff_known_cli_by_pid.get(reg_pid) != cli:
                continue
            pid_rank = 2
        elif reg_tty == norm_tty:
            if live_pids and cli not in active_cli_set:
                continue
            pid_rank = 1
        else:
            continue

        validated, rec_verdict = _validate_registry_record(
            rec,
            expected_cli=cli,
            home=home,
            proc_root=proc_root,
            matched_by="tty_registry",
            fallback_cwd=fallback_cwd,
            codex_names=codex_names,
            known_cli_by_pid=eff_known_cli_by_pid,
            pid_state_cache=pid_state_cache,
        )
        if validated is not None:
            cand, updated_at, _ = validated
            hits.append((pid_rank, -dir_idx, updated_at, cand))
        else:
            neg_verdict = neg_verdict.merge(rec_verdict)
    if not hits:
        return None, neg_verdict
    hits.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return hits[0][3], EMPTY_REGISTRY_VERDICT


def _resolve_by_window_tty_detailed(
    norm_tty: str,
    *,
    norm_cwd: str,
    window_pid: int = 0,
    window_title: str,
    runtime_dirs: Sequence[Path],
    home: Path,
    proc_root: Path | None,
    claimed_claude_sids: Mapping[str, int] | None = None,
    allow_agy_global_lock_fallback: bool = True,
    pid_state_cache: dict[tuple[int, str], str] | None = None,
) -> tuple[SessionMatch | None, bool, RouteEvidence | None]:
    """Resolve active session bound to ``norm_tty``; return ``(match, stop_fallback, route_evidence)``."""
    (
        live_pids,
        interactive_agents,
        has_mux,
        start_by_pid,
        argv_by_pid,
        detailed_rows,
    ) = _list_tty_processes_detailed(norm_tty, proc_root, window_pid=window_pid)
    active_cli_set = {cli_k for _pid, cli_k in interactive_agents}
    has_proc_root = proc_root is not None and proc_root.is_dir()
    known_cli_by_pid = None if has_proc_root else {pid: cli_k for pid, cli_k in interactive_agents}
    focus_id = f"tty:{norm_tty}" if norm_tty else ""

    reg_hit, tty_verdict = _lookup_tty_in_registry(
        norm_tty,
        live_pids,
        active_cli_set,
        runtime_dirs,
        home,
        proc_root,
        fallback_cwd=norm_cwd,
        known_cli_by_pid=known_cli_by_pid,
        pid_state_cache=pid_state_cache,
    )
    if reg_hit is not None:
        reg_cli_pids = [pid for pid, cli_k in interactive_agents if cli_k == reg_hit.cli]
        reg_pid = reg_cli_pids[0] if len(reg_cli_pids) == 1 else 0
        return (
            reg_hit,
            True,
            RouteEvidence(
                resolved_cwd=reg_hit.cwd or norm_cwd,
                focus_id=focus_id,
                matched_pid=reg_pid,
            ),
        )

    cwd_by_agent: dict[int, str] = {}
    has_proc_root = proc_root is not None and proc_root.is_dir()
    for agent_pid, cli_kind in interactive_agents:
        pid_open_files: Sequence[str] | None = None
        if has_proc_root and proc_root is not None:
            proc_cwd = _read_proc_cwd(proc_root / str(agent_pid))
        else:
            fmap, cmap = _query_pids_open_files_and_cwds((agent_pid,), None, timeout=2.0)
            proc_cwd = cmap.get(agent_pid, "")
            pid_open_files = fmap.get(agent_pid, ())
        eff_cwd = proc_cwd or norm_cwd
        if eff_cwd:
            cwd_by_agent[agent_pid] = eff_cwd
        hit = _find_storage_session_for_cli(
            cli_kind,
            home=home,
            proc_root=proc_root,
            eff_cwd=eff_cwd,
            window_title=window_title,
            agent_pid=agent_pid,
            matched_by="tty_ps",
            claimed_claude_sids=claimed_claude_sids,
            proc_start_ts=start_by_pid.get(agent_pid, 0.0),
            agent_argv=argv_by_pid.get(agent_pid, ()),
            open_files=pid_open_files,
            allow_claude_mtime_heuristic=(not tty_verdict.pid_unverified),
            allow_codex_mtime_heuristic=(not tty_verdict.pid_unverified),
            allow_agy_global_lock_fallback=(
                allow_agy_global_lock_fallback
                and not tty_verdict.blocks_agy_global_lock_fallback
                and not tty_verdict.pid_unverified
            ),
        )
        if hit is not None:
            return (
                hit,
                True,
                RouteEvidence(
                    resolved_cwd=hit.cwd or eff_cwd,
                    focus_id=focus_id,
                    matched_pid=agent_pid,
                ),
            )

    if interactive_agents:
        zt_cli, zt_pid, zt_start, _zt_argv, zt_amb = _pick_unique_leaf_cli(detailed_rows)
        zt_cwd = cwd_by_agent.get(zt_pid, "") or norm_cwd
        ev = RouteEvidence(
            resolved_cwd=zt_cwd,
            focus_id=focus_id,
            zero_turn_cli=zt_cli,
            zero_turn_pid=zt_pid,
            zero_turn_proc_start=zt_start,
            zero_turn_ambiguous=zt_amb,
        )
        return None, True, ev
    if not has_mux and (live_pids or tty_verdict.pid_unverified):
        return None, True, RouteEvidence(resolved_cwd=norm_cwd, focus_id=focus_id)
    return None, False, None


def _scan_nonproc_fallback_sessions(
    home: Path,
    runtime_dirs: Sequence[Path],
    window_cwd: str = "",
    *,
    check_pid_alive: bool = True,
    min_mtime_by_cli: Mapping[str, float] | None = None,
    include_unhooked_storage: bool = True,
    known_cli_by_pid: Mapping[int, str] | None = None,
    known_cli_provider: Callable[[], Mapping[int, str] | None] | None = None,
    pid_state_cache: dict[tuple[int, str], str] | None = None,
) -> list[SessionMatch]:
    """Fallback for macOS (no ``/proc``): active runtime registry + recent root transcripts."""
    codex_names = _load_codex_thread_names(home, wsl=_effective_is_wsl())
    by_key: dict[str, SessionMatch] = {}
    key_tier: dict[str, int] = {}
    eff_proc_for_reg: Path | None = Path("/__nonproc__") if check_pid_alive else None
    cache = pid_state_cache if pid_state_cache is not None else {}

    for dir_idx, _, rec in _iter_trusted_registry_records(runtime_dirs):
        cli = str(rec.get("cli") or "").strip().lower()
        if cli not in REGISTRY_CLIS:
            continue
        validated, _ = _validate_registry_record(
            rec,
            expected_cli=cli,
            home=home,
            proc_root=eff_proc_for_reg,
            matched_by="recent_root",
            codex_names=codex_names,
            known_cli_by_pid=known_cli_by_pid,
            known_cli_provider=known_cli_provider,
            pid_state_cache=cache,
        )
        if validated is None:
            continue
        cand, updated_at, _ = validated
        prev = by_key.get(cand.session_key)
        prev_tier = key_tier.get(cand.session_key, 999999)
        if prev is None or (-dir_idx, updated_at) >= (-prev_tier, prev.pts_mtime):
            by_key[cand.session_key] = cand
            key_tier[cand.session_key] = dir_idx

    if not include_unhooked_storage:
        return list(by_key.values())

    cx_min_mt = float((min_mtime_by_cli or {}).get("codex", 0.0) or 0.0)
    for cand in _collect_codex_storage_matches(
        home, matched_by="recent_root", limit=24, codex_names=codex_names
    ):
        if cx_min_mt > 0.0 and cand.jsonl_mtime < cx_min_mt - PROC_START_TOLERANCE_SEC:
            continue
        by_key.setdefault(cand.session_key, cand)

    cl_min_mt = float((min_mtime_by_cli or {}).get("claude", 0.0) or 0.0)
    for cand in _collect_claude_storage_matches(
        home,
        matched_by="recent_root",
        eff_cwd=window_cwd,
        allow_empty_global=not bool(window_cwd),
        limit=24,
    ):
        if cl_min_mt > 0.0 and cand.jsonl_mtime < cl_min_mt - PROC_START_TOLERANCE_SEC:
            continue
        by_key.setdefault(cand.session_key, cand)

    eff_wsl = _effective_is_wsl()
    for lf_str in _safe_wsl_glob_files(
        home / ".gemini" / "antigravity-cli" / "presence", 1, "*.lock", wsl=eff_wsl
    ):
        agy_cand = _build_agy_match(
            Path(lf_str).stem, home=home, proc_root=None, matched_by="recent_root"
        )
        if agy_cand is not None:
            by_key.setdefault(agy_cand.session_key, agy_cand)

    return list(by_key.values())
