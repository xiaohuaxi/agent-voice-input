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
import shlex
import signal
import stat
import subprocess
import sys
from typing import Any, Callable, Iterator, Mapping, Union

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


def is_windows() -> bool:
    """Return True when running on native Windows (``os.name == 'nt'``)."""
    return os.name == "nt"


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
    line = (proc.stdout or "").strip()
    if not line:
        return None
    try:
        tokens = shlex.split(line, posix=False)
    except ValueError:
        tokens = line.split()
    return [tok[1:-1] if (len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"') else tok for tok in tokens if tok]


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
    "harden_private_acl",
    "has_open_posix_mode",
    "hidden_subprocess_kwargs",
    "is_owned_by_current_user",
    "is_reparse_link",
    "is_windows",
    "mkdir_private",
    "pid_is_alive",
    "probe_pid_liveness",
    "read_windows_process_cmdline",
    "resolve_detached_python_executable",
    "resolve_env_home",
    "spawn_detached_daemon",
    "stop_ipc_failed_grace_wait_sec",
    "supports_local_cli_refiners",
    "terminate_process",
    "termination_signal_label",
    "try_read_native_process_cmdline",
    "verify_private_dir",
]
