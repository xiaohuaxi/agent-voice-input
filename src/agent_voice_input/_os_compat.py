"""Narrow cross-platform OS primitives (Layer 4).

Centralizes platform-specific OS checks, private permissions & Windows NTFS ACL
hardening, PID liveness probing, directory mutual-exclusion locking, and
symlink/reparse checks so Layer 1/2 business modules stay free of scattered
``win32`` / ``ctypes`` / ``fcntl`` branches.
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

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_TOKEN_OWNER = 4
_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SDDL_REVISION_1 = 1
_ERROR_INSUFFICIENT_BUFFER = 122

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


@dataclass(frozen=True)
class _Win32SecurityApi:
    get_current_process: Any
    open_process_token: Any
    get_token_information: Any
    convert_sid_to_string_sid: Any
    convert_string_sd_to_sd: Any
    get_sd_dacl: Any
    get_named_security_info: Any
    set_named_security_info: Any
    close_handle: Any
    local_free: Any
    get_last_error: Any
    set_last_error: Any
    c_int: Any
    c_uint32: Any
    c_void_p: Any
    create_string_buffer: Any
    sizeof: Any
    byref: Any
    wstring_at: Any


_WIN32_PROCESS_API: _Win32ProcessApi | None = None
_WIN32_SECURITY_API: _Win32SecurityApi | None = None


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


def _load_win32_security_api() -> _Win32SecurityApi:  # pragma: no cover - Windows Win32 DLL loader
    global _WIN32_SECURITY_API
    if _WIN32_SECURITY_API is not None:
        return _WIN32_SECURITY_API
    import ctypes

    c_int, c_u32, c_vp, c_wp = ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_wchar_p
    p_int, p_u32, p_vp = ctypes.POINTER(c_int), ctypes.POINTER(c_u32), ctypes.POINTER(c_vp)

    def _bind(dll: Any, name: str, argtypes: list[Any], restype: Any) -> Any:
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = argtypes, restype
        return fn

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    api = _Win32SecurityApi(
        get_current_process=_bind(k32, "GetCurrentProcess", [], c_vp),
        open_process_token=_bind(adv, "OpenProcessToken", [c_vp, c_u32, p_vp], c_int),
        get_token_information=_bind(adv, "GetTokenInformation", [c_vp, c_u32, c_vp, c_u32, p_u32], c_int),
        convert_sid_to_string_sid=_bind(adv, "ConvertSidToStringSidW", [c_vp, p_vp], c_int),
        convert_string_sd_to_sd=_bind(adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [c_wp, c_u32, p_vp, p_u32], c_int),
        get_sd_dacl=_bind(adv, "GetSecurityDescriptorDacl", [c_vp, p_int, p_vp, p_int], c_int),
        get_named_security_info=_bind(adv, "GetNamedSecurityInfoW", [c_wp, c_u32, c_u32, p_vp, p_vp, p_vp, p_vp, p_vp], c_u32),
        set_named_security_info=_bind(adv, "SetNamedSecurityInfoW", [c_wp, c_u32, c_u32, c_vp, c_vp, c_vp, c_vp], c_u32),
        close_handle=_bind(k32, "CloseHandle", [c_vp], c_int),
        local_free=_bind(k32, "LocalFree", [c_vp], c_vp),
        get_last_error=ctypes.get_last_error,
        set_last_error=ctypes.set_last_error,
        c_int=c_int,
        c_uint32=c_u32,
        c_void_p=c_vp,
        create_string_buffer=ctypes.create_string_buffer,
        sizeof=ctypes.sizeof,
        byref=ctypes.byref,
        wstring_at=ctypes.wstring_at,
    )
    _WIN32_SECURITY_API = api
    return api


def _is_valid_win32_sid(sid: str) -> bool:
    return bool(
        sid
        and sid.startswith("S-")
        and all(ch.isdigit() or ch == "-" for ch in sid[2:])
    )


def _win32_sid_ptr_to_string(api: _Win32SecurityApi, sid_ptr: int) -> str:
    str_ptr = api.c_void_p(0)
    api.set_last_error(0)
    if not api.convert_sid_to_string_sid(sid_ptr, api.byref(str_ptr)):
        err = int(api.get_last_error())
        raise OSError(errno.EACCES, f"ConvertSidToStringSidW failed (winerror={err})")
    try:
        if not str_ptr.value:
            raise OSError(errno.EINVAL, "ConvertSidToStringSidW returned NULL")
        return str(api.wstring_at(str_ptr.value))
    finally:
        if str_ptr.value:
            api.local_free(str_ptr.value)


def _win32_read_token_sid(
    api: _Win32SecurityApi, token_handle: int, info_class: int
) -> str | None:
    needed = api.c_uint32(0)
    api.set_last_error(0)
    ok = api.get_token_information(token_handle, info_class, None, 0, api.byref(needed))
    err = int(api.get_last_error())
    ptr_size = int(api.sizeof(api.c_void_p))
    if (not ok and err != _ERROR_INSUFFICIENT_BUFFER) or int(needed.value) < ptr_size:
        return None
    buf = api.create_string_buffer(int(needed.value))
    api.set_last_error(0)
    if not api.get_token_information(
        token_handle, info_class, buf, int(needed.value), api.byref(needed)
    ):
        return None
    sid_ptr = api.c_void_p.from_buffer(buf).value
    if not sid_ptr:
        return None
    return _win32_sid_ptr_to_string(api, sid_ptr)


def _win32_current_user_sids() -> tuple[str, frozenset[str]]:
    """Return ``(primary_user_sid, valid_owner_sids)`` for the current Windows process token."""
    api = _load_win32_security_api()
    token_h = api.c_void_p(0)
    api.set_last_error(0)
    if not api.open_process_token(api.get_current_process(), _TOKEN_QUERY, api.byref(token_h)):
        err = int(api.get_last_error())
        raise OSError(errno.EACCES, f"OpenProcessToken failed (winerror={err})")
    try:
        user_sid = _win32_read_token_sid(api, token_h.value, _TOKEN_USER)
        if not user_sid or not _is_valid_win32_sid(user_sid):
            raise OSError(errno.EINVAL, f"invalid current user SID: {user_sid!r}")
        owner_sid = _win32_read_token_sid(api, token_h.value, _TOKEN_OWNER)
        valid = {user_sid}
        if owner_sid and _is_valid_win32_sid(owner_sid):
            valid.add(owner_sid)
        return user_sid, frozenset(valid)
    finally:
        if token_h.value:
            api.close_handle(token_h.value)


def _win32_path_owner_sid(path: PathLike) -> str:
    api = _load_win32_security_api()
    owner_psid = api.c_void_p(0)
    sd_ptr = api.c_void_p(0)
    rc = int(
        api.get_named_security_info(
            os.fspath(path),
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION,
            api.byref(owner_psid),
            None,
            None,
            None,
            api.byref(sd_ptr),
        )
    )
    try:
        if rc != 0:
            if rc == _ERROR_ACCESS_DENIED:
                raise PermissionError(errno.EACCES, f"GetNamedSecurityInfoW denied (winerror={rc})", os.fspath(path))
            raise OSError(errno.EACCES, f"GetNamedSecurityInfoW failed (winerror={rc})", os.fspath(path))
        if not owner_psid.value:
            raise OSError(errno.EINVAL, "GetNamedSecurityInfoW returned empty owner SID", os.fspath(path))
        return _win32_sid_ptr_to_string(api, owner_psid.value)
    finally:
        if sd_ptr.value:
            api.local_free(sd_ptr.value)


def is_owned_by_current_user(
    st: os.stat_result,
    *,
    expected_uid: int | None = None,
    path: PathLike | None = None,
) -> bool:
    """Verify file/directory ownership (POSIX ``st_uid``; Windows NTFS owner SID when ``path`` is given).

    On Windows ``os.stat_result`` carries no real owner SID, so omitting ``path`` returns ``True``
    for callers that only hold an ``stat_result``; pass ``path`` for real NTFS owner verification.
    """
    if is_windows():
        if path is None:
            return True
        try:
            owner_sid = _win32_path_owner_sid(path)
            _, valid_sids = _win32_current_user_sids()
        except OSError:
            return False
        return owner_sid.upper() in {s.upper() for s in valid_sids}
    uid = os.getuid() if expected_uid is None else expected_uid
    return st.st_uid == uid


def harden_private_acl(path: PathLike, *, is_dir: bool = False) -> None:
    """Idempotently tighten ``path``'s Windows NTFS DACL to SYSTEM, Administrators, and current user."""
    if not is_windows():
        return
    api = _load_win32_security_api()
    user_sid, _ = _win32_current_user_sids()
    flags = "OICI" if is_dir else ""
    sddl = f"D:P(A;{flags};FA;;;SY)(A;{flags};FA;;;BA)(A;{flags};FA;;;{user_sid})"
    sd_ptr = api.c_void_p(0)
    api.set_last_error(0)
    if not api.convert_string_sd_to_sd(sddl, _SDDL_REVISION_1, api.byref(sd_ptr), None):
        err = int(api.get_last_error())
        raise OSError(errno.EINVAL, f"ConvertStringSecurityDescriptor failed (winerror={err})", os.fspath(path))
    try:
        dacl_present = api.c_int(0)
        dacl_ptr = api.c_void_p(0)
        dacl_defaulted = api.c_int(0)
        if not api.get_sd_dacl(
            sd_ptr.value, api.byref(dacl_present), api.byref(dacl_ptr), api.byref(dacl_defaulted)
        ) or not dacl_present.value or not dacl_ptr.value:
            raise OSError(errno.EINVAL, "failed to extract private DACL from SDDL", os.fspath(path))
        rc = int(
            api.set_named_security_info(
                os.fspath(path),
                _SE_FILE_OBJECT,
                _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
                None,
                None,
                dacl_ptr.value,
                None,
            )
        )
        if rc != 0:
            if rc == _ERROR_ACCESS_DENIED:
                raise PermissionError(errno.EACCES, f"SetNamedSecurityInfoW denied (winerror={rc})", os.fspath(path))
            raise OSError(errno.EACCES, f"SetNamedSecurityInfoW failed (winerror={rc})", os.fspath(path))
    finally:
        if sd_ptr.value:
            api.local_free(sd_ptr.value)


def verify_private_dir(
    path: PathLike,
    *,
    mode: int = 0o700,
    expected_uid: int | None = None,
    tighten: bool = True,
) -> Path:
    """Verify ``path`` is a real non-link directory owned by the current user, optionally tightening permissions."""
    target = Path(path)
    if is_windows():
        st = os.lstat(target)
        if is_reparse_link(st):
            raise OSError(errno.ELOOP, "refusing symlink/reparse directory", str(target))
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a directory", str(target))
        if not is_owned_by_current_user(st, expected_uid=expected_uid, path=target):
            raise PermissionError(errno.EPERM, f"directory not owned by current user: {target}", str(target))
        if tighten:
            harden_private_acl(target, is_dir=True)
        return target

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(str(target), open_flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a directory", str(target))
        uid = os.getuid() if expected_uid is None else expected_uid
        if st.st_uid != uid:
            raise PermissionError(errno.EPERM, f"owner uid={st.st_uid} (expected {uid})", str(target))
        if tighten:
            os.fchmod(fd, mode)
    finally:
        _close_quietly(fd)
    return target


def chmod_private(path: PathLike, mode: int = 0o600, *, is_dir: bool | None = None) -> None:
    """Apply private permissions to ``path`` (POSIX ``chmod``; Windows protected private DACL)."""
    if is_windows():
        st = os.lstat(path)
        if is_reparse_link(st):
            raise OSError(errno.ELOOP, "refusing symlink/reparse path", os.fspath(path))
        if not is_owned_by_current_user(st, path=path):
            raise PermissionError(errno.EPERM, f"path not owned by current user: {path}", os.fspath(path))
        eff_is_dir = stat.S_ISDIR(st.st_mode) if is_dir is None else bool(is_dir)
        harden_private_acl(path, is_dir=eff_is_dir)
        return
    os.chmod(path, mode)


def fchmod_private(fd: int, mode: int = 0o600) -> None:
    """Apply private POSIX permissions to an open descriptor; safe no-op on Windows."""
    if is_windows():
        return
    os.fchmod(fd, mode)


def mkdir_private(path: PathLike, mode: int = 0o700, *, parents: bool = True, exist_ok: bool = True) -> Path:
    """Create a private directory (POSIX ``chmod``; Windows protected private DACL)."""
    target = Path(path)
    target.mkdir(mode=mode, parents=parents, exist_ok=exist_ok)
    if is_windows():
        return verify_private_dir(target, mode=mode, tighten=True)
    chmod_private(target, mode, is_dir=True)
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
    "harden_private_acl",
    "is_owned_by_current_user",
    "is_reparse_link",
    "is_windows",
    "mkdir_private",
    "pid_is_alive",
    "probe_pid_liveness",
    "verify_private_dir",
]
