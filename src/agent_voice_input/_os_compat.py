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
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import subprocess
import sys
from typing import Any, Callable, Collection, Iterator, Mapping, Union

from ._vendor.py_zerokit import file_lock as _zerokit_file_lock

PathLike = Union[str, "os.PathLike[str]"]

_SYNCHRONIZE = 0x00100000
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_WAIT_TIMEOUT = 0x00000102
_WIN32_MAX_PID = 0xFFFFFFFF

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_TOKEN_OWNER = 4
_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SDDL_REVISION_1 = 1
_ERROR_INSUFFICIENT_BUFFER = 122

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_OPEN_EXISTING = 3
_ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_LOCK_VIOLATION = 33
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
_WIN32_JOB_API: _Win32JobApi | None = None
_WIN32_SECURITY_API: _Win32SecurityApi | None = None
_WIN32_CONSOLE_API: _Win32ConsoleApi | None = None
_WIN32_SNAPSHOT_API: _Win32SnapshotApi | None = None
_WIN32_LOCK_PROBE_API: _Win32LockProbeApi | None = None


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


def supports_local_cli_refiners() -> bool:
    """Return True on platforms supporting local CLI refiner subprocesses (native Windows planned for M3)."""
    return sys.platform != "win32"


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


def _load_win32_job_api() -> _Win32JobApi:  # pragma: no cover - Windows Win32 DLL loader
    global _WIN32_JOB_API
    if _WIN32_JOB_API is not None:
        return _WIN32_JOB_API
    import ctypes

    c_int, c_u32, c_vp, c_wp = ctypes.c_int, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_wchar_p
    _, _, _JobExtendedLimitInfo = _build_job_limit_structs(ctypes.c_size_t)

    def _make_kill_on_close_info() -> tuple[Any, int]:
        info = _JobExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        return ctypes.byref(info), ctypes.sizeof(info)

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
    )
    _WIN32_JOB_API = api
    return api


class Win32JobObject:
    """Thin RAII wrapper around a Win32 Job Object configured with ``KILL_ON_JOB_CLOSE``."""

    def __init__(self, handle: int, api: _Win32JobApi) -> None:
        self._handle: int | None = int(handle)
        self._api = api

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
        return self._handle is None

    def assign_process(self, proc_or_pid: Any) -> tuple[bool, str]:
        """Bind a subprocess (or PID) to this Job Object; returns ``(ok, error_detail)``."""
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

    def close(self) -> None:
        """Idempotently close the Job Object handle (terminating all assigned processes)."""
        h, self._handle = self._handle, None
        if h is not None:
            try:
                self._api.close_handle(h)
            except Exception:  # pragma: no cover - defensive handle close
                pass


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
        ok = api.process32_first(snap, api.byref(entry))
        while ok:
            pid = int(getattr(entry, "th32ProcessID", 0) or 0)
            ppid = int(getattr(entry, "th32ParentProcessID", 0) or 0)
            exe = str(getattr(entry, "szExeFile", "") or "").strip()
            if pid > 0:
                table[pid] = (ppid, exe)
            ok = api.process32_next(snap, api.byref(entry))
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


def verify_windows_cli_process(
    pid: int,
    expected_cli: str,
    *,
    expected_created_at: int = 0,
) -> bool:
    """Fail-closed Windows PID liveness, mandatory creation-time, and executable identity check."""
    if (
        not is_windows()
        or pid <= 0
        or expected_created_at <= 0
        or expected_cli not in ("claude", "codex", "agy")
    ):
        return False
    if probe_pid_liveness(pid) != "alive":
        return False
    actual_ct = get_windows_process_creation_time(pid)
    if actual_ct <= 0 or actual_ct != expected_created_at:
        return False
    table = _snapshot_windows_process_parents()
    if not table:
        return False
    info = table.get(int(pid))
    if info is None:
        return False
    exe_base = info[1].replace("\\", "/").rsplit("/", 1)[-1].lower()
    exe_stem = exe_base[:-4] if exe_base.endswith(".exe") else exe_base
    return _exe_stem_matches_windows_cli(exe_stem, expected_cli)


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
    "Win32JobObject",
    "acquire_dir_lock",
    "chmod_private",
    "claude_desktop_data_roots",
    "current_posix_uid",
    "default_app_home_dir",
    "default_cache_dir",
    "default_runtime_dir",
    "detached_daemon_popen_kwargs",
    "fchmod_private",
    "find_windows_ancestor_cli_pid",
    "harden_private_acl",
    "has_open_posix_mode",
    "hidden_subprocess_kwargs",
    "host_platform_tag",
    "is_owned_by_current_user",
    "is_reparse_link",
    "is_windows",
    "is_wsl_or_posix_host",
    "iter_windows_ancestor_chain",
    "mkdir_private",
    "pid_is_alive",
    "probe_pid_liveness",
    "read_windows_process_cmdline",
    "read_windows_process_cmdlines",
    "resolve_detached_python_executable",
    "resolve_env_home",
    "spawn_detached_daemon",
    "stop_ipc_failed_grace_wait_sec",
    "supports_local_cli_refiners",
    "terminate_process",
    "termination_signal_label",
    "try_read_native_process_cmdline",
    "verify_private_dir",
    "verify_windows_agy_presence_lock",
    "windows_documents_dir",
    "write_windows_console_osc2",
]
