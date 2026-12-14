"""POSIX exclusive flock primitives with explicit blocking and safe lock-file hygiene."""

from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path
import stat
from typing import Any, Iterator, Union

PathLike = Union[str, "os.PathLike[str]"]

_LOCK_BUSY_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK})


class LockBusyError(Exception):
    """Exclusive lock is already held by another open file description.

    Deliberately NOT an OSError subclass so ``except OSError`` cannot swallow
    lock contention.
    """


class UnsafeLockFileError(OSError):
    """Lock target is a symlink, non-regular file, or owned by another UID."""


def _load_fcntl() -> Any:
    if os.name == "nt":
        raise NotImplementedError("py_zerokit.file_lock is POSIX-only")
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover - non-POSIX platform without fcntl
        raise NotImplementedError("py_zerokit.file_lock requires POSIX fcntl") from exc
    return fcntl


def _validate_mode(mode: int) -> None:
    if isinstance(mode, bool) or not isinstance(mode, int) or mode < 0 or mode > 0o777:
        raise ValueError(f"mode must be an integer between 0o000 and 0o777, got {mode!r}")


def _flock_ex(fcntl_mod: Any, fd: int, *, blocking: bool, target_desc: str) -> None:
    op = fcntl_mod.LOCK_EX if blocking else (fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
    try:
        fcntl_mod.flock(fd, op)
    except OSError as exc:
        if not blocking and (isinstance(exc, BlockingIOError) or exc.errno in _LOCK_BUSY_ERRNOS):
            raise LockBusyError(f"Exclusive lock is already held: {target_desc}") from exc
        raise


class FileLock:
    """Already-acquired exclusive POSIX flock handle (returned by ``acquire()``).

    Do not instantiate ``FileLock`` directly; ``acquire()`` is the sole supported
    entry point. ``FileLock`` is exported for type annotations only, and its
    constructor signature is private and not guaranteed to remain compatible
    across versions.
    """

    def __init__(self, path: Path, fd: int, fcntl_mod: Any) -> None:
        self._path = path
        self._fd = fd
        self._fcntl = fcntl_mod
        self._entered: bool = False

    @property
    def path(self) -> Path:
        return self._path

    def fileno(self) -> int:
        if self._fd < 0:
            raise ValueError("I/O operation on released FileLock")
        return self._fd

    def release(self) -> None:
        """Idempotently unlock and close the lock fd without ever unlinking the file."""
        self._entered = False
        fd = self._fd
        if fd < 0:
            return
        self._fd = -1
        try:
            self._fcntl.flock(fd, self._fcntl.LOCK_UN)
        finally:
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


def acquire(
    path: PathLike,
    *,
    blocking: bool,
    mode: int = 0o600,
) -> FileLock:
    """Open/validate ``path`` and acquire an exclusive POSIX ``flock``."""
    fcntl_mod = _load_fcntl()
    _validate_mode(mode)

    target_str = os.fspath(path)
    if not isinstance(target_str, str):
        raise TypeError(f"path must be str or os.PathLike[str], got {type(target_str).__name__}")

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(target_str, flags, mode)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UnsafeLockFileError(
                exc.errno,
                f"Refusing to follow symlink lock target: {target_str}",
                target_str,
            ) from exc
        if exc.errno == errno.EISDIR:
            raise UnsafeLockFileError(
                exc.errno,
                f"Refusing to lock directory: {target_str}",
                target_str,
            ) from exc
        raise

    try:
        os.set_inheritable(fd, False)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeLockFileError(
                errno.EINVAL,
                f"Lock target is not a regular file: {target_str}",
                target_str,
            )
        euid = os.geteuid()
        if st.st_uid != euid:
            raise UnsafeLockFileError(
                errno.EPERM,
                f"Lock target is owned by uid {st.st_uid}, expected {euid}: {target_str}",
                target_str,
            )
        _flock_ex(fcntl_mod, fd, blocking=blocking, target_desc=target_str)
        os.fchmod(fd, mode)
    except BaseException:
        os.close(fd)
        raise

    return FileLock(Path(target_str), fd, fcntl_mod)


@contextlib.contextmanager
def fd_lock(fd: int, *, blocking: bool) -> Iterator[None]:
    """Acquire an exclusive POSIX ``flock`` on an existing fd without closing it."""
    fcntl_mod = _load_fcntl()
    _flock_ex(fcntl_mod, fd, blocking=blocking, target_desc=f"fd={fd}")
    try:
        yield
    finally:
        fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)


__all__ = [
    "FileLock",
    "LockBusyError",
    "UnsafeLockFileError",
    "acquire",
    "fd_lock",
]
