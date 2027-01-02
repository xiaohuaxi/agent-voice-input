"""Cross-platform process file locking (POSIX flock and Windows LockFileEx).

On POSIX, locks are implemented via ``fcntl.flock``.
On Windows, locks are implemented via Win32 ``kernel32.LockFileEx`` /
``UnlockFileEx`` on a 1-byte high-offset sentinel (``0x7FFFFFFF``) so mandatory
byte-range locks never block other processes from reading lock-file metadata
(such as PIDs) at the start of the file. Windows ``LockFileEx`` does not support
directories; callers needing directory-level mutual exclusion on Windows should
lock a regular sidecar lock file instead. ``fd_lock()`` only supports standard
synchronous file descriptors (not ``FILE_FLAG_OVERLAPPED`` asynchronous handles).
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import errno
import math
import os
import stat
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional, Union

# Defer pathlib.Path import (imports fcntl on Python 3.14+); runtime get_type_hints is not a contract.
if TYPE_CHECKING:  # pragma: no cover - typing only
    from pathlib import Path

PathLike = Union[str, "os.PathLike[str]"]

_LOCK_BUSY_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK})

_POLL_INITIAL_SECONDS = 0.005
_POLL_MAX_SECONDS = 0.05

# High-offset 1-byte sentinel locked via Win32 LockFileEx / UnlockFileEx.
# Locking at 0x7FFFFFFF (2 GiB - 1) leaves offset 0.. readable without hitting
# mandatory byte-range lock violations and does not extend file size on disk.
_WIN_LOCK_OFFSET = 0x7FFFFFFF
_WIN_LOCK_LENGTH_LOW = 1
_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_ERROR_LOCK_VIOLATION = 33
_ERROR_IO_PENDING = 997

_WIN_REPARSE_LINK_TAGS = frozenset(
    {
        getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
        getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
    }
)

_HELD_FDS_LOCK = threading.Lock()
_HELD_FDS: set[int] = set()


class LockBusyError(Exception):
    """Lock is already held by another open file description or handle.

    Deliberately NOT an OSError subclass so ``except OSError`` cannot swallow
    lock contention.
    """


class UnsafeLockFileError(OSError):
    """Lock target is a symlink/junction, non-regular file, or owned by another UID."""


@dataclass(frozen=True)
class _Win32Backend:
    overlapped_cls: Any
    byref: Any
    c_uint32: Any
    get_osfhandle: Any
    lock_file_ex: Any
    unlock_file_ex: Any
    get_overlapped_result: Any
    get_last_error: Any
    set_last_error: Any
    win_error: Any


_WIN32_BACKEND: Optional[_Win32Backend] = None


def _reserve_held_fd(fd: int) -> None:
    with _HELD_FDS_LOCK:
        if fd in _HELD_FDS:
            raise RuntimeError(
                f"Lock is already held on fd={fd}; nested locking on the same fd is not supported"
            )
        _HELD_FDS.add(fd)


def _release_held_fd(fd: int) -> None:
    with _HELD_FDS_LOCK:
        _HELD_FDS.discard(fd)


def _at_fork_after_in_child() -> None:
    global _HELD_FDS_LOCK, _HELD_FDS
    _HELD_FDS_LOCK = threading.Lock()
    _HELD_FDS = set()


def _register_at_fork_hooks() -> None:
    register = getattr(os, "register_at_fork", None)
    if register is not None:
        register(after_in_child=_at_fork_after_in_child)


_register_at_fork_hooks()


def _load_fcntl() -> Any:
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover - non-POSIX platform without fcntl
        raise NotImplementedError("py_zerokit.file_lock requires POSIX fcntl") from exc
    return fcntl


def _load_win32() -> _Win32Backend:
    global _WIN32_BACKEND
    if _WIN32_BACKEND is not None:
        return _WIN32_BACKEND

    import ctypes
    import msvcrt

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", ctypes.c_uint32),
            ("OffsetHigh", ctypes.c_uint32),
            ("hEvent", ctypes.c_void_p),
        ]

    overlapped_ptr = ctypes.POINTER(_OVERLAPPED)
    u32, void_p, c_int = ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    lock_file_ex = kernel32.LockFileEx
    lock_file_ex.argtypes = [void_p, u32, u32, u32, u32, overlapped_ptr]
    lock_file_ex.restype = c_int

    unlock_file_ex = kernel32.UnlockFileEx
    unlock_file_ex.argtypes = [void_p, u32, u32, u32, overlapped_ptr]
    unlock_file_ex.restype = c_int

    get_overlapped_result = kernel32.GetOverlappedResult
    get_overlapped_result.argtypes = [void_p, overlapped_ptr, ctypes.POINTER(u32), c_int]
    get_overlapped_result.restype = c_int

    backend = _Win32Backend(
        overlapped_cls=_OVERLAPPED,
        byref=ctypes.byref,
        c_uint32=u32,
        get_osfhandle=msvcrt.get_osfhandle,
        lock_file_ex=lock_file_ex,
        unlock_file_ex=unlock_file_ex,
        get_overlapped_result=get_overlapped_result,
        get_last_error=ctypes.get_last_error,
        set_last_error=ctypes.set_last_error,
        win_error=ctypes.WinError,
    )
    _WIN32_BACKEND = backend
    return backend


def _validate_mode(mode: int) -> None:
    if isinstance(mode, bool) or not isinstance(mode, int) or mode < 0 or mode > 0o777:
        raise ValueError(f"mode must be an integer between 0o000 and 0o777, got {mode!r}")


def _validate_timeout(blocking: bool, timeout: Optional[float]) -> Optional[float]:
    if timeout is None:
        return None
    if not blocking:
        raise ValueError("timeout cannot be set when blocking=False")
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout < 0
    ):
        raise ValueError(f"timeout must be a non-negative finite number or None, got {timeout!r}")
    return float(timeout)


def _is_windows_reparse_link(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    return getattr(st, "st_reparse_tag", 0) in _WIN_REPARSE_LINK_TAGS


def _posix_lock_once(
    fcntl_mod: Any,
    fd: int,
    *,
    blocking: bool,
    shared: bool,
    target_desc: str,
) -> None:
    base_op = fcntl_mod.LOCK_SH if shared else fcntl_mod.LOCK_EX
    op = base_op if blocking else (base_op | fcntl_mod.LOCK_NB)
    try:
        fcntl_mod.flock(fd, op)
    except OSError as exc:
        if not blocking and (isinstance(exc, BlockingIOError) or exc.errno in _LOCK_BUSY_ERRNOS):
            kind = "Shared" if shared else "Exclusive"
            raise LockBusyError(f"{kind} lock is already held: {target_desc}") from exc
        raise


def _win32_run_sentinel_op(
    backend: _Win32Backend,
    fd: int,
    op: Callable[[Any, Any], int],
) -> int:
    handle = backend.get_osfhandle(fd)
    ov = backend.overlapped_cls()
    ov.Offset = _WIN_LOCK_OFFSET
    ov.OffsetHigh = 0
    ov_ref = backend.byref(ov)

    backend.set_last_error(0)
    if op(handle, ov_ref):
        return 0

    err = backend.get_last_error()
    if err == _ERROR_IO_PENDING:
        transferred = backend.c_uint32(0)
        backend.set_last_error(0)
        if backend.get_overlapped_result(handle, ov_ref, backend.byref(transferred), 1):
            return 0
        err = backend.get_last_error()
    return err


def _win32_lock_once(
    backend: _Win32Backend,
    fd: int,
    *,
    blocking: bool,
    shared: bool,
    target_desc: str,
) -> None:
    dw_flags = 0 if shared else _LOCKFILE_EXCLUSIVE_LOCK
    if not blocking:
        dw_flags |= _LOCKFILE_FAIL_IMMEDIATELY

    err = _win32_run_sentinel_op(
        backend,
        fd,
        lambda handle, ov_ref: backend.lock_file_ex(
            handle, dw_flags, 0, _WIN_LOCK_LENGTH_LOW, 0, ov_ref
        ),
    )
    if err == 0:
        return
    if not blocking and err == _ERROR_LOCK_VIOLATION:
        kind = "Shared" if shared else "Exclusive"
        raise LockBusyError(f"{kind} lock is already held: {target_desc}") from backend.win_error(
            err
        )
    raise backend.win_error(err)


def _win32_unlock_fd(backend: _Win32Backend, fd: int) -> None:
    err = _win32_run_sentinel_op(
        backend,
        fd,
        lambda handle, ov_ref: backend.unlock_file_ex(handle, 0, _WIN_LOCK_LENGTH_LOW, 0, ov_ref),
    )
    if err != 0:
        raise backend.win_error(err)


def _lock_with_timeout(
    lock_once: Callable[[bool], None],
    *,
    blocking: bool,
    timeout: Optional[float],
) -> None:
    if timeout is None:
        lock_once(blocking)
        return

    deadline = time.monotonic() + timeout
    delay = _POLL_INITIAL_SECONDS
    while True:
        try:
            lock_once(False)
            return
        except LockBusyError:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise
            time.sleep(min(delay, remaining))
            if time.monotonic() >= deadline:
                raise
            delay = min(delay * 2.0, _POLL_MAX_SECONDS)


class FileLock:
    """Already-acquired file lock handle (returned by ``acquire()``).

    Do not instantiate ``FileLock`` directly; ``acquire()`` is the sole supported
    entry point. ``FileLock`` is exported for type annotations only, and its
    constructor signature is private and not guaranteed to remain compatible
    across versions. On POSIX, a forked child must not continue operating on an
    inherited locked fd (exiting or releasing an inherited ``FileLock`` in the
    child closes the inherited fd without calling ``LOCK_UN`` on the parent's
    ``flock(2)`` lock, and after closing it the child can safely lock a new file
    reusing the same fd number).
    """

    def __init__(self, path: Path, fd: int, unlock_fn: Callable[[int], None]) -> None:
        self._path = path
        self._fd = fd
        self._unlock_fn = unlock_fn
        self._owner_pid = os.getpid()
        self._entered: bool = False

    @property
    def path(self) -> Path:
        return self._path

    def fileno(self) -> int:
        if self._fd < 0:
            raise ValueError("I/O operation on released FileLock")
        return self._fd

    def release(self, *, unlock: bool = True) -> None:
        """Idempotently close the lock fd without ever unlinking the file.

        When ``unlock=True`` (default), explicitly unlocks the lock in the
        owning process before closing ``fd``. When ``unlock=False`` (POSIX
        only), skips calling ``flock(LOCK_UN)`` while still unregistering
        ``fd`` from the process held-fd registry and closing it. This allows a
        parent process that passed ``lock.fileno()`` to a child process (for
        example via ``subprocess.Popen(..., pass_fds=(lock.fileno(),))``) to
        close its own descriptor while keeping the child's ``flock(2)`` lock
        alive until the child exits. If no other open descriptor references the
        same open file description, closing the last descriptor automatically
        drops the kernel ``flock(2)`` lock.

        Repeated calls—including exiting a ``with lock:`` block after calling
        ``lock.release(unlock=False)``—are safe no-ops and will not invoke
        ``LOCK_UN`` or double-close ``fd``. In a forked child process
        (``os.getpid() != owner_pid``), ``release()`` always closes the
        inherited descriptor without unlocking or touching the held-fd
        registry regardless of ``unlock``.

        Raises ``TypeError`` if ``unlock`` is not a ``bool``, and
        ``NotImplementedError`` if ``unlock=False`` on Windows (where Win32
        ``LockFileEx`` locks are not inheritable by child processes) without
        mutating lock state.
        """
        if not isinstance(unlock, bool):
            raise TypeError(f"unlock must be bool, got {type(unlock).__name__}")
        if not unlock and os.name == "nt":
            raise NotImplementedError(
                "release(unlock=False) is POSIX-only; "
                "Windows LockFileEx locks are not inheritable by child processes"
            )
        self._entered = False
        fd = self._fd
        if fd < 0:
            return
        self._fd = -1
        if os.getpid() == self._owner_pid:
            try:
                if unlock:
                    self._unlock_fn(fd)
            finally:
                _release_held_fd(fd)
                os.close(fd)
        else:
            os.close(fd)

    def __enter__(self) -> FileLock:
        if self._fd < 0:
            raise ValueError("Cannot enter a released FileLock")
        if self._entered:
            raise RuntimeError(
                "FileLock is already entered; re-entrant 'with' is not supported"
            )
        self._entered = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._entered = False
        self.release()


def _acquire_posix(
    target_str: str,
    lock_path: Path,
    *,
    blocking: bool,
    mode: int,
    shared: bool,
    timeout: Optional[float],
) -> FileLock:
    fcntl_mod = _load_fcntl()
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(target_str, flags, mode)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UnsafeLockFileError(
                exc.errno, f"Refusing to follow symlink lock target: {target_str}", target_str
            ) from exc
        if exc.errno == errno.EISDIR:
            raise UnsafeLockFileError(
                exc.errno, f"Refusing to lock directory: {target_str}", target_str
            ) from exc
        raise

    try:
        os.set_inheritable(fd, False)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeLockFileError(
                errno.EINVAL, f"Lock target is not a regular file: {target_str}", target_str
            )
        euid = os.geteuid()
        if st.st_uid != euid:
            raise UnsafeLockFileError(
                errno.EPERM,
                f"Lock target is owned by uid {st.st_uid}, expected {euid}: {target_str}",
                target_str,
            )
        _lock_with_timeout(
            lambda blk: _posix_lock_once(
                fcntl_mod, fd, blocking=blk, shared=shared, target_desc=target_str
            ),
            blocking=blocking,
            timeout=timeout,
        )
        os.fchmod(fd, mode)
        _reserve_held_fd(fd)
    except BaseException:
        os.close(fd)
        raise

    return FileLock(lock_path, fd, lambda lock_fd: fcntl_mod.flock(lock_fd, fcntl_mod.LOCK_UN))


def _acquire_windows(
    target_str: str,
    lock_path: Path,
    *,
    blocking: bool,
    shared: bool,
    timeout: Optional[float],
) -> FileLock:
    backend = _load_win32()
    try:
        pre_st = os.lstat(target_str)
    except FileNotFoundError:
        pre_st = None

    if pre_st is not None:
        if _is_windows_reparse_link(pre_st):
            raise UnsafeLockFileError(
                errno.ELOOP, f"Refusing to follow symlink lock target: {target_str}", target_str
            )
        if stat.S_ISDIR(pre_st.st_mode):
            raise UnsafeLockFileError(
                errno.EISDIR,
                "Refusing to lock directory (Windows LockFileEx does not support "
                f"directories; use a regular lock file): {target_str}",
                target_str,
            )
        if not stat.S_ISREG(pre_st.st_mode):
            raise UnsafeLockFileError(
                errno.EINVAL, f"Lock target is not a regular file: {target_str}", target_str
            )

    # Always pass 0o600 on Windows so POSIX read-only bits (e.g. 0o400) do not
    # set the CRT read-only attribute and break subsequent O_RDWR opens.
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(target_str, flags, 0o600)
    try:
        os.set_inheritable(fd, False)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UnsafeLockFileError(
                errno.EINVAL, f"Lock target is not a regular file: {target_str}", target_str
            )
        _lock_with_timeout(
            lambda blk: _win32_lock_once(
                backend, fd, blocking=blk, shared=shared, target_desc=target_str
            ),
            blocking=blocking,
            timeout=timeout,
        )
        _reserve_held_fd(fd)
    except BaseException:
        os.close(fd)
        raise

    return FileLock(lock_path, fd, lambda lock_fd: _win32_unlock_fd(backend, lock_fd))


def acquire(
    path: PathLike,
    *,
    blocking: bool,
    mode: int = 0o600,
    shared: bool = False,
    timeout: Optional[float] = None,
) -> FileLock:
    """Open/validate ``path`` and acquire an exclusive (or shared) file lock.

    ``mode`` controls permissions on POSIX only (enforced via ``fchmod`` after
    acquiring ``flock``). On Windows, ``mode`` is validated for API parity but
    not applied to the CRT creation mask (files are opened with ``0o600`` and
    access control relies on parent directory NTFS ACLs). Windows uses
    ``LockFileEx`` on a 1-byte high-offset sentinel (``0x7FFFFFFF``), and
    directories are always rejected with ``UnsafeLockFileError``. On POSIX, a
    forked child must not continue operating on an inherited locked fd (exiting
    or releasing an inherited ``FileLock`` in the child closes the inherited fd
    without calling ``LOCK_UN`` on the parent's ``flock(2)`` lock, and after
    closing it the child can safely lock a new file reusing the same fd number).
    """
    _validate_mode(mode)
    timeout_val = _validate_timeout(blocking, timeout)

    target_str = os.fspath(path)
    if not isinstance(target_str, str):
        raise TypeError(f"path must be str or os.PathLike[str], got {type(target_str).__name__}")
    from pathlib import Path

    lock_path = Path(target_str)

    if os.name == "nt":
        return _acquire_windows(
            target_str,
            lock_path,
            blocking=blocking,
            shared=shared,
            timeout=timeout_val,
        )
    return _acquire_posix(
        target_str,
        lock_path,
        blocking=blocking,
        mode=mode,
        shared=shared,
        timeout=timeout_val,
    )


@contextlib.contextmanager
def fd_lock(
    fd: int,
    *,
    blocking: bool,
    shared: bool = False,
    timeout: Optional[float] = None,
) -> Iterator[None]:
    """Acquire an exclusive (or shared) lock on an existing synchronous fd without closing it.

    Nested ``fd_lock()`` calls on a descriptor already locked by ``acquire()`` or
    an outer ``fd_lock()`` raise ``RuntimeError`` without altering the outer lock.
    On POSIX, uses ``fcntl.flock`` (supports regular files and directory fds); a
    forked child must not continue operating on an inherited locked fd (exiting
    an inherited ``fd_lock()`` context in the child skips ``LOCK_UN`` so the
    parent's ``flock(2)`` lock stays intact, and after closing the inherited fd
    the child can safely lock a new file reusing the same fd number).
    On Windows, uses ``LockFileEx`` on a 1-byte high-offset sentinel
    (``0x7FFFFFFF``) and requires a standard synchronous regular file descriptor
    (directories raise ``UnsafeLockFileError`` with ``EISDIR``; asynchronous
    ``FILE_FLAG_OVERLAPPED`` handles are not supported).
    """
    owner_pid = os.getpid()
    timeout_val = _validate_timeout(blocking, timeout)
    target_desc = f"fd={fd}"
    _reserve_held_fd(fd)
    try:
        if os.name == "nt":
            backend = _load_win32()
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode):
                raise UnsafeLockFileError(
                    errno.EISDIR,
                    "Windows LockFileEx does not support locking directories "
                    f"(use a regular sidecar lock file): {target_desc}",
                )
            if not stat.S_ISREG(st.st_mode):
                raise UnsafeLockFileError(
                    errno.EINVAL,
                    f"Windows LockFileEx requires a regular file descriptor: {target_desc}",
                )
            _lock_with_timeout(
                lambda blk: _win32_lock_once(
                    backend, fd, blocking=blk, shared=shared, target_desc=target_desc
                ),
                blocking=blocking,
                timeout=timeout_val,
            )
            unlock: Callable[[], None] = lambda: _win32_unlock_fd(backend, fd)
        else:
            fcntl_mod = _load_fcntl()
            _lock_with_timeout(
                lambda blk: _posix_lock_once(
                    fcntl_mod, fd, blocking=blk, shared=shared, target_desc=target_desc
                ),
                blocking=blocking,
                timeout=timeout_val,
            )
            unlock = lambda: fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
    except BaseException:
        _release_held_fd(fd)
        raise

    try:
        yield
    finally:
        if os.getpid() == owner_pid:
            try:
                unlock()
            finally:
                _release_held_fd(fd)


__all__ = [
    "FileLock",
    "LockBusyError",
    "UnsafeLockFileError",
    "acquire",
    "fd_lock",
]
