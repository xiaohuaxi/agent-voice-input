"""Stateless process, TTY, Darwin PTY tree, and CLI local storage session discovery."""
from __future__ import annotations

from dataclasses import replace
import errno
import fnmatch
import glob
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from typing import Collection, Mapping, Sequence

from . import _os_compat
from ._remote_probe import (
    PROC_START_TOLERANCE_SEC,
    _ci_hex_glob,
    _classify_interactive_cli,
    _classify_proc_cli,
    _classify_proc_cli_with_status,
    _cwd_match_rank,
    _extract_agy_cwd,
    _extract_claude_cmdline_intent,
    _is_agy_subagent,
    _is_claude_resume_argv,
    _is_flock_held,
    _is_headless_cli,
    _is_path_under_dir,
    _load_codex_thread_names,
    _normalize_cwd,
    _parse_claude_argv_intent,
    _read_claude_root_meta,
    _read_codex_root_meta,
    _read_proc_cmdline_args,
    _read_proc_comm,
    _read_proc_ppid,
    _read_proc_start_time,
    _readlink_clean,
    _resolve_agy_transcript_path,
    _safe_mtime,
    _safe_realpath,
    encode_claude_project_dir,
)
from ._tmux import _norm_same_path
from .session_model import _infer_cli_word_from_title
from .workspace_ctx import (
    SessionMatch,
    _effective_is_wsl,
    _resolve_safe_local_dir,
    is_wsl_slow_mount_path,
)


# ---------------------------------------------------------------------------
# Root-session predicates, TTY/CWD normalization & process helpers
# ---------------------------------------------------------------------------

def normalize_tty_path(raw_tty: str) -> str:
    """Normalize a TTY name or path (e.g. ``ttys019`` -> ``/dev/ttys019``), excluding ``?``/``??``."""
    s = (raw_tty or "").strip()
    if not s or s in ("?", "??", "-", "/dev/tty", "/dev/null"):
        return ""
    if s.startswith("/dev/"):
        norm = "/" + "/".join(part for part in s.split("/") if part)
        if norm.startswith("/dev/pts/") and len(norm) > len("/dev/pts/"):
            return norm
        if norm.startswith("/dev/tty") and norm != "/dev/tty":
            return norm
        return ""
    if s.startswith("/") and os.path.basename(s).lower().startswith(("pts", "tty")) and os.path.exists(s):
        return "/" + "/".join(part for part in s.split("/") if part)
    if s.startswith("pts/") and len(s) > 4:
        return f"/dev/{s}"
    if s.startswith("tty") and len(s) > 3:
        return f"/dev/{s}"
    if re.fullmatch(r"s\d+", s):
        return f"/dev/{s}" if os.path.exists(f"/dev/{s}") else f"/dev/tty{s}"
    for cand in (f"/dev/{s}", f"/dev/tty{s}"):
        if os.path.exists(cand):
            return cand
    return ""


def _default_agy_expected_transcript_path(home: Path, cid: str) -> Path:
    return (
        home
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / cid
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    )


def _upgrade_agy_transcript_path(path_str: str) -> str:
    if not path_str:
        return path_str
    p = Path(path_str)
    if p.name == "transcript.jsonl":
        full_p = p.with_name("transcript_full.jsonl")
        if _effective_is_wsl():
            safe_full = _safe_realpath(str(full_p), wsl=True)
            if safe_full and os.path.isfile(safe_full):
                return str(full_p)
        elif full_p.is_file():
            return str(full_p)
    return str(p)


_is_agy_transcript_subagent = _is_agy_subagent
_extract_agy_transcript_cwd = _extract_agy_cwd


def _split_cmdline(raw_args: str) -> list[str]:
    return (raw_args or "").split()


_PS_ETIME_RE = re.compile(r"^(?:(\d+)-)?(?:(\d{1,2}):)?(\d{1,2}):(\d{2})$")


def _parse_ps_etime_seconds(raw: str) -> float | None:
    m = _PS_ETIME_RE.match((raw or "").strip())
    if not m:
        return None
    days = int(m.group(1) or 0)
    hours = int(m.group(2) or 0)
    mins = int(m.group(3) or 0)
    secs = int(m.group(4) or 0)
    return float(days * 86400 + hours * 3600 + mins * 60 + secs)


def _parse_ps_table_with_start(
    output: str, *, now: float | None = None
) -> tuple[list[tuple[int, int, str, str, list[str]]], dict[int, float]]:
    eff_now = time.time() if now is None else float(now)
    rows: list[tuple[int, int, str, str, list[str]]] = []
    start_by_pid: dict[int, float] = {}
    for raw_ln in output.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        parts6 = ln.split(None, 5)
        if len(parts6) < 4:
            continue
        try:
            row_pid = int(parts6[0])
            row_ppid = int(parts6[1])
        except ValueError:
            continue
        stat_str = parts6[2]
        tty_path = normalize_tty_path(parts6[3])
        elapsed = _parse_ps_etime_seconds(parts6[4]) if len(parts6) >= 5 else None
        if elapsed is not None:
            argv = _split_cmdline(parts6[5] if len(parts6) > 5 else "")
            start_by_pid[row_pid] = max(0.0, eff_now - elapsed)
        else:
            parts5 = ln.split(None, 4)
            argv = _split_cmdline(parts5[4] if len(parts5) > 4 else "")
        rows.append((row_pid, row_ppid, stat_str, tty_path, argv))
    return rows, start_by_pid


def _parse_ps_table(output: str) -> list[tuple[int, int, str, str, list[str]]]:
    rows, _ = _parse_ps_table_with_start(output)
    return rows


def ps_proc_info_with_start(
    pid: int,
    *,
    timeout_sec: float = 1.0,
) -> tuple[str, int, str, list[str], bool, float] | None:
    """Query ``(comm, ppid, tty_path, argv, is_session_leader, proc_start_ts)`` for ``pid``."""
    if pid <= 0 or timeout_sec <= 0.0 or not _os_compat.is_wsl_or_posix_host():
        return None
    try:
        r = subprocess.run(
            ["ps", "-ww", "-o", "pid=,ppid=,stat=,tty=,etime=,args=", "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=float(timeout_sec),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    rows, start_by_pid = _parse_ps_table_with_start(r.stdout.decode("utf-8", errors="ignore"))
    if not rows:
        return None
    chosen = next((row for row in rows if row[0] == pid), rows[0])
    rpid, ppid, stat_str, tty_path, argv = chosen
    comm = os.path.basename(argv[0].replace("\\", "/")).lstrip("-") if argv else ""
    return comm, ppid, tty_path, argv, ("s" in stat_str), start_by_pid.get(rpid, 0.0)


def ps_proc_info(
    pid: int, *, timeout_sec: float = 1.0
) -> tuple[str, int, str, list[str], bool] | None:
    """Query ``(comm, ppid, tty_path, argv, is_session_leader)`` for ``pid`` via ``ps``."""
    res = (
        ps_proc_info_with_start(pid)
        if timeout_sec == 1.0
        else ps_proc_info_with_start(pid, timeout_sec=timeout_sec)
    )
    if res is None:
        return None
    return res[0], res[1], res[2], res[3], res[4]


def _is_pid_alive(pid: int) -> bool:
    return _os_compat.pid_is_alive(pid, treat_perm_as_alive=_os_compat.is_wsl_or_posix_host())


def _query_pids_open_files_cwds_and_observed(
    pids: Sequence[int],
    proc_root: Path | None = None,
    *,
    timeout: float = 2.5,
) -> tuple[dict[int, list[str]], dict[int, str], set[int]]:
    """Query open file paths, CWDs, and observed PID set via ``/proc/<pid>`` or ``lsof``."""
    valid_pids = list(dict.fromkeys(p for p in pids if p > 0))
    if not valid_pids:
        return {}, {}, set()
    files_by_pid: dict[int, list[str]] = {}
    cwd_by_pid: dict[int, str] = {}
    observed_pids: set[int] = set()
    if proc_root is not None and proc_root.is_dir():
        for pid in valid_pids:
            proc_dir = proc_root / str(pid)
            pcwd = _read_proc_cwd(proc_dir)
            if pcwd:
                cwd_by_pid[pid] = pcwd
            fd_dir = proc_dir / "fd"
            try:
                fd_names = os.listdir(fd_dir)
            except OSError:
                continue
            observed_pids.add(pid)
            targets = [t for fn in fd_names if (t := _readlink_clean(fd_dir / fn))]
            if targets:
                files_by_pid[pid] = targets
        return files_by_pid, cwd_by_pid, observed_pids

    if not _os_compat.is_wsl_or_posix_host():
        return {}, {}, set()

    pid_csv = ",".join(str(p) for p in valid_pids[:32])
    try:
        lr = subprocess.run(
            ["lsof", "-b", "-n", "-P", "-a", "-w", "-d", "cwd,0-999", "-p", pid_csv, "-Fn"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}, {}, set()
    if lr.returncode != 0 and not lr.stdout:
        return {}, {}, set()
    cur_pid = 0
    cur_fd = ""
    for ln in lr.stdout.decode("utf-8", errors="replace").splitlines():
        if ln.startswith("p") and ln[1:].isdigit():
            cur_pid = int(ln[1:])
            cur_fd = ""
            if cur_pid > 0:
                observed_pids.add(cur_pid)
        elif ln.startswith("f"):
            cur_fd = ln[1:]
        elif ln.startswith("n") and cur_pid > 0:
            path_val = ln[1:]
            if cur_fd == "cwd":
                if path_val.startswith("/"):
                    cwd_by_pid[cur_pid] = _normalize_cwd(path_val, wsl=_effective_is_wsl())
            elif cur_fd == "":
                files_by_pid.setdefault(cur_pid, []).append(path_val)
                if (
                    path_val.startswith("/")
                    and cur_pid not in cwd_by_pid
                    and not path_val.endswith((".jsonl", ".lock"))
                ):
                    cwd_by_pid[cur_pid] = _normalize_cwd(path_val, wsl=_effective_is_wsl())
            else:
                files_by_pid.setdefault(cur_pid, []).append(path_val)
    return files_by_pid, cwd_by_pid, observed_pids


def _query_pids_open_files_and_cwds(
    pids: Sequence[int],
    proc_root: Path | None = None,
    *,
    timeout: float = 2.5,
) -> tuple[dict[int, list[str]], dict[int, str]]:
    """Query open file paths and CWDs for ``pids`` via ``/proc/<pid>`` or non-blocking ``lsof``."""
    files_by_pid, cwd_by_pid, _ = _query_pids_open_files_cwds_and_observed(
        pids, proc_root, timeout=timeout
    )
    return files_by_pid, cwd_by_pid


def _query_pid_cwd_nonproc(pid: int) -> str:
    if pid <= 0:
        return ""
    _, cwd_by_pid = _query_pids_open_files_and_cwds((pid,), None, timeout=2.0)
    return cwd_by_pid.get(pid, "")


def _query_pid_agy_lock_cids(pid: int, proc_root: Path | None = None) -> list[str]:
    """Return open ``presence/<cid>.lock`` stems held by ``pid`` via ``/proc`` or ``lsof``."""
    if pid <= 0:
        return []
    files_by_pid, _ = _query_pids_open_files_and_cwds((pid,), proc_root)
    out: list[str] = []
    for t in files_by_pid.get(pid, ()):
        if t.endswith(".lock") and "/presence/" in t.replace("\\", "/"):
            cid = Path(t).stem.lower()
            if cid and cid not in out:
                out.append(cid)
    return out


def _query_pid_codex_rollout_paths(
    pid: int, home: Path, proc_root: Path | None = None
) -> list[str]:
    """Return open ``rollout-*.jsonl`` realpaths under ``home / .codex`` held by ``pid``."""
    return _query_pids_codex_rollout_paths((pid,), home, proc_root)


def _safe_wsl_dir(dir_path: Path, *, wsl: bool) -> Path | None:
    if not wsl:
        return dir_path if dir_path.is_dir() else None
    real = _resolve_safe_local_dir(str(dir_path), wsl=True)
    return Path(real) if real else None


def _safe_wsl_glob_files(
    root_dir: Path, depth: int, file_glob: str, *, wsl: bool
) -> list[str]:
    """Match ``file_glob`` ``depth`` levels below ``root_dir`` without following WSL ``/mnt/`` symlinks."""
    if not wsl:
        pat = str(root_dir.joinpath(*(["*"] * (depth - 1)), file_glob))
        return [p for p in glob.glob(pat) if os.path.isfile(p)]
    safe_root = _safe_wsl_dir(root_dir, wsl=True)
    if safe_root is None:
        return []
    dirs: list[Path] = [safe_root]
    for _ in range(depth - 1):
        next_dirs: list[Path] = []
        for d in dirs:
            try:
                with os.scandir(d) as it:
                    for entry in it:
                        if entry.name.startswith("."):
                            continue
                        sd = _safe_wsl_dir(Path(entry.path), wsl=True)
                        if sd is not None:
                            next_dirs.append(sd)
            except OSError:
                continue
        dirs = next_dirs
        if not dirs:
            return []
    allow_hidden_file = file_glob.startswith(".")
    matched: list[str] = []
    for d in dirs:
        try:
            with os.scandir(d) as it:
                for entry in it:
                    if not allow_hidden_file and entry.name.startswith("."):
                        continue
                    if not fnmatch.fnmatch(entry.name, file_glob):
                        continue
                    safe_f = _safe_realpath(entry.path, wsl=True)
                    if safe_f and os.path.isfile(safe_f):
                        matched.append(entry.path)
        except OSError:
            continue
    return matched


def _query_pids_codex_rollout_paths_status(
    pids: Sequence[int], home: Path, proc_root: Path | None = None
) -> tuple[list[str], bool]:
    """Return ``(open_rollout_realpaths, fds_observed)`` for Codex ``pids``."""
    eff_wsl = _effective_is_wsl()
    safe_codex_root = _safe_wsl_dir(home / ".codex", wsl=eff_wsl)
    files_by_pid, _, observed_pids = _query_pids_open_files_cwds_and_observed(pids, proc_root)
    if safe_codex_root is None or not files_by_pid:
        return [], bool(observed_pids)
    out: list[str] = []
    for targets in files_by_pid.values():
        for t in targets:
            if (
                not t.endswith(".jsonl")
                or not os.path.basename(t).startswith("rollout-")
                or not _is_path_under_dir(t, safe_codex_root, wsl=eff_wsl)
            ):
                continue
            real_t = _safe_realpath(t, wsl=eff_wsl)
            if real_t and os.path.isfile(real_t) and real_t not in out:
                out.append(real_t)
    return out, bool(observed_pids)


def _query_pids_codex_rollout_paths(
    pids: Sequence[int], home: Path, proc_root: Path | None = None
) -> list[str]:
    out, _ = _query_pids_codex_rollout_paths_status(pids, home, proc_root)
    return out


_is_headless_cli_invocation = _is_headless_cli


def _ps_pid_matches_cli(pid: int, expected_cli: str) -> bool:
    pinfo = ps_proc_info(pid)
    if pinfo is None:
        return False
    return _classify_interactive_cli(pinfo[0], pinfo[3]) == expected_cli


def _collect_open_agy_presence_cids(
    proc_root: Path,
) -> tuple[bool, dict[str, tuple[int, str, float]]]:
    """Scan ``/proc/<pid>/fd`` of live interactive ``agy`` processes for open ``presence/<cid>.lock``."""
    saw_agy = False
    open_locks: dict[str, tuple[int, str, float]] = {}
    if not proc_root.is_dir():
        return False, open_locks

    agy_entries: list[tuple[int, float]] = []
    for entry in _iter_numeric_proc_dirs(proc_root):
        if _classify_proc_cli(entry) != "agy":
            continue
        saw_agy = True
        agy_entries.append((int(entry.name), _read_proc_pts_mtime(entry)))
    if not agy_entries:
        return saw_agy, open_locks

    files_by_pid, cwd_by_pid = _query_pids_open_files_and_cwds(
        [pid for pid, _ in agy_entries], proc_root
    )
    for pid, pts_mtime in agy_entries:
        cwd = cwd_by_pid.get(pid, "")
        for target in files_by_pid.get(pid, ()):
            if not target.endswith(".lock") or "/presence/" not in target.replace("\\", "/"):
                continue
            cid = Path(target).stem.lower()
            if cid:
                prev = open_locks.get(cid)
                if prev is None or pts_mtime >= prev[2]:
                    open_locks[cid] = (pid, cwd, pts_mtime)
    return saw_agy, open_locks


is_agy_presence_lock_held_nonproc = _is_flock_held


def _pid_holds_agy_lock_file(
    files: Sequence[str],
    expected_lock_real: str,
    *,
    wsl: bool,
) -> bool:
    for target in files:
        if not target.endswith(".lock") or "/presence/" not in target.replace("\\", "/"):
            continue
        target_real = _safe_realpath(target, wsl=wsl)
        if target_real and target_real == expected_lock_real:
            return True
    return False


def _inspect_agy_root_meta(
    cid: str,
    home: Path,
    proc_root: Path | None = None,
    *,
    owner_pid: int = 0,
    owner_created_at: int = 0,
) -> tuple[str, str, float]:
    """Return ``(status, cwd, pts_mtime)`` for an ``agy`` conversation ID.

    ``status`` distinguishes:
    - ``"valid"``: confirmed live root session (lock held, and by ``owner_pid`` when specified);
    - ``"lock_released"``: structurally valid non-subagent conversation whose lock is
      confirmed released/unheld (e.g. in-process ``/resume`` switched away);
    - ``"owner_unverified"``: lock exists/is held globally, but ``owner_pid`` FDs could not
      be observed (e.g. ``lsof`` failure/timeout or unreadable ``/proc/<pid>/fd``);
    - ``"invalid"``: malformed ID, unsafe WSL path, or subagent transcript.
    """
    cid_low = cid.strip().lower()
    if (
        not cid_low
        or "\x00" in cid_low
        or "/" in cid_low
        or "\\" in cid_low
        or cid_low in (".", "..")
    ):
        return "invalid", "", 0.0
    eff_wsl = _effective_is_wsl()
    presence_dir = home / ".gemini" / "antigravity-cli" / "presence"
    if eff_wsl:
        real_presence = _safe_realpath(str(presence_dir), wsl=True)
        if not real_presence:
            return "invalid", "", 0.0
        safe_presence = Path(real_presence)
    else:
        safe_presence = presence_dir
    try:
        pdir_st = os.stat(safe_presence)
    except (FileNotFoundError, NotADirectoryError):
        return "invalid", "", 0.0
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return "invalid", "", 0.0
        return "owner_unverified", "", 0.0
    if not stat.S_ISDIR(pdir_st.st_mode):
        return "invalid", "", 0.0

    # Check subagent before missing-lock so a retired subagent never masquerades as lock_released.
    tp = _resolve_agy_transcript_path(home, cid_low, wsl=eff_wsl)
    if tp is not None and _is_agy_transcript_subagent(tp):
        return "invalid", "", 0.0

    lock_candidate = safe_presence / f"{cid_low}.lock"
    try:
        lst = os.lstat(lock_candidate)
    except FileNotFoundError:
        return "lock_released", "", 0.0
    except NotADirectoryError:
        return "invalid", "", 0.0
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return "invalid", "", 0.0
        return "owner_unverified", "", 0.0
    if _os_compat.is_reparse_link(lst):
        if not _os_compat.is_wsl_or_posix_host():
            return "invalid", "", 0.0
        if eff_wsl:
            safe_lock = _safe_realpath(str(lock_candidate), wsl=True)
            if not safe_lock:
                return "invalid", "", 0.0
            try:
                st = os.stat(safe_lock)
            except (FileNotFoundError, NotADirectoryError):
                return "invalid", "", 0.0
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    return "invalid", "", 0.0
                return "owner_unverified", "", 0.0
            if not stat.S_ISREG(st.st_mode):
                return "invalid", "", 0.0
            lock_file = Path(safe_lock)
        else:
            try:
                st = os.stat(lock_candidate)
            except (FileNotFoundError, NotADirectoryError):
                return "invalid", "", 0.0
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    return "invalid", "", 0.0
                return "owner_unverified", "", 0.0
            if not stat.S_ISREG(st.st_mode):
                return "invalid", "", 0.0
            lock_file = lock_candidate
    else:
        if not stat.S_ISREG(lst.st_mode):
            return "invalid", "", 0.0
        lock_file = lock_candidate

    if not _os_compat.is_wsl_or_posix_host():
        win_status = _os_compat.verify_windows_agy_presence_lock(
            lock_file, owner_pid=owner_pid, owner_created_at=owner_created_at
        )
        if win_status != "valid":
            return win_status, "", 0.0
        agy_cwd = _extract_agy_transcript_cwd(tp, wsl=eff_wsl) if tp is not None else ""
        return "valid", agy_cwd, 0.0

    if proc_root is not None and proc_root.is_dir():
        if owner_pid > 0:
            pid_dir = proc_root / str(owner_pid)
            cli_status, cli_k = _classify_proc_cli_with_status(pid_dir)
            if cli_status == "error":
                return "owner_unverified", "", 0.0
            if cli_k != "agy":
                return "lock_released", "", 0.0
            files_by_pid, cwd_by_pid, observed_pids = _query_pids_open_files_cwds_and_observed(
                (owner_pid,), proc_root
            )
            if owner_pid not in observed_pids:
                return "owner_unverified", "", 0.0
            expected_lock_real = _safe_realpath(str(lock_file), wsl=eff_wsl)
            if not expected_lock_real:
                return "invalid", "", 0.0
            if _pid_holds_agy_lock_file(
                files_by_pid.get(owner_pid, ()), expected_lock_real, wsl=eff_wsl
            ):
                return "valid", cwd_by_pid.get(owner_pid, ""), _read_proc_pts_mtime(pid_dir)
            return "lock_released", "", 0.0
        _, open_locks = _collect_open_agy_presence_cids(proc_root)
        info = open_locks.get(cid_low)
        if info is None:
            return "lock_released", "", 0.0
        return "valid", info[1], info[2]

    try:
        held = is_agy_presence_lock_held_nonproc(lock_file)
    except (NotImplementedError, OSError):
        return "owner_unverified", "", 0.0
    if not held:
        return "lock_released", "", 0.0
    if owner_pid > 0 and proc_root is not None:
        files_by_pid, cwd_by_pid, observed_pids = _query_pids_open_files_cwds_and_observed(
            (owner_pid,), None
        )
        if owner_pid not in observed_pids:
            return "owner_unverified", "", 0.0
        expected_lock_real = _safe_realpath(str(lock_file), wsl=eff_wsl)
        if not expected_lock_real:
            return "invalid", "", 0.0
        if not _pid_holds_agy_lock_file(
            files_by_pid.get(owner_pid, ()), expected_lock_real, wsl=eff_wsl
        ):
            return "lock_released", "", 0.0
        agy_cwd = (
            cwd_by_pid.get(owner_pid, "")
            or (_extract_agy_transcript_cwd(tp, wsl=eff_wsl) if tp is not None else "")
        )
        return "valid", agy_cwd, 0.0
    agy_cwd = _extract_agy_transcript_cwd(tp, wsl=eff_wsl) if tp is not None else ""
    return "valid", agy_cwd, 0.0


def _resolve_valid_agy_root_meta(
    cid: str,
    home: Path,
    proc_root: Path | None = None,
    *,
    owner_pid: int = 0,
) -> tuple[bool, str, float]:
    """Return ``(is_valid_root, cwd, pts_mtime)`` for an ``agy`` conversation ID."""
    status, agy_cwd, pts_mtime = _inspect_agy_root_meta(
        cid, home, proc_root, owner_pid=owner_pid
    )
    return status == "valid", agy_cwd, pts_mtime


# ---------------------------------------------------------------------------
# Linux /proc & storage discovery helpers
# ---------------------------------------------------------------------------

def _iter_numeric_proc_dirs(proc_root: Path) -> list[Path]:
    out: list[Path] = []
    try:
        names = os.listdir(proc_root)
    except OSError:
        return out
    for name in names:
        if name.isdigit():
            out.append(proc_root / name)
    return out


def _read_proc_cwd(proc_pid_dir: Path) -> str:
    return _normalize_cwd(_readlink_clean(proc_pid_dir / "cwd"), wsl=_effective_is_wsl())


def _read_proc_tty_path(proc_pid_dir: Path) -> str:
    # 1. Primary: /proc/<pid>/stat tty_nr -> /dev/pts/<minor>
    try:
        stat_txt = (proc_pid_dir / "stat").read_text(encoding="utf-8", errors="replace")
        rpar = stat_txt.rfind(")")
        if rpar != -1:
            fields_after = stat_txt[rpar + 2 :].split()
            if len(fields_after) >= 5:
                tty_nr = int(fields_after[4])
                if tty_nr > 0:
                    major = (tty_nr >> 8) & 0xFFF
                    minor = (tty_nr & 0xFF) | ((tty_nr >> 12) & 0xFFF00)
                    if 136 <= major <= 143:
                        pts_path = f"/dev/pts/{(major - 136) * 256 + minor}"
                        if os.path.exists(pts_path):
                            return pts_path
    except (OSError, ValueError):
        pass

    # 2. Fallback: fd/0 when pointing to a real tty/pts device (or test pts_* fixture), never /dev/null
    fd0 = _readlink_clean(proc_pid_dir / "fd" / "0")
    if not fd0 or fd0 == "/dev/null":
        return ""
    try:
        st = os.stat(fd0)
    except OSError:
        return ""
    base = os.path.basename(fd0).lower()
    if (
        stat.S_ISCHR(st.st_mode)
        or fd0.startswith(("/dev/pts/", "/dev/tty"))
        or base.startswith(("pts", "tty"))
    ):
        return fd0
    return ""


def _read_proc_pts_mtime(proc_pid_dir: Path) -> float:
    tty_path = _read_proc_tty_path(proc_pid_dir)
    return _safe_mtime(tty_path) if tty_path else 0.0


def _read_proc_stat_state_pgrp_tpgid(proc_pid_dir: Path) -> tuple[str, int, int]:
    """Return ``(proc_state_char, pgrp, tpgid)`` from ``/proc/<pid>/stat``."""
    try:
        stat_txt = (proc_pid_dir / "stat").read_text(encoding="utf-8", errors="replace")
        rpar = stat_txt.rfind(")")
        if rpar != -1:
            fields_after = stat_txt[rpar + 2 :].split()
            if len(fields_after) >= 6:
                return fields_after[0], int(fields_after[2]), int(fields_after[5])
            if len(fields_after) >= 3:
                return fields_after[0], int(fields_after[2]), 0
    except (OSError, ValueError):
        pass
    return "", 0, 0


def _collect_descendant_pids(proc_root: Path, root_pids: Sequence[int]) -> set[int]:
    seeds = {p for p in root_pids if p > 1}
    if not seeds or not proc_root.is_dir():
        return set()
    children_by_ppid: dict[int, list[int]] = {}
    existing: set[int] = set()
    for pdir in _iter_numeric_proc_dirs(proc_root):
        pid = int(pdir.name)
        existing.add(pid)
        ppid = _read_proc_ppid(pdir)
        if ppid > 1:
            children_by_ppid.setdefault(ppid, []).append(pid)
    visited: set[int] = set()
    stack = [p for p in seeds if p in existing]
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        for ch in children_by_ppid.get(cur, ()):
            if ch not in visited:
                stack.append(ch)
    return visited


def _collect_pane_pids(proc_root: Path, pane_pid: int, pane_tty: str = "") -> set[int]:
    if not proc_root.is_dir():
        return set()
    if pane_pid > 1:
        return _collect_descendant_pids(proc_root, (pane_pid,))
    if not pane_tty:
        return set()
    norm_tty = os.path.realpath(pane_tty) if os.path.exists(pane_tty) else pane_tty
    matched: set[int] = set()
    for pdir in _iter_numeric_proc_dirs(proc_root):
        ptty = _read_proc_tty_path(pdir)
        if not ptty:
            continue
        norm_p = os.path.realpath(ptty) if os.path.exists(ptty) else ptty
        if norm_p == norm_tty:
            matched.add(int(pdir.name))
    return matched


def _collect_live_cli_pids(proc_root: Path, allowed_pids: set[int]) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}
    if not allowed_pids or not proc_root.is_dir():
        return out
    for pid in allowed_pids:
        pdir = proc_root / str(pid)
        cli = _classify_proc_cli(pdir)
        if cli is not None:
            out.setdefault(cli, set()).add(pid)
    return out


def _dir_basename_in_title(window_title: str, dir_path: str) -> bool:
    if not window_title or not dir_path:
        return False
    base = os.path.basename(dir_path.rstrip("/\\"))
    if not base:
        return False
    tail = r"(?:[/\\]+)?(?=$|[\s:·\]\)\}\"'])"
    if len(base) == 1:
        pat = rf"[/\\]{re.escape(base)}{tail}"
    else:
        pat = rf"(?:^|[\s/\\:·\[\(\{{\"']){re.escape(base)}{tail}"
    return bool(re.search(pat, window_title, re.IGNORECASE))


def _agy_transcript_and_mtime(
    home: Path, cid: str, fallback_path: str | Path | None = None
) -> tuple[str, float]:
    eff_wsl = _effective_is_wsl()
    tp = _resolve_agy_transcript_path(home, cid, wsl=eff_wsl)
    if tp is not None:
        return str(tp), _safe_mtime(tp)
    tp_str = str(_default_agy_expected_transcript_path(home, cid))
    fb_target = str(fallback_path) if fallback_path is not None else tp_str
    if eff_wsl and not _safe_realpath(fb_target, wsl=True):
        return tp_str, 0.0
    return tp_str, _safe_mtime(fb_target)


def _build_agy_match_with_status(
    cid: str,
    *,
    home: Path,
    proc_root: Path | None,
    matched_by: str,
    fallback_cwd: str = "",
    owner_pid: int = 0,
) -> tuple[SessionMatch | None, str]:
    cid_low = cid.strip().lower()
    status, live_cwd, live_pts = _inspect_agy_root_meta(
        cid_low, home, proc_root, owner_pid=owner_pid
    )
    if status != "valid":
        return None, status
    eff_wsl = _effective_is_wsl()
    lock_file = home / ".gemini" / "antigravity-cli" / "presence" / f"{cid_low}.lock"
    tp_str, j_mtime = _agy_transcript_and_mtime(home, cid_low, lock_file)
    return (
        SessionMatch(
            cli="agy",
            session_id=cid_low,
            jsonl_path=tp_str,
            cwd=live_cwd or _normalize_cwd(fallback_cwd, wsl=eff_wsl),
            matched_by=matched_by,
            pts_mtime=live_pts,
            jsonl_mtime=j_mtime,
        ),
        status,
    )


def _build_agy_match(
    cid: str,
    *,
    home: Path,
    proc_root: Path | None,
    matched_by: str,
    fallback_cwd: str = "",
    owner_pid: int = 0,
) -> SessionMatch | None:
    hit, _ = _build_agy_match_with_status(
        cid,
        home=home,
        proc_root=proc_root,
        matched_by=matched_by,
        fallback_cwd=fallback_cwd,
        owner_pid=owner_pid,
    )
    return hit


def _collect_codex_storage_matches(
    home: Path,
    *,
    matched_by: str,
    file_glob: str = "rollout-*.jsonl",
    sid_prefix: str = "",
    fallback_sid: str = "",
    exact_sid: str = "",
    eff_cwd: str = "",
    limit: int = 0,
    codex_names: Mapping[str, str] | None = None,
) -> list[SessionMatch]:
    eff_wsl = _effective_is_wsl()
    files = sorted(
        _safe_wsl_glob_files(home / ".codex" / "sessions", 4, file_glob, wsl=eff_wsl),
        key=_safe_mtime,
        reverse=True,
    )
    if limit > 0:
        files = files[:limit]
    names = _load_codex_thread_names(home, wsl=eff_wsl) if codex_names is None else codex_names
    exact_low = exact_sid.strip().lower()
    prefix_low = sid_prefix.lower()
    out: list[SessionMatch] = []
    for cf in files:
        is_cli, sid, meta_cwd = _read_codex_root_meta(cf, wsl=eff_wsl)
        if not is_cli or not sid:
            continue
        if exact_low:
            if sid.lower() != exact_low:
                continue
            eff_sid = sid.lower()
        else:
            eff_sid = sid
        if not eff_sid or (prefix_low and not eff_sid.lower().startswith(prefix_low)):
            continue
        if eff_cwd and _cwd_match_rank(eff_cwd, meta_cwd, home, wsl=eff_wsl) == 0:
            continue
        out.append(
            SessionMatch(
                cli="codex",
                session_id=eff_sid,
                jsonl_path=cf,
                cwd=meta_cwd or eff_cwd,
                matched_by=matched_by,
                jsonl_mtime=_safe_mtime(cf),
                thread_name=names.get(eff_sid, ""),
            )
        )
    return out


def _collect_claude_storage_matches(
    home: Path,
    *,
    matched_by: str,
    file_glob: str = "*.jsonl",
    sid_prefix: str = "",
    fallback_sid: str = "",
    eff_cwd: str = "",
    filter_cwd: bool = False,
    include_global: bool = True,
    allow_empty_global: bool = False,
    pts_mtime: float = 0.0,
    limit: int = 0,
    claimed_claude_sids: Mapping[str, int] | None = None,
    owner_pid: int = 0,
) -> list[SessionMatch]:
    eff_wsl = _effective_is_wsl()
    safe_projects = _safe_wsl_dir(home / ".claude" / "projects", wsl=eff_wsl)
    if safe_projects is None:
        return []
    cands: list[SessionMatch] = []
    seen_paths: set[str] = set()
    prefix_low = sid_prefix.lower()
    if eff_cwd:
        for enc in encode_claude_project_dir(eff_cwd, wsl=eff_wsl):
            proj_files = sorted(
                _safe_wsl_glob_files(safe_projects / enc, 1, file_glob, wsl=eff_wsl),
                key=_safe_mtime,
                reverse=True,
            )
            for jf_str in proj_files:
                norm_jf = os.path.normcase(os.path.abspath(jf_str))
                if norm_jf in seen_paths:
                    continue
                seen_paths.add(norm_jf)
                jf = Path(jf_str)
                is_root, sid, meta_cwd = _read_claude_root_meta(
                    jf, allow_empty_or_meta_only=True, wsl=eff_wsl
                )
                eff_sid = sid or fallback_sid
                if not is_root or not eff_sid or (prefix_low and not eff_sid.lower().startswith(prefix_low)):
                    continue
                if claimed_claude_sids:
                    claimed_owner = claimed_claude_sids.get(eff_sid, 0)
                    if claimed_owner not in (0, owner_pid):
                        continue
                cands.append(
                    SessionMatch(
                        cli="claude",
                        session_id=eff_sid,
                        jsonl_path=jf_str,
                        cwd=meta_cwd or eff_cwd,
                        matched_by=matched_by,
                        pts_mtime=pts_mtime,
                        jsonl_mtime=_safe_mtime(jf),
                    )
                )
    if include_global and (not filter_cwd or not cands):
        claude_files = sorted(
            _safe_wsl_glob_files(safe_projects, 2, file_glob, wsl=eff_wsl),
            key=_safe_mtime,
            reverse=True,
        )
        if limit > 0:
            claude_files = claude_files[:limit]
        for clf in claude_files:
            norm_clf = os.path.normcase(os.path.abspath(clf))
            if norm_clf in seen_paths:
                continue
            seen_paths.add(norm_clf)
            is_root, sid, meta_cwd = _read_claude_root_meta(
                clf, allow_empty_or_meta_only=allow_empty_global, wsl=eff_wsl
            )
            eff_sid = sid or fallback_sid
            if not is_root or not eff_sid or (prefix_low and not eff_sid.lower().startswith(prefix_low)):
                continue
            if claimed_claude_sids:
                claimed_owner = claimed_claude_sids.get(eff_sid, 0)
                if claimed_owner not in (0, owner_pid):
                    continue
            if filter_cwd and eff_cwd and _cwd_match_rank(eff_cwd, meta_cwd, home, wsl=eff_wsl) == 0:
                continue
            cands.append(
                SessionMatch(
                    cli="claude",
                    session_id=eff_sid,
                    jsonl_path=clf,
                    cwd=meta_cwd or (eff_cwd if filter_cwd else ""),
                    matched_by=matched_by,
                    pts_mtime=pts_mtime,
                    jsonl_mtime=_safe_mtime(clf),
                )
            )
    return cands


def scan_proc_root_sessions(
    home: Path,
    proc_root: Path = Path("/proc"),
    *,
    allowed_pids: set[int] | None = None,
    excluded_pids: set[int] | None = None,
    claimed_claude_sids: Mapping[str, int] | None = None,
    allow_claude_mtime_heuristic: bool = True,
    pids_by_key_out: dict[str, set[int]] | None = None,
) -> list[SessionMatch]:
    """Discover active foreground root sessions for ``codex``, ``agy``, and ``claude``."""
    if not proc_root.is_dir():
        return []
    if allowed_pids is not None:
        if not allowed_pids:
            return []
        proc_dirs = [
            proc_root / str(pid)
            for pid in sorted(allowed_pids)
            if pid > 0 and (proc_root / str(pid)).is_dir()
        ]
    else:
        proc_dirs = _iter_numeric_proc_dirs(proc_root)

    live_proc_entries: list[tuple[int, Path, str, float]] = []
    for proc_dir in proc_dirs:
        pid = int(proc_dir.name)
        if excluded_pids is not None and pid in excluded_pids:
            continue
        cli_kind = _classify_proc_cli(proc_dir)
        if cli_kind is None:
            continue
        live_proc_entries.append((pid, proc_dir, cli_kind, _read_proc_pts_mtime(proc_dir)))
    if not live_proc_entries:
        return []

    eff_wsl = _effective_is_wsl()
    files_by_pid, cwd_by_pid = _query_pids_open_files_and_cwds(
        [pid for pid, _, _, _ in live_proc_entries], proc_root
    )
    codex_root_dir = _safe_wsl_dir(home / ".codex", wsl=eff_wsl)
    agy_root_dir = _safe_wsl_dir(home / ".gemini", wsl=eff_wsl)
    claude_projects_dir = _safe_wsl_dir(home / ".claude" / "projects", wsl=eff_wsl)
    codex_names = _load_codex_thread_names(home, wsl=eff_wsl)
    by_key: dict[str, SessionMatch] = {}

    def _record_cand(cand: SessionMatch, owner_pid: int) -> None:
        if pids_by_key_out is not None:
            pids_by_key_out.setdefault(cand.session_key, set()).add(owner_pid)
        prev = by_key.get(cand.session_key)
        if prev is None or (cand.pts_mtime, cand.jsonl_mtime) > (
            prev.pts_mtime,
            prev.jsonl_mtime,
        ):
            by_key[cand.session_key] = cand

    for pid, proc_dir, cli_kind, pts_mtime in live_proc_entries:
        proc_cwd = cwd_by_pid.get(pid, "")
        open_files = files_by_pid.get(pid, ())

        if cli_kind == "codex":
            if codex_root_dir is None:
                continue
            for target in open_files:
                if not target.endswith(".jsonl"):
                    continue
                base = os.path.basename(target)
                if (
                    not base.startswith("rollout-")
                    or not _is_path_under_dir(target, codex_root_dir, wsl=eff_wsl)
                ):
                    continue
                safe_t = _safe_realpath(target, wsl=eff_wsl)
                if not safe_t or not os.path.isfile(safe_t):
                    continue
                is_cli, sid, meta_cwd = _read_codex_root_meta(safe_t, wsl=eff_wsl)
                if not is_cli or not sid:
                    continue
                j_mtime = _safe_mtime(safe_t)
                cand = SessionMatch(
                    cli="codex",
                    session_id=sid,
                    jsonl_path=safe_t,
                    cwd=meta_cwd or proc_cwd,
                    matched_by="proc_scan",
                    pts_mtime=pts_mtime,
                    jsonl_mtime=j_mtime,
                    thread_name=codex_names.get(sid, ""),
                )
                _record_cand(cand, pid)

        elif cli_kind == "agy":
            if agy_root_dir is None:
                continue
            for target in open_files:
                if not target.endswith(".lock"):
                    continue
                if "/presence/" not in target.replace("\\", "/") or not _is_path_under_dir(
                    target, agy_root_dir, wsl=eff_wsl
                ):
                    continue
                safe_t = _safe_realpath(target, wsl=eff_wsl)
                cid = Path(safe_t).stem.lower() if safe_t else ""
                if not cid or not os.path.isfile(safe_t):
                    continue
                tp = _resolve_agy_transcript_path(home, cid, wsl=eff_wsl)
                if tp is not None and _is_agy_transcript_subagent(tp):
                    continue
                tp_str, j_mtime = _agy_transcript_and_mtime(home, cid, safe_t)
                cand = SessionMatch(
                    cli="agy",
                    session_id=cid,
                    jsonl_path=tp_str,
                    cwd=proc_cwd,
                    matched_by="proc_scan",
                    pts_mtime=pts_mtime,
                    jsonl_mtime=j_mtime,
                )
                _record_cand(cand, pid)

        elif cli_kind == "claude":
            if not proc_cwd or claude_projects_dir is None:
                continue
            pinned_sid, excluded_sids, is_unpinned_resume = _extract_claude_cmdline_intent(proc_dir)
            proc_start_ts = _read_proc_start_time(proc_dir, proc_root)
            fd_by_sid: dict[str, SessionMatch] = {}
            for target in open_files:
                if (
                    target
                    and target.endswith(".jsonl")
                    and _is_path_under_dir(target, claude_projects_dir, wsl=eff_wsl)
                ):
                    safe_t = _safe_realpath(target, wsl=eff_wsl)
                    if safe_t and os.path.isfile(safe_t):
                        is_root, fsid, meta_cwd = _read_claude_root_meta(
                            Path(safe_t), allow_empty_or_meta_only=True, wsl=eff_wsl
                        )
                        if is_root and fsid and fsid not in excluded_sids:
                            jm = _safe_mtime(safe_t)
                            cand_fd = SessionMatch(
                                cli="claude",
                                session_id=fsid,
                                jsonl_path=safe_t,
                                cwd=meta_cwd or proc_cwd,
                                matched_by="proc_scan",
                                pts_mtime=pts_mtime,
                                jsonl_mtime=jm,
                            )
                            prev_fd = fd_by_sid.get(fsid)
                            if prev_fd is None or cand_fd.jsonl_mtime > prev_fd.jsonl_mtime:
                                fd_by_sid[fsid] = cand_fd
            # Explicit --resume <UUID> / --session-id <UUID> ALWAYS takes precedence over open FDs.
            chosen: SessionMatch | None = fd_by_sid.get(pinned_sid) if pinned_sid else None
            if chosen is None and not pinned_sid:
                if len(fd_by_sid) == 1:
                    chosen = next(iter(fd_by_sid.values()))
                elif len(fd_by_sid) > 1:
                    # Multiple distinct root transcripts open without a pinned SID: stay ambiguous.
                    continue
            if chosen is None and (
                pinned_sid or (allow_claude_mtime_heuristic and not is_unpinned_resume)
            ):
                best_pinned: SessionMatch | None = None
                best_unclaimed: SessionMatch | None = None
                for enc in encode_claude_project_dir(proc_cwd, wsl=eff_wsl):
                    for jf_str in _safe_wsl_glob_files(
                        claude_projects_dir / enc, 1, "*.jsonl", wsl=eff_wsl
                    ):
                        jf = Path(jf_str)
                        is_root, sid, meta_cwd = _read_claude_root_meta(
                            jf, allow_empty_or_meta_only=True, wsl=eff_wsl
                        )
                        if not is_root or not sid or sid in excluded_sids:
                            continue
                        j_mtime = _safe_mtime(jf)
                        cand = SessionMatch(
                            cli="claude",
                            session_id=sid,
                            jsonl_path=str(jf),
                            cwd=meta_cwd or proc_cwd,
                            matched_by="proc_scan",
                            pts_mtime=pts_mtime,
                            jsonl_mtime=j_mtime,
                        )
                        if pinned_sid and sid == pinned_sid:
                            if best_pinned is None or cand.jsonl_mtime > best_pinned.jsonl_mtime:
                                best_pinned = cand
                        elif not pinned_sid:
                            owner_pid = (claimed_claude_sids or {}).get(sid, 0)
                            if owner_pid in (0, pid) and (
                                proc_start_ts <= 0.0
                                or cand.jsonl_mtime >= proc_start_ts - PROC_START_TOLERANCE_SEC
                            ):
                                if best_unclaimed is None or cand.jsonl_mtime > best_unclaimed.jsonl_mtime:
                                    best_unclaimed = cand
                chosen = best_pinned if pinned_sid else best_unclaimed
            if chosen is not None:
                _record_cand(chosen, pid)

    return list(by_key.values())


def _disambiguate_candidates(
    candidates: Sequence[SessionMatch],
    window_title: str,
    window_cwd: str = "",
    home: Path | None = None,
) -> SessionMatch | None:
    """Apply disambiguation: window_cwd -> CLI/basename -> thread_name -> PTS/JSONL mtime."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    pool = list(candidates)
    eff_wsl = _effective_is_wsl()
    norm_cwd = "" if is_wsl_slow_mount_path(window_cwd, wsl=eff_wsl) else _normalize_cwd(window_cwd)
    if norm_cwd:
        cwd_ranked = [(_cwd_match_rank(norm_cwd, c.cwd, home, wsl=eff_wsl), c) for c in pool]
        max_cwd_rank = max(r for r, _ in cwd_ranked)
        if max_cwd_rank > 0:
            pool = [c for r, c in cwd_ranked if r == max_cwd_rank]
            if len(pool) == 1:
                return pool[0]

    title_low = (window_title or "").lower()

    if title_low:
        # Level 1: strict word-bounded CLI name & cwd basename match in window title
        cli_hint = _infer_cli_word_from_title(window_title)
        scored_l1: list[tuple[int, SessionMatch]] = []
        for c in pool:
            score = 0
            if cli_hint and c.cli == cli_hint:
                score += 2
            if c.cwd:
                base = os.path.basename(c.cwd.replace("\\", "/").rstrip("/")).lower()
                if len(base) >= 2 and base in title_low:
                    score += 2
            scored_l1.append((score, c))
        max_l1 = max(s for s, _ in scored_l1)
        if max_l1 > 0:
            pool = [c for s, c in scored_l1 if s == max_l1]
            if len(pool) == 1:
                return pool[0]

        # Level 2: Codex session_index thread_name match in window title
        tname_matched = [
            c
            for c in pool
            if c.thread_name and len(c.thread_name) >= 2 and c.thread_name.lower() in title_low
        ]
        if tname_matched:
            pool = tname_matched
            if len(pool) == 1:
                return pool[0]

    # Prefer interactive sessions attached to a controlling terminal over headless processes
    with_tty = [c for c in pool if c.pts_mtime > 0]
    if with_tty:
        pool = with_tty

    # Level 3 & 4: Controlling terminal /dev/pts/N mtime & root JSONL mtime latest
    pool.sort(
        key=lambda c: (max(c.pts_mtime, c.jsonl_mtime), c.jsonl_mtime, c.pts_mtime),
        reverse=True,
    )
    return pool[0]


# ---------------------------------------------------------------------------
# TTY process inspection & CLI storage matching
# ---------------------------------------------------------------------------

def _pick_unique_leaf_cli(
    agent_rows: Sequence[tuple[int, int, str, float, list[str]]],
) -> tuple[str, int, float, list[str], bool]:
    """Return ``(cli, pid, proc_start, argv, ambiguous)`` from interactive CLI rows."""
    if not agent_rows:
        return "", 0, 0.0, [], False
    cli_by_pid = {pid: cli_k for pid, _ppid, cli_k, _st, _argv in agent_rows if pid > 0}
    wrapper_pids = {
        ppid
        for pid, ppid, cli_k, _st, _argv in agent_rows
        if ppid > 0 and ppid != pid and cli_by_pid.get(ppid) == cli_k
    }
    leaves = [row for row in agent_rows if row[0] not in wrapper_pids]
    if not leaves:
        leaves = list(agent_rows)
    if len(leaves) > 1:
        return "", 0, 0.0, [], True
    pid, _ppid, cli_k, proc_start, argv = leaves[0]
    if cli_k == "claude" and argv and _is_claude_resume_argv(argv):
        # Resuming an existing Claude session whose identity is not yet confirmed:
        # never classify as a brand-new 0th-turn CLI (falls back cleanly to workspace info).
        # Note: explicit `--session-id <new UUID>` without `--resume`/`--continue` is NOT a
        # resume and retains 0th-turn cold-start eligibility until its transcript appears.
        return "", 0, 0.0, argv, False
    return cli_k, pid, proc_start, argv, False


def _list_tty_processes_detailed(
    norm_tty: str,
    proc_root: Path | None = None,
    window_pid: int = 0,
    *,
    probe_status_out: list[str] | None = None,
) -> tuple[
    set[int],
    list[tuple[int, str]],
    bool,
    dict[int, float],
    dict[int, list[str]],
    list[tuple[int, int, str, float, list[str]]],
]:
    """Return ``(live_pids, interactive_agents, has_mux, start_by_pid, argv_by_pid, detailed_agent_rows)``."""
    live_pids: set[int] = set()
    agent_rows: list[tuple[int, int, str, float, list[str]]] = []
    start_by_pid: dict[int, float] = {}
    argv_by_pid: dict[int, list[str]] = {}
    has_mux = False
    if not _os_compat.is_wsl_or_posix_host() and (proc_root is None or not proc_root.is_dir()):
        return live_pids, [], has_mux, start_by_pid, argv_by_pid, agent_rows
    tty_arg = norm_tty[5:] if norm_tty.startswith("/dev/") else norm_tty
    ps_failed = False
    try:
        r = subprocess.run(
            ["ps", "-ww", "-o", "pid=,ppid=,stat=,tty=,etime=,args=", "-t", tty_arg],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            check=False,
        )
        # On BSD/macOS and procps, `ps -t <tty>` exits 1 with empty stdout when the TTY has no
        # matching processes; treat only other non-zero exit codes with empty stdout as probe failure.
        if r.returncode not in (0, 1) and not r.stdout:
            ps_failed = True
        rows, parsed_starts = _parse_ps_table_with_start(
            r.stdout.decode("utf-8", errors="ignore")
        )
        for pid, ppid, _stat, row_tty, argv in rows:
            if row_tty and row_tty != norm_tty:
                continue
            live_pids.add(pid)
            pstart = parsed_starts.get(pid, 0.0)
            if pstart > 0.0:
                start_by_pid[pid] = pstart
            argv_by_pid[pid] = argv
            a0 = os.path.basename(argv[0].replace("\\", "/")).lstrip("-").lower() if argv else ""
            if a0 in ("tmux", "screen", "zellij"):
                has_mux = True
            cli_k = _classify_interactive_cli(a0, argv)
            if cli_k is not None:
                agent_rows.append((pid, ppid, cli_k, pstart, argv))
    except (OSError, subprocess.SubprocessError):
        ps_failed = True

    if window_pid > 0 and window_pid not in live_pids:
        pinfo = ps_proc_info_with_start(window_pid)
        if pinfo is not None:
            comm, ppid, ptty, argv, _is_sl, pstart = pinfo
            is_mux = comm.lower() in ("tmux", "screen", "zellij")
            cli_k = _classify_interactive_cli(comm, argv)
            if ptty == norm_tty or (not ptty and (cli_k is not None or is_mux)):
                live_pids.add(window_pid)
                if pstart > 0.0:
                    start_by_pid[window_pid] = pstart
                argv_by_pid[window_pid] = argv
                if is_mux:
                    has_mux = True
                if cli_k is not None:
                    agent_rows.append((window_pid, ppid, cli_k, pstart, argv))

    proc_fallback_checked = False
    if not live_pids and proc_root is not None and proc_root.is_dir():
        proc_fallback_checked = True
        for pdir in _iter_numeric_proc_dirs(proc_root):
            if _readlink_clean(pdir / "fd" / "0") != norm_tty:
                continue
            pid = int(pdir.name)
            live_pids.add(pid)
            pstart = _read_proc_start_time(pdir, proc_root)
            if pstart > 0.0:
                start_by_pid[pid] = pstart
            argv = _read_proc_cmdline_args(pdir)
            argv_by_pid[pid] = argv
            if _read_proc_comm(pdir).lower() in ("tmux", "screen", "zellij"):
                has_mux = True
            cli_k = _classify_proc_cli(pdir)
            if cli_k is not None:
                agent_rows.append((pid, _read_proc_ppid(pdir), cli_k, pstart, argv))

    if probe_status_out is not None:
        if ps_failed and not proc_fallback_checked:
            probe_status_out.append("partial" if live_pids else "failed")
        else:
            probe_status_out.append("ok")

    parent_pids = {ppid for _pid, ppid, _cli, _st, _argv in agent_rows if ppid > 0}
    agent_rows.sort(key=lambda item: (0 if item[0] in parent_pids else 1, item[0]), reverse=True)
    return (
        live_pids,
        [(pid, cli_k) for pid, _ppid, cli_k, _st, _argv in agent_rows],
        has_mux,
        start_by_pid,
        argv_by_pid,
        agent_rows,
    )


def _extract_claude_fd_matches(
    fd_targets: Sequence[str],
    cl_proj_dir: Path | None,
    excluded_sids: Collection[str],
    *,
    eff_cwd: str = "",
    matched_by: str = "tty_ps",
    wsl: bool = False,
) -> dict[str, SessionMatch]:
    """Return ``{sid: SessionMatch}`` for valid non-excluded root Claude transcripts in ``fd_targets``."""
    fd_by_sid: dict[str, SessionMatch] = {}
    if not fd_targets or cl_proj_dir is None:
        return fd_by_sid
    for ft in fd_targets:
        if ft and ft.endswith(".jsonl") and _is_path_under_dir(ft, cl_proj_dir, wsl=wsl):
            safe_ft = _safe_realpath(ft, wsl=wsl)
            if safe_ft and os.path.isfile(safe_ft):
                is_r, fsid, mcwd = _read_claude_root_meta(
                    Path(safe_ft), allow_empty_or_meta_only=True, wsl=wsl
                )
                if is_r and fsid and fsid not in excluded_sids:
                    jm = _safe_mtime(safe_ft)
                    cand_fd = SessionMatch(
                        cli="claude",
                        session_id=fsid,
                        jsonl_path=safe_ft,
                        cwd=mcwd or eff_cwd,
                        matched_by=matched_by,
                        jsonl_mtime=jm,
                    )
                    prev_fd = fd_by_sid.get(fsid)
                    if prev_fd is None or jm > prev_fd.jsonl_mtime:
                        fd_by_sid[fsid] = cand_fd
    return fd_by_sid


def _find_storage_session_for_cli(
    cli_kind: str,
    *,
    home: Path,
    proc_root: Path | None,
    eff_cwd: str,
    window_title: str,
    agent_pid: int = 0,
    matched_by: str = "tty_ps",
    claimed_claude_sids: Mapping[str, int] | None = None,
    proc_start_ts: float = 0.0,
    agent_argv: Sequence[str] = (),
    open_files: Sequence[str] | None = None,
    allow_claude_mtime_heuristic: bool = True,
    allow_codex_mtime_heuristic: bool = True,
    allow_agy_global_lock_fallback: bool = True,
) -> SessionMatch | None:
    eff_wsl = _effective_is_wsl()
    if cli_kind == "codex":
        if agent_pid > 0:
            open_real, fds_observed = _query_pids_codex_rollout_paths_status(
                (agent_pid,), home, proc_root
            )
            if open_real:
                codex_names = _load_codex_thread_names(home, wsl=eff_wsl)
                pid_cands: list[SessionMatch] = []
                for rp in open_real:
                    is_cli, sid, meta_cwd = _read_codex_root_meta(rp, wsl=eff_wsl)
                    if is_cli and sid:
                        pid_cands.append(
                            SessionMatch(
                                cli="codex",
                                session_id=sid,
                                jsonl_path=rp,
                                cwd=meta_cwd or eff_cwd,
                                matched_by=matched_by,
                                jsonl_mtime=_safe_mtime(rp),
                                thread_name=codex_names.get(sid, ""),
                            )
                        )
                if pid_cands:
                    return _disambiguate_candidates(pid_cands, window_title, eff_cwd, home)
            if fds_observed:
                # Positive-evidence guard: open files were observed for this live Codex process
                # and none is a rollout file -> confirmed zero-turn session; never bind stale disk rollout.
                return None
        if not allow_codex_mtime_heuristic:
            return None
        cands = _collect_codex_storage_matches(
            home, matched_by=matched_by, eff_cwd=eff_cwd, limit=48
        )
        if proc_start_ts > 0.0:
            min_mt = proc_start_ts - PROC_START_TOLERANCE_SEC
            cands = [c for c in cands if c.jsonl_mtime >= min_mt]
        return _disambiguate_candidates(cands, window_title, eff_cwd, home)

    if cli_kind == "claude":
        if agent_argv:
            pinned_sid, excluded_sids, is_unpinned_resume = _parse_claude_argv_intent(agent_argv)
        elif agent_pid > 0 and proc_root is not None and proc_root.is_dir():
            pinned_sid, excluded_sids, is_unpinned_resume = _extract_claude_cmdline_intent(
                proc_root / str(agent_pid)
            )
        else:
            pinned_sid, excluded_sids, is_unpinned_resume = "", set(), False
        cl_proj_dir = _safe_wsl_dir(home / ".claude" / "projects", wsl=eff_wsl)
        fd_targets: Sequence[str] = ()
        if open_files is not None:
            fd_targets = open_files
        elif agent_pid > 0 and proc_root is not None and proc_root.is_dir():
            fd_dir = proc_root / str(agent_pid) / "fd"
            try:
                fd_targets = [_readlink_clean(fd_dir / fn) for fn in os.listdir(fd_dir)]
            except OSError:
                fd_targets = ()
        elif agent_pid > 0 and is_unpinned_resume:
            fmap, _ = _query_pids_open_files_and_cwds((agent_pid,), None, timeout=2.0)
            fd_targets = fmap.get(agent_pid, ())
        fd_by_sid = _extract_claude_fd_matches(
            fd_targets,
            cl_proj_dir,
            excluded_sids,
            eff_cwd=eff_cwd,
            matched_by=matched_by,
            wsl=eff_wsl,
        )
        # Explicit --resume <UUID> / --session-id <UUID> ALWAYS takes precedence over open FDs.
        if pinned_sid:
            if pinned_sid in fd_by_sid:
                return fd_by_sid[pinned_sid]
        elif fd_by_sid:
            if len(fd_by_sid) == 1:
                return next(iter(fd_by_sid.values()))
            # Multiple distinct root transcripts open without a pinned SID: stay ambiguous.
            return None
        if is_unpinned_resume and not pinned_sid:
            # Unpinned --continue / --resume <name> with no unique open transcript FD:
            # never guess from same-directory disk files (prevents cross-window misbinding).
            return None
        if not pinned_sid and not allow_claude_mtime_heuristic:
            return None
        cands = _collect_claude_storage_matches(
            home,
            matched_by=matched_by,
            eff_cwd=eff_cwd,
            filter_cwd=True,
            allow_empty_global=not bool(eff_cwd),
            limit=48,
            claimed_claude_sids=claimed_claude_sids,
            owner_pid=agent_pid,
        )
        if excluded_sids:
            cands = [c for c in cands if c.session_id not in excluded_sids]
        if pinned_sid:
            pinned_hits = [c for c in cands if c.session_id == pinned_sid]
            return _disambiguate_candidates(pinned_hits, window_title, eff_cwd, home) if pinned_hits else None
        if proc_start_ts > 0.0:
            min_mt = proc_start_ts - PROC_START_TOLERANCE_SEC
            fresh_cands = [c for c in cands if c.jsonl_mtime >= min_mt]
            if fresh_cands:
                return _disambiguate_candidates(fresh_cands, window_title, eff_cwd, home)
            return None
        return _disambiguate_candidates(cands, window_title, eff_cwd, home)

    if cli_kind == "agy":
        presence_dir = _safe_wsl_dir(
            home / ".gemini" / "antigravity-cli" / "presence", wsl=eff_wsl
        )
        if presence_dir is None:
            return None
        if agent_pid > 0:
            pid_cands = [
                cand
                for cid in _query_pid_agy_lock_cids(agent_pid, proc_root)
                if (
                    cand := _build_agy_match(
                        cid,
                        home=home,
                        proc_root=proc_root,
                        matched_by=matched_by,
                        fallback_cwd=eff_cwd,
                    )
                )
                is not None
            ]
            if pid_cands:
                return _disambiguate_candidates(pid_cands, window_title, eff_cwd, home)
        if not allow_agy_global_lock_fallback:
            return None
        matched_cands: list[SessionMatch] = []
        unknown_cwd_cands: list[SessionMatch] = []
        for lf_str in _safe_wsl_glob_files(presence_dir, 1, "*.lock", wsl=eff_wsl):
            cand = _build_agy_match(
                Path(lf_str).stem, home=home, proc_root=proc_root, matched_by=matched_by
            )
            if cand is None:
                continue
            if not eff_cwd:
                matched_cands.append(cand)
            elif cand.cwd:
                if _cwd_match_rank(eff_cwd, cand.cwd, home, wsl=eff_wsl) > 0:
                    matched_cands.append(cand)
            else:
                unknown_cwd_cands.append(replace(cand, cwd=eff_cwd))
        pool = (
            matched_cands
            if matched_cands
            else (unknown_cwd_cands if len(unknown_cwd_cands) == 1 else [])
        )
        return _disambiguate_candidates(pool, window_title, eff_cwd, home)

    return None


# ---------------------------------------------------------------------------
# Darwin GUI terminal PTY tree helpers
# ---------------------------------------------------------------------------

def _tty_matches(a: str, b: str) -> bool:
    if not a or not b:
        return False
    na = normalize_tty_path(a) or a.strip()
    nb = normalize_tty_path(b) or b.strip()
    return na == nb or _norm_same_path(na, nb)


def collect_darwin_window_pty_tree(
    rows: Sequence[tuple[int, int, str, str, list[str]]],
    root_pid: int,
    *,
    exclude_root_tty: bool = False,
) -> tuple[set[str], set[int]]:
    """Collect ``(tab_ttys, descendant_pids)`` beneath a Darwin GUI terminal ``root_pid``.

    ``tab_ttys`` stops descending along a branch once it enters its first
    controlling TTY so nested tool sub-PTYs (e.g. ``agy`` / ``codex`` PTY
    runners) are not mistaken for separate terminal tabs, while
    ``descendant_pids`` captures the full process subtree under ``root_pid``.
    When ``exclude_root_tty=True`` (used for a known GUI app root that may have
    inherited its launcher shell's controlling TTY), the root's own TTY is
    excluded so only newly allocated child tab PTYs are collected.
    """
    if root_pid <= 1 or not rows:
        return set(), set()
    tty_by_pid: dict[int, str] = {}
    children: dict[int, list[int]] = {}
    for pid, ppid, _stat, row_tty, _argv in rows:
        tty_by_pid[pid] = row_tty
        if ppid > 0 and pid != ppid:
            children.setdefault(ppid, []).append(pid)

    descendant_pids: set[int] = set()
    tab_ttys: set[str] = set()
    root_tty = tty_by_pid.get(root_pid, "")
    if root_tty and not exclude_root_tty:
        tab_ttys.add(root_tty)

    queue: list[tuple[int, bool]] = [(root_pid, bool(root_tty) and not exclude_root_tty)]
    seen: set[int] = {root_pid}
    while queue:
        cur, has_tab_tty = queue.pop(0)
        for ch in children.get(cur, ()):
            if ch in seen:
                continue
            seen.add(ch)
            descendant_pids.add(ch)
            ch_tty = tty_by_pid.get(ch, "")
            if exclude_root_tty and root_tty and ch_tty and _tty_matches(ch_tty, root_tty):
                ch_tty = ""
            next_has_tty = has_tab_tty or bool(ch_tty)
            if not has_tab_tty and ch_tty:
                tab_ttys.add(ch_tty)
            queue.append((ch, next_has_tty))
    return tab_ttys, descendant_pids
