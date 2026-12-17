"""Crash-safe atomic file writes (POSIX private defaults and Windows).

On POSIX, writes to a same-directory temp file, applies ``mode`` via ``fchmod``,
calls ``fsync`` on the file, atomically replaces the target with ``os.replace``,
and calls ``fsync`` on the parent directory.

On Windows, writes in binary mode (``O_BINARY``), calls ``fsync`` on the file,
skips POSIX-only ``fchmod`` and directory-fd ``fsync`` (access control relies on
parent directory NTFS ACLs rather than POSIX ``mode``), and performs bounded
short exponential backoff retries (up to 6 retries, 315 ms total planned sleep
backoff, excluding syscall/scheduling time) if ``os.replace`` hits transient
``PermissionError`` with ``winerror`` 5 (``ERROR_ACCESS_DENIED``) or 32
(``ERROR_SHARING_VIOLATION``) caused by antivirus/indexers/concurrent readers.
"""

from __future__ import annotations

import errno
import os
import secrets
import stat
import time
from typing import Union

PathLike = Union[str, "os.PathLike[str]"]

_UNSUPPORTED_DIR_SYNC_ERRNOS = frozenset(
    code
    for code in (
        errno.EINVAL,
        errno.EISDIR,
        getattr(errno, "ENOSYS", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if code is not None
)

_WIN_REPARSE_LINK_TAGS = frozenset(
    {
        getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
        getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
    }
)

# Bounded short retries for transient Windows os.replace sharing conflicts
# (ERROR_ACCESS_DENIED = 5, ERROR_SHARING_VIOLATION = 32);
# 315 ms total planned sleep backoff (excluding syscall/scheduling time).
_WIN_REPLACE_RETRY_WINERRORS = frozenset({5, 32})
_WIN_REPLACE_RETRY_DELAYS: tuple[float, ...] = (0.005, 0.010, 0.020, 0.040, 0.080, 0.160)


class UnsafeTargetError(OSError):
    """Target path is a symlink/junction or non-regular file."""


class DirectorySyncError(OSError):
    """os.replace() succeeded and new content is visible, but parent dir fsync failed."""


def _validate_mode(mode: int) -> None:
    if isinstance(mode, bool) or not isinstance(mode, int) or mode < 0 or mode > 0o777:
        raise ValueError(f"mode must be an integer between 0o000 and 0o777, got {mode!r}")


def _is_symlink_target(st: os.stat_result, *, is_windows: bool) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    if is_windows:
        return getattr(st, "st_reparse_tag", 0) in _WIN_REPARSE_LINK_TAGS
    return False


def _validate_target(target_str: str, *, is_windows: bool) -> str:
    try:
        st = os.lstat(target_str)
    except FileNotFoundError:
        st = None

    if st is not None:
        if _is_symlink_target(st, is_windows=is_windows):
            raise UnsafeTargetError(
                errno.ELOOP,
                f"Refusing to overwrite symlink target: {target_str}",
                target_str,
            )
        if not stat.S_ISREG(st.st_mode):
            err = errno.EISDIR if stat.S_ISDIR(st.st_mode) else errno.EINVAL
            raise UnsafeTargetError(
                err,
                f"Refusing to overwrite non-regular file target: {target_str}",
                target_str,
            )

    base_name = os.path.basename(target_str)
    if base_name in ("", ".", ".."):
        raise UnsafeTargetError(
            errno.EISDIR,
            f"Target path does not name a regular file: {target_str}",
            target_str,
        )

    parent_dir = os.path.dirname(target_str) or "."
    return parent_dir


def _replace_with_windows_retry(tmp_path: str, target_str: str) -> None:
    for delay in _WIN_REPLACE_RETRY_DELAYS:
        try:
            os.replace(tmp_path, target_str)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in _WIN_REPLACE_RETRY_WINERRORS:
                raise
            time.sleep(delay)
    os.replace(tmp_path, target_str)


def atomic_write_bytes(
    path: PathLike,
    data: Union[bytes, bytearray, memoryview],
    *,
    mode: int = 0o600,
) -> None:
    """Atomically write bytes to ``path`` (POSIX private ``mode`` default; Windows relies on parent NTFS ACLs)."""
    _validate_mode(mode)

    target_str = os.fspath(path)
    if not isinstance(target_str, str):
        raise TypeError(f"path must be str or os.PathLike[str], got {type(target_str).__name__}")

    is_windows = os.name == "nt"
    parent_dir = _validate_target(target_str, is_windows=is_windows)

    dir_fd = -1
    if not is_windows:
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            dir_fd = os.open(parent_dir, dir_flags)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED_DIR_SYNC_ERRNOS:
                raise

    primary_exc = False
    try:
        with memoryview(data).cast("B") as view:
            tmp_name = f".pyzk.{os.getpid()}.{secrets.token_hex(8)}.tmp"
            tmp_path = os.path.join(parent_dir, tmp_name)
            tmp_flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_BINARY", 0)
            )
            fd = os.open(tmp_path, tmp_flags, 0o600)
            try:
                os.set_inheritable(fd, False)
                written = 0
                total = len(view)
                while written < total:
                    written += os.write(fd, view[written:])
                if not is_windows:
                    os.fchmod(fd, mode)
                os.fsync(fd)
                fd_to_close = fd
                fd = -1
                os.close(fd_to_close)
                if is_windows:
                    _replace_with_windows_retry(tmp_path, target_str)
                else:
                    os.replace(tmp_path, target_str)
            except BaseException:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:  # pragma: no cover - best-effort cleanup after failure
                        pass
                try:
                    os.unlink(tmp_path)
                except OSError:  # pragma: no cover - best-effort cleanup after failure
                    pass
                raise

        if dir_fd >= 0:
            try:
                os.fsync(dir_fd)
            except OSError as exc:
                if exc.errno not in _UNSUPPORTED_DIR_SYNC_ERRNOS:
                    raise DirectorySyncError(
                        exc.errno,
                        f"os.replace() succeeded, but parent directory fsync failed: {exc.strerror or exc}",
                        parent_dir,
                    ) from exc
    except BaseException:
        primary_exc = True
        raise
    finally:
        if dir_fd >= 0:
            if primary_exc:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass
            else:
                os.close(dir_fd)


def atomic_write_text(
    path: PathLike,
    text: str,
    *,
    encoding: str = "utf-8",
    mode: int = 0o600,
) -> None:
    """Atomically write encoded text to ``path`` (POSIX private ``mode`` default; Windows relies on parent NTFS ACLs)."""
    if not isinstance(text, str):
        raise TypeError(f"text must be str, got {type(text).__name__}")
    atomic_write_bytes(path, text.encode(encoding), mode=mode)


__all__ = [
    "DirectorySyncError",
    "UnsafeTargetError",
    "atomic_write_bytes",
    "atomic_write_text",
]
