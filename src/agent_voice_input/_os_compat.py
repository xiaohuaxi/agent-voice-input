"""Narrow cross-platform OS primitives (Layer 4; strictly <= 300 lines).

Centralizes platform-specific OS checks, private permissions, PID liveness
probing, directory mutual-exclusion locking, and symlink/reparse checks so
Layer 1/2 business modules stay free of scattered ``win32`` / ``ctypes`` /
``fcntl`` branches.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import stat
from typing import Any, Callable, Iterator, Union

from ._vendor.py_zerokit import file_lock as _zerokit_file_lock

PathLike = Union[str, "os.PathLike[str]"]

_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_WAIT_TIMEOUT = 0x00000102
_WIN32_MAX_PID = 0xFFFFFFFF

_WIN_REPARSE_LINK_TAGS = frozenset({
    getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
    getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
})


@dataclass(frozen=True)
class _Win32ProcessApi:
    open_process: Any
    get_exit_code_process: Any
    wait_for_single_object: Any
    close_handle: Any
    get_last_error: Any
    set_last_error: Any
    c_uint32: Any
    byref: Any


_WIN32_PROCESS_API: _Win32ProcessApi | None = None


def is_windows() -> bool:
    """Return True when running on native Windows (``os.name == 'nt'``)."""
    return os.name == "nt"


def is_reparse_link(st: os.stat_result) -> bool:
    """Return True if ``st`` represents a POSIX symlink or Windows symlink/junction."""
    if stat.S_ISLNK(st.st_mode):
        return True
    if is_windows():
        return getattr(st, "st_reparse_tag", 0) in _WIN_REPARSE_LINK_TAGS
    return False


def is_owned_by_current_user(st: os.stat_result, *, expected_uid: int | None = None) -> bool:
    """Verify POSIX file ownership.

    Temporarily returns ``True`` on Windows without checking file security descriptors;
    this does NOT substitute for M1 NTFS ACL verification on private directories.
    """
    if is_windows():
        return True
    uid = os.getuid() if expected_uid is None else expected_uid
    return st.st_uid == uid


def chmod_private(path: PathLike, mode: int = 0o600) -> None:
    """Apply private POSIX permissions to ``path``; safe no-op on Windows."""
    if is_windows():
        return
    os.chmod(path, mode)


def fchmod_private(fd: int, mode: int = 0o600) -> None:
    """Apply private POSIX permissions to an open descriptor; safe no-op on Windows."""
    if is_windows():
        return
    os.fchmod(fd, mode)


def mkdir_private(path: PathLike, mode: int = 0o700, *, parents: bool = True, exist_ok: bool = True) -> Path:
    """Create a private directory (POSIX ``chmod``; Windows inherits parent NTFS ACL)."""
    target = Path(path)
    target.mkdir(mode=mode, parents=parents, exist_ok=exist_ok)
    chmod_private(target, mode)
    return target


def _close_quietly(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:  # pragma: no cover - defensive close cleanup
        pass


def _load_win32_process_api() -> _Win32ProcessApi:  # pragma: no cover - Windows Win32 DLL loader
    global _WIN32_PROCESS_API
    if _WIN32_PROCESS_API is not None:
        return _WIN32_PROCESS_API
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    open_process.restype = ctypes.c_void_p

    get_exit_code = kernel32.GetExitCodeProcess
    get_exit_code.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    get_exit_code.restype = ctypes.c_int

    wait_single = kernel32.WaitForSingleObject
    wait_single.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    wait_single.restype = ctypes.c_uint32

    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = ctypes.c_int

    api = _Win32ProcessApi(
        open_process=open_process,
        get_exit_code_process=get_exit_code,
        wait_for_single_object=wait_single,
        close_handle=close_handle,
        get_last_error=ctypes.get_last_error,
        set_last_error=ctypes.set_last_error,
        c_uint32=ctypes.c_uint32,
        byref=ctypes.byref,
    )
    _WIN32_PROCESS_API = api
    return api


def _probe_pid_liveness_windows(pid: int) -> str:
    if pid > _WIN32_MAX_PID:
        return "gone"
    api = _load_win32_process_api()
    has_sync = True
    api.set_last_error(0)
    handle = api.open_process(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, 0, int(pid))
    if not handle:
        err = int(api.get_last_error())
        if err != _ERROR_ACCESS_DENIED:
            return "gone"
        has_sync = False
        api.set_last_error(0)
        handle = api.open_process(_PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not handle:
            err = int(api.get_last_error())
            return "perm" if err == _ERROR_ACCESS_DENIED else "gone"
    try:
        exit_code = api.c_uint32(0)
        api.set_last_error(0)
        ok = api.get_exit_code_process(handle, api.byref(exit_code))
        if not ok:
            err = int(api.get_last_error())
            return "perm" if err == _ERROR_ACCESS_DENIED else "gone"
        if int(exit_code.value) != _STILL_ACTIVE:
            return "gone"
        if has_sync:
            return "alive" if int(api.wait_for_single_object(handle, 0)) == _WAIT_TIMEOUT else "gone"
        return "alive"
    finally:
        api.close_handle(handle)


def probe_pid_liveness(pid: int) -> str:
    """Return ``'gone'``, ``'alive'``, or ``'perm'`` for ``pid`` without terminating it."""
    if pid <= 0:
        return "gone"
    if is_windows():
        return _probe_pid_liveness_windows(pid)
    try:
        os.kill(pid, 0)
        return "alive"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "perm"
    except OSError:
        return "gone"


def pid_is_alive(pid: int, *, treat_perm_as_alive: bool = True) -> bool:
    """Return True when ``pid`` is alive (optionally treating ``perm`` as alive)."""
    state = probe_pid_liveness(pid)
    return state in ("alive", "perm") if treat_perm_as_alive else state == "alive"


@contextmanager
def acquire_dir_lock(
    directory: PathLike,
    *,
    blocking: bool,
    sidecar_lock_path: PathLike | Callable[[], PathLike | None] | None = None,
    nofollow: bool = False,
    expected_uid: int | None = None,
    open_error_factory: Callable[[OSError], Exception] | None = None,
) -> Iterator[None]:
    """Acquire an exclusive directory mutex (POSIX dir-fd ``flock``; Windows sidecar lock file)."""
    dir_str = os.fspath(directory)
    if is_windows():
        try:
            st = os.lstat(dir_str)
            if is_reparse_link(st):
                if nofollow:
                    raise OSError(errno.ELOOP, "refusing symlink/reparse directory", dir_str)
                st = os.stat(dir_str)
            if not stat.S_ISDIR(st.st_mode):
                raise NotADirectoryError(errno.ENOTDIR, "not a directory", dir_str)
        except OSError as exc:
            if open_error_factory is not None:
                raise open_error_factory(exc) from None
            raise
        resolved_sidecar = sidecar_lock_path() if callable(sidecar_lock_path) else sidecar_lock_path
        if resolved_sidecar is not None:
            lock_path = Path(resolved_sidecar)
            mkdir_private(lock_path.parent, mode=0o700)
        else:
            lock_path = Path(dir_str) / ".dir.lock"
        with _zerokit_file_lock.acquire(lock_path, blocking=blocking, mode=0o600):
            yield
        return

    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | (getattr(os, "O_NOFOLLOW", 0) if nofollow else 0)
    )
    dfd = -1
    try:
        dfd = os.open(dir_str, flags)
        os.set_inheritable(dfd, False)
        st = os.fstat(dfd)
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a directory", dir_str)
        if expected_uid is not None and st.st_uid != expected_uid:
            raise PermissionError(errno.EPERM, f"directory owned by uid {st.st_uid}, expected {expected_uid}", dir_str)
    except BaseException as exc:
        if dfd >= 0:
            _close_quietly(dfd)
        if isinstance(exc, OSError) and open_error_factory is not None:
            raise open_error_factory(exc) from None
        raise
    try:
        with _zerokit_file_lock.fd_lock(dfd, blocking=blocking):
            yield
    finally:
        _close_quietly(dfd)


__all__ = [
    "acquire_dir_lock",
    "chmod_private",
    "fchmod_private",
    "is_owned_by_current_user",
    "is_reparse_link",
    "is_windows",
    "mkdir_private",
    "pid_is_alive",
    "probe_pid_liveness",
]
