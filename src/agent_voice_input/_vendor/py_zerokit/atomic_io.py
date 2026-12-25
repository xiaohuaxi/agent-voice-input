"""Crash-safe atomic file writes and bounded-retry file replacement.

On POSIX, writes to a same-directory temp file, applies ``mode`` via ``fchmod``,
calls ``fsync`` on the file, atomically replaces the target with ``os.replace``,
and (when ``dir_sync=True``) calls ``fsync`` on the parent directory.

On Windows, writes in binary mode (``O_BINARY``), calls ``fsync`` on the file,
skips POSIX-only ``fchmod`` and directory-fd ``fsync`` (access control relies on
parent directory NTFS ACLs rather than POSIX ``mode``; directory rename
durability is not guaranteed on Windows because directory-fd ``fsync`` is
POSIX-only), and performs bounded short exponential backoff retries (up to 6
retries, 315 ms total planned sleep backoff, excluding syscall/scheduling time)
if ``os.replace`` hits transient ``PermissionError`` with ``winerror`` 5
(``ERROR_ACCESS_DENIED``) or 32 (``ERROR_SHARING_VIOLATION``) caused by
antivirus/indexers/concurrent readers.
"""

from __future__ import annotations

import errno
import os
import secrets
import stat
import time
from typing import Callable, Optional, Union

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
    """Target path failed safety checks (symlink/junction, wrong file type, or unsafe ACL/mode)."""


class DirectorySyncError(OSError):
    """os.replace() succeeded and new content is visible, but parent dir fsync failed."""


def _validate_mode(mode: int) -> None:
    if isinstance(mode, bool) or not isinstance(mode, int) or mode < 0 or mode > 0o777:
        raise ValueError(f"mode must be an integer between 0o000 and 0o777, got {mode!r}")


def _validate_dir_sync(dir_sync: bool) -> None:
    if not isinstance(dir_sync, bool):
        raise TypeError(f"dir_sync must be bool, got {type(dir_sync).__name__}")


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


def replace_file(src: PathLike, dst: PathLike) -> None:
    """Atomically replace ``dst`` with ``src`` (thin ``os.replace`` wrapper).

    On POSIX, calls ``os.replace(src, dst)`` once with zero retries.
    On Windows, retries transient ``PermissionError`` with ``winerror`` 5
    (``ERROR_ACCESS_DENIED``) or 32 (``ERROR_SHARING_VIOLATION``) using bounded
    exponential backoff (up to 6 retries, 315 ms total planned sleep).

    This function does not validate ``dst`` (e.g., symlinks or directories are
    not rejected beforehand; replacing a directory on Windows triggers
    ``winerror`` 5 and retries before failing), does not ``fsync`` files or
    parent directories, and does not perform cross-filesystem copy fallback.
    """
    src_str = os.fspath(src)
    if not isinstance(src_str, str):
        raise TypeError(f"src must be str or os.PathLike[str], got {type(src_str).__name__}")
    dst_str = os.fspath(dst)
    if not isinstance(dst_str, str):
        raise TypeError(f"dst must be str or os.PathLike[str], got {type(dst_str).__name__}")
    if os.name == "nt":
        _replace_with_windows_retry(src_str, dst_str)
    else:
        os.replace(src_str, dst_str)


def _atomic_write_bytes_impl(
    path: PathLike,
    data: Union[bytes, bytearray, memoryview],
    *,
    mode: Optional[int],
    dir_sync: bool = True,
    _open_tmp: Optional[Callable[[str], int]] = None,
) -> None:
    """Internal atomic-write engine shared by ``atomic_io`` and ``private_fs``."""
    _validate_dir_sync(dir_sync)

    target_str = os.fspath(path)
    if not isinstance(target_str, str):
        raise TypeError(f"path must be str or os.PathLike[str], got {type(target_str).__name__}")

    is_windows = os.name == "nt"
    if not is_windows and target_str and not os.path.isabs(target_str):
        # Anchor relative POSIX paths once against CWD (preserving symlinks and "..")
        # before target validation so concurrent CWD changes cannot split validation,
        # temp-file creation, replacement, and parent directory fsync across directories.
        target_str = os.path.join(os.getcwd(), target_str)
    parent_dir = _validate_target(target_str, is_windows=is_windows)

    dir_fd = -1
    if dir_sync and not is_windows:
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
            if _open_tmp is None:
                tmp_flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                    | getattr(os, "O_BINARY", 0)
                )
                fd = os.open(tmp_path, tmp_flags, 0o600)
            else:
                fd = _open_tmp(tmp_path)
            try:
                if _open_tmp is None:
                    os.set_inheritable(fd, False)
                written = 0
                total = len(view)
                while written < total:
                    chunk_written = os.write(fd, view[written:])
                    if chunk_written <= 0:
                        raise OSError(errno.EIO, "Short write returned 0 bytes", tmp_path)
                    written += chunk_written
                if not is_windows and mode is not None:
                    os.fchmod(fd, mode)
                os.fsync(fd)
                fd_to_close = fd
                fd = -1
                os.close(fd_to_close)
                replace_file(tmp_path, target_str)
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


def atomic_write_bytes(
    path: PathLike,
    data: Union[bytes, bytearray, memoryview],
    *,
    mode: int = 0o600,
    dir_sync: bool = True,
) -> None:
    """Atomically write bytes to ``path``.

    On POSIX, applies ``mode`` via ``fchmod``, calls ``fsync`` on the temp file,
    replaces ``path``, and (when ``dir_sync=True``) calls ``fsync`` on the
    parent directory. Setting ``dir_sync=False`` skips parent-directory sync
    while keeping file-level ``fsync`` and atomic replacement.

    On Windows, writes in binary mode (``O_BINARY``), keeps file-level ``fsync``,
    relies on parent directory NTFS ACLs rather than POSIX ``mode``, and retries
    transient ``os.replace`` sharing conflicts. Windows does not guarantee
    directory rename durability (directory-fd ``fsync`` is POSIX-only, so
    ``dir_sync`` has no effect on Windows).
    """
    _validate_mode(mode)
    _atomic_write_bytes_impl(path, data, mode=mode, dir_sync=dir_sync)


def atomic_write_text(
    path: PathLike,
    text: str,
    *,
    encoding: str = "utf-8",
    mode: int = 0o600,
    dir_sync: bool = True,
) -> None:
    """Atomically write encoded text to ``path``.

    See ``atomic_write_bytes`` for ``mode``, ``dir_sync``, and Windows
    directory rename durability semantics.
    """
    if not isinstance(text, str):
        raise TypeError(f"text must be str, got {type(text).__name__}")
    atomic_write_bytes(path, text.encode(encoding), mode=mode, dir_sync=dir_sync)


__all__ = [
    "DirectorySyncError",
    "UnsafeTargetError",
    "atomic_write_bytes",
    "atomic_write_text",
    "replace_file",
]
