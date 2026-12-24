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
import json
import ntpath
import os
from pathlib import Path
import re
import secrets
import selectors
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Collection, Iterator, Mapping, Sequence, Union

from ._vendor.py_zerokit import atomic_io as _zerokit_atomic_io, file_lock as _zerokit_file_lock

PathLike = Union[str, "os.PathLike[str]"]

_SYNCHRONIZE = 0x00100000
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_ERROR_INVALID_HANDLE = 6
_ERROR_NO_MORE_FILES = 18
_ERROR_INVALID_PARAMETER = 87
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x00000102
_WIN32_MAX_PID = 0xFFFFFFFF

_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_CREATE_SUSPENDED = getattr(subprocess, "CREATE_SUSPENDED", 0x00000004)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
_WIN32_INVALID_RESUME_COUNT = 0xFFFFFFFF

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_TOKEN_OWNER = 4
_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SDDL_REVISION_1 = 1
_ERROR_INSUFFICIENT_BUFFER = 122
_ACL_SIZE_INFORMATION = 2
_ACCESS_ALLOWED_ACE_TYPE = 0
_ACCESS_DENIED_ACE_TYPE = 1
_ACCESS_ALLOWED_ACE_SID_OFFSET = 8
_WIN32_PRIVATE_BUILTIN_SIDS = frozenset({"S-1-5-18", "S-1-5-32-544"})

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_CREATE_NEW = 1
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_LOCK_VIOLATION = 33
_ERROR_FILE_EXISTS = 80
_ERROR_ALREADY_EXISTS = 183
_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_WIN_LOCK_PROBE_FULL_LOW = 0xFFFFFFFF
_WIN_LOCK_PROBE_FULL_HIGH = 0xFFFFFFFF
_TH32CS_SNAPPROCESS = 0x00000002
_MAX_PATH = 260
_OSC2_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_AGY_ALLOWED_WIN_EXES = frozenset(
    {"agy", "antigravity", "antigravity-cli", "node", "nodejs", "bun", "deno", "python", "pythonw"}
)
_WIN_CLI_WRAPPER_EXES = frozenset({"node", "nodejs", "bun", "deno"})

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
    terminate_process: Any = None
    get_process_times: Any = None
    c_uint64: Any = None


@dataclass(frozen=True)
class _Win32JobApi:
    create_job_object: Any
    set_information_job_object: Any
    assign_process_to_job_object: Any
    open_process: Any
    close_handle: Any
    get_last_error: Any
    set_last_error: Any
    make_kill_on_close_info: Callable[[], tuple[Any, int]]
    terminate_job_object: Any = None
    query_information_job_object: Any = None
    make_basic_accounting_info: Callable[[], tuple[Any, Any, int]] | None = None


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
    get_acl_information: Any = None
    get_ace: Any = None
    acl_size_info_cls: Any = None
    string_at: Any = None
    create_file: Any = None
    security_attributes_cls: Any = None
    invalid_handle_value: int = -1
    open_osfhandle: Any = None


_WIN32_PROCESS_API: _Win32ProcessApi | None = None
_WIN32_JOB_API: _Win32JobApi | None = None
_WIN32_THREAD_RESUME_API: _Win32ThreadResumeApi | None = None
_WIN32_SECURITY_API: _Win32SecurityApi | None = None
_WIN32_CONSOLE_API: _Win32ConsoleApi | None = None
_WIN32_SNAPSHOT_API: _Win32SnapshotApi | None = None
_WIN32_LOCK_PROBE_API: _Win32LockProbeApi | None = None


@dataclass(frozen=True)
class _Win32ThreadResumeApi:
    create_toolhelp32_snapshot: Any
    thread32_first: Any
    thread32_next: Any
    open_thread: Any
    resume_thread: Any
    close_handle: Any
    make_entry: Callable[[], Any]
    byref: Any
    get_last_error: Any
    set_last_error: Any
    invalid_handle_value: int


@dataclass(frozen=True)
class _Win32LockProbeApi:
    create_file: Any
    lock_file_ex: Any
    unlock_file_ex: Any
    close_handle: Any
    overlapped_cls: Any
    byref: Any
    get_last_error: Any
    set_last_error: Any
    invalid_handle_value: int


@dataclass(frozen=True)
class _Win32ConsoleApi:
    create_file: Any
    get_console_mode: Any
    write_console: Any
    close_handle: Any
    c_uint32: Any
    byref: Any
    invalid_handle_value: int


@dataclass(frozen=True)
class _Win32SnapshotApi:
    create_toolhelp32_snapshot: Any
    process32_first: Any
    process32_next: Any
    close_handle: Any
    make_entry: Callable[[], Any]
    byref: Any
    get_last_error: Any
    set_last_error: Any
    invalid_handle_value: int


def is_windows() -> bool:
    """Return True when running on native Windows (``os.name == 'nt'``)."""
    return os.name == "nt"


def is_wsl_or_posix_host() -> bool:
    """Return True on POSIX hosts (Linux, WSL2, macOS) and False on native Windows."""
    return current_posix_uid() is not None


def host_platform_tag(env: Mapping[str, str] | None = None) -> str:
    """Return normalized host platform tag: ``'windows'``, ``'darwin'``, ``'wsl'``, or ``'linux'``."""
    if is_windows():
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    src_env = os.environ if env is None else env
    if (src_env.get("WSL_DISTRO_NAME") or "").strip() or (src_env.get("WSL_INTEROP") or "").strip():
        return "wsl"
    return "linux" if sys.platform.startswith("linux") else sys.platform


def is_reparse_link(st: os.stat_result) -> bool:
    """Return True if ``st`` represents a POSIX symlink or Windows symlink/junction."""
    if stat.S_ISLNK(st.st_mode):
        return True
    if is_windows():
        return getattr(st, "st_reparse_tag", 0) in _WIN_REPARSE_LINK_TAGS
    return False


def _is_any_reparse_point(st: os.stat_result) -> bool:
    """Return True if ``st`` is a POSIX symlink, Windows symlink/junction, or any NTFS reparse point."""
    if is_reparse_link(st):
        return True
    if is_windows():
        attrs = getattr(st, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        return bool(attrs & reparse_flag)
    return False


def verify_private_regular_file(
    path: PathLike,
    st: os.stat_result | None = None,
    *,
    mode: int = 0o600,
) -> bool:
    """Verify existing ``path`` is a regular, non-reparse private file.

    Raises ``OSError`` if ``path`` is a symlink/reparse point or not a regular file.
    Returns ``True`` iff the file also satisfies current-user ownership and private
    permission requirements (POSIX ``(st_mode & 0o777) == mode``; Windows relies on
    current-user NTFS owner SID + protected inheritable parent DACL rather than ``st_mode``).
    Returns ``False`` when the file is a valid regular file but needs permission
    tightening or atomic rewrite.
    """
    lst = os.lstat(path) if st is None else st
    if _is_any_reparse_point(lst) or not stat.S_ISREG(lst.st_mode):
        raise OSError(errno.ELOOP, "not a regular non-reparse file", os.fspath(path))
    if not is_owned_by_current_user(lst, path=path):
        return False
    if is_windows():
        # Deliberate platform exception: Windows NTFS st_mode exposes only the read-only
        # bit (0o666/0o444) and never equals 0o600; privacy is enforced by the current-user
        # owner SID check above plus protected OICI parent DACL and chmod_private on write.
        return True
    return (lst.st_mode & 0o777) == mode


def _load_win32_security_api() -> _Win32SecurityApi:  # pragma: no cover - Windows Win32 DLL loader
    global _WIN32_SECURITY_API
    if _WIN32_SECURITY_API is not None:
        return _WIN32_SECURITY_API
    import ctypes
    import msvcrt

    c_int, c_u32, c_vp, c_wp = ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_wchar_p
    p_int, p_u32, p_vp = ctypes.POINTER(c_int), ctypes.POINTER(c_u32), ctypes.POINTER(c_vp)

    class _Win32AclSizeInfo(ctypes.Structure):
        _fields_ = [
            ("AceCount", c_u32),
            ("AclBytesInUse", c_u32),
            ("AclBytesFree", c_u32),
        ]

    class _Win32SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", c_u32),
            ("lpSecurityDescriptor", c_vp),
            ("bInheritHandle", c_int),
        ]

    def _bind(dll: Any, name: str, argtypes: list[Any], restype: Any) -> Any:
        fn = getattr(dll, name)
        fn.argtypes, fn.restype = argtypes, restype
        return fn

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    invalid_h = c_vp(-1).value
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
        get_acl_information=_bind(adv, "GetAclInformation", [c_vp, c_vp, c_u32, c_u32], c_int),
        get_ace=_bind(adv, "GetAce", [c_vp, c_u32, p_vp], c_int),
        acl_size_info_cls=_Win32AclSizeInfo,
        string_at=ctypes.string_at,
        create_file=_bind(k32, "CreateFileW", [c_wp, c_u32, c_u32, c_vp, c_u32, c_u32, c_vp], c_vp),
        security_attributes_cls=_Win32SecurityAttributes,
        invalid_handle_value=int(invalid_h if invalid_h is not None else -1),
        open_osfhandle=msvcrt.open_osfhandle,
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


def _win32_is_dacl_private(path: PathLike) -> bool:
    """Read-only Win32 binary ACL privacy check (owner == current user, non-NULL DACL, allowed SIDs only)."""
    try:
        api = _load_win32_security_api()
        _, valid_sids = _win32_current_user_sids()
    except OSError:
        return False
    valid_owner_sids = {s.upper() for s in valid_sids}
    allowed_sids = valid_owner_sids | _WIN32_PRIVATE_BUILTIN_SIDS
    owner_psid = api.c_void_p(0)
    dacl_ptr = api.c_void_p(0)
    sd_ptr = api.c_void_p(0)
    rc = int(
        api.get_named_security_info(
            os.fspath(path),
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            api.byref(owner_psid),
            None,
            api.byref(dacl_ptr),
            None,
            api.byref(sd_ptr),
        )
    )
    try:
        if rc != 0 or not owner_psid.value or not dacl_ptr.value:
            return False
        try:
            owner_sid = _win32_sid_ptr_to_string(api, owner_psid.value)
        except OSError:
            return False
        if owner_sid.upper() not in valid_owner_sids:
            return False
        acl_info = api.acl_size_info_cls()
        if not api.get_acl_information(
            dacl_ptr.value,
            api.byref(acl_info),
            api.sizeof(acl_info),
            _ACL_SIZE_INFORMATION,
        ):
            return False
        for idx in range(int(acl_info.AceCount)):
            ace_ptr = api.c_void_p(0)
            if not api.get_ace(dacl_ptr.value, idx, api.byref(ace_ptr)) or not ace_ptr.value:
                return False
            hdr = api.string_at(ace_ptr.value, 4)
            if len(hdr) != 4:
                return False
            ace_type, _ace_flags, ace_size = struct.unpack("<BBH", hdr)
            if ace_type == _ACCESS_DENIED_ACE_TYPE:
                continue
            if ace_type != _ACCESS_ALLOWED_ACE_TYPE or ace_size <= _ACCESS_ALLOWED_ACE_SID_OFFSET:
                return False
            ace_sid_ptr = int(ace_ptr.value) + _ACCESS_ALLOWED_ACE_SID_OFFSET
            try:
                ace_sid = _win32_sid_ptr_to_string(api, ace_sid_ptr)
            except OSError:
                return False
            if ace_sid.upper() not in allowed_sids:
                return False
        return True
    finally:
        if sd_ptr.value:
            api.local_free(sd_ptr.value)


def is_private_path(path: PathLike, *, expected_uid: int | None = None) -> bool:
    """Read-only check that ``path`` is a non-link path restricted to the current user (never mutates ACL/mode)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if is_reparse_link(st):
        return False
    if is_windows():
        return _win32_is_dacl_private(path)
    uid = os.getuid() if expected_uid is None else expected_uid
    return st.st_uid == uid and (st.st_mode & 0o077) == 0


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


def _win32_private_sddl(user_sid: str, *, is_dir: bool = False) -> str:
    flags = "OICI" if is_dir else ""
    return f"D:P(A;{flags};FA;;;SY)(A;{flags};FA;;;BA)(A;{flags};FA;;;{user_sid})"


def _win32_create_private_file_fd(path: PathLike) -> int:
    """Create a new exclusive Windows file with a protected private DACL at creation time."""
    path_str = os.fspath(path)
    api = _load_win32_security_api()
    user_sid, _ = _win32_current_user_sids()
    sddl = _win32_private_sddl(user_sid, is_dir=False)
    sd_ptr = api.c_void_p(0)
    api.set_last_error(0)
    if (
        not api.convert_string_sd_to_sd(sddl, _SDDL_REVISION_1, api.byref(sd_ptr), None)
        or not sd_ptr.value
    ):
        err = int(api.get_last_error())
        raise OSError(
            errno.EINVAL,
            f"ConvertStringSecurityDescriptor failed (winerror={err})",
            path_str,
        )
    try:
        sa = api.security_attributes_cls()
        sa.nLength = api.sizeof(sa)
        sa.lpSecurityDescriptor = sd_ptr.value
        sa.bInheritHandle = 0
        api.set_last_error(0)
        handle = api.create_file(
            path_str,
            _GENERIC_WRITE,
            0,
            api.byref(sa),
            _CREATE_NEW,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        err = int(api.get_last_error())
    finally:
        api.local_free(sd_ptr.value)
    if not handle or int(handle) in (-1, api.invalid_handle_value):
        if err in (_ERROR_FILE_EXISTS, _ERROR_ALREADY_EXISTS):
            raise FileExistsError(errno.EEXIST, f"file already exists (winerror={err})", path_str)
        if err == _ERROR_ACCESS_DENIED:
            raise PermissionError(errno.EACCES, f"CreateFileW denied (winerror={err})", path_str)
        if err in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
            raise FileNotFoundError(errno.ENOENT, f"CreateFileW path not found (winerror={err})", path_str)
        raise OSError(errno.EIO, f"CreateFileW failed (winerror={err})", path_str)
    try:
        return int(api.open_osfhandle(int(handle), os.O_WRONLY | getattr(os, "O_BINARY", 0)))
    except BaseException:
        try:
            api.close_handle(handle)
        finally:
            try:
                os.unlink(path_str)
            except OSError:
                pass
        raise


def create_private_exclusive_fd(path: PathLike, mode: int = 0o600) -> int:
    """Exclusively create a new private writable file and return its non-inheritable fd.

    On Windows, creates the file via ``CreateFileW(CREATE_NEW, dwShareMode=0)`` with a
    protected private ``SECURITY_ATTRIBUTES`` DACL (current user, SYSTEM, Administrators)
    so the file is private from creation—even inside a wide-permission inheritable parent
    directory—with zero pre-ACL exposure window.

    On POSIX, opens exclusively with ``O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC``
    and applies ``os.fchmod(fd, mode)`` before returning.
    """
    if isinstance(mode, bool) or not isinstance(mode, int) or mode < 0 or mode > 0o777:
        raise ValueError(f"mode must be an integer between 0o000 and 0o777, got {mode!r}")
    path_str = os.fspath(path)
    if is_windows():
        return _win32_create_private_file_fd(path_str)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(path_str, flags, 0o600)
    try:
        os.set_inheritable(fd, False)
        os.fchmod(fd, mode)
    except BaseException:
        _close_quietly(fd)
        try:
            os.unlink(path_str)
        except OSError:
            pass
        raise
    return fd


def harden_private_acl(path: PathLike, *, is_dir: bool = False) -> None:
    """Idempotently tighten ``path``'s Windows NTFS DACL to SYSTEM, Administrators, and current user."""
    if not is_windows():
        return
    api = _load_win32_security_api()
    user_sid, _ = _win32_current_user_sids()
    sddl = _win32_private_sddl(user_sid, is_dir=is_dir)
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


def fchmod_private(fd: int, mode: int = 0o600, *, path: PathLike | None = None) -> None:
    """Apply private permissions to an open file (POSIX ``fchmod``; Windows protected DACL when ``path`` is given)."""
    if is_windows():
        if path is not None:
            chmod_private(path, mode, is_dir=False)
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


def replace_file(src: PathLike, dst: PathLike) -> None:
    """Atomically replace ``dst`` with ``src`` (retrying transient Windows sharing conflicts)."""
    src_str = os.fspath(src)
    dst_str = os.fspath(dst)
    if is_windows():
        _zerokit_atomic_io._replace_with_windows_retry(src_str, dst_str)
        return
    os.replace(src_str, dst_str)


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


def atomic_write_private_bytes(
    path: PathLike,
    data: Union[bytes, bytearray, memoryview],
    *,
    mode: int = 0o600,
    ensure_parent: bool = False,
    dir_sync: bool = True,
) -> None:
    """Atomically write ``data`` to ``path``, ensuring private permissions from creation before writing bytes.

    On POSIX, creates an exclusive same-directory temp file via ``create_private_exclusive_fd``
    (``O_CREAT | O_EXCL`` + ``os.fchmod(fd, mode)``), loops until all bytes are written, calls
    ``fsync``, atomically replaces ``path`` via ``replace_file``, and optionally ``fsync``s the
    parent directory.

    On Windows, creates the exclusive same-directory temp file via ``create_private_exclusive_fd``
    (``CreateFileW(CREATE_NEW, dwShareMode=0)`` with a protected private ``SECURITY_ATTRIBUTES``
    DACL) so the file is private from creation—even inside a wide-permission external parent
    directory without mutating the parent—then writes all bytes, calls ``fsync``, closes the
    handle, and replaces via ``replace_file`` (with bounded transient sharing-conflict retries).
    """
    if isinstance(mode, bool) or not isinstance(mode, int) or mode < 0 or mode > 0o777:
        raise ValueError(f"mode must be an integer between 0o000 and 0o777, got {mode!r}")

    target_str = os.fspath(path)
    if not isinstance(target_str, str):
        raise TypeError(f"path must be str or os.PathLike[str], got {type(target_str).__name__}")

    try:
        st = os.lstat(target_str)
    except FileNotFoundError:
        st = None
    if st is not None:
        if is_reparse_link(st):
            raise _zerokit_atomic_io.UnsafeTargetError(
                errno.ELOOP,
                f"Refusing to overwrite symlink target: {target_str}",
                target_str,
            )
        if not stat.S_ISREG(st.st_mode):
            err = errno.EISDIR if stat.S_ISDIR(st.st_mode) else errno.EINVAL
            raise _zerokit_atomic_io.UnsafeTargetError(
                err,
                f"Refusing to overwrite non-regular file target: {target_str}",
                target_str,
            )

    base_name = os.path.basename(target_str)
    if base_name in ("", ".", ".."):
        raise _zerokit_atomic_io.UnsafeTargetError(
            errno.EISDIR,
            f"Target path does not name a regular file: {target_str}",
            target_str,
        )

    parent_dir = os.path.dirname(target_str) or "."
    if ensure_parent and not os.path.exists(parent_dir):
        mkdir_private(parent_dir, 0o700, parents=True, exist_ok=True)

    win = is_windows()
    dir_fd = -1
    if dir_sync and not win:
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            dir_fd = os.open(parent_dir, dir_flags)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED_DIR_SYNC_ERRNOS:
                raise

    primary_exc = False
    try:
        with memoryview(data).cast("B") as view:
            tmp_name = f".{base_name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
            tmp_path = os.path.join(parent_dir, tmp_name)
            fd = create_private_exclusive_fd(tmp_path, mode=mode)
            published = False
            try:
                written = 0
                total = len(view)
                while written < total:
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError(errno.EIO, "short write returned 0 bytes", tmp_path)
                    written += n
                os.fsync(fd)
                fd_to_close = fd
                fd = -1
                os.close(fd_to_close)
                replace_file(tmp_path, target_str)
                published = True
            finally:
                if fd >= 0:
                    _close_quietly(fd)
                if not published:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

        if dir_fd >= 0:
            try:
                os.fsync(dir_fd)
            except OSError as exc:
                if exc.errno not in _UNSUPPORTED_DIR_SYNC_ERRNOS:
                    raise _zerokit_atomic_io.DirectorySyncError(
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
                _close_quietly(dir_fd)
            else:
                os.close(dir_fd)


def _is_windows_transient_open_perm_error(exc: PermissionError) -> bool:
    winerr = getattr(exc, "winerror", None)
    if winerr is not None:
        return winerr in _zerokit_atomic_io._WIN_REPLACE_RETRY_WINERRORS
    # CPython os.open() on Windows wraps CRT _wopen(), which maps Win32 ERROR_ACCESS_DENIED (5)
    # and ERROR_SHARING_VIOLATION (32) to EACCES (13) with winerror=None.
    return exc.errno == errno.EACCES


def open_readonly_file(path: PathLike, flags: int) -> int:
    """Open ``path`` for reading, retrying transient Windows sharing conflicts (WinError 5/32 / CRT EACCES)."""
    path_str = os.fspath(path)
    if not is_windows():
        return os.open(path_str, flags)
    for delay in _zerokit_atomic_io._WIN_REPLACE_RETRY_DELAYS:
        try:
            return os.open(path_str, flags)
        except PermissionError as exc:
            if not _is_windows_transient_open_perm_error(exc):
                raise
            time.sleep(delay)
    return os.open(path_str, flags)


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

    terminate_proc = kernel32.TerminateProcess
    terminate_proc.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    terminate_proc.restype = ctypes.c_int

    p_u64 = ctypes.POINTER(ctypes.c_uint64)
    get_proc_times = kernel32.GetProcessTimes
    get_proc_times.argtypes = [ctypes.c_void_p, p_u64, p_u64, p_u64, p_u64]
    get_proc_times.restype = ctypes.c_int

    api = _Win32ProcessApi(
        open_process=open_process,
        get_exit_code_process=get_exit_code,
        wait_for_single_object=wait_single,
        close_handle=close_handle,
        get_last_error=ctypes.get_last_error,
        set_last_error=ctypes.set_last_error,
        c_uint32=ctypes.c_uint32,
        byref=ctypes.byref,
        terminate_process=terminate_proc,
        get_process_times=get_proc_times,
        c_uint64=ctypes.c_uint64,
    )
    _WIN32_PROCESS_API = api
    return api


def _build_job_limit_structs(size_t_type: Any) -> tuple[type[Any], type[Any], type[Any]]:
    """Build Win32 ``JOBOBJECT_*_LIMIT_INFORMATION`` ``ctypes.Structure`` types for ``size_t_type``."""
    import ctypes

    c_u32, c_u64, c_i64 = ctypes.c_uint32, ctypes.c_uint64, ctypes.c_int64

    class _JobBasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", c_i64),
            ("PerJobUserTimeLimit", c_i64),
            ("LimitFlags", c_u32),
            ("MinimumWorkingSetSize", size_t_type),
            ("MaximumWorkingSetSize", size_t_type),
            ("ActiveProcessLimit", c_u32),
            ("Affinity", size_t_type),
            ("PriorityClass", c_u32),
            ("SchedulingClass", c_u32),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", c_u64),
            ("WriteOperationCount", c_u64),
            ("OtherOperationCount", c_u64),
            ("ReadTransferCount", c_u64),
            ("WriteTransferCount", c_u64),
            ("OtherTransferCount", c_u64),
        ]

    class _JobExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobBasicLimitInfo),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", size_t_type),
            ("JobMemoryLimit", size_t_type),
            ("PeakProcessMemoryUsed", size_t_type),
            ("PeakJobMemoryUsed", size_t_type),
        ]

    return _JobBasicLimitInfo, _IoCounters, _JobExtendedLimitInfo


def _build_job_accounting_struct() -> type[Any]:
    """Build fixed 48-byte Win32 ``JOBOBJECT_BASIC_ACCOUNTING_INFORMATION`` ``ctypes.Structure``."""
    import ctypes

    c_u32, c_i64 = ctypes.c_uint32, ctypes.c_int64

    class _JobBasicAccountingInfo(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", c_i64),
            ("TotalKernelTime", c_i64),
            ("ThisPeriodTotalUserTime", c_i64),
            ("ThisPeriodTotalKernelTime", c_i64),
            ("TotalPageFaultCount", c_u32),
            ("TotalProcesses", c_u32),
            ("ActiveProcesses", c_u32),
            ("TotalTerminatedProcesses", c_u32),
        ]

    return _JobBasicAccountingInfo


def _load_win32_job_api() -> _Win32JobApi:  # pragma: no cover - Windows Win32 DLL loader
    global _WIN32_JOB_API
    if _WIN32_JOB_API is not None:
        return _WIN32_JOB_API
    import ctypes

    c_int, c_u32, c_vp, c_wp = ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_wchar_p
    p_u32 = ctypes.POINTER(c_u32)
    _, _, _JobExtendedLimitInfo = _build_job_limit_structs(ctypes.c_size_t)
    _JobBasicAccountingInfo = _build_job_accounting_struct()

    def _make_kill_on_close_info() -> tuple[Any, int]:
        info = _JobExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        return ctypes.byref(info), ctypes.sizeof(info)

    def _make_basic_accounting_info() -> tuple[Any, Any, int]:
        info = _JobBasicAccountingInfo()
        return info, ctypes.byref(info), ctypes.sizeof(info)

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def _bind(name: str, argtypes: list[Any], restype: Any) -> Any:
        fn = getattr(k32, name)
        fn.argtypes, fn.restype = argtypes, restype
        return fn

    api = _Win32JobApi(
        create_job_object=_bind("CreateJobObjectW", [c_vp, c_wp], c_vp),
        set_information_job_object=_bind("SetInformationJobObject", [c_vp, c_int, c_vp, c_u32], c_int),
        assign_process_to_job_object=_bind("AssignProcessToJobObject", [c_vp, c_vp], c_int),
        open_process=_bind("OpenProcess", [c_u32, c_int, c_u32], c_vp),
        close_handle=_bind("CloseHandle", [c_vp], c_int),
        get_last_error=ctypes.get_last_error,
        set_last_error=ctypes.set_last_error,
        make_kill_on_close_info=_make_kill_on_close_info,
        terminate_job_object=_bind("TerminateJobObject", [c_vp, c_u32], c_int),
        query_information_job_object=_bind(
            "QueryInformationJobObject", [c_vp, c_int, c_vp, c_u32, p_u32], c_int
        ),
        make_basic_accounting_info=_make_basic_accounting_info,
    )
    _WIN32_JOB_API = api
    return api


class Win32JobObject:
    """Thin RAII wrapper around a Win32 Job Object configured with ``KILL_ON_JOB_CLOSE``."""

    def __init__(self, handle: int, api: _Win32JobApi) -> None:
        self._handle: int | None = int(handle)
        self._api = api
        self._lock = threading.Lock()

    @classmethod
    def create_kill_on_close(cls) -> Win32JobObject | None:
        """Create a ``KILL_ON_JOB_CLOSE`` Job Object on Windows (returns ``None`` on POSIX)."""
        if not is_windows():
            return None
        api = _load_win32_job_api()
        api.set_last_error(0)
        h_job = api.create_job_object(None, None)
        if not h_job:
            err = int(api.get_last_error())
            raise OSError(errno.EPERM, f"CreateJobObjectW failed (winerror={err})")
        try:
            info_ref, info_size = api.make_kill_on_close_info()
            api.set_last_error(0)
            ok = api.set_information_job_object(
                h_job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, info_ref, info_size
            )
            if not ok:
                err = int(api.get_last_error())
                raise OSError(errno.EPERM, f"SetInformationJobObject failed (winerror={err})")
        except BaseException:
            api.close_handle(h_job)
            raise
        return cls(h_job, api)

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._handle is None

    def assign_process(self, proc_or_pid: Any) -> tuple[bool, str]:
        """Bind a subprocess (or PID) to this Job Object; returns ``(ok, error_detail)``."""
        with self._lock:
            if self._handle is None:
                return False, "job object is closed"
            raw_handle = getattr(proc_or_pid, "_handle", None)
            opened_handle: int | None = None
            if isinstance(raw_handle, int) and raw_handle > 0:
                proc_handle = raw_handle
            else:
                pid = int(getattr(proc_or_pid, "pid", proc_or_pid) or 0)
                if pid <= 0 or pid > _WIN32_MAX_PID:
                    return False, f"invalid process pid {pid!r}"
                self._api.set_last_error(0)
                opened = self._api.open_process(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, 0, pid)
                if not opened:
                    err = int(self._api.get_last_error())
                    return False, f"OpenProcess failed (winerror={err})"
                opened_handle = int(opened)
                proc_handle = opened_handle
            try:
                self._api.set_last_error(0)
                if not self._api.assign_process_to_job_object(self._handle, proc_handle):
                    err = int(self._api.get_last_error())
                    return False, f"AssignProcessToJobObject failed (winerror={err})"
                return True, ""
            finally:
                if opened_handle is not None:
                    self._api.close_handle(opened_handle)

    def terminate(self, exit_code: int = 1) -> bool:
        """Terminate all processes currently associated with this Job Object."""
        with self._lock:
            h = self._handle
            if h is None:
                return False
            fn = self._api.terminate_job_object
            if fn is None:
                return False
            self._api.set_last_error(0)
            return bool(fn(h, int(exit_code)))

    def active_process_count(self) -> int | None:
        """Return ``ActiveProcesses`` via ``JobObjectBasicAccountingInformation``, or ``None`` if unavailable."""
        with self._lock:
            h = self._handle
            if h is None:
                return 0
            qfn = self._api.query_information_job_object
            mk = self._api.make_basic_accounting_info
            if qfn is None or mk is None:
                return None
            info, info_ref, info_size = mk()
            self._api.set_last_error(0)
            if not qfn(h, _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION, info_ref, info_size, None):
                return None
            return int(getattr(info, "ActiveProcesses", 0))

    def close(self) -> None:
        """Idempotently close the Job Object handle (terminating all assigned processes)."""
        with self._lock:
            h, self._handle = self._handle, None
        if h is not None:
            try:
                self._api.close_handle(h)
            except Exception:  # pragma: no cover - defensive handle close
                pass


def posix_process_group_alive(pgid: int) -> bool:
    """Return True iff POSIX process group ``pgid`` still has at least one live process."""
    if pgid <= 0 or is_windows():
        return False
    killpg = getattr(os, "killpg", None)
    if killpg is None:  # pragma: no cover - defensive non-POSIX guard
        return False
    try:
        killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - OS permission edge for process group probe
        return True


def process_tree_eof_grace_sec() -> float:
    """Grace period after closing stdin before escalating termination (0.3s POSIX; 0.5s Windows)."""
    return 0.5 if is_windows() else 0.3


def needs_socket_read_abort_poll() -> bool:
    """Return True on platforms where ``socket.shutdown(SHUT_RDWR)`` does not wake a blocking recv()."""
    return is_windows()


class ChildProcessTree:
    """Cross-platform managed subprocess tree (POSIX process group; Windows Job Object)."""

    def __init__(
        self,
        proc: subprocess.Popen[Any],
        *,
        job: Win32JobObject | None = None,
        close_stdin_fn: Callable[[], bool] | None = None,
    ) -> None:
        self.proc = proc
        self._job = job
        self.close_stdin_fn = close_stdin_fn
        self._closed = False

    @property
    def pid(self) -> int:
        return int(getattr(self.proc, "pid", 0) or 0)

    @property
    def job(self) -> Win32JobObject | None:
        return self._job

    def is_alive(self) -> bool:
        """Return True when the root process or any descendant in the managed tree is still alive."""
        if self.proc.poll() is None:
            return True
        if is_windows():
            if self._job is not None and not self._job.closed:
                cnt = self._job.active_process_count()
                if cnt is not None:
                    return cnt > 0
            return False
        return posix_process_group_alive(self.pid)

    def interrupt(self) -> bool:
        """Send graceful interrupt to the tree (POSIX ``SIGINT``; no-op returning ``False`` on Windows)."""
        if is_windows():
            return False
        pgid = self.pid
        if pgid <= 0:
            return False
        try:
            os.killpg(pgid, signal.SIGINT)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def terminate(self, *, hard: bool = False) -> None:
        """Terminate the process tree (POSIX ``killpg`` SIGTERM/SIGKILL; Windows ``TerminateJobObject``)."""
        if is_windows():
            killed = False
            if self._job is not None and not self._job.closed:
                killed = self._job.terminate(1)
            if not killed and self.proc.poll() is None:
                try:
                    if hard:
                        self.proc.kill()
                    else:
                        self.proc.terminate()
                except OSError:
                    pass
            return
        pgid = self.pid
        if pgid <= 0:
            return
        sig = getattr(signal, "SIGKILL", signal.SIGTERM) if hard else signal.SIGTERM
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def close(self) -> None:
        """Idempotently release OS tree resources (closes Windows Job Object handle)."""
        self._closed = True
        if self._job is not None:
            self._job.close()


def is_process_tree_alive(target: Any) -> bool:
    """Return True if a ``ChildProcessTree``, ``Popen``, or PGID/PID still has live processes."""
    if isinstance(target, ChildProcessTree):
        return target.is_alive()
    if isinstance(target, int):
        if target <= 0:
            return False
        return pid_is_alive(target) if is_windows() else posix_process_group_alive(target)
    poll = getattr(target, "poll", None)
    if callable(poll) and poll() is None:
        return True
    pid = int(getattr(target, "pid", 0) or 0)
    if pid <= 0:
        return False
    return pid_is_alive(pid) if is_windows() else posix_process_group_alive(pid)


def _build_thread_entry32_struct() -> type[Any]:
    """Build fixed 28-byte Win32 ``THREADENTRY32`` ``ctypes.Structure``."""
    import ctypes

    c_u32, c_i32 = ctypes.c_uint32, ctypes.c_int32

    class _ThreadEntry32(ctypes.Structure):
        _fields_ = [
            ("dwSize", c_u32),
            ("cntUsage", c_u32),
            ("th32ThreadID", c_u32),
            ("th32OwnerProcessID", c_u32),
            ("tpBasePri", c_i32),
            ("tpDeltaPri", c_i32),
            ("dwFlags", c_u32),
        ]

    return _ThreadEntry32


def _load_win32_thread_resume_api() -> _Win32ThreadResumeApi:  # pragma: no cover - Windows Win32 DLL loader
    global _WIN32_THREAD_RESUME_API
    if _WIN32_THREAD_RESUME_API is not None:
        return _WIN32_THREAD_RESUME_API
    import ctypes

    c_int, c_u32, c_vp = ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p
    _ThreadEntry32 = _build_thread_entry32_struct()

    def _make_entry() -> Any:
        entry = _ThreadEntry32()
        entry.dwSize = ctypes.sizeof(_ThreadEntry32)
        return entry

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def _bind(name: str, argtypes: list[Any], restype: Any) -> Any:
        fn = getattr(k32, name)
        fn.argtypes, fn.restype = argtypes, restype
        return fn

    invalid_h = c_vp(-1).value
    api = _Win32ThreadResumeApi(
        create_toolhelp32_snapshot=_bind("CreateToolhelp32Snapshot", [c_u32, c_u32], c_vp),
        thread32_first=_bind("Thread32First", [c_vp, c_vp], c_int),
        thread32_next=_bind("Thread32Next", [c_vp, c_vp], c_int),
        open_thread=_bind("OpenThread", [c_u32, c_int, c_u32], c_vp),
        resume_thread=_bind("ResumeThread", [c_vp], c_u32),
        close_handle=_bind("CloseHandle", [c_vp], c_int),
        make_entry=_make_entry,
        byref=ctypes.byref,
        get_last_error=ctypes.get_last_error,
        set_last_error=ctypes.set_last_error,
        invalid_handle_value=int(invalid_h if invalid_h is not None else -1),
    )
    _WIN32_THREAD_RESUME_API = api
    return api


def _resume_windows_process_threads(pid: int) -> tuple[bool, str]:
    """Resume initial suspended thread(s) of Windows process ``pid`` via Toolhelp32."""
    if pid <= 0 or pid > _WIN32_MAX_PID:
        return False, f"invalid process pid {pid!r}"
    api = _load_win32_thread_resume_api()
    api.set_last_error(0)
    snap = api.create_toolhelp32_snapshot(_TH32CS_SNAPTHREAD, 0)
    if not snap or int(snap) in (-1, api.invalid_handle_value):
        err = int(api.get_last_error())
        return False, f"CreateToolhelp32Snapshot(THREAD) failed (winerror={err})"
    resumed = 0
    last_detail = ""
    try:
        entry = api.make_entry()
        ok = api.thread32_first(snap, api.byref(entry))
        while ok:
            owner_pid = int(getattr(entry, "th32OwnerProcessID", 0) or 0)
            tid = int(getattr(entry, "th32ThreadID", 0) or 0)
            if owner_pid == pid and tid > 0:
                api.set_last_error(0)
                h_th = api.open_thread(_THREAD_SUSPEND_RESUME, 0, tid)
                if not h_th:
                    err = int(api.get_last_error())
                    last_detail = f"OpenThread({tid}) failed (winerror={err})"
                else:
                    try:
                        api.set_last_error(0)
                        prev_count = int(api.resume_thread(h_th))
                        if prev_count == _WIN32_INVALID_RESUME_COUNT or prev_count < 0:
                            err = int(api.get_last_error())
                            last_detail = f"ResumeThread({tid}) failed (winerror={err})"
                        elif prev_count != 1:
                            last_detail = (
                                f"ResumeThread({tid}) returned unexpected suspend count {prev_count}"
                            )
                        else:
                            resumed += 1
                    finally:
                        try:
                            api.close_handle(h_th)
                        except Exception:  # pragma: no cover - defensive handle close
                            pass
            ok = api.thread32_next(snap, api.byref(entry))
    finally:
        try:
            api.close_handle(snap)
        except Exception:  # pragma: no cover - defensive handle close
            pass
    if resumed > 0 and not last_detail:
        return True, ""
    return False, last_detail or f"no suspended threads found for pid {pid}"


def _cleanup_failed_spawn(
    proc: subprocess.Popen[Any] | None,
    job: Win32JobObject,
) -> None:
    """Best-effort teardown of child process, pipes, and Job Object on failed spawn."""
    if not job.closed:
        try:
            job.terminate(1)
        except Exception:  # pragma: no cover - defensive teardown
            pass
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:  # pragma: no cover - defensive teardown
            pass
        try:
            proc.wait(timeout=1.0)
        except Exception:  # pragma: no cover - defensive teardown
            pass
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:  # pragma: no cover - defensive teardown
                    pass
    try:
        job.close()
    except Exception:  # pragma: no cover - defensive teardown
        pass


def spawn_process_tree(
    cmd: Sequence[str],
    *,
    popen_fn: Callable[..., subprocess.Popen[Any]] | None = None,
    **popen_kwargs: Any,
) -> ChildProcessTree:
    """Spawn a subprocess inside an isolated process tree (POSIX session; Windows Job Object).

    Forwards ``popen_fn`` so unit tests patching ``subprocess.Popen`` stay compatible.
    On Windows, creates a ``KILL_ON_JOB_CLOSE`` Job Object before launch, applies
    ``hidden_subprocess_kwargs()`` (``CREATE_NO_WINDOW``), spawns suspended with
    ``CREATE_SUSPENDED`` when using ``subprocess.Popen``, binds the child to the Job before
    resuming its initial thread via Toolhelp32 (closing the pre-Job descendant escape window),
    and cleans up child/pipes/Job completely on any failure or exception.
    """
    eff_popen = subprocess.Popen if popen_fn is None else popen_fn
    kwargs = dict(popen_kwargs)
    if not is_windows():
        kwargs.setdefault("start_new_session", True)
        proc = eff_popen(list(cmd), **kwargs)
        return ChildProcessTree(proc, job=None)

    kwargs.pop("start_new_session", None)
    hidden = hidden_subprocess_kwargs()
    if "creationflags" in hidden:
        kwargs["creationflags"] = int(kwargs.get("creationflags", 0)) | int(hidden["creationflags"])

    use_suspended = eff_popen is subprocess.Popen
    if use_suspended:
        kwargs["creationflags"] = int(kwargs.get("creationflags", 0)) | int(_CREATE_SUSPENDED)

    job = Win32JobObject.create_kill_on_close()
    if job is None:  # pragma: no cover - defensive when is_windows() is True
        raise OSError(errno.EPERM, "Win32 Job Object unavailable for process tree isolation")

    proc: subprocess.Popen[Any] | None = None
    handed_off = False
    try:
        proc = eff_popen(list(cmd), **kwargs)
        ok, detail = job.assign_process(proc)
        if not ok:
            raise OSError(errno.EPERM, f"failed to assign process to Win32 Job Object: {detail}")
        if use_suspended:
            resumed_ok, resume_detail = _resume_windows_process_threads(
                int(getattr(proc, "pid", 0) or 0)
            )
            if not resumed_ok:
                raise OSError(
                    errno.EPERM,
                    f"failed to resume suspended Windows child after Job bind: {resume_detail}",
                )
        tree = ChildProcessTree(proc, job=job)
        handed_off = True
        return tree
    except BaseException:
        if not handed_off:
            _cleanup_failed_spawn(proc, job)
        raise


class StdinPipeWriteError(OSError):
    """Protocol/OS-level stdin pipe write failure raised by ``StdinPipeWriter``."""


@dataclass
class _StdinWriteReq:
    data: bytes
    track_first_byte: bool
    write_fn: Callable[[int, Any], int] | None = None
    cancelled: bool = False
    first_byte_written: bool = False
    done: bool = False
    outcome: str = ""
    error: OSError | None = None


class StdinPipeWriter:
    """Cross-platform bounded stdin pipe writer.

    - POSIX: uses ``os.set_blocking(fd, False)`` + ``selectors.DefaultSelector`` directly on
      the caller thread (zero extra threads, exact parity with legacy refiner loops).
    - Windows: uses a single-slot daemon writer thread doing raw ``os.write(stdin_fd, ...)``
      (never mixing ``TextIOWrapper`` buffering or cross-thread ``stdin.close()``). When
      ``on_first_write`` is supplied, writes byte 0 alone before 4096-byte chunks so 0-byte
      ``BrokenPipeError`` never triggers ``on_first_write`` and the callback always runs on
      the caller thread.
    """

    def __init__(
        self,
        proc: subprocess.Popen[Any],
        *,
        name: str = "avi-stdin-writer",
        on_poisoned: Callable[[], None] | None = None,
        use_threaded: bool | None = None,
    ) -> None:
        if proc.stdin is None:
            raise ValueError("StdinPipeWriter requires proc.stdin to be a pipe")
        self._proc = proc
        self._stdin_file = proc.stdin
        self.stdin_fd = proc.stdin.fileno()
        self._on_poisoned = on_poisoned
        self._threaded = is_windows() if use_threaded is None else bool(use_threaded)
        self._lock = threading.Lock()
        self._req_cond = threading.Condition(self._lock)
        self._done_cond = threading.Condition(self._lock)
        self._shutdown = False
        self._aborted = False
        self._poisoned = False
        self._first_byte_uncertain = False
        self._stdin_closed = False
        self._current_req: _StdinWriteReq | None = None
        self._thread: threading.Thread | None = None
        if not self._threaded:
            os.set_blocking(self.stdin_fd, False)
        else:
            self._thread = threading.Thread(target=self._worker_loop, name=name, daemon=True)
            self._thread.start()

    @property
    def poisoned(self) -> bool:
        if not self._threaded:
            return False
        with self._lock:
            return self._poisoned

    @property
    def first_byte_uncertain(self) -> bool:
        if not self._threaded:
            return False
        with self._lock:
            return self._first_byte_uncertain

    @property
    def in_flight(self) -> bool:
        if not self._threaded:
            return False
        with self._lock:
            return self._current_req is not None

    def _worker_loop(self) -> None:
        chunk_size = 4096
        while True:
            with self._lock:
                while self._current_req is None and not self._shutdown:
                    self._req_cond.wait()
                if self._current_req is None and self._shutdown:
                    return
                req = self._current_req
                assert req is not None
                if req.cancelled or self._aborted or self._poisoned or self._stdin_closed:
                    req.outcome = "cancelled"
                    req.done = True
                    self._current_req = None
                    self._done_cond.notify_all()
                    if self._shutdown:
                        return
                    continue

            view = memoryview(req.data)
            total = len(req.data)
            sent = 0
            outcome = "ok"
            err_obj: OSError | None = None
            raw_write = os.write if req.write_fn is None else req.write_fn
            should_exit = False
            try:
                while sent < total:
                    with self._lock:
                        if req.cancelled or self._aborted or self._poisoned or self._stdin_closed:
                            outcome = "cancelled"
                            break
                    if sent == 0 and req.track_first_byte:
                        piece = view[0:1]
                    else:
                        end = min(total, sent + chunk_size)
                        piece = view[sent:end]
                    try:
                        n = raw_write(self.stdin_fd, piece)
                    except InterruptedError:
                        continue
                    except BrokenPipeError:
                        outcome = "peer_gone"
                        break
                    except OSError as exc:
                        if self._proc.poll() is not None:
                            outcome = "peer_gone"
                        else:
                            outcome = "error"
                            err_obj = exc
                        break
                    if n == 0:
                        outcome = "peer_gone" if self._proc.poll() is not None else "zero_write"
                        break
                    sent += n
                    if sent > 0 and not req.first_byte_written:
                        with self._lock:
                            req.first_byte_written = True
                            self._done_cond.notify_all()
            except Exception as exc:  # pragma: no cover - defensive writer guard
                outcome = "error"
                err_obj = exc if isinstance(exc, OSError) else OSError(str(exc))
            finally:
                with self._lock:
                    req.outcome = outcome
                    req.error = err_obj
                    req.done = True
                    if self._current_req is req:
                        self._current_req = None
                    self._done_cond.notify_all()
                    should_exit = self._shutdown
            if should_exit:
                return

    def write(
        self,
        data: bytes,
        *,
        deadline: float,
        check_write: Callable[[], None] | None = None,
        on_first_write: Callable[[], None] | None = None,
        on_abort: Callable[[], None] | None = None,
        on_uncertain_write: Callable[[], None] | None = None,
        write_fn: Callable[[int, Any], int] | None = None,
    ) -> bool:
        if not self._threaded:
            return self._write_posix(
                data,
                deadline=deadline,
                check_write=check_write,
                on_first_write=on_first_write,
                write_fn=write_fn,
            )
        return self._write_threaded(
            data,
            deadline=deadline,
            check_write=check_write,
            on_first_write=on_first_write,
            on_abort=on_abort,
            on_uncertain_write=on_uncertain_write,
            write_fn=write_fn,
        )

    def _write_posix(
        self,
        data: bytes,
        *,
        deadline: float,
        check_write: Callable[[], None] | None = None,
        on_first_write: Callable[[], None] | None = None,
        write_fn: Callable[[int, Any], int] | None = None,
    ) -> bool:
        raw_write = os.write if write_fn is None else write_fn
        view = memoryview(data)
        sent = 0
        total = len(data)
        sel = selectors.DefaultSelector()
        with sel:
            try:
                sel.register(self.stdin_fd, selectors.EVENT_WRITE)
            except (OSError, ValueError) as exc:
                if self._proc.poll() is not None:
                    return False
                raise StdinPipeWriteError(f"stdin register failed: {exc}") from None
            while sent < total:
                if check_write is not None:
                    check_write()
                rem = deadline - time.monotonic()
                if rem <= 0:
                    if check_write is not None:
                        check_write()
                    return False
                if self._proc.poll() is not None:
                    return False
                ready = sel.select(timeout=min(0.05, max(0.0, rem)))
                if not ready:
                    continue
                try:
                    n = raw_write(self.stdin_fd, view[sent:])
                except (BlockingIOError, InterruptedError):
                    continue
                except BrokenPipeError:
                    return False
                except OSError as exc:
                    if self._proc.poll() is not None:
                        return False
                    raise StdinPipeWriteError(f"stdin write failed: {exc}") from None
                if n == 0:
                    if self._proc.poll() is not None:
                        return False
                    raise StdinPipeWriteError("stdin write returned 0 bytes")
                if sent == 0 and on_first_write is not None:
                    on_first_write()
                sent += n
        return True

    def _write_threaded(
        self,
        data: bytes,
        *,
        deadline: float,
        check_write: Callable[[], None] | None = None,
        on_first_write: Callable[[], None] | None = None,
        on_abort: Callable[[], None] | None = None,
        on_uncertain_write: Callable[[], None] | None = None,
        write_fn: Callable[[int, Any], int] | None = None,
    ) -> bool:
        if check_write is not None:
            check_write()
        if deadline - time.monotonic() <= 0:
            return False
        if self._proc.poll() is not None:
            return False
        if not data:
            return True

        req = _StdinWriteReq(
            data=data,
            track_first_byte=(on_first_write is not None),
            write_fn=write_fn,
        )
        with self._lock:
            while self._current_req is not None:
                if self._poisoned or self._aborted or self._shutdown or self._stdin_closed:
                    return False
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._done_cond.wait(timeout=min(0.05, max(0.0, rem)))
                if check_write is not None:
                    self._lock.release()
                    try:
                        check_write()
                    finally:
                        self._lock.acquire()
            if self._poisoned or self._aborted or self._shutdown or self._stdin_closed:
                return False
            if self._current_req is not None or deadline - time.monotonic() <= 0:
                return False
            self._current_req = req
            self._req_cond.notify()

        first_cb_fired = on_first_write is None

        def _fire_first_cb() -> None:
            nonlocal first_cb_fired
            if not first_cb_fired and on_first_write is not None:
                first_cb_fired = True
                on_first_write()

        def _abandon_in_flight() -> None:
            with self._lock:
                req.cancelled = True
                still_busy = not req.done
                wrote_first = req.first_byte_written
                if still_busy:
                    self._poisoned = True
                    self._aborted = True
            aborted_peer = False
            if still_busy:
                if on_abort is not None:
                    aborted_peer = True
                    try:
                        on_abort()
                    except Exception:  # pragma: no cover - defensive abort hook
                        pass
                if self._on_poisoned is not None:
                    aborted_peer = True
                    try:
                        self._on_poisoned()
                    except Exception:  # pragma: no cover - defensive poison hook
                        pass
                if aborted_peer:
                    # Wait briefly for OS write to unwind after terminating the reader process tree
                    # so we observe exact first-byte truth (wrote >= 1 byte vs 0-byte BrokenPipeError).
                    wait_dl = time.monotonic() + 0.5
                    with self._lock:
                        while not req.done and time.monotonic() < wait_dl:
                            self._done_cond.wait(timeout=max(0.0, wait_dl - time.monotonic()))
                        wrote_first = req.first_byte_written
                        still_busy = not req.done
            if wrote_first:
                _fire_first_cb()
            elif still_busy:
                # Never fabricate a confirmed first-byte write when 0 bytes are confirmed;
                # only record/report uncertain state when a blocked write refused to unwind.
                with self._lock:
                    self._first_byte_uncertain = True
                if aborted_peer and on_uncertain_write is not None:
                    on_uncertain_write()

        while True:
            need_first_cb = False
            with self._lock:
                if req.first_byte_written and not first_cb_fired:
                    need_first_cb = True
                if req.done:
                    outcome = req.outcome
                    err_obj = req.error
                    wrote_first = req.first_byte_written
                    done_now = True
                else:
                    done_now = False
                    outcome = ""
                    err_obj = None
                    wrote_first = req.first_byte_written
            if need_first_cb:
                _fire_first_cb()
            if done_now:
                if wrote_first:
                    _fire_first_cb()
                if outcome == "ok":
                    return True
                if outcome in ("peer_gone", "cancelled"):
                    return False
                if outcome == "zero_write":
                    raise StdinPipeWriteError("stdin write returned 0 bytes")
                raise StdinPipeWriteError(f"stdin write failed: {err_obj}")

            try:
                if check_write is not None:
                    check_write()
            except BaseException:
                _abandon_in_flight()
                raise

            rem = deadline - time.monotonic()
            if rem <= 0:
                try:
                    if check_write is not None:
                        check_write()
                except BaseException:
                    _abandon_in_flight()
                    raise
                _abandon_in_flight()
                return False

            with self._lock:
                if not req.done and not (req.first_byte_written and not first_cb_fired):
                    self._done_cond.wait(timeout=min(0.05, max(0.0, rem)))

    def abort(self) -> None:
        """Non-blocking abort of pending/active writes (never closes stdin directly)."""
        if not self._threaded:
            return
        with self._lock:
            self._aborted = True
            if self._current_req is not None:
                self._current_req.cancelled = True
                self._poisoned = True
            self._req_cond.notify_all()
            self._done_cond.notify_all()

    def close_stdin_if_idle(self) -> bool:
        """Close stdin cleanly for graceful EOF iff no write is currently in flight or poisoned."""
        if not self._threaded:
            try:
                if not self._stdin_file.closed:
                    self._stdin_file.close()
                return True
            except OSError:
                return False
        with self._lock:
            if self._poisoned or self._current_req is not None:
                return False
            self._shutdown = True
            self._req_cond.notify_all()
        cur = threading.current_thread()
        if self._thread is not None and self._thread is not cur:
            self._thread.join(timeout=0.5)
        if self._thread is not None and self._thread.is_alive():
            return False
        with self._lock:
            if not self._stdin_closed:
                self._stdin_closed = True
                try:
                    if not self._stdin_file.closed:
                        self._stdin_file.close()
                except OSError:
                    return False
        return True

    def shutdown_and_close_stdin(self, *, join_timeout: float = 0.5) -> bool:
        """Join writer thread (if any) and close ``proc.stdin`` only after the writer exits."""
        if not self._threaded:
            try:
                if not self._stdin_file.closed:
                    self._stdin_file.close()
                return True
            except OSError:
                return False
        with self._lock:
            self._aborted = True
            self._shutdown = True
            if self._current_req is not None:
                self._current_req.cancelled = True
            self._req_cond.notify_all()
            self._done_cond.notify_all()
        cur = threading.current_thread()
        if self._thread is not None and self._thread is not cur:
            self._thread.join(timeout=max(0.0, float(join_timeout)))
        if self._thread is not None and self._thread.is_alive():
            # Writer thread is still blocked in OS write; skip cross-thread close to avoid
            # Windows CRT fd lock deadlock or POSIX fd reuse hazards.
            return False
        with self._lock:
            if not self._stdin_closed:
                self._stdin_closed = True
                try:
                    if not self._stdin_file.closed:
                        self._stdin_file.close()
                except OSError:
                    return False
        return True


def _probe_pid_liveness_windows(pid: int) -> str:
    if pid > _WIN32_MAX_PID:
        return "gone"
    api = _load_win32_process_api()
    has_sync = True
    api.set_last_error(0)
    handle = api.open_process(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, 0, int(pid))
    if not handle:
        err = int(api.get_last_error())
        if err == _ERROR_INVALID_PARAMETER:
            return "gone"
        if err != _ERROR_ACCESS_DENIED:
            return "error"
        has_sync = False
        api.set_last_error(0)
        handle = api.open_process(_PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not handle:
            err = int(api.get_last_error())
            if err == _ERROR_ACCESS_DENIED:
                return "perm"
            return "gone" if err == _ERROR_INVALID_PARAMETER else "error"
    try:
        exit_code = api.c_uint32(0)
        api.set_last_error(0)
        ok = api.get_exit_code_process(handle, api.byref(exit_code))
        if not ok:
            err = int(api.get_last_error())
            if err == _ERROR_ACCESS_DENIED:
                return "perm"
            return "gone" if err in (_ERROR_INVALID_HANDLE, _ERROR_INVALID_PARAMETER) else "error"
        if int(exit_code.value) != _STILL_ACTIVE:
            return "gone"
        if has_sync:
            rc = int(api.wait_for_single_object(handle, 0))
            if rc == _WAIT_TIMEOUT:
                return "alive"
            return "gone" if rc == _WAIT_OBJECT_0 else "error"
        return "alive"
    finally:
        api.close_handle(handle)


def probe_pid_liveness(pid: int) -> str:
    """Return ``'gone'``, ``'alive'``, ``'perm'``, or ``'error'`` for ``pid`` without terminating it."""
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


def terminate_process(
    pid: int, *, posix_kill: Callable[[int, int], Any] | None = None
) -> bool:
    """Request process termination (POSIX ``SIGTERM``; Windows ``TerminateProcess``)."""
    if pid <= 0:
        return False
    if is_windows():
        if pid > _WIN32_MAX_PID:
            return False
        api = _load_win32_process_api()
        if api.terminate_process is None:
            return False
        api.set_last_error(0)
        handle = api.open_process(_PROCESS_TERMINATE, 0, int(pid))
        if not handle:
            return False
        try:
            api.set_last_error(0)
            return bool(api.terminate_process(handle, 1))
        finally:
            api.close_handle(handle)
    kill_fn = os.kill if posix_kill is None else posix_kill
    try:
        kill_fn(pid, signal.SIGTERM)
        return True
    except (ProcessLookupError, OSError):
        return False


def termination_signal_label() -> str:
    """Human-readable label for forced termination mechanism (``SIGTERM`` or ``TerminateProcess``)."""
    return "TerminateProcess" if is_windows() else "SIGTERM"


def hidden_subprocess_kwargs() -> dict[str, Any]:
    """Return subprocess kwargs that suppress console windows on Windows (empty dict on POSIX)."""
    if is_windows():
        return {"creationflags": _CREATE_NO_WINDOW}
    return {}


def resolve_detached_python_executable(exe: str) -> str:
    """Prefer sibling ``pythonw.exe`` on Windows to avoid console flash; unchanged on POSIX."""
    if not is_windows() or not exe:
        return exe
    p = Path(exe)
    if p.name.lower() == "python.exe":
        pythonw = p.with_name("pythonw.exe")
        if pythonw.is_file():
            return str(pythonw)
    return exe


def detached_daemon_popen_kwargs() -> dict[str, Any]:
    """Return background daemon ``Popen`` kwargs (POSIX new session; Windows detached no-window)."""
    if is_windows():
        return {
            "creationflags": _CREATE_NO_WINDOW | _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
        }
    return {"start_new_session": True}


def spawn_detached_daemon(
    cmd: list[str],
    *,
    log_path: Path,
    env: Mapping[str, str],
    popen_fn: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
) -> subprocess.Popen[Any]:
    """Launch detached daemon process with platform-native stdio/log strategy.

    On POSIX, opens ``log_path`` (0600) and binds ``stdout``/``stderr`` directly so fd 1/2
    can be atomically rebound on rotation. On Windows, launches ``pythonw.exe`` (if present)
    with ``DEVNULL`` stdio and ``AGENT_VOICE_INPUT_MANAGED_DAEMON_LOG=1`` so the daemon owns
    the single lock-protected ``daemon.log`` handle and rotates without sharing violations.
    """
    if is_windows():
        win_cmd = list(cmd)
        if win_cmd:
            win_cmd[0] = resolve_detached_python_executable(win_cmd[0])
        win_env = dict(env)
        win_env["AGENT_VOICE_INPUT_MANAGED_DAEMON_LOG"] = "1"
        win_env["AGENT_VOICE_INPUT_RUNTIME_DIR"] = os.fspath(log_path.parent)
        return popen_fn(
            win_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=win_env,
            **detached_daemon_popen_kwargs(),
        )
    fd = os.open(str(log_path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    fchmod_private(fd, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log_f:
        return popen_fn(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            env=dict(env),
            **detached_daemon_popen_kwargs(),
        )


def _env_get_ci(env: Mapping[str, str], name: str) -> str:
    direct = env.get(name)
    if direct is not None:
        return direct.strip()
    low = name.lower()
    for k, v in env.items():
        if k.lower() == low:
            return (v or "").strip()
    return ""


def env_lookup_ci(env: Mapping[str, str] | None, key: str) -> str | None:
    """Lookup ``key`` in ``env`` preserving ``None`` vs ``""`` (POSIX exact; Windows case-insensitive)."""
    if env is None:
        return None
    if not is_windows():
        return env.get(key)
    if key in env:
        return env[key]
    up = key.upper()
    if up in env:
        return env[up]
    low = key.lower()
    for k, v in env.items():
        if k.lower() == low:
            return v
    return None


def _norm_win_path_key(raw: str) -> str:
    s = (raw or "").strip().replace("/", "\\")
    if not s:
        return ""
    return ntpath.normcase(ntpath.normpath(s))


def is_hermetic_env(
    env: Mapping[str, str] | None,
    *,
    host_env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when ``env`` is an isolated test mapping rather than the host environment."""
    if env is None or env is os.environ:
        return False
    host = os.environ if host_env is None else host_env
    if not is_windows():
        src_home = (env.get("HOME") or "").strip()
        host_home = (host.get("HOME") or "").strip()
        return "PATH" not in env or not src_home or (bool(host_home) and src_home != host_home)

    if env_lookup_ci(env, "PATH") is None:
        return True
    src_home = resolve_env_home(env)
    if not src_home:
        return True
    host_home = resolve_env_home(host)
    if host_home and _norm_win_path_key(src_home) != _norm_win_path_key(host_home):
        return True

    # Detect Windows CI / POSIX-style isolation where caller overrides HOME while keeping USERPROFILE.
    raw_src_home_var = env_lookup_ci(env, "HOME")
    if raw_src_home_var is not None:
        src_home_var = raw_src_home_var.strip()
        host_home_var = (env_lookup_ci(host, "HOME") or "").strip()
        if not src_home_var:
            if host_home_var:
                return True
        elif host_home_var:
            if _norm_win_path_key(src_home_var) != _norm_win_path_key(host_home_var):
                return True
        elif host_home and _norm_win_path_key(src_home_var) != _norm_win_path_key(host_home):
            return True
    return False


_WIN_CHILD_ENV_ESSENTIALS: frozenset[str] = frozenset(
    {
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "COMSPEC",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "TEMP",
        "TMP",
        "PATH",
        "PATHEXT",
        "NUMBER_OF_PROCESSORS",
    }
)
_DEFAULT_STRIP_CHILD_ENV_KEYS: frozenset[str] = frozenset(
    {
        "NODE_OPTIONS",
        "NODE_PATH",
        "PYTHONPATH",
        "BASH_ENV",
        "ENV",
        "PROMPT_COMMAND",
        "PYTHONSTARTUP",
    }
)


def filter_child_env(
    env: Mapping[str, str],
    *,
    allowed_keys: Collection[str],
    allowed_prefixes: tuple[str, ...] = (),
    strip_keys: Collection[str] = (),
    strip_prefixes: tuple[str, ...] = (),
) -> dict[str, str]:
    """Filter child subprocess environment with platform-safe key semantics.

    - POSIX: exact case matching (preserves ``http_proxy`` vs ``HTTP_PROXY`` separately to
      avoid httpoxy ambiguity) while stripping dangerous hook/injection variables.
    - Windows: case-insensitive matching & deduplication (exact uppercase wins), merges
      minimal required Windows runtime variables, and strips dangerous hook/API variables.
    """
    if not is_windows():
        allowed_set = frozenset(allowed_keys)
        strip_set = _DEFAULT_STRIP_CHILD_ENV_KEYS | frozenset(strip_keys)
        out: dict[str, str] = {}
        for k, v in env.items():
            if k in strip_set or (strip_prefixes and k.startswith(strip_prefixes)):
                continue
            if k in allowed_set or (allowed_prefixes and k.startswith(allowed_prefixes)):
                out[k] = v
        return out

    allowed_up = frozenset(k.upper() for k in allowed_keys) | _WIN_CHILD_ENV_ESSENTIALS
    prefixes_up = tuple(p.upper() for p in allowed_prefixes if p)
    strip_up = frozenset(k.upper() for k in _DEFAULT_STRIP_CHILD_ENV_KEYS) | frozenset(
        k.upper() for k in strip_keys
    )
    strip_prefixes_up = tuple(p.upper() for p in strip_prefixes if p)

    chosen: dict[str, tuple[str, bool]] = {}
    for k, v in env.items():
        k_up = k.upper()
        if k_up in strip_up or (strip_prefixes_up and k_up.startswith(strip_prefixes_up)):
            continue
        if k_up not in allowed_up and not (prefixes_up and k_up.startswith(prefixes_up)):
            continue
        is_exact_upper = k == k_up
        prev = chosen.get(k_up)
        if prev is None or (is_exact_upper and not prev[1]):
            chosen[k_up] = (v, is_exact_upper)
    return {k_up: val for k_up, (val, _) in chosen.items()}


_WIN_CMD_SHIM_MAX_BYTES = 8192
_WIN_PKG_JSON_MAX_BYTES = 65536
_WIN_JS_EXTS = frozenset({".js", ".cjs", ".mjs"})
_WIN_NATIVE_EXE_EXTS = frozenset({".exe", ".com"})
_WIN_SHELL_META_CHARS = frozenset('"%&|^<>!;`\'$()\r\n\x00')
_NPM_CMD_SHIM_RE = re.compile(
    r'(?:^|[&\s])(?:"%_prog%"|"%~?dp0%?\\node\.exe"|node(?:\.exe)?)\s+'
    r'"%(?:~dp0|dp0%)\\(node_modules\\[^"%\r\n&|^<>!;`\'$()]+?\.(?:js|cjs|mjs))"\s+%\*\s*$',
    re.IGNORECASE | re.MULTILINE,
)


def _split_windows_path_dirs(raw_path: str) -> list[str]:
    dirs: list[str] = []
    for seg in (raw_path or "").split(";"):
        clean = seg.strip()
        if len(clean) >= 2 and clean[0] == '"' and clean[-1] == '"':
            clean = clean[1:-1].strip()
        if not clean or "\x00" in clean or _is_unc_or_device_path_str(clean):
            continue
        if not _is_abs_path_str(clean):
            continue
        dirs.append(clean)
    return dirs


def _is_windows_node_exe_file(cand: Path) -> bool:
    try:
        st = os.stat(cand)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISREG(st.st_mode)


def _find_windows_node_exe(
    dp0: Path,
    *,
    env: Mapping[str, str] | None,
    which_fn: Callable[..., str | None] = shutil.which,
) -> str | None:
    sibling = dp0 / "node.exe"
    if not _is_unc_or_device_path_str(str(sibling)):
        try:
            if _is_windows_node_exe_file(sibling):
                real_sib = os.path.realpath(str(sibling))
                if not _is_unc_or_device_path_str(real_sib):
                    return os.path.abspath(str(sibling))
        except OSError as exc:
            raise ValueError(
                f"unable to verify Windows node.exe ({exc.strerror or type(exc).__name__})"
            ) from None

    first_os_err: OSError | None = None
    src_env = os.environ if env is None else env
    raw_path = env_lookup_ci(src_env, "PATH")
    if raw_path:
        for d in _split_windows_path_dirs(raw_path):
            cand = Path(d) / "node.exe"
            try:
                if _is_windows_node_exe_file(cand):
                    real_c = os.path.realpath(str(cand))
                    if not _is_unc_or_device_path_str(real_c):
                        return os.path.abspath(str(cand))
            except OSError as exc:
                if first_os_err is None:
                    first_os_err = exc
                continue
        if which_fn is not shutil.which:
            try:
                found = which_fn("node.exe", path=raw_path)
                if (
                    found
                    and found.lower().endswith(".exe")
                    and not _is_unc_or_device_path_str(found)
                    and not _is_unc_or_device_path_str(os.path.realpath(found))
                ):
                    return os.path.abspath(found)
            except OSError as exc:
                if first_os_err is None:
                    first_os_err = exc
    elif raw_path is None and env is None:
        try:
            found = which_fn("node.exe")
            if (
                found
                and found.lower().endswith(".exe")
                and not _is_unc_or_device_path_str(found)
                and not _is_unc_or_device_path_str(os.path.realpath(found))
            ):
                return os.path.abspath(found)
        except OSError as exc:
            if first_os_err is None:
                first_os_err = exc
    if first_os_err is not None:
        raise ValueError(
            f"unable to verify Windows node.exe ({first_os_err.strerror or type(first_os_err).__name__})"
        ) from None
    return None


def _safe_windows_realpath(path: str, label: str) -> str:
    try:
        real = os.path.realpath(path)
    except OSError as exc:
        raise ValueError(
            f"cannot resolve {label} ({exc.strerror or type(exc).__name__})"
        ) from None
    if not real or _is_unc_or_device_path_str(real):
        raise ValueError(f"refusing UNC/device {label}")
    return real


def _verify_windows_local_cli_dir(dir_path: Path) -> str:
    """Verify a Windows CLI parent directory resolves to an existing local non-UNC directory."""
    raw = str(dir_path).strip()
    if not raw or "\x00" in raw or "\r" in raw or "\n" in raw or _is_unc_or_device_path_str(raw):
        raise ValueError("refusing unsafe Windows CLI directory")
    abs_dir = os.path.abspath(raw)
    if not _is_local_abs_windows_cli_path(abs_dir) or ".." in Path(abs_dir).parts:
        raise ValueError("refusing unsafe Windows CLI directory")
    # Single-user desktop boundary: allow local directory junctions (nvm-windows/scoop/fnm/pnpm);
    # realpath still enforces local non-UNC containment.
    real_dir = _safe_windows_realpath(abs_dir, "Windows CLI directory")
    if not _is_local_abs_windows_cli_path(real_dir):
        raise ValueError("refusing non-local Windows CLI directory")
    try:
        st = os.stat(real_dir)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(
            f"cannot stat Windows CLI directory ({exc.strerror or type(exc).__name__})"
        ) from None
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError("refusing non-directory Windows CLI directory")
    return real_dir


def _verify_windows_npm_shim_entry(base_dir: Path, rel_parts: Sequence[str]) -> str:
    """Verify ``base_dir / rel_parts`` resolves to a regular local file inside ``node_modules``."""
    if not rel_parts:
        raise ValueError("empty relative JS entry path")
    real_base = _verify_windows_local_cli_dir(base_dir)
    cur = base_dir
    for idx, part in enumerate(rel_parts):
        if not part or part in (".", "..") or any(ch in _WIN_SHELL_META_CHARS for ch in part):
            raise ValueError("unsafe path segment in npm shim")
        if ":" in part:
            raise ValueError("drive/stream specifier forbidden in npm shim")
        cur = cur / part
        try:
            st = os.stat(cur)
        except (FileNotFoundError, NotADirectoryError):
            raise ValueError("npm shim target component missing") from None
        except OSError as exc:
            raise ValueError(
                f"cannot access npm shim target ({exc.strerror or type(exc).__name__})"
            ) from None
        is_last = idx == len(rel_parts) - 1
        if is_last:
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("npm shim target is not a regular file")
        elif not stat.S_ISDIR(st.st_mode):
            raise ValueError("npm shim intermediate component is not a directory")
    # Literal containment check under <dp0>/node_modules/ and resolved realpath non-UNC containment.
    nm_norm = _norm_win_path_key(str(base_dir / "node_modules"))
    target_norm = _norm_win_path_key(str(cur))
    if not (target_norm.startswith(nm_norm + "\\") or target_norm.startswith(nm_norm + "/")):
        raise ValueError("npm shim target escapes node_modules")
    real_target = _safe_windows_realpath(str(cur), "npm shim target")
    if not _is_local_abs_windows_cli_path(real_target):
        raise ValueError("refusing non-local npm shim target")
    real_nm_norm = _norm_win_path_key(os.path.join(real_base, "node_modules"))
    real_target_norm = _norm_win_path_key(real_target)
    if not (
        real_target_norm.startswith(real_nm_norm + "\\")
        or real_target_norm.startswith(real_nm_norm + "/")
    ):
        raise ValueError("npm shim realpath escapes node_modules")
    return os.path.abspath(str(cur))


def _resolve_codex_fixed_package_entry(dp0: Path) -> str | None:
    """Fallback for ``codex.cmd`` via fixed sibling ``node_modules/@openai/codex/package.json``."""
    pkg_parts = ("node_modules", "@openai", "codex", "package.json")
    try:
        pkg_json_path = _verify_windows_npm_shim_entry(dp0, pkg_parts)
    except ValueError:
        return None
    try:
        st = os.stat(pkg_json_path)
        if st.st_size <= 0 or st.st_size > _WIN_PKG_JSON_MAX_BYTES:
            return None
        data = json.loads(Path(pkg_json_path).read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, Mapping) or data.get("name") != "@openai/codex":
        return None
    raw_bin = data.get("bin")
    if isinstance(raw_bin, str):
        bin_rel = raw_bin.strip()
    elif isinstance(raw_bin, Mapping) and isinstance(raw_bin.get("codex"), str):
        bin_rel = raw_bin["codex"].strip()
    else:
        return None
    if not bin_rel or bin_rel.startswith(("/", "\\")) or ":" in bin_rel:
        return None
    if any(ch in _WIN_SHELL_META_CHARS for ch in bin_rel):
        return None
    raw_segs = [seg for seg in re.split(r"[\\/]+", bin_rel) if seg and seg != "."]
    if not raw_segs or any(seg == ".." for seg in raw_segs):
        return None
    if Path(raw_segs[-1]).suffix.lower() not in _WIN_JS_EXTS:
        return None
    try:
        return _verify_windows_npm_shim_entry(dp0, ("node_modules", "@openai", "codex", *raw_segs))
    except ValueError:
        return None


def _unpack_windows_npm_cmd_shim(
    cmd_path: str,
    *,
    env: Mapping[str, str] | None,
    which_fn: Callable[..., str | None] = shutil.which,
) -> list[str]:
    """Statically unpack a standard npm/pnpm/yarn ``.cmd`` shim into ``[node.exe, entry.js]``.

    Never executes ``cmd.exe`` or the ``.cmd`` file itself; fails closed on any non-standard
    or unsafe wrapper.
    """
    if _is_unc_or_device_path_str(cmd_path):
        raise ValueError("refusing UNC/device .cmd shim")
    abs_cmd = os.path.abspath(cmd_path)
    dp0 = Path(os.path.dirname(abs_cmd))
    _verify_windows_local_cli_dir(dp0)
    try:
        st = os.lstat(cmd_path)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(
            f"cannot stat Windows .cmd shim ({exc.strerror or type(exc).__name__})"
        ) from None
    if _is_any_reparse_point(st) or not stat.S_ISREG(st.st_mode):
        raise ValueError("refusing non-regular or reparse .cmd shim")
    _safe_windows_realpath(abs_cmd, ".cmd shim target")
    if st.st_size <= 0 or st.st_size > _WIN_CMD_SHIM_MAX_BYTES:
        raise ValueError(f"refusing oversized or empty .cmd shim ({st.st_size} bytes)")
    try:
        raw_bytes = Path(cmd_path).read_bytes()
    except OSError as exc:
        raise ValueError(
            f"cannot read .cmd shim ({exc.strerror or type(exc).__name__})"
        ) from None
    if len(raw_bytes) > _WIN_CMD_SHIM_MAX_BYTES or b"\x00" in raw_bytes:
        raise ValueError("refusing invalid binary .cmd shim")
    try:
        text = raw_bytes.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("refusing non-ASCII .cmd shim") from None
    matches = _NPM_CMD_SHIM_RE.findall(text)
    entry_js: str | None = None
    if matches:
        norm_targets: set[str] = set()
        chosen_parts: list[str] = []
        for raw_rel in matches:
            if any(ch in _WIN_SHELL_META_CHARS for ch in raw_rel):
                raise ValueError("refusing .cmd shim with shell metacharacters in target")
            parts = [seg for seg in re.split(r"[\\/]+", raw_rel)]
            if not parts or parts[0].lower() != "node_modules" or any(
                not seg or seg in (".", "..") for seg in parts
            ):
                raise ValueError("refusing unsafe relative path in .cmd shim")
            norm_key = "/".join(parts).lower()
            norm_targets.add(norm_key)
            chosen_parts = parts
        if len(norm_targets) != 1:
            raise ValueError("refusing .cmd shim with conflicting target entries")
        entry_js = _verify_windows_npm_shim_entry(dp0, chosen_parts)
    else:
        low_text = text.lower()
        if (
            Path(cmd_path).name.lower() == "codex.cmd"
            and "node_modules" in low_text
            and ("@openai\\codex" in low_text or "@openai/codex" in low_text)
        ):
            entry_js = _resolve_codex_fixed_package_entry(dp0)
        if entry_js is None:
            raise ValueError(
                "refusing non-standard Windows .cmd wrapper (BatBadBut protection)"
            )

    node_exe = _find_windows_node_exe(dp0, env=env, which_fn=which_fn)
    if not node_exe:
        raise ValueError("Windows npm shim requires node.exe (not found in dp0 or PATH)")
    return [node_exe, entry_js]


def _is_local_abs_windows_cli_path(raw: str) -> bool:
    """Return True iff ``raw`` is an absolute non-UNC local path for Windows CLI execution.

    On real Windows (``os.name == 'nt'``), requires a drive-letter absolute path (``C:\\...`` or
    ``C:/...``), rejecting relative, drive-relative (``C:foo``), and root-relative (``\\foo``/``/foo``)
    paths. On POSIX hosts with ``is_windows()`` mocked in tests, also allows single-slash POSIX
    absolute paths (``/...``) so temp-dir fixtures remain cross-platform testable.
    """
    s = (raw or "").strip()
    if not s or _is_unc_or_device_path_str(s):
        return False
    if len(s) >= 3 and s[0].isalpha() and s[1] == ":" and s[2] in ("\\", "/"):
        return True
    return os.name != "nt" and s.startswith("/")


def _probe_windows_extensionless_cli(
    raw: str,
    *,
    env: Mapping[str, str] | None,
    which_fn: Callable[..., str | None],
) -> tuple[str, list[str]]:
    """Probe ``raw`` + (``.exe``, ``.com``, ``.cmd``), failing closed on the first existing or inaccessible match."""
    try:
        os.lstat(raw)
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as exc:
        raise ValueError(
            f"cannot access Windows CLI path ({exc.strerror or type(exc).__name__})"
        ) from None
    else:
        raise ValueError("refusing extensionless Windows CLI file (BatBadBut protection)")

    for suf in (".exe", ".com", ".cmd"):
        cand = raw + suf
        try:
            st = os.stat(cand)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            raise ValueError(
                f"cannot access Windows CLI path ({exc.strerror or type(exc).__name__})"
            ) from None
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Windows CLI path is not a regular executable")
        argv = resolve_local_cli_command(cand, env=env, which_fn=which_fn, allow_js_entry=False)
        return os.path.abspath(cand), argv
    raise FileNotFoundError(errno.ENOENT, "local CLI executable not found", raw)


def resolve_local_cli_command(
    target: str,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
    allow_js_entry: bool = False,
) -> list[str]:
    """Resolve a local CLI binary path into a shell-free argv prefix.

    - POSIX: returns ``[target]`` directly.
    - Windows: requires an absolute non-UNC local path, accepts native ``.exe``/``.com`` directly,
      statically unpacks standard npm/pnpm/yarn ``.cmd`` shims into ``[node.exe, entry.js]``
      (never invoking ``cmd.exe``), optionally allows explicit ``.js``/``.cjs``/``.mjs`` entries
      when ``allow_js_entry=True``, and fails closed on relative paths or arbitrary
      ``.cmd``/``.bat``/``.ps1``/extensionless wrappers.
    """
    raw = (target or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("empty or invalid local CLI target")
    if not is_windows():
        return [raw]

    if _is_unc_or_device_path_str(raw) or "\r" in raw or "\n" in raw:
        raise ValueError("refusing unsafe Windows CLI path")
    if not _is_local_abs_windows_cli_path(raw):
        raise ValueError(
            "refusing non-absolute Windows CLI path (must be an absolute local path)"
        )

    p = Path(raw)
    ext = p.suffix.lower()

    if ext in _WIN_NATIVE_EXE_EXTS:
        abs_exe = os.path.abspath(raw)
        if _is_unc_or_device_path_str(abs_exe):
            raise ValueError("refusing UNC/device executable target")
        try:
            st = os.stat(raw)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError(
                f"cannot access Windows CLI executable ({exc.strerror or type(exc).__name__})"
            ) from None
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("Windows CLI path is not a regular executable")
        real = _safe_windows_realpath(raw, "executable target")
        if not _is_local_abs_windows_cli_path(real):
            raise ValueError("refusing non-local executable target")
        return [abs_exe]

    if ext == ".cmd":
        return _unpack_windows_npm_cmd_shim(raw, env=env, which_fn=which_fn)

    if ext in _WIN_JS_EXTS:
        if not allow_js_entry:
            raise ValueError("refusing direct JS entry without explicit *_BIN override")
        abs_js = os.path.abspath(raw)
        if _is_unc_or_device_path_str(abs_js):
            raise ValueError("refusing UNC/device JS CLI entry")
        _verify_windows_local_cli_dir(Path(abs_js).parent)
        try:
            st = os.lstat(raw)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError(
                f"cannot stat JS CLI entry ({exc.strerror or type(exc).__name__})"
            ) from None
        if _is_any_reparse_point(st) or not stat.S_ISREG(st.st_mode):
            raise ValueError("refusing non-regular or reparse JS CLI entry")
        real_js = _safe_windows_realpath(abs_js, "JS CLI entry")
        if not _is_local_abs_windows_cli_path(real_js):
            raise ValueError("refusing non-local JS CLI entry")
        node_exe = _find_windows_node_exe(Path(abs_js).parent, env=env, which_fn=which_fn)
        if not node_exe:
            raise ValueError("JS CLI entry requires node.exe (not found in directory or PATH)")
        return [node_exe, abs_js]

    if ext == "":
        _, argv = _probe_windows_extensionless_cli(raw, env=env, which_fn=which_fn)
        return argv

    raise ValueError(
        "refusing unsupported Windows CLI wrapper extension (BatBadBut protection)"
    )


def inspect_local_cli_candidate(
    path: PathLike,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
    allow_js_entry: bool = False,
) -> tuple[str | None, str | None]:
    """Inspect an auto-discovered local CLI candidate, returning ``(resolved_path, broken_reason)``.

    Missing candidates and inaccessible unrelated PATH directories return ``(None, None)``.
    Existing Windows candidates that fail safety or npm shim verification return ``(None, reason)``
    without echoing raw paths so callers can fail closed when no valid installation is found.
    """
    raw = os.fspath(path)
    if not raw:
        return None, None
    if not is_windows():
        if os.path.isfile(raw) and os.access(raw, os.X_OK):
            return os.path.abspath(raw), None
        return None, None
    try:
        os.lstat(raw)
    except (OSError, ValueError):
        return None, None
    try:
        resolve_local_cli_command(
            raw, env=env, which_fn=which_fn, allow_js_entry=allow_js_entry
        )
        return os.path.abspath(raw), None
    except ValueError as exc:
        return None, str(exc)
    except OSError as exc:
        return None, f"cannot access Windows CLI path ({exc.strerror or type(exc).__name__})"


def is_launchable_local_cli(
    path: PathLike,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
    allow_js_entry: bool = False,
) -> bool:
    """Return True iff ``path`` can be safely launched without a shell."""
    raw = os.fspath(path)
    if not raw:
        return False
    if not is_windows():
        return os.path.isfile(raw) and os.access(raw, os.X_OK)
    try:
        resolve_local_cli_command(
            raw, env=env, which_fn=which_fn, allow_js_entry=allow_js_entry
        )
        return True
    except (OSError, ValueError):
        return False


def expand_explicit_local_cli_path(
    raw_bin: str,
    *,
    env: Mapping[str, str],
    explicit: bool,
    hermetic: bool,
    eff_home: str,
    expand_fn: Callable[..., Path],
) -> tuple[Path | None, str | None]:
    """Expand explicit ``*_BIN`` honoring Windows fail-closed tilde, absolute-path, and hermetic checks.

    Returns ``(expanded_path, explicit_error)``:
    - ``(Path, None)``: ready for ``inspect_explicit_local_cli_bin``.
    - ``(None, error)``: Windows fail-closed rejection (unsafe/relative/unexpandable path).
    - ``(None, None)``: POSIX explicit unexpandable tilde (legacy missing_cli behavior).
    """
    raw_stripped = (raw_bin or "").strip()
    if is_windows():
        if (
            not raw_stripped
            or "\x00" in raw_stripped
            or "\r" in raw_stripped
            or "\n" in raw_stripped
            or _is_unc_or_device_path_str(raw_stripped)
        ):
            return None, "refusing unsafe Windows CLI path"
    if raw_stripped.startswith("~"):
        if is_windows() and _is_other_user_tilde_str(raw_stripped):
            return None, "refusing unexpandable Windows CLI path"
        if explicit and (not eff_home or _is_other_user_tilde_str(raw_stripped)):
            if is_windows():
                return (
                    None,
                    "refusing unexpandable Windows CLI path without isolated home",
                )
            return None, None
        if hermetic and eff_home:
            expanded = expand_fn(raw_stripped, home_dir=eff_home)
        else:
            expanded = expand_fn(raw_stripped, env=env)
    else:
        expanded = expand_fn(raw_stripped, env=env)
    if is_windows():
        exp_str = str(expanded).strip()
        if (
            not exp_str
            or "\x00" in exp_str
            or "\r" in exp_str
            or "\n" in exp_str
            or _is_unc_or_device_path_str(exp_str)
        ):
            return None, "refusing unsafe Windows CLI path"
        if not _is_local_abs_windows_cli_path(exp_str):
            return (
                None,
                "refusing non-absolute Windows CLI path (must be an absolute local path)",
            )
    return expanded, None


def inspect_explicit_local_cli_bin(
    bin_path: Path,
    *,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
) -> tuple[str | None, str | None]:
    """Validate an explicit ``*_BIN`` path, returning ``(resolved_path, unsafe_error)``.

    - POSIX: uses ``os.stat`` so missing paths return ``(None, None)`` (preserving fallback),
      non-missing ``OSError`` (e.g. ``PermissionError``) fails closed with ``(None, error)``,
      and regular executable files return ``(abspath, None)``.
    - Windows: rejects literal UNC/device and non-absolute paths purely by string before touching the
      filesystem, returns ``(abspath, None)`` for safe ``.exe``/``.com``/``.cmd``/``.js`` targets,
      ``(None, None)`` only when an absolute local target does not exist, and ``(None, error_reason)``
      when an explicit path fails safety/unpacking validation (callers MUST fail closed without falling back).
    """
    raw = str(bin_path)
    if not is_windows():
        try:
            st = os.stat(raw)
        except (FileNotFoundError, NotADirectoryError):
            return None, None
        except (OSError, ValueError) as exc:
            detail = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
            return None, f"cannot access local CLI path ({detail})"
        if stat.S_ISREG(st.st_mode) and os.access(raw, os.X_OK):
            return os.path.abspath(raw), None
        return None, None

    stripped = raw.strip()
    if not stripped or "\x00" in stripped or "\r" in stripped or "\n" in stripped or _is_unc_or_device_path_str(stripped):
        return None, "refusing unsafe Windows CLI path"
    if not _is_local_abs_windows_cli_path(stripped):
        return (
            None,
            "refusing non-absolute Windows CLI path (must be an absolute local path)",
        )

    if not bin_path.suffix:
        try:
            resolved_cand, _ = _probe_windows_extensionless_cli(
                stripped, env=env, which_fn=which_fn
            )
            return resolved_cand, None
        except FileNotFoundError:
            return None, None
        except ValueError as exc:
            return None, str(exc)

    try:
        resolve_local_cli_command(stripped, env=env, which_fn=which_fn, allow_js_entry=True)
        return os.path.abspath(stripped), None
    except FileNotFoundError:
        return None, None
    except ValueError as exc:
        return None, str(exc)
    except OSError as exc:
        return None, f"cannot access Windows CLI path ({exc.strerror or type(exc).__name__})"


def _host_windows_cli_install_dir_keys(
    host_env: Mapping[str, str] | None = None,
) -> set[str]:
    """Return normalized Windows path keys for host default CLI install directories."""
    host = os.environ if host_env is None else host_env
    keys: set[str] = set()

    def _add(p: Path) -> None:
        k = _norm_win_path_key(str(p))
        if k:
            keys.add(k)

    for raw_home in (_env_get_ci(host, "USERPROFILE"), _env_get_ci(host, "HOME")):
        if raw_home and not _is_unc_or_device_path_str(raw_home):
            hp = Path(raw_home)
            _add(hp / ".local" / "bin")
            _add(hp / "AppData" / "Local" / "agy" / "bin")
            _add(hp / "AppData" / "Roaming" / "npm")
    local_appdata = _env_get_ci(host, "LOCALAPPDATA")
    if local_appdata and not _is_unc_or_device_path_str(local_appdata):
        _add(Path(local_appdata) / "agy" / "bin")
    appdata = _env_get_ci(host, "APPDATA")
    if appdata and not _is_unc_or_device_path_str(appdata):
        _add(Path(appdata) / "npm")
    return keys


def inspect_local_cli_in_path(
    name: str,
    *,
    raw_path: str | None,
    hermetic: bool,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
) -> tuple[str | None, str | None]:
    """Find ``name`` in ``PATH``, returning ``(resolved_path, first_broken_reason)``."""
    if not is_windows():
        if raw_path is not None:
            found = which_fn(name, path=raw_path) if raw_path else None
        elif not hermetic:
            found = which_fn(name)
        else:
            found = None
        return (os.path.abspath(found), None) if found else (None, None)

    if raw_path is not None:
        search_path = raw_path
    elif not hermetic:
        search_path = env_lookup_ci(os.environ, "PATH") or ""
    else:
        search_path = ""
    if not search_path:
        return None, None

    dirs = _split_windows_path_dirs(search_path)
    if hermetic:
        excluded_dirs = _host_windows_cli_install_dir_keys()
        if excluded_dirs:
            dirs = [d for d in dirs if _norm_win_path_key(d) not in excluded_dirs]
    first_err: str | None = None
    for ext in (".exe", ".com", ".cmd"):
        for d in dirs:
            cand = Path(d) / f"{name}{ext}"
            resolved, err = inspect_local_cli_candidate(
                cand, env=env, which_fn=which_fn, allow_js_entry=False
            )
            if resolved:
                return resolved, None
            if err and first_err is None:
                first_err = err
    return None, first_err


def find_local_cli_in_path(
    name: str,
    *,
    raw_path: str | None,
    hermetic: bool,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[..., str | None] = shutil.which,
) -> str | None:
    """Find ``name`` in ``PATH`` (POSIX ``which``; Windows native ``.exe``/``.com`` first, then safe ``.cmd``)."""
    return inspect_local_cli_in_path(
        name, raw_path=raw_path, hermetic=hermetic, env=env, which_fn=which_fn
    )[0]


_WIN_STORE_PACKAGES_REG_PATH = (
    r"Software\Classes\Local Settings\Software\Microsoft\Windows"
    r"\CurrentVersion\AppModel\Repository\Packages"
)
_WIN_STORE_CODEX_PKG_RE = re.compile(
    r"^(?:openai\.codex|openai\.chatgpt-desktop)_"
    r"(\d+(?:\.\d+){1,3})_[a-z0-9]+_[a-z0-9.-]*_2p2nqsd0c76g0$",
    re.IGNORECASE,
)


def _discover_windows_store_codex_candidates(
    env: Mapping[str, str] | None = None,
) -> list[Path]:
    """Return Microsoft Store official OpenAI desktop bundled ``codex.exe`` paths, newest version first."""
    if not is_windows():
        return []
    src_env = os.environ if env is None else env
    if (env_lookup_ci(src_env, "CODEX_BIN") or "").strip():
        return []
    try:
        import winreg
    except ImportError:
        return []
    matches: list[tuple[tuple[int, ...], str, Path]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_STORE_PACKAGES_REG_PATH) as root_key:
            idx = 0
            while True:
                try:
                    subkey_name = winreg.EnumKey(root_key, idx)
                except OSError:
                    break
                idx += 1
                m = _WIN_STORE_CODEX_PKG_RE.match(subkey_name)
                if not m:
                    continue
                try:
                    with winreg.OpenKey(root_key, subkey_name) as pkg_key:
                        pkg_root, reg_type = winreg.QueryValueEx(pkg_key, "PackageRootFolder")
                except OSError:
                    continue
                if reg_type != winreg.REG_SZ or not isinstance(pkg_root, str):
                    continue
                root_str = pkg_root.strip()
                if not root_str or not _is_local_abs_windows_cli_path(root_str):
                    continue
                ver_parts = [int(seg) for seg in m.group(1).split(".")]
                ver_tuple = tuple((ver_parts + [0, 0, 0, 0])[:4])
                matches.append(
                    (ver_tuple, subkey_name.lower(), Path(os.path.join(root_str, "app", "resources", "codex.exe")))
                )
    except OSError:
        return []
    matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in matches]


def local_cli_fallback_candidates(
    name: str,
    *,
    home: Path,
    env: Mapping[str, str],
    hermetic: bool,
) -> list[Path]:
    """Return ordered fallback candidate paths for local CLI ``name``."""
    if not is_windows():
        cands: list[Path] = [home / ".local" / "bin" / name]
        if not hermetic:
            cands.extend(
                (
                    Path(f"/opt/homebrew/bin/{name}"),
                    Path(f"/usr/local/bin/{name}"),
                    Path(f"/opt/local/bin/{name}"),
                )
            )
        return cands

    dirs: list[Path] = [home / ".local" / "bin"]
    if not hermetic:
        if name.lower() == "agy":
            local_appdata = _env_get_ci(env, "LOCALAPPDATA")
            if local_appdata and not _is_unc_or_device_path_str(local_appdata) and _is_abs_path_str(local_appdata):
                dirs.append(Path(local_appdata) / "agy" / "bin")
        appdata = _env_get_ci(env, "APPDATA")
        if appdata and not _is_unc_or_device_path_str(appdata) and _is_abs_path_str(appdata):
            dirs.append(Path(appdata) / "npm")

    cands_win: list[Path] = []
    for ext in (".exe", ".com"):
        for d in dirs:
            cands_win.append(d / f"{name}{ext}")
    for d in dirs:
        cands_win.append(d / f"{name}.cmd")
    if not hermetic and name.lower() == "codex":
        cands_win.extend(_discover_windows_store_codex_candidates(env))
    return cands_win


def _is_abs_path_str(raw: str) -> bool:
    if not raw:
        return False
    if Path(raw).is_absolute():
        return True
    if is_windows():
        if raw.startswith("\\\\"):
            return True
        if len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("\\", "/"):
            return True
    return False


def _is_other_user_tilde_str(raw: str) -> bool:
    return bool(raw.startswith("~") and raw != "~" and not raw.startswith("~/") and not raw.startswith("~\\"))


def resolve_env_home(env: Mapping[str, str] | None) -> str:
    """Return user home directory string from ``env`` (POSIX ``HOME``; Windows ``USERPROFILE`` -> ``HOME``)."""
    if env is None:
        return ""
    if is_windows():
        return _env_get_ci(env, "USERPROFILE") or _env_get_ci(env, "HOME")
    return (env.get("HOME") or "").strip()


def resolve_isolated_home(
    env: Mapping[str, str] | None,
    *,
    host_env: Mapping[str, str] | None = None,
) -> str:
    """Return isolated home dir for CLI discovery (never leaks host ``USERPROFILE`` when hermetic)."""
    if env is None:
        return ""
    if not is_windows():
        return (env.get("HOME") or "").strip()
    if not is_hermetic_env(env, host_env=host_env):
        return resolve_env_home(env)
    host = os.environ if host_env is None else host_env
    host_keys: set[str] = set()
    for hkey in (_env_get_ci(host, "USERPROFILE"), _env_get_ci(host, "HOME")):
        norm_h = _norm_win_path_key(hkey)
        if norm_h:
            host_keys.add(norm_h)
    raw_home = _env_get_ci(env, "HOME")
    if raw_home and _norm_win_path_key(raw_home) not in host_keys:
        return raw_home
    raw_up = _env_get_ci(env, "USERPROFILE")
    if raw_up and _norm_win_path_key(raw_up) not in host_keys:
        return raw_up
    return ""


def default_app_home_dir(env: Mapping[str, str], *, explicit: bool) -> Path | None:
    """Resolve platform default app-home directory (without ``AGENT_VOICE_INPUT_HOME``).

    - POSIX: ``$HOME/.agent-voice-input`` (or ``None`` for hermetic empty ``env``).
    - Windows: ``%LOCALAPPDATA%\\agent-voice-input`` (fallback ``%USERPROFILE%\\.agent-voice-input``).
    """
    if is_windows():
        local_app_data = _env_get_ci(env, "LOCALAPPDATA")
        if local_app_data and _is_abs_path_str(local_app_data):
            return Path(local_app_data) / "agent-voice-input"
        user_home = resolve_env_home(env)
        if user_home:
            if explicit and _is_other_user_tilde_str(user_home):
                return None
            return Path(user_home) / ".agent-voice-input"
        if explicit:
            return None
        return Path.home() / ".agent-voice-input"

    raw_home = (env.get("HOME") or "").strip()
    if raw_home:
        if explicit and _is_other_user_tilde_str(raw_home):
            return None
        return Path(raw_home) / ".agent-voice-input"
    if explicit:
        return None
    return Path.home() / ".agent-voice-input"


def default_runtime_dir(
    env: Mapping[str, str], *, expand_fn: Callable[[str], Path]
) -> Path:
    """Resolve platform default runtime directory (without ``AGENT_VOICE_INPUT_RUNTIME_DIR``)."""
    if is_windows():
        local_app_data = _env_get_ci(env, "LOCALAPPDATA")
        if local_app_data and _is_abs_path_str(local_app_data):
            return Path(local_app_data) / "agent-voice-input" / "runtime"
        user_home = resolve_env_home(env)
        base = Path(user_home) if user_home else expand_fn("~")
        return base / ".agent-voice-input" / "runtime"

    xdg = (env.get("XDG_RUNTIME_DIR") or "").strip()
    xdg_path = Path(xdg) if xdg else None
    if xdg_path is not None and xdg_path.is_absolute():
        return xdg_path / "agent-voice-input"
    cache_home = (env.get("XDG_CACHE_HOME") or "").strip()
    cache_path = expand_fn(cache_home) if cache_home else None
    if cache_path is not None and cache_path.is_absolute():
        base_cache = cache_path
    else:
        base_cache = expand_fn("~") / ".cache"
    return base_cache / "agent-voice-input"


def default_cache_dir(
    env: Mapping[str, str], *, expand_fn: Callable[[str], Path]
) -> Path:
    """Resolve platform default cache directory."""
    if is_windows():
        explicit_home = _env_get_ci(env, "AGENT_VOICE_INPUT_HOME")
        if explicit_home:
            home_path = expand_fn(explicit_home)
            if home_path.is_absolute():
                return home_path / "cache"
        local_app_data = _env_get_ci(env, "LOCALAPPDATA")
        if local_app_data and _is_abs_path_str(local_app_data):
            return Path(local_app_data) / "agent-voice-input" / "cache"
        user_home = resolve_env_home(env)
        base = Path(user_home) if user_home else expand_fn("~")
        return base / ".agent-voice-input" / "cache"

    cache_home = (env.get("XDG_CACHE_HOME") or "").strip()
    cache_path = expand_fn(cache_home) if cache_home else None
    if cache_path is not None and cache_path.is_absolute():
        base_cache = cache_path
    else:
        base_cache = expand_fn("~") / ".cache"
    return base_cache / "agent-voice-input"


def _is_unc_or_device_path_str(raw: str) -> bool:
    """Return True if ``raw`` starts with any pair of slashes (``\\\\``, ``//``, ``/\\``, ``\\/``)."""
    s = (raw or "").strip()
    return len(s) >= 2 and s[0] in ("/", "\\") and s[1] in ("/", "\\")


def claude_desktop_data_roots(
    home: Path, env: Mapping[str, str] | None = None
) -> tuple[Path, ...]:
    """Return platform-specific Claude Desktop data roots (official, 3P, and Windows MSIX if present)."""
    home_str = str(home)
    home_is_unc = _is_unc_or_device_path_str(home_str)
    if not is_windows():
        if home_is_unc:
            return ()
        app_support = home / "Library" / "Application Support"
        return (app_support / "Claude", app_support / "Claude-3p")

    src_env = os.environ if env is None else env
    raw_cands: list[Path] = []
    appdata = _env_get_ci(src_env, "APPDATA")
    if appdata and not _is_unc_or_device_path_str(appdata) and _is_abs_path_str(appdata):
        ap = Path(appdata)
        raw_cands.extend((ap / "Claude", ap / "Claude-3p"))
    if not home_is_unc:
        roaming_home = home / "AppData" / "Roaming"
        raw_cands.extend((roaming_home / "Claude", roaming_home / "Claude-3p"))

    # Optional Windows Store / MSIX virtualized Roaming AppData under %LOCALAPPDATA%\Packages\Claude_*
    local_appdata = _env_get_ci(src_env, "LOCALAPPDATA")
    if local_appdata and not _is_unc_or_device_path_str(local_appdata) and _is_abs_path_str(local_appdata):
        local_base: Path | None = Path(local_appdata)
    elif not home_is_unc:
        local_base = home / "AppData" / "Local"
    else:
        local_base = None

    if local_base is not None and not _is_unc_or_device_path_str(str(local_base)):
        try:
            local_st = os.lstat(local_base)
            local_ok = not is_reparse_link(local_st) and stat.S_ISDIR(local_st.st_mode)
        except OSError:
            local_ok = False
        if local_ok:
            pkgs_dir = local_base / "Packages"
            try:
                pkgs_st = os.lstat(pkgs_dir)
                if not is_reparse_link(pkgs_st) and stat.S_ISDIR(pkgs_st.st_mode):
                    matched_pkgs = 0
                    with os.scandir(pkgs_dir) as it:
                        for entry in it:
                            ename = entry.name
                            if not ename or not ename.lower().startswith("claude_"):
                                continue
                            matched_pkgs += 1
                            if matched_pkgs > 128:
                                break
                            try:
                                est = entry.stat(follow_symlinks=False)
                                if is_reparse_link(est) or not stat.S_ISDIR(est.st_mode):
                                    continue
                            except OSError:
                                continue
                            msix_cur = Path(entry.path)
                            msix_ok = True
                            for seg in ("LocalCache", "Roaming", "Claude"):
                                msix_cur = msix_cur / seg
                                try:
                                    mst = os.lstat(msix_cur)
                                    if is_reparse_link(mst) or not stat.S_ISDIR(mst.st_mode):
                                        msix_ok = False
                                        break
                                except OSError:
                                    msix_ok = False
                                    break
                            if msix_ok:
                                raw_cands.append(msix_cur)
            except OSError:
                pass

    out: list[Path] = []
    seen_keys: set[str] = set()
    for cand in raw_cands:
        cand_str = str(cand)
        if _is_unc_or_device_path_str(cand_str):
            continue
        key = cand_str.replace("\\", "/").rstrip("/").lower()
        if key and key not in seen_keys:
            seen_keys.add(key)
            out.append(cand)
    return tuple(out)


def current_posix_uid() -> int | None:
    """Return ``os.getuid()`` on POSIX or ``None`` on Windows."""
    if is_windows():
        return None
    getuid = getattr(os, "getuid", None)
    return int(getuid()) if callable(getuid) else None


def has_open_posix_mode(st: os.stat_result) -> bool:
    """Return True iff ``st`` is a regular POSIX file with group/other permission bits set."""
    if is_windows():
        return False
    return stat.S_ISREG(st.st_mode) and (st.st_mode & 0o077) != 0


def _load_win32_console_api() -> _Win32ConsoleApi:  # pragma: no cover - Windows Win32 DLL loader
    global _WIN32_CONSOLE_API
    if _WIN32_CONSOLE_API is not None:
        return _WIN32_CONSOLE_API
    import ctypes

    c_int, c_u32, c_vp, c_wp = ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_wchar_p
    p_u32 = ctypes.POINTER(c_u32)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def _bind(name: str, argtypes: list[Any], restype: Any) -> Any:
        fn = getattr(k32, name)
        fn.argtypes, fn.restype = argtypes, restype
        return fn

    invalid_h = c_vp(-1).value
    api = _Win32ConsoleApi(
        create_file=_bind("CreateFileW", [c_wp, c_u32, c_u32, c_vp, c_u32, c_u32, c_vp], c_vp),
        get_console_mode=_bind("GetConsoleMode", [c_vp, p_u32], c_int),
        write_console=_bind("WriteConsoleW", [c_vp, c_wp, c_u32, p_u32, c_vp], c_int),
        close_handle=_bind("CloseHandle", [c_vp], c_int),
        c_uint32=c_u32,
        byref=ctypes.byref,
        invalid_handle_value=int(invalid_h if invalid_h is not None else -1),
    )
    _WIN32_CONSOLE_API = api
    return api


def write_windows_console_osc2(title: str) -> bool:
    """Write an OSC 2 title directly to ``CONOUT$`` via ``WriteConsoleW`` (never touches stdout)."""
    if not is_windows():
        return False
    clean = _OSC2_CTRL_RE.sub("", title or "")
    if not clean:
        return False
    payload = f"\x1b]2;{clean}\x07"
    try:
        api = _load_win32_console_api()
    except Exception:
        return False
    handle = api.create_file(
        "CONOUT$",
        _GENERIC_READ | _GENERIC_WRITE,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE,
        None,
        _OPEN_EXISTING,
        0,
        None,
    )
    if not handle or int(handle) in (-1, api.invalid_handle_value):
        return False
    try:
        mode = api.c_uint32(0)
        if not api.get_console_mode(handle, api.byref(mode)):
            return False
        if (int(mode.value) & _ENABLE_VIRTUAL_TERMINAL_PROCESSING) == 0:
            return False
        utf16_units = len(payload.encode("utf-16-le")) // 2
        written = api.c_uint32(0)
        ok = api.write_console(handle, payload, utf16_units, api.byref(written), None)
        return bool(ok) and int(written.value) == utf16_units
    except Exception:
        return False
    finally:
        try:
            api.close_handle(handle)
        except Exception:  # pragma: no cover - defensive handle close
            pass


def _load_win32_snapshot_api() -> _Win32SnapshotApi:  # pragma: no cover - Windows Win32 DLL loader
    global _WIN32_SNAPSHOT_API
    if _WIN32_SNAPSHOT_API is not None:
        return _WIN32_SNAPSHOT_API
    import ctypes

    c_int, c_u32, c_vp = ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p
    c_long = ctypes.c_long

    class _ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", c_u32),
            ("cntUsage", c_u32),
            ("th32ProcessID", c_u32),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", c_u32),
            ("cntThreads", c_u32),
            ("th32ParentProcessID", c_u32),
            ("pcPriClassBase", c_long),
            ("dwFlags", c_u32),
            ("szExeFile", ctypes.c_wchar * _MAX_PATH),
        ]

    def _make_entry() -> Any:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        return entry

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def _bind(name: str, argtypes: list[Any], restype: Any) -> Any:
        fn = getattr(k32, name)
        fn.argtypes, fn.restype = argtypes, restype
        return fn

    invalid_h = c_vp(-1).value
    api = _Win32SnapshotApi(
        create_toolhelp32_snapshot=_bind("CreateToolhelp32Snapshot", [c_u32, c_u32], c_vp),
        process32_first=_bind("Process32FirstW", [c_vp, c_vp], c_int),
        process32_next=_bind("Process32NextW", [c_vp, c_vp], c_int),
        close_handle=_bind("CloseHandle", [c_vp], c_int),
        make_entry=_make_entry,
        byref=ctypes.byref,
        get_last_error=ctypes.get_last_error,
        set_last_error=ctypes.set_last_error,
        invalid_handle_value=int(invalid_h if invalid_h is not None else -1),
    )
    _WIN32_SNAPSHOT_API = api
    return api


def _snapshot_windows_process_parents() -> dict[int, tuple[int, str]]:
    """Build lightweight ``{pid: (ppid, exe_name)}`` map via ``CreateToolhelp32Snapshot``."""
    if not is_windows():
        return {}
    try:
        api = _load_win32_snapshot_api()
    except Exception:
        return {}
    snap = api.create_toolhelp32_snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or int(snap) in (-1, api.invalid_handle_value):
        return {}
    table: dict[int, tuple[int, str]] = {}
    try:
        entry = api.make_entry()
        api.set_last_error(0)
        ok = api.process32_first(snap, api.byref(entry))
        if not ok:
            return {}
        while ok:
            pid = int(getattr(entry, "th32ProcessID", 0) or 0)
            ppid = int(getattr(entry, "th32ParentProcessID", 0) or 0)
            exe = str(getattr(entry, "szExeFile", "") or "").strip()
            if pid > 0:
                table[pid] = (ppid, exe)
            api.set_last_error(0)
            ok = api.process32_next(snap, api.byref(entry))
        if int(api.get_last_error()) != _ERROR_NO_MORE_FILES:
            return {}
    except Exception:
        return {}
    finally:
        try:
            api.close_handle(snap)
        except Exception:  # pragma: no cover - defensive handle close
            pass
    return table


def iter_windows_ancestor_chain(
    start_pid: int | None = None, *, max_hops: int = 16
) -> list[tuple[int, str]]:
    """Walk only the ancestor ``ppid`` chain from ``start_pid`` (bounded by ``max_hops``)."""
    if not is_windows():
        return []
    cur = int(os.getpid() if start_pid is None else start_pid)
    if cur <= 0:
        return []
    table = _snapshot_windows_process_parents()
    if not table:
        return []
    chain: list[tuple[int, str]] = []
    seen: set[int] = set()
    limit = max(1, int(max_hops))
    for _ in range(limit):
        if cur <= 0 or cur in seen:
            break
        seen.add(cur)
        info = table.get(cur)
        if info is None:
            break
        ppid, exe_name = info
        chain.append((cur, exe_name))
        if ppid <= 0 or ppid == cur:
            break
        cur = ppid
    return chain


def find_windows_ancestor_cli_pid(
    allowed_names: Collection[str],
    *,
    start_pid: int | None = None,
    max_hops: int = 16,
) -> int:
    """Return nearest ancestor PID matching ``allowed_names`` along ``start_pid``'s parent chain."""
    if not is_windows():
        return 0
    norm_allowed: set[str] = set()
    for raw in allowed_names:
        low = (raw or "").strip().lower()
        if not low:
            continue
        norm_allowed.add(low)
        if low.endswith(".exe"):
            norm_allowed.add(low[:-4])
        else:
            norm_allowed.add(low + ".exe")
    if not norm_allowed:
        return 0
    for pid, exe_name in iter_windows_ancestor_chain(start_pid=start_pid, max_hops=max_hops):
        base = exe_name.replace("\\", "/").rsplit("/", 1)[-1].lower()
        stem = base[:-4] if base.endswith(".exe") else base
        if base in norm_allowed or stem in norm_allowed:
            return pid
    return 0


def get_windows_process_creation_time(pid: int) -> int:
    """Return Win32 FILETIME 100ns creation timestamp (>0) for ``pid``, or ``0`` if unavailable."""
    if not is_windows() or pid <= 0 or pid > _WIN32_MAX_PID:
        return 0
    try:
        api = _load_win32_process_api()
    except Exception:
        return 0
    if api.get_process_times is None or api.c_uint64 is None:
        return 0
    api.set_last_error(0)
    handle = api.open_process(_PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
    if not handle:
        return 0
    try:
        ct = api.c_uint64(0)
        et = api.c_uint64(0)
        kt = api.c_uint64(0)
        ut = api.c_uint64(0)
        if not api.get_process_times(
            handle, api.byref(ct), api.byref(et), api.byref(kt), api.byref(ut)
        ):
            return 0
        val = int(ct.value)
        return val if val > 0 else 0
    except Exception:
        return 0
    finally:
        api.close_handle(handle)


def _exe_stem_matches_windows_cli(exe_stem: str, expected_cli: str) -> bool:
    if not exe_stem:
        return False
    if expected_cli == "agy":
        return exe_stem in _AGY_ALLOWED_WIN_EXES
    if expected_cli == "claude":
        return exe_stem == "claude" or exe_stem in _WIN_CLI_WRAPPER_EXES
    if expected_cli == "codex":
        return (
            exe_stem == "codex"
            or exe_stem.startswith(("codex-x86_64-", "codex-aarch64-"))
            or exe_stem in _WIN_CLI_WRAPPER_EXES
        )
    return False


def probe_windows_cli_process(
    pid: int,
    expected_cli: str,
    *,
    expected_created_at: int = 0,
) -> str:
    """Probe a Windows CLI PID and return ``'alive'``, ``'dead'``, or ``'indeterminate'``."""
    if (
        not is_windows()
        or pid <= 0
        or expected_created_at <= 0
        or expected_cli not in ("claude", "codex", "agy")
    ):
        return "dead"
    liveness = probe_pid_liveness(pid)
    if liveness == "gone":
        return "dead"
    if liveness != "alive":
        return "indeterminate"
    actual_ct = get_windows_process_creation_time(pid)
    if actual_ct <= 0:
        return "indeterminate"
    if actual_ct != expected_created_at:
        return "dead"
    table = _snapshot_windows_process_parents()
    if not table:
        return "indeterminate"
    info = table.get(int(pid))
    if info is None:
        return "dead"
    exe_base = info[1].replace("\\", "/").rsplit("/", 1)[-1].lower()
    exe_stem = exe_base[:-4] if exe_base.endswith(".exe") else exe_base
    return "alive" if _exe_stem_matches_windows_cli(exe_stem, expected_cli) else "dead"


def verify_windows_cli_process(
    pid: int,
    expected_cli: str,
    *,
    expected_created_at: int = 0,
) -> bool:
    """Fail-closed Windows PID liveness, mandatory creation-time, and executable identity check."""
    return (
        probe_windows_cli_process(pid, expected_cli, expected_created_at=expected_created_at)
        == "alive"
    )


def _load_win32_lock_probe_api() -> _Win32LockProbeApi:  # pragma: no cover - Windows Win32 DLL loader
    global _WIN32_LOCK_PROBE_API
    if _WIN32_LOCK_PROBE_API is not None:
        return _WIN32_LOCK_PROBE_API
    import ctypes

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", ctypes.c_uint32),
            ("OffsetHigh", ctypes.c_uint32),
            ("hEvent", ctypes.c_void_p),
        ]

    c_int, c_u32, c_vp, c_wp = ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_wchar_p
    ov_ptr = ctypes.POINTER(_OVERLAPPED)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def _bind(name: str, argtypes: list[Any], restype: Any) -> Any:
        fn = getattr(k32, name)
        fn.argtypes, fn.restype = argtypes, restype
        return fn

    invalid_h = c_vp(-1).value
    api = _Win32LockProbeApi(
        create_file=_bind("CreateFileW", [c_wp, c_u32, c_u32, c_vp, c_u32, c_u32, c_vp], c_vp),
        lock_file_ex=_bind("LockFileEx", [c_vp, c_u32, c_u32, c_u32, c_u32, ov_ptr], c_int),
        unlock_file_ex=_bind("UnlockFileEx", [c_vp, c_u32, c_u32, c_u32, ov_ptr], c_int),
        close_handle=_bind("CloseHandle", [c_vp], c_int),
        overlapped_cls=_OVERLAPPED,
        byref=ctypes.byref,
        get_last_error=ctypes.get_last_error,
        set_last_error=ctypes.set_last_error,
        invalid_handle_value=int(invalid_h if invalid_h is not None else -1),
    )
    _WIN32_LOCK_PROBE_API = api
    return api


def _probe_windows_file_lock_held(path: PathLike) -> str:
    """Non-blocking probe for an active lock on existing ``path``: ``'held'``, ``'unlocked'``, or ``'error'``."""
    raw = os.fspath(path)
    if os.name == "nt":
        try:
            api = _load_win32_lock_probe_api()
        except Exception:
            return "error"
        api.set_last_error(0)
        handle = api.create_file(
            raw,
            _GENERIC_READ | _GENERIC_WRITE,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
            None,
            _OPEN_EXISTING,
            0,
            None,
        )
        if not handle or int(handle) in (-1, api.invalid_handle_value):
            err = int(api.get_last_error())
            if err in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
                return "unlocked"
            # Do not treat ERROR_SHARING_VIOLATION (32) as lock evidence: it only reflects
            # share-mode mismatch rather than an active sentinel byte-range lock.
            return "error"
        try:
            ov = api.overlapped_cls()
            ov.Offset = 0
            ov.OffsetHigh = 0
            api.set_last_error(0)
            ok = api.lock_file_ex(
                handle,
                _LOCKFILE_EXCLUSIVE_LOCK | _LOCKFILE_FAIL_IMMEDIATELY,
                0,
                _WIN_LOCK_PROBE_FULL_LOW,
                _WIN_LOCK_PROBE_FULL_HIGH,
                api.byref(ov),
            )
            if ok:
                try:
                    api.unlock_file_ex(
                        handle,
                        0,
                        _WIN_LOCK_PROBE_FULL_LOW,
                        _WIN_LOCK_PROBE_FULL_HIGH,
                        api.byref(ov),
                    )
                except Exception:  # pragma: no cover - defensive unlock
                    pass
                return "unlocked"
            err = int(api.get_last_error())
            return "held" if err == _ERROR_LOCK_VIOLATION else "error"
        except Exception:
            return "error"
        finally:
            try:
                api.close_handle(handle)
            except Exception:  # pragma: no cover - defensive handle close
                pass

    try:
        fl = _zerokit_file_lock.acquire(raw, blocking=False, shared=False)
    except _zerokit_file_lock.LockBusyError:
        return "held"
    except OSError:
        return "error"
    try:
        fl.release()
    except OSError:  # pragma: no cover - defensive unlock
        pass
    return "unlocked"


def verify_windows_agy_presence_lock(
    lock_path: PathLike, *, owner_pid: int = 0, owner_created_at: int = 0
) -> str:
    """Fail-closed verification of an ``agy`` presence lock on native Windows.

    Returns ``'valid'``, ``'lock_released'``, ``'owner_unverified'``, or ``'invalid'``.
    """
    if not is_windows():
        return "owner_unverified"
    raw = os.fspath(lock_path)
    if not raw or _is_unc_or_device_path_str(raw):
        return "invalid"
    try:
        lst = os.lstat(raw)
    except FileNotFoundError:
        return "lock_released"
    except NotADirectoryError:
        return "invalid"
    except OSError:
        return "owner_unverified"
    if is_reparse_link(lst) or not stat.S_ISREG(lst.st_mode):
        return "invalid"
    if owner_pid <= 0 or owner_created_at <= 0:
        return "owner_unverified"
    liveness = probe_pid_liveness(owner_pid)
    if liveness == "gone":
        return "lock_released"
    if liveness != "alive":
        return "owner_unverified"
    actual_ct = get_windows_process_creation_time(owner_pid)
    if actual_ct <= 0:
        return "owner_unverified"
    if actual_ct != owner_created_at:
        return "lock_released"
    table = _snapshot_windows_process_parents()
    if not table:
        return "owner_unverified"
    info = table.get(int(owner_pid))
    if info is None:
        return "lock_released"
    exe_base = info[1].replace("\\", "/").rsplit("/", 1)[-1].lower()
    exe_stem = exe_base[:-4] if exe_base.endswith(".exe") else exe_base
    if not exe_stem or exe_stem not in _AGY_ALLOWED_WIN_EXES:
        return "lock_released"
    lock_state = _probe_windows_file_lock_held(raw)
    if lock_state == "held":
        return "valid"
    if lock_state == "unlocked":
        return "lock_released"
    return "owner_unverified"


def is_posix_system_symlink_root(path_str: str) -> bool:
    """Return True for macOS/POSIX top-level system symlinks (``/var``, ``/tmp``, ``/etc``) on non-NT hosts."""
    return os.name != "nt" and path_str in ("/var", "/tmp", "/etc")


def validate_local_windows_dir(path_str: str, *, stop_at: Path | None = None) -> str:
    """Verify ``path_str`` is a local non-UNC, non-reparse directory top-down before calling ``realpath``/``isdir``."""
    raw = (path_str or "").strip()
    if not raw or "\x00" in raw or _is_unc_or_device_path_str(raw):
        return ""
    if not _is_abs_path_str(raw):
        return ""
    target = Path(raw)
    if ".." in target.parts:
        return ""
    chain: list[Path] = []
    cur = target
    while len(chain) < 64:
        chain.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    else:
        return ""
    chain.reverse()
    start_idx = 0
    if stop_at is not None:
        stop_key = str(stop_at).replace("\\", "/").rstrip("/").lower()
        for idx, anc in enumerate(chain):
            if str(anc).replace("\\", "/").rstrip("/").lower() == stop_key:
                start_idx = idx
                break
    for anc in chain[start_idx:]:
        anc_str = str(anc)
        if _is_unc_or_device_path_str(anc_str):
            return ""
        if is_posix_system_symlink_root(anc_str):
            continue
        try:
            st = os.lstat(anc)
        except OSError:
            return ""
        if is_reparse_link(st) or not stat.S_ISDIR(st.st_mode):
            return ""
    try:
        real = os.path.realpath(raw)
    except OSError:
        return ""
    if not real or _is_unc_or_device_path_str(real):
        return ""
    try:
        rst = os.lstat(real)
        if is_reparse_link(rst) or not stat.S_ISDIR(rst.st_mode):
            return ""
    except OSError:
        return ""
    return real


def _query_windows_known_documents_dir() -> str:  # pragma: no cover - Windows Win32 Shell API
    """Query Win32 ``SHGetKnownFolderPath(FOLDERID_Documents)``, returning ``''`` on failure."""
    if os.name != "nt":
        return ""
    import ctypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    # FOLDERID_Documents: {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
    folder_id = _GUID(
        0xFDD39AD0,
        0x238F,
        0x46AF,
        (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7),
    )
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    sh_get = shell32.SHGetKnownFolderPath
    sh_get.argtypes = [ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    sh_get.restype = ctypes.c_long
    co_free = ole32.CoTaskMemFree
    co_free.argtypes = [ctypes.c_void_p]
    co_free.restype = None

    psz_path = ctypes.c_void_p(0)
    try:
        hr = int(sh_get(ctypes.byref(folder_id), 0, None, ctypes.byref(psz_path)))
        if hr != 0 or not psz_path.value:
            return ""
        return str(ctypes.wstring_at(psz_path.value)).strip()
    except Exception:
        return ""
    finally:
        if psz_path.value:
            try:
                co_free(psz_path.value)
            except Exception:
                pass


_WIN_DOCS_ISOLATION_ENV_KEYS: tuple[str, ...] = (
    "USERPROFILE",
    "HOME",
    "OneDrive",
    "OneDriveCommercial",
    "OneDriveConsumer",
)


def _env_matches_host_for_windows_docs(env: Mapping[str, str] | None) -> bool:
    """Return True when ``env`` is host environment (or a copy without sandbox overrides on user/OneDrive keys)."""
    if env is None or env is os.environ:
        return True
    if not env:
        return False
    for key in _WIN_DOCS_ISOLATION_ENV_KEYS:
        if _env_get_ci(env, key) != _env_get_ci(os.environ, key):
            return False
    return True


def windows_documents_dir(
    home: Path,
    env: Mapping[str, str] | None = None,
    *,
    home_explicit: bool = False,
) -> Path:
    """Resolve Windows user Documents directory (Known Folder API, OneDrive redirection, and test isolation)."""
    if is_windows() and not home_explicit and _env_matches_host_for_windows_docs(env):
        known = _query_windows_known_documents_dir()
        if known and validate_local_windows_dir(known):
            return Path(known)
    src_env = None if (home_explicit and env is None) else (os.environ if env is None else env)
    if src_env is not None:
        for key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            od_raw = _env_get_ci(src_env, key)
            if not od_raw or _is_unc_or_device_path_str(od_raw) or not _is_abs_path_str(od_raw):
                continue
            od_docs = Path(od_raw) / "Documents"
            if validate_local_windows_dir(str(od_docs)):
                has_ps = any(
                    bool(validate_local_windows_dir(str(od_docs / sub), stop_at=od_docs))
                    and (od_docs / sub).is_dir()
                    for sub in ("PowerShell", "WindowsPowerShell")
                )
                home_docs = home / "Documents"
                if has_ps or not (
                    bool(validate_local_windows_dir(str(home_docs))) and home_docs.is_dir()
                ):
                    return od_docs
    return home / "Documents"


def stop_ipc_failed_grace_wait_sec(graceful_timeout_sec: float) -> float:
    """Return Phase-1 grace wait after failed stop IPC (0 on POSIX; full graceful timeout on Windows before TerminateProcess)."""
    if not is_windows():
        return 0.0
    return max(0.0, float(graceful_timeout_sec))


def try_read_native_process_cmdline(pid: int) -> tuple[bool, list[str] | None]:
    """Return ``(handled, tokens)``; on Windows CIM is authoritative so callers never fall back to POSIX ``ps``."""
    if not is_windows():
        return False, None
    return True, read_windows_process_cmdline(pid)


def _parse_windows_cmdline_tokens(line: str) -> list[str]:
    s = (line or "").strip()
    if not s:
        return []
    try:
        tokens = shlex.split(s, posix=False)
    except ValueError:
        tokens = s.split()
    return [tok[1:-1] if (len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"') else tok for tok in tokens if tok]


def read_windows_process_cmdline(
    pid: int,
    *,
    env: Mapping[str, str] | None = None,
    timeout_sec: float = 2.0,
    subprocess_run: Callable[..., Any] = subprocess.run,
) -> list[str] | None:
    """Best-effort read of argv tokens for ``pid`` on Windows via pinned PowerShell 5.1 CIM."""
    if not is_windows() or pid <= 0 or pid > _WIN32_MAX_PID:
        return None
    src = os.environ if env is None else env
    sys_root = _env_get_ci(src, "SystemRoot") or _env_get_ci(src, "WINDIR") or r"C:\Windows"
    ps_exe = str(Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    if not os.path.isfile(ps_exe):
        return None
    ps_cmd = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"
    )
    try:
        proc = subprocess_run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.2, float(timeout_sec)),
            check=False,
            **hidden_subprocess_kwargs(),
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    toks = _parse_windows_cmdline_tokens(proc.stdout or "")
    return toks if toks else None


def read_windows_process_cmdlines(
    pids: Collection[int],
    *,
    env: Mapping[str, str] | None = None,
    timeout_sec: float = 2.0,
    subprocess_run: Callable[..., Any] = subprocess.run,
) -> dict[int, list[str]]:
    """Batch-read argv tokens for multiple ``pids`` on Windows in a single PowerShell 5.1 CIM query."""
    if not is_windows():
        return {}
    valid: list[int] = []
    seen: set[int] = set()
    for raw_pid in pids:
        try:
            p = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if 0 < p <= _WIN32_MAX_PID and p not in seen:
            seen.add(p)
            valid.append(p)
    if not valid:
        return {}
    if len(valid) == 1:
        toks = read_windows_process_cmdline(
            valid[0], env=env, timeout_sec=timeout_sec, subprocess_run=subprocess_run
        )
        return {valid[0]: toks} if toks else {}
    src = os.environ if env is None else env
    sys_root = _env_get_ci(src, "SystemRoot") or _env_get_ci(src, "WINDIR") or r"C:\Windows"
    ps_exe = str(Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    if not os.path.isfile(ps_exe):
        return {}
    filt = " OR ".join(f"ProcessId={p}" for p in valid)
    ps_cmd = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        f"$items = @(Get-CimInstance Win32_Process -Filter '{filt}' | "
        "ForEach-Object { @{ pid = [int]$_.ProcessId; cmd = [string]$_.CommandLine } }); "
        "ConvertTo-Json -InputObject $items -Compress"
    )
    try:
        proc = subprocess_run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.2, float(timeout_sec)),
            check=False,
            **hidden_subprocess_kwargs(),
        )
    except Exception:
        return {}
    if proc.returncode != 0:
        return {}
    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return {}
    try:
        parsed = json.loads(raw_out)
    except ValueError:
        return {}
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        return {}
    out: dict[int, list[str]] = {}
    for row in parsed:
        if not isinstance(row, dict):
            continue
        try:
            rpid = int(row.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if rpid not in seen:
            continue
        toks = _parse_windows_cmdline_tokens(str(row.get("cmd") or ""))
        if toks:
            out[rpid] = toks
    return out


@contextmanager
def acquire_dir_lock(
    directory: PathLike,
    *,
    blocking: bool,
    timeout: float | None = None,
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
        acq_kw: dict[str, Any] = {"blocking": blocking, "mode": 0o600}
        if timeout is not None:
            acq_kw["timeout"] = timeout
        with _zerokit_file_lock.acquire(lock_path, **acq_kw):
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
        fd_kw: dict[str, Any] = {"blocking": blocking}
        if timeout is not None:
            fd_kw["timeout"] = timeout
        with _zerokit_file_lock.fd_lock(dfd, **fd_kw):
            yield
    finally:
        _close_quietly(dfd)


__all__ = [
    "ChildProcessTree",
    "StdinPipeWriteError",
    "StdinPipeWriter",
    "Win32JobObject",
    "acquire_dir_lock",
    "atomic_write_private_bytes",
    "chmod_private",
    "claude_desktop_data_roots",
    "current_posix_uid",
    "default_app_home_dir",
    "default_cache_dir",
    "default_runtime_dir",
    "detached_daemon_popen_kwargs",
    "env_lookup_ci",
    "expand_explicit_local_cli_path",
    "fchmod_private",
    "filter_child_env",
    "find_local_cli_in_path",
    "find_windows_ancestor_cli_pid",
    "harden_private_acl",
    "has_open_posix_mode",
    "hidden_subprocess_kwargs",
    "host_platform_tag",
    "inspect_explicit_local_cli_bin",
    "inspect_local_cli_candidate",
    "inspect_local_cli_in_path",
    "is_hermetic_env",
    "is_launchable_local_cli",
    "is_owned_by_current_user",
    "is_private_path",
    "is_process_tree_alive",
    "is_reparse_link",
    "is_windows",
    "is_wsl_or_posix_host",
    "iter_windows_ancestor_chain",
    "local_cli_fallback_candidates",
    "mkdir_private",
    "needs_socket_read_abort_poll",
    "pid_is_alive",
    "posix_process_group_alive",
    "probe_pid_liveness",
    "process_tree_eof_grace_sec",
    "read_windows_process_cmdline",
    "read_windows_process_cmdlines",
    "resolve_detached_python_executable",
    "resolve_env_home",
    "resolve_isolated_home",
    "resolve_local_cli_command",
    "spawn_detached_daemon",
    "spawn_process_tree",
    "stop_ipc_failed_grace_wait_sec",
    "terminate_process",
    "termination_signal_label",
    "try_read_native_process_cmdline",
    "verify_private_dir",
    "verify_private_regular_file",
    "verify_windows_agy_presence_lock",
    "windows_documents_dir",
    "write_windows_console_osc2",
]
