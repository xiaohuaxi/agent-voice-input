"""Cross-platform private filesystem primitives (POSIX mode and Windows NTFS ACL).

Provides strict ownership checks, read-only privacy audits, private directory
creation/verification, exclusive private file creation, and crash-safe private
atomic writes using only the Python 3.9+ standard library.

Platform and security boundaries:

- **POSIX**: Checks effective UID (``os.geteuid()``) and classic POSIX mode
  bits (``0o600`` for files, ``0o700`` for directories, requiring
  ``(mode & 0o077) == 0``). Extended platform ACLs (such as macOS ``chmod +a``
  entries) are not inspected. Filesystems that silently ignore permission bits
  (such as exFAT/vfat or some FUSE mounts) are rejected with
  ``OSError(errno.ENOTSUP, ...)`` on creation and hardening operations.
- **Windows**: Requires a volume supporting ``FILE_PERSISTENT_ACLS`` (such as
  local NTFS); FAT32/exFAT and other volumes without persistent ACLs fail with
  ``OSError(errno.ENOTSUP, ...)`` rather than silently degrading. Ownership
  matches the current process ``TokenUser`` SID, plus the process's own
  ``TokenOwner`` SID only when that ``TokenOwner`` is ``LOCAL SYSTEM``
  (``S-1-5-18``) or ``BUILTIN\\Administrators`` (``S-1-5-32-544``) (so
  non-elevated processes still accept only ``TokenUser`` and reject
  ``BUILTIN\\Administrators``-owned objects, while elevated processes accept
  objects created with their kernel default owner; non-privileged group
  ``TokenOwner`` SIDs remain rejected fail-closed). Newly created private
  directories and files still write explicit ``O:<user_sid>D:P(...)`` so even
  elevated creation remains owned by ``TokenUser``. Private DACLs require
  ``SE_DACL_PROTECTED`` and allow only ``TokenUser``, ``LOCAL SYSTEM``
  (``S-1-5-18``), and ``BUILTIN\\Administrators`` (``S-1-5-32-544``).
  ``INHERIT_ONLY_ACE`` allow entries are audited against the same allowlist
  (fail-closed, so entries such as ``CREATOR OWNER`` ``OICIIO`` fail privacy
  checks until hardened).
- **Network filesystems & parent directories**: Network shares (SMB/NFS) and
  hostile parent directories are outside the confidentiality/integrity boundary.
  A broad-permission parent directory (e.g. ``0o755`` or Windows readable
  parent) is preserved without modifying its ACL, so file contents remain
  private, but same-directory writers with delete/rename privileges (including
  Windows ``FILE_DELETE_CHILD``) can still unlink or replace entries.
"""

from __future__ import annotations

from dataclasses import dataclass
import errno
import os
import stat
from typing import Any, Optional, Union

from .atomic_io import (
    DirectorySyncError,
    UnsafeTargetError,
    _atomic_write_bytes_impl,
)

PathLike = Union[str, "os.PathLike[str]"]

_ENOTSUP = getattr(errno, "ENOTSUP", getattr(errno, "EOPNOTSUPP", errno.EINVAL))

# Windows reparse & file attribute constants
_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
_FILE_ATTRIBUTE_DEVICE = 0x00000040
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_REPARSE_TAG_NAME_SURROGATE_BIT = 0x20000000

# Windows volume, handle, and security constants
_FILE_PERSISTENT_ACLS = 0x00000008
_FILE_TYPE_DISK = 0x0001
_FILE_ATTRIBUTE_TAG_INFO_CLASS = 9

_GENERIC_WRITE = 0x40000000
_FILE_READ_ATTRIBUTES = 0x00000080
_READ_CONTROL = 0x00020000
_WRITE_DAC = 0x00040000
_FILE_SHARE_ALL = 0x00000007  # READ | WRITE | DELETE
_CREATE_NEW = 1
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000

_TOKEN_QUERY = 0x0008
_TOKEN_USER_CLASS = 1
_TOKEN_OWNER_CLASS = 4
_ERROR_ACCESS_DENIED = 5
_ERROR_INSUFFICIENT_BUFFER = 122
_ERROR_ALREADY_EXISTS = 183

_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SDDL_REVISION_1 = 1

_SE_DACL_PRESENT = 0x0004
_SE_DACL_PROTECTED = 0x1000
_ACL_SIZE_INFORMATION_CLASS = 2
_ACL_HEADER_SIZE = 8

_ACCESS_ALLOWED_ACE_TYPE = 0
_ACCESS_DENIED_ACE_TYPE = 1
# OBJECT_INHERIT | CONTAINER_INHERIT | NO_PROPAGATE_INHERIT | INHERIT_ONLY | INHERITED
_KNOWN_DACL_ACE_FLAGS = 0x1F
_ACE_SID_OFFSET = 8
_SID_HEADER_SIZE = 8
_SID_REVISION = 1
_SID_MAX_SUB_AUTHORITIES = 15

_SID_LOCAL_SYSTEM = "S-1-5-18"
_SID_BUILTIN_ADMINS = "S-1-5-32-544"

_WIN_RESERVED_DEVICE_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
        "COM\u00b9",
        "COM\u00b2",
        "COM\u00b3",
        "LPT\u00b9",
        "LPT\u00b2",
        "LPT\u00b3",
    }
)

_WIN32_ERRNO_MAP: dict[int, tuple[type[OSError], int]] = {
    2: (FileNotFoundError, errno.ENOENT),
    3: (FileNotFoundError, errno.ENOENT),
    5: (PermissionError, errno.EACCES),
    32: (PermissionError, errno.EACCES),
    80: (FileExistsError, errno.EEXIST),
    123: (OSError, errno.EINVAL),
    183: (FileExistsError, errno.EEXIST),
    267: (NotADirectoryError, errno.ENOTDIR),
    1314: (PermissionError, errno.EPERM),
}


@dataclass(frozen=True)
class _Win32SecurityApi:
    token_user_cls: Any
    token_owner_cls: Any
    security_attributes_cls: Any
    acl_size_info_cls: Any
    file_attr_tag_info_cls: Any
    invalid_handle_value: int
    byref: Any
    sizeof: Any
    c_void_p: Any
    c_int: Any
    c_uint16: Any
    c_uint32: Any
    create_string_buffer: Any
    string_at: Any
    wstring_at: Any
    get_last_error: Any
    set_last_error: Any
    win_error: Any
    open_osfhandle: Any
    get_current_process: Any
    close_handle: Any
    local_free: Any
    create_file: Any
    create_directory: Any
    get_file_type: Any
    get_file_info_by_handle_ex: Any
    get_volume_info_by_handle: Any
    open_process_token: Any
    get_token_information: Any
    convert_sid_to_string_sid: Any
    convert_string_sd_to_sd: Any
    get_security_descriptor_control: Any
    get_security_descriptor_dacl: Any
    get_security_info: Any
    set_security_info: Any
    get_acl_information: Any
    get_ace: Any


_WIN32_API: Optional[_Win32SecurityApi] = None


def _load_win32_security_api() -> _Win32SecurityApi:
    global _WIN32_API
    if _WIN32_API is not None:
        return _WIN32_API

    import ctypes
    import msvcrt

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Sid", ctypes.c_void_p),
            ("Attributes", ctypes.c_uint32),
        ]

    class _TOKEN_USER(ctypes.Structure):
        _fields_ = [("User", _SID_AND_ATTRIBUTES)]

    class _TOKEN_OWNER(ctypes.Structure):
        _fields_ = [("Owner", ctypes.c_void_p)]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", ctypes.c_uint32),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", ctypes.c_int),
        ]

    class _ACL_SIZE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("AceCount", ctypes.c_uint32),
            ("AclBytesInUse", ctypes.c_uint32),
            ("AclBytesFree", ctypes.c_uint32),
        ]

    class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
        _fields_ = [
            ("FileAttributes", ctypes.c_uint32),
            ("ReparseTag", ctypes.c_uint32),
        ]

    c_void_p = ctypes.c_void_p
    c_int = ctypes.c_int
    c_uint16 = ctypes.c_uint16
    c_uint32 = ctypes.c_uint32
    c_wchar_p = ctypes.c_wchar_p
    sa_ptr = ctypes.POINTER(_SECURITY_ATTRIBUTES)
    u16_ptr = ctypes.POINTER(c_uint16)
    u32_ptr = ctypes.POINTER(c_uint32)
    int_ptr = ctypes.POINTER(c_int)
    void_pp = ctypes.POINTER(c_void_p)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    get_current_process = kernel32.GetCurrentProcess
    get_current_process.argtypes = []
    get_current_process.restype = c_void_p

    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [c_void_p]
    close_handle.restype = c_int

    local_free = kernel32.LocalFree
    local_free.argtypes = [c_void_p]
    local_free.restype = c_void_p

    create_file = kernel32.CreateFileW
    create_file.argtypes = [c_wchar_p, c_uint32, c_uint32, sa_ptr, c_uint32, c_uint32, c_void_p]
    create_file.restype = c_void_p

    create_directory = kernel32.CreateDirectoryW
    create_directory.argtypes = [c_wchar_p, sa_ptr]
    create_directory.restype = c_int

    get_file_type = kernel32.GetFileType
    get_file_type.argtypes = [c_void_p]
    get_file_type.restype = c_uint32

    get_file_info_by_handle_ex = kernel32.GetFileInformationByHandleEx
    get_file_info_by_handle_ex.argtypes = [c_void_p, c_int, c_void_p, c_uint32]
    get_file_info_by_handle_ex.restype = c_int

    get_volume_info_by_handle = kernel32.GetVolumeInformationByHandleW
    get_volume_info_by_handle.argtypes = [
        c_void_p,
        c_wchar_p,
        c_uint32,
        u32_ptr,
        u32_ptr,
        u32_ptr,
        c_wchar_p,
        c_uint32,
    ]
    get_volume_info_by_handle.restype = c_int

    open_process_token = advapi32.OpenProcessToken
    open_process_token.argtypes = [c_void_p, c_uint32, void_pp]
    open_process_token.restype = c_int

    get_token_information = advapi32.GetTokenInformation
    get_token_information.argtypes = [c_void_p, c_int, c_void_p, c_uint32, u32_ptr]
    get_token_information.restype = c_int

    convert_sid_to_string_sid = advapi32.ConvertSidToStringSidW
    convert_sid_to_string_sid.argtypes = [c_void_p, void_pp]
    convert_sid_to_string_sid.restype = c_int

    convert_string_sd_to_sd = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert_string_sd_to_sd.argtypes = [c_wchar_p, c_uint32, void_pp, u32_ptr]
    convert_string_sd_to_sd.restype = c_int

    get_security_descriptor_control = advapi32.GetSecurityDescriptorControl
    get_security_descriptor_control.argtypes = [c_void_p, u16_ptr, u32_ptr]
    get_security_descriptor_control.restype = c_int

    get_security_descriptor_dacl = advapi32.GetSecurityDescriptorDacl
    get_security_descriptor_dacl.argtypes = [c_void_p, int_ptr, void_pp, int_ptr]
    get_security_descriptor_dacl.restype = c_int

    get_security_info = advapi32.GetSecurityInfo
    get_security_info.argtypes = [
        c_void_p,
        c_uint32,
        c_uint32,
        void_pp,
        void_pp,
        void_pp,
        void_pp,
        void_pp,
    ]
    get_security_info.restype = c_uint32

    set_security_info = advapi32.SetSecurityInfo
    set_security_info.argtypes = [
        c_void_p,
        c_uint32,
        c_uint32,
        c_void_p,
        c_void_p,
        c_void_p,
        c_void_p,
    ]
    set_security_info.restype = c_uint32

    get_acl_information = advapi32.GetAclInformation
    get_acl_information.argtypes = [c_void_p, c_void_p, c_uint32, c_int]
    get_acl_information.restype = c_int

    get_ace = advapi32.GetAce
    get_ace.argtypes = [c_void_p, c_uint32, void_pp]
    get_ace.restype = c_int

    invalid_handle = c_void_p(-1).value
    assert invalid_handle is not None  # pragma: no cover - ctypes invariant

    api = _Win32SecurityApi(
        token_user_cls=_TOKEN_USER,
        token_owner_cls=_TOKEN_OWNER,
        security_attributes_cls=_SECURITY_ATTRIBUTES,
        acl_size_info_cls=_ACL_SIZE_INFORMATION,
        file_attr_tag_info_cls=_FILE_ATTRIBUTE_TAG_INFO,
        invalid_handle_value=invalid_handle,
        byref=ctypes.byref,
        sizeof=ctypes.sizeof,
        c_void_p=c_void_p,
        c_int=c_int,
        c_uint16=c_uint16,
        c_uint32=c_uint32,
        create_string_buffer=ctypes.create_string_buffer,
        string_at=ctypes.string_at,
        wstring_at=ctypes.wstring_at,
        get_last_error=ctypes.get_last_error,
        set_last_error=ctypes.set_last_error,
        win_error=ctypes.WinError,
        open_osfhandle=msvcrt.open_osfhandle,
        get_current_process=get_current_process,
        close_handle=close_handle,
        local_free=local_free,
        create_file=create_file,
        create_directory=create_directory,
        get_file_type=get_file_type,
        get_file_info_by_handle_ex=get_file_info_by_handle_ex,
        get_volume_info_by_handle=get_volume_info_by_handle,
        open_process_token=open_process_token,
        get_token_information=get_token_information,
        convert_sid_to_string_sid=convert_sid_to_string_sid,
        convert_string_sd_to_sd=convert_string_sd_to_sd,
        get_security_descriptor_control=get_security_descriptor_control,
        get_security_descriptor_dacl=get_security_descriptor_dacl,
        get_security_info=get_security_info,
        set_security_info=set_security_info,
        get_acl_information=get_acl_information,
        get_ace=get_ace,
    )
    _WIN32_API = api
    return api


# ---------------------------------------------------------------------------
# Pure helpers (path safety, SDDL, ACE/SID validation, error mapping)
# ---------------------------------------------------------------------------


def _fspath_str(path: PathLike) -> str:
    path_str = os.fspath(path)
    if not isinstance(path_str, str):
        raise TypeError(f"path must be str or os.PathLike[str], got {type(path_str).__name__}")
    if "\x00" in path_str:
        raise ValueError("path must not contain embedded null characters")
    return path_str


def _strip_trailing_slashes(path_str: str) -> tuple[str, bool]:
    if not path_str:
        return "", False
    if os.name == "nt":
        stripped = path_str.rstrip("/\\")
        had_trailing = stripped != path_str
        if not stripped:
            return path_str[:1], False
        # Preserve volume root slash ONLY when input already had a trailing slash;
        # bare drive-relative "C:" denotes that drive's CWD and must not become "C:\\".
        if (
            len(stripped) == 2
            and stripped[0].isascii()
            and stripped[0].isalpha()
            and stripped[1] == ":"
        ):
            return (stripped + "\\", False) if had_trailing else (stripped, False)
        # Preserve trailing backslash on extended-length drive roots ("\\\\?\\C:\\").
        if (
            len(stripped) == 6
            and stripped.startswith(("\\\\?\\", "//?/"))
            and stripped[4].isascii()
            and stripped[4].isalpha()
            and stripped[5] == ":"
        ):
            return (stripped + "\\", False) if had_trailing else (stripped, False)
        # Preserve trailing backslash on UNC share roots ("\\\\server\\share\\").
        if stripped.startswith(("\\\\", "//")) and not stripped.startswith(
            ("\\\\?\\", "//?/", "\\\\.\\", "//./")
        ):
            norm_unc = stripped.replace("/", "\\")
            if norm_unc[2:].count("\\") == 1:
                return (stripped + "\\", False) if had_trailing else (stripped, False)
        # Paths ending in ".", "..", "C:.", or "C:.." syntactically require a
        # directory target and must not normalize into a regular file target.
        norm_tail_src = stripped.replace("/", "\\")
        if (
            len(norm_tail_src) >= 2
            and norm_tail_src[0].isascii()
            and norm_tail_src[0].isalpha()
            and norm_tail_src[1] == ":"
        ):
            norm_tail_src = norm_tail_src[2:]
        tail = norm_tail_src.rsplit("\\", 1)[-1]
        requires_dir = had_trailing or tail in (".", "..")
        return stripped, requires_dir
    stripped = path_str.rstrip("/")
    if not stripped:
        return "/", False
    return stripped, stripped != path_str


def _anchor_posix_path(path_str: str) -> str:
    """Anchor a relative POSIX path once against CWD without normalizing symlinks or ``..``."""
    if path_str and not os.path.isabs(path_str):
        return os.path.join(os.getcwd(), path_str)
    return path_str


def _is_windows_drive_or_unc(path_str: str) -> bool:
    if path_str.startswith(("\\\\", "//")):
        return True
    return (
        len(path_str) >= 2
        and path_str[0].isascii()
        and path_str[0].isalpha()
        and path_str[1] == ":"
    )


def _win32_abspath(path_str: str) -> str:
    """Anchor a Windows path once via ``os.path.abspath`` (Win32 ``GetFullPathNameW``).

    Validated extended-length ``\\\\?\\`` paths are returned verbatim so
    ``ntpath.abspath`` / ``normpath`` never alters their raw Win32 semantics.
    """
    if not path_str:
        return ""
    if path_str.startswith("\\\\?\\"):
        return path_str
    if os.path.sep == "\\":
        return os.path.abspath(path_str)
    if _is_windows_drive_or_unc(path_str):
        return path_str
    return os.path.abspath(path_str)


def _is_name_surrogate_reparse_tag(tag: int) -> bool:
    return bool(tag & _REPARSE_TAG_NAME_SURROGATE_BIT)


def _is_unsafe_windows_path(path_str: str) -> bool:
    """Return True if ``path_str`` uses a Windows device namespace, ADS, or reserved DOS name."""
    if not path_str:
        return False
    if path_str.startswith("\\\\?\\"):
        # Win32 extended-length paths disable "/" translation and "." / ".." normalization.
        if "/" in path_str:
            return True
        rest = path_str[4:]
        if not (
            len(rest) >= 3
            and rest[0].isascii()
            and rest[0].isalpha()
            and rest[1] == ":"
            and rest[2] == "\\"
        ):
            return True
        ext_tail = rest[2:]
        if ":" in ext_tail:
            return True
        for segment in ext_tail.split("\\"):
            if not segment:
                continue
            if segment in (".", ".."):
                return True
            stem = segment.split(".", 1)[0].rstrip(" ").upper()
            if stem in _WIN_RESERVED_DEVICE_NAMES:
                return True
        return False

    norm = path_str.replace("/", "\\")
    if norm.startswith(("\\\\.\\", "\\\\?\\")):
        return True
    rest = norm
    if len(rest) >= 2 and rest[0].isascii() and rest[0].isalpha() and rest[1] == ":":
        rest = rest[2:]
    if ":" in rest:
        return True
    for segment in rest.split("\\"):
        if not segment or segment in (".", ".."):
            continue
        stem = segment.split(".", 1)[0].rstrip(" ").upper()
        if stem in _WIN_RESERVED_DEVICE_NAMES:
            return True
    return False


def _validate_windows_path(path_str: str) -> None:
    if _is_unsafe_windows_path(path_str):
        raise UnsafeTargetError(
            errno.EINVAL,
            f"Refusing unsafe Windows path (ADS or device name): {path_str}",
            path_str,
        )


def _validate_windows_file_target_name(path_str: str) -> None:
    """Validate raw Windows path names a regular file BEFORE any abspath normalization."""
    if not path_str or path_str[-1] in ("/", "\\"):
        raise UnsafeTargetError(
            errno.EISDIR,
            f"Target path does not name a regular file: {path_str}",
            path_str,
        )
    norm = path_str.replace("/", "\\")
    if len(norm) >= 2 and norm[0].isascii() and norm[0].isalpha() and norm[1] == ":":
        norm = norm[2:]
    base = norm.rsplit("\\", 1)[-1]
    if base in ("", ".", ".."):
        raise UnsafeTargetError(
            errno.EISDIR,
            f"Target path does not name a regular file: {path_str}",
            path_str,
        )


def _win32_private_sddl(user_sid: str, *, is_dir: bool) -> str:
    if is_dir:
        return f"O:{user_sid}D:P(A;OICI;FA;;;{user_sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    return f"O:{user_sid}D:P(A;;FA;;;{user_sid})(A;;FA;;;SY)(A;;FA;;;BA)"


def _parse_and_validate_ace_header(header_bytes: bytes) -> Optional[tuple[int, int, int]]:
    if len(header_bytes) != 4:
        return None
    ace_type = header_bytes[0]
    ace_flags = header_bytes[1]
    ace_size = int.from_bytes(header_bytes[2:4], "little")
    if ace_size < 4 or (ace_flags & ~_KNOWN_DACL_ACE_FLAGS):
        return None
    return ace_type, ace_flags, ace_size


def _validate_ace_sid_bounds(ace_size: int, sid_rev: int, sub_auth_count: int) -> bool:
    if ace_size < _ACE_SID_OFFSET + _SID_HEADER_SIZE:
        return False
    if sid_rev != _SID_REVISION or sub_auth_count > _SID_MAX_SUB_AUTHORITIES:
        return False
    required_size = _ACE_SID_OFFSET + _SID_HEADER_SIZE + (4 * sub_auth_count)
    return required_size <= ace_size


def _win32_oserror(api: _Win32SecurityApi, err: int, path_str: str) -> OSError:
    base = api.win_error(err)
    msg = base.strerror or str(base)
    mapped = _WIN32_ERRNO_MAP.get(err)
    if mapped is not None:
        exc_cls, err_no = mapped
        exc: OSError = exc_cls(err_no, msg, path_str)
    else:
        exc = OSError(base.errno or errno.EIO, msg, path_str)
    if getattr(exc, "winerror", None) is None:
        exc.winerror = err  # type: ignore[attr-defined]
    return exc


def _collect_missing_dirs(norm_path: str) -> tuple[str, list[str]]:
    missing: list[str] = []
    cur = norm_path
    while True:
        try:
            os.lstat(cur)
            break
        except FileNotFoundError:
            parent = os.path.dirname(cur)
            if not parent:
                missing.append(cur)
                missing.reverse()
                return ".", missing
            if parent == cur:
                raise
            missing.append(cur)
            cur = parent
    missing.reverse()
    return cur, missing


# ---------------------------------------------------------------------------
# Windows Security API helpers
# ---------------------------------------------------------------------------


def _win32_sid_to_str(api: _Win32SecurityApi, sid_ptr: Any) -> Optional[str]:
    if not sid_ptr:
        return None
    str_ptr = api.c_void_p()
    api.set_last_error(0)
    if not api.convert_sid_to_string_sid(sid_ptr, api.byref(str_ptr)):
        return None
    if not str_ptr.value:
        return None
    try:
        return str(api.wstring_at(str_ptr.value))
    finally:
        api.local_free(str_ptr)


def _win32_open_process_token(api: _Win32SecurityApi) -> Any:
    token = api.c_void_p()
    api.set_last_error(0)
    if not api.open_process_token(api.get_current_process(), _TOKEN_QUERY, api.byref(token)):
        raise _win32_oserror(api, api.get_last_error(), "")
    return token


def _win32_query_token_info(
    api: _Win32SecurityApi,
    token: Any,
    info_class: int,
    min_size: int,
) -> Any:
    needed = api.c_uint32(0)
    api.set_last_error(0)
    ok = api.get_token_information(token, info_class, None, 0, api.byref(needed))
    err = api.get_last_error()
    if ok or err != _ERROR_INSUFFICIENT_BUFFER or needed.value < min_size:
        raise _win32_oserror(api, err or _ERROR_INSUFFICIENT_BUFFER, "")

    buf = api.create_string_buffer(needed.value)
    api.set_last_error(0)
    if not api.get_token_information(token, info_class, buf, needed.value, api.byref(needed)):
        raise _win32_oserror(api, api.get_last_error(), "")
    return buf


def _win32_token_user_sid(api: _Win32SecurityApi, token: Any) -> str:
    buf = _win32_query_token_info(
        api, token, _TOKEN_USER_CLASS, api.sizeof(api.token_user_cls)
    )
    token_user = api.token_user_cls.from_buffer(buf)
    sid_str = _win32_sid_to_str(api, token_user.User.Sid)
    if not sid_str:
        raise OSError(errno.EIO, "Failed to resolve current process TokenUser SID")
    return sid_str


def _win32_current_user_sid(api: _Win32SecurityApi) -> str:
    token = _win32_open_process_token(api)
    try:
        return _win32_token_user_sid(api, token)
    finally:
        api.close_handle(token)


def _win32_current_owner_sids(api: _Win32SecurityApi) -> tuple[str, frozenset[str]]:
    token = _win32_open_process_token(api)
    try:
        user_sid = _win32_token_user_sid(api, token)
        owner_buf = _win32_query_token_info(
            api, token, _TOKEN_OWNER_CLASS, api.sizeof(api.token_owner_cls)
        )
        token_owner = api.token_owner_cls.from_buffer(owner_buf)
        token_owner_sid = _win32_sid_to_str(api, token_owner.Owner)
        if not token_owner_sid:
            raise OSError(errno.EIO, "Failed to resolve current process TokenOwner SID")
        if token_owner_sid in (_SID_LOCAL_SYSTEM, _SID_BUILTIN_ADMINS):
            return user_sid, frozenset((user_sid, token_owner_sid))
        return user_sid, frozenset((user_sid,))
    finally:
        api.close_handle(token)


def _win32_handle_has_persistent_acls(api: _Win32SecurityApi, handle: Any) -> bool:
    fs_flags = api.c_uint32(0)
    api.set_last_error(0)
    if not api.get_volume_info_by_handle(
        handle, None, 0, None, None, api.byref(fs_flags), None, 0
    ):
        return False
    return bool(fs_flags.value & _FILE_PERSISTENT_ACLS)


def _win32_check_dir_persistent_acls(api: _Win32SecurityApi, dir_path: str, err_path: str) -> None:
    api.set_last_error(0)
    handle = api.create_file(
        dir_path,
        0,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if handle is None or handle == api.invalid_handle_value:
        raise _win32_oserror(api, api.get_last_error(), dir_path)
    try:
        if not _win32_handle_has_persistent_acls(api, handle):
            raise OSError(
                _ENOTSUP,
                f"Volume does not support persistent ACLs (FILE_PERSISTENT_ACLS): {dir_path}",
                err_path,
            )
    finally:
        api.close_handle(handle)


def _win32_open_handle(
    api: _Win32SecurityApi,
    path_str: str,
    desired_access: int,
    *,
    follow_symlinks: bool,
) -> Any:
    flags = _FILE_FLAG_BACKUP_SEMANTICS
    if not follow_symlinks:
        flags |= _FILE_FLAG_OPEN_REPARSE_POINT
    api.set_last_error(0)
    handle = api.create_file(
        path_str,
        desired_access,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        flags,
        None,
    )
    if handle is None or handle == api.invalid_handle_value:
        raise _win32_oserror(api, api.get_last_error(), path_str)
    return handle


def _win32_query_handle_tag_info(api: _Win32SecurityApi, handle: Any, path_str: str) -> tuple[int, int]:
    if api.get_file_type(handle) != _FILE_TYPE_DISK:
        raise UnsafeTargetError(
            errno.EINVAL,
            f"Target is not a regular disk file or directory: {path_str}",
            path_str,
        )
    tag_info = api.file_attr_tag_info_cls()
    api.set_last_error(0)
    if not api.get_file_info_by_handle_ex(
        handle,
        _FILE_ATTRIBUTE_TAG_INFO_CLASS,
        api.byref(tag_info),
        api.sizeof(tag_info),
    ):
        raise _win32_oserror(api, api.get_last_error(), path_str)
    return int(tag_info.FileAttributes), int(tag_info.ReparseTag)


def _win32_audit_dacl(
    api: _Win32SecurityApi,
    sd_ptr: Any,
    dacl_ptr: Any,
    user_sid: str,
) -> bool:
    control = api.c_uint16(0)
    revision = api.c_uint32(0)
    if not api.get_security_descriptor_control(sd_ptr, api.byref(control), api.byref(revision)):
        return False
    if not (control.value & _SE_DACL_PRESENT) or not (control.value & _SE_DACL_PROTECTED):
        return False
    if not dacl_ptr:
        return False

    acl_info = api.acl_size_info_cls()
    if not api.get_acl_information(
        dacl_ptr,
        api.byref(acl_info),
        api.sizeof(acl_info),
        _ACL_SIZE_INFORMATION_CLASS,
    ):
        return False
    if acl_info.AclBytesInUse < _ACL_HEADER_SIZE:
        return False

    available_bytes = acl_info.AclBytesInUse - _ACL_HEADER_SIZE
    allowed_sids = {user_sid, _SID_LOCAL_SYSTEM, _SID_BUILTIN_ADMINS}
    consumed_bytes = 0

    for idx in range(acl_info.AceCount):
        if available_bytes - consumed_bytes < 4:
            return False
        ace_ptr = api.c_void_p()
        if not api.get_ace(dacl_ptr, idx, api.byref(ace_ptr)) or not ace_ptr.value:
            return False
        parsed = _parse_and_validate_ace_header(api.string_at(ace_ptr.value, 4))
        if parsed is None:
            return False
        ace_type, _ace_flags, ace_size = parsed
        if ace_size % 4 != 0:
            return False
        consumed_bytes += ace_size
        if consumed_bytes > available_bytes:
            return False
        if ace_type not in (_ACCESS_ALLOWED_ACE_TYPE, _ACCESS_DENIED_ACE_TYPE):
            return False
        if ace_size < _ACE_SID_OFFSET + _SID_HEADER_SIZE:
            return False
        sid_prefix = api.string_at(ace_ptr.value + _ACE_SID_OFFSET, 2)
        if not _validate_ace_sid_bounds(ace_size, sid_prefix[0], sid_prefix[1]):
            return False
        if ace_type == _ACCESS_DENIED_ACE_TYPE:
            continue
        sid_str = _win32_sid_to_str(api, ace_ptr.value + _ACE_SID_OFFSET)
        if sid_str is None or sid_str not in allowed_sids:
            return False
    if consumed_bytes != available_bytes:
        return False
    return True


def _win32_convert_sddl(api: _Win32SecurityApi, sddl: str, path_str: str) -> Any:
    sd_ptr = api.c_void_p()
    api.set_last_error(0)
    if not api.convert_string_sd_to_sd(sddl, _SDDL_REVISION_1, api.byref(sd_ptr), None):
        raise _win32_oserror(api, api.get_last_error(), path_str)
    if not sd_ptr.value:
        raise OSError(errno.EIO, "Security descriptor conversion returned NULL", path_str)
    return sd_ptr


def _win32_inspect_handle_privacy(
    api: _Win32SecurityApi,
    handle: Any,
    path_str: str,
    *,
    require_dir: bool,
    had_trailing_slash: bool,
) -> None:
    """Validate handle type, reparse link, volume ACLs, owner, and protected DACL."""
    attrs, reparse_tag = _win32_query_handle_tag_info(api, handle, path_str)
    if (attrs & _FILE_ATTRIBUTE_REPARSE_POINT) and _is_name_surrogate_reparse_tag(reparse_tag):
        raise UnsafeTargetError(
            errno.ELOOP,
            f"Refusing symlink or junction target: {path_str}",
            path_str,
        )
    if attrs & _FILE_ATTRIBUTE_DEVICE:
        raise UnsafeTargetError(
            errno.EINVAL,
            f"Refusing device target: {path_str}",
            path_str,
        )
    is_dir = bool(attrs & _FILE_ATTRIBUTE_DIRECTORY)
    if (require_dir or had_trailing_slash) and not is_dir:
        raise UnsafeTargetError(
            errno.ENOTDIR,
            f"Expected a directory target: {path_str}",
            path_str,
        )
    if not _win32_handle_has_persistent_acls(api, handle):
        raise UnsafeTargetError(
            _ENOTSUP,
            f"Volume does not support persistent ACLs (FILE_PERSISTENT_ACLS): {path_str}",
            path_str,
        )

    user_sid, accepted_owner_sids = _win32_current_owner_sids(api)
    owner_psid = api.c_void_p()
    dacl_ptr = api.c_void_p()
    sd_ptr = api.c_void_p()
    sec_info = _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION
    rc = api.get_security_info(
        handle,
        _SE_FILE_OBJECT,
        sec_info,
        api.byref(owner_psid),
        None,
        api.byref(dacl_ptr),
        None,
        api.byref(sd_ptr),
    )
    if rc != 0:
        raise _win32_oserror(api, rc, path_str)
    try:
        owner_sid = _win32_sid_to_str(api, owner_psid.value)
        if owner_sid not in accepted_owner_sids:
            raise UnsafeTargetError(
                errno.EPERM,
                f"Target is not owned by current user: {path_str}",
                path_str,
            )
        if not _win32_audit_dacl(api, sd_ptr.value, dacl_ptr.value, user_sid):
            raise UnsafeTargetError(
                errno.EPERM,
                f"Target DACL is not private or not protected: {path_str}",
                path_str,
            )
    finally:
        if sd_ptr.value:
            api.local_free(sd_ptr)


def _win32_validate_chmod_handle(
    api: _Win32SecurityApi,
    handle: Any,
    path_str: str,
    *,
    had_trailing_slash: bool,
) -> tuple[bool, str]:
    attrs, reparse_tag = _win32_query_handle_tag_info(api, handle, path_str)
    if (attrs & _FILE_ATTRIBUTE_REPARSE_POINT) and _is_name_surrogate_reparse_tag(reparse_tag):
        raise UnsafeTargetError(
            errno.ELOOP, f"Refusing symlink or junction target: {path_str}", path_str
        )
    if attrs & _FILE_ATTRIBUTE_DEVICE:
        raise UnsafeTargetError(
            errno.EINVAL, f"Refusing device target: {path_str}", path_str
        )
    is_dir = bool(attrs & _FILE_ATTRIBUTE_DIRECTORY)
    if had_trailing_slash and not is_dir:
        raise UnsafeTargetError(
            errno.ENOTDIR, f"Expected a directory target: {path_str}", path_str
        )
    if not _win32_handle_has_persistent_acls(api, handle):
        raise OSError(
            _ENOTSUP,
            f"Volume does not support persistent ACLs (FILE_PERSISTENT_ACLS): {path_str}",
            path_str,
        )

    user_sid, accepted_owner_sids = _win32_current_owner_sids(api)
    owner_psid = api.c_void_p()
    cur_sd_ptr = api.c_void_p()
    rc = api.get_security_info(
        handle,
        _SE_FILE_OBJECT,
        _OWNER_SECURITY_INFORMATION,
        api.byref(owner_psid),
        None,
        None,
        None,
        api.byref(cur_sd_ptr),
    )
    if rc != 0:
        raise _win32_oserror(api, rc, path_str)
    try:
        owner_sid = _win32_sid_to_str(api, owner_psid.value)
    finally:
        if cur_sd_ptr.value:
            api.local_free(cur_sd_ptr)
    if owner_sid not in accepted_owner_sids:
        raise UnsafeTargetError(
            errno.EPERM, f"Target is not owned by current user: {path_str}", path_str
        )
    return is_dir, user_sid


def _win32_chmod_private(path_str: str) -> None:
    _validate_windows_path(path_str)
    norm_path, had_trailing_slash = _strip_trailing_slashes(path_str)
    abs_path = _win32_abspath(norm_path)
    api = _load_win32_security_api()

    try:
        handle = _win32_open_handle(
            api,
            abs_path,
            _READ_CONTROL | _WRITE_DAC | _FILE_READ_ATTRIBUTES,
            follow_symlinks=False,
        )
    except PermissionError as exc:
        if getattr(exc, "winerror", None) == _ERROR_ACCESS_DENIED:
            # Inspect read-only so links, devices, non-ACL volumes, or foreign owners
            # report their specific safety/support error instead of generic EACCES.
            try:
                ro_handle = _win32_open_handle(
                    api,
                    abs_path,
                    _READ_CONTROL | _FILE_READ_ATTRIBUTES,
                    follow_symlinks=False,
                )
            except OSError:
                raise exc
            try:
                _win32_validate_chmod_handle(
                    api, ro_handle, path_str, had_trailing_slash=had_trailing_slash
                )
            finally:
                api.close_handle(ro_handle)
        raise

    try:
        is_dir, user_sid = _win32_validate_chmod_handle(
            api, handle, path_str, had_trailing_slash=had_trailing_slash
        )

        sddl = _win32_private_sddl(user_sid, is_dir=is_dir)
        new_sd_ptr = _win32_convert_sddl(api, sddl, path_str)
        try:
            dacl_present = api.c_int(0)
            dacl_defaulted = api.c_int(0)
            new_dacl_ptr = api.c_void_p()
            api.set_last_error(0)
            if (
                not api.get_security_descriptor_dacl(
                    new_sd_ptr.value,
                    api.byref(dacl_present),
                    api.byref(new_dacl_ptr),
                    api.byref(dacl_defaulted),
                )
                or not dacl_present.value
                or not new_dacl_ptr.value
            ):
                raise _win32_oserror(api, api.get_last_error() or errno.EIO, path_str)
            set_rc = api.set_security_info(
                handle,
                _SE_FILE_OBJECT,
                _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
                None,
                None,
                new_dacl_ptr.value,
                None,
            )
            if set_rc != 0:
                raise _win32_oserror(api, set_rc, path_str)
        finally:
            api.local_free(new_sd_ptr)
    finally:
        api.close_handle(handle)


def _win32_mkdir_private(path_str: str, *, parents: bool, exist_ok: bool) -> None:
    _validate_windows_path(path_str)
    norm_path, _ = _strip_trailing_slashes(path_str)
    abs_path = _win32_abspath(norm_path)
    ancestor, missing = _collect_missing_dirs(abs_path)
    if not missing:
        if not exist_ok:
            raise FileExistsError(errno.EEXIST, f"Directory already exists: {path_str}", path_str)
        verify_private_dir(abs_path)
        return
    if len(missing) > 1 and not parents:
        raise FileNotFoundError(
            errno.ENOENT, f"Parent directory does not exist: {path_str}", path_str
        )

    api = _load_win32_security_api()
    _win32_check_dir_persistent_acls(api, ancestor, path_str)
    user_sid = _win32_current_user_sid(api)
    sddl = _win32_private_sddl(user_sid, is_dir=True)
    sd_ptr = _win32_convert_sddl(api, sddl, path_str)
    try:
        sa = api.security_attributes_cls()
        sa.nLength = api.sizeof(sa)
        sa.lpSecurityDescriptor = sd_ptr.value
        sa.bInheritHandle = 0
        for cur in missing:
            api.set_last_error(0)
            if not api.create_directory(cur, api.byref(sa)):
                err = api.get_last_error()
                if err == _ERROR_ALREADY_EXISTS:
                    if cur == abs_path:
                        if not exist_ok:
                            raise _win32_oserror(api, err, cur)
                        verify_private_dir(abs_path)
                        return
                    # Re-verify volume ACL support on an intermediate directory that
                    # already exists (may be a mount point or junction to another volume).
                    _win32_check_dir_persistent_acls(api, cur, path_str)
                    continue
                raise _win32_oserror(api, err, cur)
    finally:
        api.local_free(sd_ptr)


def _win32_create_private_exclusive_fd(path_str: str) -> int:
    _validate_windows_path(path_str)
    _validate_windows_file_target_name(path_str)

    abs_path = _win32_abspath(path_str)
    api = _load_win32_security_api()
    parent_dir = os.path.dirname(abs_path) or "."
    _win32_check_dir_persistent_acls(api, parent_dir, path_str)

    user_sid = _win32_current_user_sid(api)
    sddl = _win32_private_sddl(user_sid, is_dir=False)
    sd_ptr = _win32_convert_sddl(api, sddl, path_str)
    try:
        sa = api.security_attributes_cls()
        sa.nLength = api.sizeof(sa)
        sa.lpSecurityDescriptor = sd_ptr.value
        sa.bInheritHandle = 0
        api.set_last_error(0)
        handle = api.create_file(
            abs_path,
            _GENERIC_WRITE,
            0,  # dwShareMode=0 (Windows-specific exclusive sharing)
            api.byref(sa),
            _CREATE_NEW,
            _FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle is None or handle == api.invalid_handle_value:
            raise _win32_oserror(api, api.get_last_error(), path_str)
    finally:
        api.local_free(sd_ptr)

    # Two-phase ownership transfer:
    # Phase 1: Win32 HANDLE owned directly -> re-verify FILE_PERSISTENT_ACLS on the
    # created object handle itself before transferring to CRT; CloseHandle on error.
    # Phase 2: CRT fd owns the handle -> os.close on error (never double-CloseHandle).
    fd: Optional[int] = None
    try:
        if not _win32_handle_has_persistent_acls(api, handle):
            raise OSError(
                _ENOTSUP,
                f"Volume does not support persistent ACLs (FILE_PERSISTENT_ACLS): {abs_path}",
                path_str,
            )
        open_flags = os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
        fd = api.open_osfhandle(handle, open_flags)
        handle = None
        os.set_inheritable(fd, False)
        return fd
    except BaseException:
        if handle is not None:
            try:
                api.close_handle(handle)
            except OSError:  # pragma: no cover - best-effort handle cleanup
                pass
        else:
            assert fd is not None  # pragma: no cover - handle cleared only after fd assigned
            try:
                os.close(fd)
            except OSError:  # pragma: no cover - best-effort fd cleanup
                pass
        try:
            os.unlink(abs_path)
        except OSError:  # pragma: no cover - best-effort unlink cleanup
            pass
        raise


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def is_reparse_link(st: os.stat_result) -> bool:
    """Return True if ``st`` (from ``os.lstat``) represents a symlink or link reparse point.

    On POSIX, checks ``stat.S_ISLNK(st.st_mode)``.
    On Windows, checks ``stat.S_ISLNK(st.st_mode)`` and the reparse tag
    name-surrogate bit (``st_reparse_tag & 0x20000000``, equivalent to
    ``IsReparseTagNameSurrogate``), matching symlinks, junctions, mount points,
    and WSL symlinks while allowing non-surrogate cloud placeholders such as
    OneDrive (``0x9000xxxx``).
    """
    if stat.S_ISLNK(st.st_mode):
        return True
    if os.name == "nt":
        attrs = getattr(st, "st_file_attributes", None)
        if attrs is not None and not (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
            return False
        return _is_name_surrogate_reparse_tag(getattr(st, "st_reparse_tag", 0))
    return False


def is_owned_by_current_user(
    path: PathLike,
    *,
    follow_symlinks: bool = False,
) -> bool:
    """Return True if ``path`` is owned by the current user (fail-closed read-only check).

    When ``follow_symlinks=False`` (default), encountering a final symlink or
    Windows link reparse point returns ``False`` on both platforms.
    On POSIX, compares ``st_uid`` against ``os.geteuid()``.
    On Windows, matches the NTFS owner SID against the current process
    ``TokenUser`` SID, and also accepts the process's own ``TokenOwner`` SID
    only when that ``TokenOwner`` is ``LOCAL SYSTEM`` (``S-1-5-18``) or
    ``BUILTIN\\Administrators`` (``S-1-5-32-544``). Under a standard
    non-elevated token (where ``TokenOwner == TokenUser``), only
    ``TokenUser`` is accepted and ``BUILTIN\\Administrators`` is rejected.
    Any filesystem or API error returns ``False``.
    """
    path_str = _fspath_str(path)
    if not isinstance(follow_symlinks, bool):
        raise TypeError(f"follow_symlinks must be bool, got {type(follow_symlinks).__name__}")

    if os.name == "nt":
        if _is_unsafe_windows_path(path_str):
            return False
        norm_path, had_trailing_slash = _strip_trailing_slashes(path_str)
        abs_path = _win32_abspath(norm_path)
        try:
            api = _load_win32_security_api()
            handle = _win32_open_handle(
                api,
                abs_path,
                _READ_CONTROL | _FILE_READ_ATTRIBUTES,
                follow_symlinks=follow_symlinks,
            )
        except OSError:
            return False
        try:
            attrs, reparse_tag = _win32_query_handle_tag_info(api, handle, path_str)
            if attrs & _FILE_ATTRIBUTE_DEVICE:
                return False
            if (
                not follow_symlinks
                and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT)
                and _is_name_surrogate_reparse_tag(reparse_tag)
            ):
                return False
            if had_trailing_slash and not (attrs & _FILE_ATTRIBUTE_DIRECTORY):
                return False
            _user_sid, accepted_owner_sids = _win32_current_owner_sids(api)
            owner_psid = api.c_void_p()
            sd_ptr = api.c_void_p()
            rc = api.get_security_info(
                handle,
                _SE_FILE_OBJECT,
                _OWNER_SECURITY_INFORMATION,
                api.byref(owner_psid),
                None,
                None,
                None,
                api.byref(sd_ptr),
            )
            if rc != 0:
                return False
            try:
                owner_sid = _win32_sid_to_str(api, owner_psid.value)
            finally:
                if sd_ptr.value:
                    api.local_free(sd_ptr)
            return owner_sid in accepted_owner_sids
        except OSError:
            return False
        finally:
            api.close_handle(handle)

    norm_path, had_trailing_slash = _strip_trailing_slashes(path_str)
    try:
        if follow_symlinks:
            st = os.stat(path_str)
        else:
            st = os.lstat(norm_path)
            if is_reparse_link(st):
                return False
            if had_trailing_slash and not stat.S_ISDIR(st.st_mode):
                return False
    except OSError:
        return False
    return st.st_uid == os.geteuid()


def is_private_path(path: PathLike) -> bool:
    """Strictly read-only privacy audit for a regular file or directory.

    Never modifies the filesystem. Rejects missing paths, symlinks, junctions,
    special files (FIFO/socket/device), and Windows ADS or reserved device names
    by returning ``False``.

    On POSIX, verifies ``st_uid == os.geteuid()`` and
    ``(stat.S_IMODE(st.st_mode) & 0o077) == 0`` (extended macOS ACLs are not
    inspected).

    On Windows, verifies the hosting volume supports ``FILE_PERSISTENT_ACLS``,
    the owner SID matches the current process ``TokenUser`` SID (or the
    process's own privileged ``TokenOwner`` SID when it is ``LOCAL SYSTEM``
    ``S-1-5-18`` or ``BUILTIN\\Administrators`` ``S-1-5-32-544``; non-elevated
    tokens still accept only ``TokenUser``), the DACL is present, non-NULL,
    and marked ``SE_DACL_PROTECTED``, and every ACE passes strict header/SID
    boundary validation with all allow ACEs limited to ``TokenUser``,
    ``LOCAL SYSTEM`` (``S-1-5-18``), or ``BUILTIN\\Administrators``
    (``S-1-5-32-544``). ``INHERIT_ONLY_ACE`` allow entries are audited against
    the same allowlist (fail-closed, so entries such as ``CREATOR OWNER``
    ``OICIIO`` return ``False``). Unknown ACE types, unknown flags, or
    malformed buffers fail closed.
    """
    path_str = _fspath_str(path)
    if os.name == "nt":
        if _is_unsafe_windows_path(path_str):
            return False
        norm_path, had_trailing_slash = _strip_trailing_slashes(path_str)
        abs_path = _win32_abspath(norm_path)
        try:
            api = _load_win32_security_api()
            handle = _win32_open_handle(
                api,
                abs_path,
                _READ_CONTROL | _FILE_READ_ATTRIBUTES,
                follow_symlinks=False,
            )
        except OSError:
            return False
        try:
            _win32_inspect_handle_privacy(
                api,
                handle,
                path_str,
                require_dir=False,
                had_trailing_slash=had_trailing_slash,
            )
            return True
        except OSError:
            return False
        finally:
            api.close_handle(handle)

    norm_path, had_trailing_slash = _strip_trailing_slashes(path_str)
    try:
        st = os.lstat(norm_path)
    except OSError:
        return False
    if is_reparse_link(st):
        return False
    if had_trailing_slash and not stat.S_ISDIR(st.st_mode):
        return False
    if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
        return False
    return st.st_uid == os.geteuid() and (stat.S_IMODE(st.st_mode) & 0o077) == 0


def chmod_private(path: PathLike) -> None:
    """Tighten an existing regular file or directory to private permissions.

    Refuses symlinks/junctions, special files, Windows ADS/reserved device
    names, and paths owned by another user by raising ``UnsafeTargetError``.

    On POSIX, opens with ``O_NOFOLLOW`` and applies ``0o600`` (regular file) or
    ``0o700`` (directory) via ``os.fchmod``, verifying via ``os.fstat`` that the
    filesystem did not ignore permission bits (raises ``OSError(ENOTSUP)`` if
    ignored). Never falls back to a racy path-based ``os.chmod``; an unreadable
    ``0o000`` entry propagates ``PermissionError``.

    On Windows, verifies ``FILE_PERSISTENT_ACLS`` first (raises
    ``OSError(ENOTSUP)`` if unsupported), verifies ownership on the open handle
    (``TokenUser``, plus the process's own ``TokenOwner`` only when it is
    ``LOCAL SYSTEM`` or ``BUILTIN\\Administrators``; non-elevated tokens still
    accept only ``TokenUser``), and applies a protected DACL allowing only
    ``TokenUser``, ``LOCAL SYSTEM``, and ``BUILTIN\\Administrators`` without
    changing the existing owner (directories include ``OICI`` inheritance
    flags, which per Windows ACL rules propagate to existing children; files
    have no inheritance flags).
    """
    path_str = _fspath_str(path)
    if os.name == "nt":
        _win32_chmod_private(path_str)
        return

    norm_path, had_trailing_slash = _strip_trailing_slashes(path_str)
    norm_path = _anchor_posix_path(norm_path)
    st = os.lstat(norm_path)
    if is_reparse_link(st):
        raise UnsafeTargetError(
            errno.ELOOP, f"Refusing to modify symlink target: {path_str}", path_str
        )
    if stat.S_ISDIR(st.st_mode):
        is_dir = True
    elif stat.S_ISREG(st.st_mode):
        if had_trailing_slash:
            raise UnsafeTargetError(
                errno.ENOTDIR, f"Expected a directory target: {path_str}", path_str
            )
        is_dir = False
    else:
        raise UnsafeTargetError(
            errno.EINVAL,
            f"Refusing to modify non-regular, non-directory target: {path_str}",
            path_str,
        )

    euid = os.geteuid()
    if st.st_uid != euid:
        raise UnsafeTargetError(
            errno.EPERM,
            f"Target is owned by uid {st.st_uid}, expected {euid}: {path_str}",
            path_str,
        )

    base_flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    if is_dir:
        open_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | base_flags
    else:
        open_flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | base_flags

    try:
        fd = os.open(norm_path, open_flags)
    except PermissionError:
        if is_dir:
            raise
        # Deliberate limited retry for write-only (e.g. 0o200) regular files:
        # open O_WRONLY without O_TRUNC while keeping O_NOFOLLOW. Never fall back
        # to racy path-based os.chmod; 0o000 files propagate PermissionError.
        wr_flags = os.O_WRONLY | getattr(os, "O_NONBLOCK", 0) | base_flags
        fd = os.open(norm_path, wr_flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            try:
                st2 = os.lstat(norm_path)
            except OSError:
                raise exc
            if is_reparse_link(st2):
                raise UnsafeTargetError(
                    errno.ELOOP, f"Refusing to modify symlink target: {path_str}", path_str
                ) from exc
        raise

    try:
        fst = os.fstat(fd)
        if fst.st_uid != euid:
            raise UnsafeTargetError(
                errno.EPERM,
                f"Target is owned by uid {fst.st_uid}, expected {euid}: {path_str}",
                path_str,
            )
        if is_dir and not stat.S_ISDIR(fst.st_mode):
            raise UnsafeTargetError(
                errno.ENOTDIR, f"Target changed to non-directory: {path_str}", path_str
            )
        if not is_dir and not stat.S_ISREG(fst.st_mode):
            raise UnsafeTargetError(
                errno.EINVAL, f"Target changed to non-regular file: {path_str}", path_str
            )
        target_mode = 0o700 if is_dir else 0o600
        os.fchmod(fd, target_mode)
        after = os.fstat(fd)
        if stat.S_IMODE(after.st_mode) != target_mode:
            raise OSError(
                _ENOTSUP,
                f"Filesystem ignored private permissions (got {stat.S_IMODE(after.st_mode):#o}, "
                f"expected {target_mode:#o}): {path_str}",
                path_str,
            )
    finally:
        os.close(fd)


def verify_private_dir(path: PathLike) -> None:
    """Strictly read-only verification that ``path`` is a private directory.

    Never modifies permissions or ACLs. Raises ``FileNotFoundError`` if missing
    and ``UnsafeTargetError`` if ``path`` is a link, non-directory, owned by
    another user, lacks private permissions/protected DACL, or resides on a
    Windows volume without ``FILE_PERSISTENT_ACLS``.
    """
    path_str = _fspath_str(path)
    if os.name == "nt":
        _validate_windows_path(path_str)
        norm_path, had_trailing_slash = _strip_trailing_slashes(path_str)
        abs_path = _win32_abspath(norm_path)
        api = _load_win32_security_api()
        handle = _win32_open_handle(
            api,
            abs_path,
            _READ_CONTROL | _FILE_READ_ATTRIBUTES,
            follow_symlinks=False,
        )
        try:
            _win32_inspect_handle_privacy(
                api,
                handle,
                path_str,
                require_dir=True,
                had_trailing_slash=had_trailing_slash,
            )
        finally:
            api.close_handle(handle)
        return

    norm_path, _ = _strip_trailing_slashes(path_str)
    st = os.lstat(norm_path)
    if is_reparse_link(st):
        raise UnsafeTargetError(
            errno.ELOOP, f"Refusing symlink directory target: {path_str}", path_str
        )
    if not stat.S_ISDIR(st.st_mode):
        raise UnsafeTargetError(
            errno.ENOTDIR, f"Target is not a directory: {path_str}", path_str
        )
    euid = os.geteuid()
    if st.st_uid != euid:
        raise UnsafeTargetError(
            errno.EPERM,
            f"Directory is owned by uid {st.st_uid}, expected {euid}: {path_str}",
            path_str,
        )
    if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        raise UnsafeTargetError(
            errno.EPERM,
            f"Directory permissions are not private (mode={stat.S_IMODE(st.st_mode):#o}): {path_str}",
            path_str,
        )


def mkdir_private(
    path: PathLike,
    *,
    parents: bool = True,
    exist_ok: bool = True,
) -> None:
    """Create a private directory without modifying already-existing directories.

    On POSIX, creates each missing directory with ``0o700``, verifies via
    ``O_NOFOLLOW`` + ``fchmod`` + ``fstat`` that group/other bits are clear
    (removing the newly created directory and raising ``OSError(ENOTSUP)`` if
    the filesystem ignored permission bits).

    On Windows, verifies ``FILE_PERSISTENT_ACLS`` on the hosting volume first
    (raises ``OSError(ENOTSUP)`` if unsupported) and creates each missing
    directory with ``CreateDirectoryW`` and explicit creation-time
    ``SECURITY_ATTRIBUTES`` (``O:<user_sid>D:P(A;OICI;FA;;;...)``).

    When ``exist_ok=True`` and ``path`` already exists, only calls
    ``verify_private_dir(path)`` and never implicitly re-chmods or re-ACLs an
    existing directory.
    """
    path_str = _fspath_str(path)
    if not isinstance(parents, bool):
        raise TypeError(f"parents must be bool, got {type(parents).__name__}")
    if not isinstance(exist_ok, bool):
        raise TypeError(f"exist_ok must be bool, got {type(exist_ok).__name__}")

    if os.name == "nt":
        _win32_mkdir_private(path_str, parents=parents, exist_ok=exist_ok)
        return

    norm_path, _ = _strip_trailing_slashes(path_str)
    norm_path = _anchor_posix_path(norm_path)
    _ancestor, missing = _collect_missing_dirs(norm_path)
    if not missing:
        if not exist_ok:
            raise FileExistsError(errno.EEXIST, f"Directory already exists: {path_str}", path_str)
        verify_private_dir(norm_path)
        return
    if len(missing) > 1 and not parents:
        raise FileNotFoundError(
            errno.ENOENT, f"Parent directory does not exist: {path_str}", path_str
        )

    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    euid = os.geteuid()
    for cur in missing:
        try:
            os.mkdir(cur, 0o700)
        except FileExistsError:
            if cur == norm_path:
                if not exist_ok:
                    raise
                verify_private_dir(norm_path)
                return
            continue
        fd = -1
        try:
            fd = os.open(cur, dir_flags)
            os.fchmod(fd, 0o700)
            fst = os.fstat(fd)
            if fst.st_uid != euid:
                raise UnsafeTargetError(
                    errno.EPERM,
                    f"Created directory owned by unexpected uid {fst.st_uid}: {cur}",
                    cur,
                )
            if stat.S_IMODE(fst.st_mode) != 0o700:
                raise OSError(
                    _ENOTSUP,
                    f"Filesystem ignored private permissions (got {stat.S_IMODE(fst.st_mode):#o}, "
                    f"expected 0o700): {cur}",
                    cur,
                )
        except BaseException:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:  # pragma: no cover - best-effort fd cleanup
                    pass
            try:
                os.rmdir(cur)
            except OSError:  # pragma: no cover - best-effort cleanup after failure
                pass
            raise
        os.close(fd)


def create_private_exclusive_fd(path: PathLike) -> int:
    """Exclusively create a new private regular file and return a non-inheritable writable fd.

    Raises ``FileExistsError`` if ``path`` already exists (including symlinks).
    The caller owns the returned file descriptor and must close it.

    On POSIX, opens with ``O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC``
    and mode ``0o600``, then verifies via ``fstat`` that group/other bits are
    clear (closing, best-effort unlinking, and raising ``OSError(ENOTSUP)`` if
    ignored).

    On Windows, verifies ``FILE_PERSISTENT_ACLS`` on the parent volume first
    (raises ``OSError(ENOTSUP)`` if unsupported), creates the file with
    ``CreateFileW(CREATE_NEW, dwShareMode=0)`` and creation-time explicit
    ``SECURITY_ATTRIBUTES`` (``O:<user_sid>D:P(...)``, ``bInheritHandle=0``),
    and converts the handle via ``msvcrt.open_osfhandle`` with ``O_NOINHERIT``.
    Note that ``dwShareMode=0`` blocks concurrent opens/deletes on Windows while
    the fd is open; POSIX ``O_EXCL`` only enforces exclusive creation (use
    ``py_zerokit.file_lock`` for cross-platform mutual exclusion).
    """
    path_str = _fspath_str(path)
    if os.name == "nt":
        return _win32_create_private_exclusive_fd(path_str)

    base_name = os.path.basename(path_str)
    if base_name in ("", ".", ".."):
        raise UnsafeTargetError(
            errno.EISDIR,
            f"Target path does not name a regular file: {path_str}",
            path_str,
        )

    anchored_path = _anchor_posix_path(path_str)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(anchored_path, flags, 0o600)
    try:
        os.set_inheritable(fd, False)
        os.fchmod(fd, 0o600)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise UnsafeTargetError(
                errno.EINVAL,
                f"Created descriptor is not a regular file: {path_str}",
                path_str,
            )
        euid = os.geteuid()
        if fst.st_uid != euid:
            raise UnsafeTargetError(
                errno.EPERM,
                f"Created file is owned by uid {fst.st_uid}, expected {euid}: {path_str}",
                path_str,
            )
        if stat.S_IMODE(fst.st_mode) != 0o600:
            raise OSError(
                _ENOTSUP,
                f"Filesystem ignored private permissions (got {stat.S_IMODE(fst.st_mode):#o}, "
                f"expected 0o600): {path_str}",
                path_str,
            )
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:  # pragma: no cover - best-effort fd cleanup
            pass
        try:
            os.unlink(anchored_path)
        except OSError:  # pragma: no cover - best-effort unlink cleanup
            pass
        raise


def atomic_write_private_bytes(
    path: PathLike,
    data: Union[bytes, bytearray, memoryview],
    *,
    dir_sync: bool = True,
) -> None:
    """Crash-safe atomic write that creates a private temp file from birth.

    Does not modify parent directory permissions or ACLs when the parent has
    broad permissions. On failure before replacement, temp-file cleanup is
    best-effort and the existing target is preserved. Note that while file
    contents remain private, a broad-permission parent directory cannot prevent
    same-directory writers (e.g. with POSIX write or Windows
    ``FILE_DELETE_CHILD`` rights) from deleting or replacing directory entries.

    See ``py_zerokit.atomic_io.atomic_write_bytes`` for ``dir_sync`` and
    Windows directory rename durability details.
    """
    path_str = _fspath_str(path)
    if os.name == "nt":
        _validate_windows_path(path_str)
        _validate_windows_file_target_name(path_str)
        path_str = _win32_abspath(path_str)
        try:
            st = os.lstat(path_str)
        except FileNotFoundError:
            st = None
        if st is not None and is_reparse_link(st):
            raise UnsafeTargetError(
                errno.ELOOP,
                f"Refusing to overwrite symlink or junction target: {path_str}",
                path_str,
            )

    _atomic_write_bytes_impl(
        path_str,
        data,
        mode=None,
        dir_sync=dir_sync,
        _open_tmp=create_private_exclusive_fd,
    )


def atomic_write_private_text(
    path: PathLike,
    text: str,
    *,
    encoding: str = "utf-8",
    errors: str = "strict",
    newline: Optional[str] = None,
    dir_sync: bool = True,
) -> None:
    """Crash-safe atomic write of encoded text to a private file.

    When ``newline`` is ``None``, ``""``, or ``"\\n"``, line endings in ``text``
    are written verbatim (consistent with ``atomic_io.atomic_write_text`` on all
    platforms, including Windows). Pass ``newline="\\r\\n"`` or ``newline="\\r"``
    to translate ``"\\n"`` characters before encoding.
    """
    if not isinstance(text, str):
        raise TypeError(f"text must be str, got {type(text).__name__}")
    if newline is not None:
        if not isinstance(newline, str):
            raise TypeError(f"newline must be str or None, got {type(newline).__name__}")
        if newline not in ("", "\n", "\r", "\r\n"):
            raise ValueError(f"illegal newline value: {newline!r}")
        if newline in ("\r", "\r\n"):
            text = text.replace("\n", newline)
    atomic_write_private_bytes(path, text.encode(encoding, errors=errors), dir_sync=dir_sync)


__all__ = [
    "DirectorySyncError",
    "UnsafeTargetError",
    "atomic_write_private_bytes",
    "atomic_write_private_text",
    "chmod_private",
    "create_private_exclusive_fd",
    "is_owned_by_current_user",
    "is_private_path",
    "is_reparse_link",
    "mkdir_private",
    "verify_private_dir",
]
