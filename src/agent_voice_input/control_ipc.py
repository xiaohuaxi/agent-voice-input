"""Local IPC (POSIX control.sock / Windows loopback TCP control.json), daemon lock/PID, log rotation, and diag I/O."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import select
import socket
import stat
import sys
import threading
import time
from typing import Any, Iterator, Mapping, Sequence, TextIO

from . import (
    DAEMON_CLOSE_BUDGET_SEC,
    DAEMON_STOP_GRACEFUL_EXTRA_SEC,
    DAEMON_STOP_GRACEFUL_TIMEOUT_SEC,
    DAEMON_STOP_TERM_TIMEOUT_SEC,
    __version__,
    _os_compat,
)
from ._vendor.py_zerokit import atomic_io as _zerokit_atomic_io, file_lock as _zerokit_file_lock
from .cancel import deadline_after
from .config import (
    UTTERANCE_ID_RE,
    ConfigError,
    ensure_secure_dir,
    format_local_iso_ts,
    generate_utterance_id,
    parse_diag_ts,
)
from .platform_common import ForegroundWindow, _TITLE_ASCII_WS

DIAG_FILENAME: str = "diag.jsonl"
_LEGACY_DIAG_FILENAME: str = "telemetry.jsonl"
DIAG_MAX_BYTES: int = 10 * 1024 * 1024
RECENT_RESULTS_MAXLEN: int = 20
DAEMON_LOG_FILENAME: str = "daemon.log"
DAEMON_LOG_BACKUP_FILENAME: str = "daemon.log.1"
DEFAULT_DAEMON_LOG_MAX_BYTES: int = 2 * 1024 * 1024

CONTROL_RESPONSE_MAX_BYTES: int = 1_048_576
CONTROL_REQUEST_MAX_BYTES: int = 256 * 1024
CONTROL_REQUEST_READ_TIMEOUT_SEC: float = 2.0
CONTROL_AUTH_TIMEOUT_SEC: float = 0.3
CONTROL_MAX_TIMEOUT_SEC: float = 86_400.0
COPY_LAST_IPC_TIMEOUT_SEC: float = 12.0
CONTROL_ENDPOINT_FILENAME: str = "control.json"
_CONTROL_ENDPOINT_MAX_BYTES: int = 4096
_UNIX_SOCK_MAX_BYTES_DARWIN: int = 103
_UNIX_SOCK_MAX_BYTES_LINUX: int = 107
_BRIDGE_ASSET_NAMES: tuple[str, ...] = ("win_shim.ps1",)
_BRIDGE_ASSET_GLOBS: tuple[tuple[str, str], ...] = (
    ("mac_shim", "*.swift"),
    ("win_shim", "*.cs"),
)

_WINDOW_REQ_KEYS: tuple[str, ...] = (
    "hwnd",
    "process",
    "title",
    "bundle_id",
    "surface_id",
    "tty",
    "cwd",
    "pid",
    "tmux_socket",
    "tmux_pane",
    "tmux_client_tty",
    "document",
    "page_url",
)


class DaemonAlreadyRunningError(RuntimeError):
    """Raised when another daemon instance already holds ``daemon.lock``."""

    def __init__(self, pid: int | None = None) -> None:
        self.pid = pid if (pid is not None and pid > 0) else None
        suffix = f" (pid={self.pid})" if self.pid else ""
        super().__init__(f"agent-voice-input daemon is already running{suffix}")


class _MalformedControlResponseError(ValueError):
    """Raised when control IPC returns EOF, malformed JSON, or an incomplete status payload."""


class ControlAuthError(PermissionError):
    """Raised when a Windows loopback TCP control request fails authentication (never embeds tokens)."""

    def __init__(self) -> None:
        super().__init__("unauthorized control request")


def control_endpoint_path(runtime_dir: Path) -> Path:
    """Return ``control.json`` on Windows or ``control.sock`` on POSIX."""
    return runtime_dir / (CONTROL_ENDPOINT_FILENAME if _os_compat.is_windows() else "control.sock")


def has_control_endpoint(runtime_dir: Path) -> bool:
    """Return True when the platform-native daemon control endpoint file exists."""
    return control_endpoint_path(runtime_dir).exists()


def _validate_unix_socket_path_length(
    sock_path: Path | str, *, platform: str | None = None
) -> None:
    """Validate AF_UNIX ``sun_path`` encoded byte length before spawning native shims."""
    eff_plat = sys.platform if platform is None else platform
    max_bytes = _UNIX_SOCK_MAX_BYTES_DARWIN if eff_plat == "darwin" else _UNIX_SOCK_MAX_BYTES_LINUX
    actual_bytes = len(os.fsencode(sock_path))
    if actual_bytes > max_bytes:
        raise OSError(
            f"Unix control socket path is too long ({actual_bytes} bytes > {max_bytes}-byte limit "
            f"for {eff_plat}): {sock_path}; set a shorter AGENT_VOICE_INPUT_RUNTIME_DIR "
            "(for example /tmp/avi-rt)"
        )


_ACTIVE_MANAGED_LOGS_LOCK = threading.Lock()
_ACTIVE_MANAGED_LOGS: dict[str, "ManagedDaemonLogStream"] = {}


def _managed_log_key(log_path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(log_path)))


class ManagedDaemonLogStream:
    """Lock-protected internal daemon log stream supporting close-rename-reopen rotation on Windows."""

    encoding: str = "utf-8"
    errors: str = "replace"

    def __init__(self, log_path: Path) -> None:
        self.log_path = Path(log_path)
        self._lock = threading.Lock()
        self._fh: TextIO | None = None
        self._closed: bool = False
        with self._lock:
            self._open_locked()

    def _open_locked(self) -> None:
        if self._fh is not None or self._closed:
            return
        ensure_secure_dir(self.log_path.parent)
        existed = False
        try:
            st = os.lstat(self.log_path)
            if _os_compat.is_reparse_link(st) or not stat.S_ISREG(st.st_mode):
                raise OSError(
                    errno.ELOOP,
                    "refusing non-regular or symlink/reparse daemon log file",
                    str(self.log_path),
                )
            if not _os_compat.is_owned_by_current_user(st, path=self.log_path):
                raise PermissionError(
                    errno.EPERM,
                    f"daemon log file not owned by current user: {self.log_path}",
                    str(self.log_path),
                )
            existed = True
        except FileNotFoundError:
            pass
        if existed and _os_compat.is_windows():
            _os_compat.chmod_private(self.log_path, 0o600)
        flags = (
            os.O_CREAT
            | os.O_WRONLY
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(str(self.log_path), flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.ELOOP, "refusing non-regular daemon log file", str(self.log_path))
            if _os_compat.is_windows():
                if not existed:
                    _os_compat.chmod_private(self.log_path, 0o600)
            else:
                _os_compat.fchmod_private(fd, 0o600)
            self._fh = os.fdopen(fd, "a", encoding="utf-8", errors="replace")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise

    def isatty(self) -> bool:
        return False

    def write(self, text: str) -> int:
        if not text:
            return 0
        with self._lock:
            if self._closed:
                return 0
            if self._fh is None:
                self._open_locked()
            assert self._fh is not None
            n = self._fh.write(text)
            self._fh.flush()
            return n

    def flush(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                except OSError:
                    pass

    def rotate_if_needed(self, max_bytes: int = DEFAULT_DAEMON_LOG_MAX_BYTES) -> bool:
        """Close the owned file handle, rename ``daemon.log`` -> ``daemon.log.1``, and reopen cleanly."""
        if max_bytes <= 0:
            return False
        with self._lock:
            if self._closed:
                return False
            if self._fh is not None:
                try:
                    self._fh.flush()
                except OSError:
                    pass
            try:
                st = os.lstat(self.log_path)
                if _os_compat.is_reparse_link(st) or not stat.S_ISREG(st.st_mode) or st.st_size < max_bytes:
                    return False
                backup_path = self.log_path.with_name(f"{self.log_path.name}.1")
                try:
                    bst = os.lstat(backup_path)
                    if _os_compat.is_reparse_link(bst) or not stat.S_ISREG(bst.st_mode):
                        return False
                except FileNotFoundError:
                    pass
            except OSError:
                return False

            fh, self._fh = self._fh, None
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            rotated = False
            try:
                _os_compat.replace_file(self.log_path, backup_path)
                rotated = True
                try:
                    _os_compat.chmod_private(backup_path, 0o600)
                except OSError:
                    pass
            except OSError:
                rotated = False
            finally:
                try:
                    self._open_locked()
                except (OSError, ConfigError):
                    pass
            return rotated

    def close(self) -> None:
        with self._lock:
            self._closed = True
            fh, self._fh = self._fh, None
            if fh is not None:
                try:
                    fh.flush()
                except OSError:
                    pass
                try:
                    fh.close()
                except OSError:
                    pass


def get_active_managed_daemon_log(log_path: Path) -> ManagedDaemonLogStream | None:
    """Return the active ``ManagedDaemonLogStream`` bound to ``log_path`` (if any)."""
    key = _managed_log_key(log_path)
    with _ACTIVE_MANAGED_LOGS_LOCK:
        return _ACTIVE_MANAGED_LOGS.get(key)


@contextmanager
def managed_daemon_log_context(
    runtime_dir: Path, *, env: Mapping[str, str] | None = None
) -> Iterator[ManagedDaemonLogStream | None]:
    """Attach a lock-protected reopenable ``daemon.log`` stream on Windows background daemons."""
    src_env = os.environ if env is None else env
    should_manage = _os_compat.is_windows() and (
        (src_env.get("AGENT_VOICE_INPUT_MANAGED_DAEMON_LOG") or "").strip() == "1"
        or sys.stderr is None
    )
    if not should_manage:
        yield None
        return
    ensure_secure_dir(runtime_dir)
    log_path = runtime_dir / DAEMON_LOG_FILENAME
    stream = ManagedDaemonLogStream(log_path)
    key = _managed_log_key(log_path)
    prev_out, prev_err = sys.stdout, sys.stderr
    with _ACTIVE_MANAGED_LOGS_LOCK:
        prev_registered = _ACTIVE_MANAGED_LOGS.get(key)
        _ACTIVE_MANAGED_LOGS[key] = stream
    sys.stdout = stream  # type: ignore[assignment]
    sys.stderr = stream  # type: ignore[assignment]
    try:
        yield stream
    finally:
        sys.stdout = prev_out
        sys.stderr = prev_err
        with _ACTIVE_MANAGED_LOGS_LOCK:
            if _ACTIVE_MANAGED_LOGS.get(key) is stream:
                if prev_registered is not None:
                    _ACTIVE_MANAGED_LOGS[key] = prev_registered
                else:
                    _ACTIVE_MANAGED_LOGS.pop(key, None)
        stream.close()


def _rotate_daemon_log_windows_standalone(log_path: Path, *, max_bytes: int) -> bool:
    """Windows rotation when no open ``ManagedDaemonLogStream`` holds ``log_path`` (never calls ``os.dup2``)."""
    try:
        st = os.lstat(log_path)
        if _os_compat.is_reparse_link(st) or not stat.S_ISREG(st.st_mode) or st.st_size < max_bytes:
            return False
        backup_path = log_path.with_name(f"{log_path.name}.1")
        try:
            bst = os.lstat(backup_path)
            if _os_compat.is_reparse_link(bst) or not stat.S_ISREG(bst.st_mode):
                return False
        except FileNotFoundError:
            pass
        _os_compat.replace_file(log_path, backup_path)
        try:
            _os_compat.chmod_private(backup_path, 0o600)
        except OSError:
            pass
        fd = os.open(
            str(log_path),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            _os_compat.fchmod_private(fd, 0o600)
        finally:
            os.close(fd)
        try:
            _os_compat.chmod_private(log_path, 0o600)
        except OSError:
            pass
        return True
    except Exception:
        return False


def rotate_daemon_log_if_needed(
    log_path: Path,
    *,
    max_bytes: int = DEFAULT_DAEMON_LOG_MAX_BYTES,
    rebind_stdio: bool = True,
    managed_stream: ManagedDaemonLogStream | None = None,
) -> bool:
    """Safely rotate ``daemon.log`` -> ``daemon.log.1`` (0600) once size reaches ``max_bytes``."""
    if max_bytes <= 0:
        return False
    if managed_stream is not None:
        return managed_stream.rotate_if_needed(max_bytes=max_bytes)
    if _os_compat.is_windows():
        active = get_active_managed_daemon_log(log_path)
        if active is not None:
            return active.rotate_if_needed(max_bytes=max_bytes)
        return _rotate_daemon_log_windows_standalone(log_path, max_bytes=max_bytes)
    try:
        st = os.lstat(log_path)
        if not stat.S_ISREG(st.st_mode):
            return False
        backup_path = log_path.with_name(f"{log_path.name}.1")
        bst: os.stat_result | None = None
        try:
            bst = os.lstat(backup_path)
            if not stat.S_ISREG(bst.st_mode):
                return False
        except FileNotFoundError:
            bst = None

        # Idempotent self-heal: if a prior rotation partially failed dup2 and left fd 1/2
        # still pointing at daemon.log.1 while daemon.log exists, rebind those fds back now.
        if rebind_stdio and bst is not None:
            backup_fid = (bst.st_dev, bst.st_ino)
            stale_fds: list[int] = []
            for fd_num in (1, 2):
                try:
                    fst = os.fstat(fd_num)
                    if (fst.st_dev, fst.st_ino) == backup_fid:
                        stale_fds.append(fd_num)
                except OSError:
                    pass
            if stale_fds:
                for fd_num, stream in ((1, sys.stdout), (2, sys.stderr)):
                    if fd_num in stale_fds:
                        try:
                            stream.flush()
                        except Exception:
                            pass
                heal_flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
                heal_fd: int | None = None
                try:
                    heal_fd = os.open(str(log_path), heal_flags, 0o600)
                    for fd_num in stale_fds:
                        try:
                            os.dup2(heal_fd, fd_num)
                        except OSError:
                            pass
                except OSError:
                    pass
                finally:
                    if heal_fd is not None:
                        try:
                            os.close(heal_fd)
                        except OSError:
                            pass

        if st.st_size < max_bytes:
            return False

        rebind_fds: list[int] = []
        if rebind_stdio:
            target_fid = (st.st_dev, st.st_ino)
            for fd_num in (1, 2):
                try:
                    fst = os.fstat(fd_num)
                    if (fst.st_dev, fst.st_ino) == target_fid:
                        rebind_fds.append(fd_num)
                except OSError:
                    pass
            if 1 in rebind_fds:
                try:
                    sys.stdout.flush()
                except Exception:
                    pass
            if 2 in rebind_fds:
                try:
                    sys.stderr.flush()
                except Exception:
                    pass

        tmp_path = log_path.with_name(
            f".{log_path.name}.rotate.{os.getpid()}.{time.monotonic_ns()}.tmp"
        )
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
        )
        new_fd: int | None = None
        tmp_exists = False
        try:
            new_fd = os.open(str(tmp_path), flags, 0o600)
            tmp_exists = True
            _os_compat.fchmod_private(new_fd, 0o600)

            os.replace(log_path, backup_path)
            try:
                os.replace(tmp_path, log_path)
                tmp_exists = False
            except BaseException:
                # Best-effort rollback so log_path never stays permanently missing on .1
                try:
                    os.replace(backup_path, log_path)
                except OSError:
                    pass
                raise

            try:
                _os_compat.chmod_private(backup_path, 0o600)
            except OSError:
                pass
            dup_failed = False
            for fd_num in rebind_fds:
                try:
                    os.dup2(new_fd, fd_num)
                except OSError:
                    dup_failed = True
            return not dup_failed
        finally:
            if new_fd is not None:
                try:
                    os.close(new_fd)
                except OSError:
                    pass
            if tmp_exists:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    except Exception:
        return False


def append_diag_record(
    runtime_dir: Path,
    record: Mapping[str, Any],
    *,
    max_bytes: int = DIAG_MAX_BYTES,
) -> None:
    """Append one JSON record to ``0600`` ``diag.jsonl`` with atomic >10MB tail truncation (retaining ~80%)."""
    try:
        rt = ensure_secure_dir(runtime_dir)
        diag_path = rt / DIAG_FILENAME
        lock_path = rt / ".diag.lock"
        line_bytes = (
            json.dumps(dict(record), ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        with _zerokit_file_lock.acquire(lock_path, blocking=True, mode=0o600):
            try:
                st_pre = os.lstat(diag_path)
                if not stat.S_ISREG(st_pre.st_mode):
                    return
            except FileNotFoundError:
                pass
            afd = os.open(
                str(diag_path),
                os.O_CREAT
                | os.O_WRONLY
                | os.O_APPEND
                | nofollow
                | getattr(os, "O_BINARY", 0),
                0o600,
            )
            with os.fdopen(afd, "wb") as af:
                _os_compat.fchmod_private(af.fileno(), 0o600)
                af.write(line_bytes)
                af.flush()
            st = os.lstat(diag_path)
            if not stat.S_ISREG(st.st_mode) or st.st_size <= max_bytes:
                return
            keep_target = max(1, (max_bytes * 4) // 5)
            seek_pos = max(0, st.st_size - keep_target)
            with open(diag_path, "rb") as rf:
                if seek_pos > 0:
                    rf.seek(seek_pos)
                raw_tail = rf.read()
            if seek_pos > 0:
                nl = raw_tail.find(b"\n")
                if 0 <= nl < len(raw_tail) - 1:
                    tail = raw_tail[nl + 1 :]
                else:
                    tail = line_bytes if len(line_bytes) <= max_bytes else b""
            else:
                tail = raw_tail
            _os_compat.atomic_write_private_bytes(diag_path, tail, mode=0o600)
    except Exception:
        pass


_GEMINI_BLOCKED_TEXT_FIELDS: tuple[str, ...] = ("error", "refiner_warning", "audio_error")


def _sanitize_diag_record_reasons(rec: Mapping[str, Any]) -> dict[str, Any]:
    """Enforce allowlist filtering on retry/inline-hotword reasons and legacy Gemini blockReason text."""
    out = dict(rec)
    if "asr_retry_reasons" in out:
        raw = out.get("asr_retry_reasons")
        if isinstance(raw, (list, tuple)):
            from .llm_common import cap_asr_retry_reasons

            clean = list(cap_asr_retry_reasons(raw))
            if clean:
                out["asr_retry_reasons"] = clean
            else:
                out.pop("asr_retry_reasons", None)
        else:
            out.pop("asr_retry_reasons", None)
    if "inline_hotword_reasons" in out:
        raw_hw = out.get("inline_hotword_reasons")
        if isinstance(raw_hw, (list, tuple)):
            from .inline_hotwords import cap_inline_hotword_reasons

            clean_hw = list(cap_inline_hotword_reasons(raw_hw))
            if clean_hw:
                out["inline_hotword_reasons"] = clean_hw
            else:
                out.pop("inline_hotword_reasons", None)
        else:
            out.pop("inline_hotword_reasons", None)
    for field_name in _GEMINI_BLOCKED_TEXT_FIELDS:
        raw_text = out.get(field_name)
        if isinstance(raw_text, str) and "Gemini generateContent blocked (" in raw_text:
            from .llm_common import sanitize_gemini_blocked_text

            out[field_name] = sanitize_gemini_blocked_text(raw_text)
    return out


def read_diag_history(
    runtime_dir: Path,
    limit: int = 10,
    *,
    max_scan_bytes: int = DIAG_MAX_BYTES + 65536,
) -> list[dict[str, Any]]:
    """Read up to ``limit`` most recent JSONL records from ``diag.jsonl`` via backward chunked tail scanning."""
    eff_limit = max(0, int(limit))
    if eff_limit <= 0:
        return []
    diag_path = runtime_dir / DIAG_FILENAME
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    binary = getattr(os, "O_BINARY", 0)
    try:
        try:
            fd = os.open(str(diag_path), os.O_RDONLY | nofollow | binary)
        except FileNotFoundError:
            # One-shot read-only compatibility for runtimes upgraded from pre-v0.18.0.
            fd = os.open(str(runtime_dir / _LEGACY_DIAG_FILENAME), os.O_RDONLY | nofollow | binary)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                return []
            eff_max_scan = max(4096, int(max_scan_bytes))
            min_pos = max(0, st.st_size - eff_max_scan)
            chunk_size = min(eff_max_scan, max(64 * 1024, eff_limit * 2048))
            cursor = st.st_size
            carry = b""
            collected_rev: list[dict[str, Any]] = []
            while cursor > min_pos and len(collected_rev) < eff_limit:
                start = max(min_pos, cursor - chunk_size)
                # When hitting a non-zero lower bound, include the preceding byte so a
                # record aligned exactly at min_pos (preceded by '\n') is kept intact.
                read_start = start - 1 if start == min_pos and start > 0 else start
                to_read = cursor - read_start
                f.seek(read_start)
                buf = f.read(to_read)
                if not buf:
                    break
                combined = buf + carry
                parts = combined.split(b"\n")
                if start > 0:
                    carry = parts[0]
                    complete_lines = parts[1:]
                else:
                    carry = b""
                    complete_lines = parts
                for raw_ln in reversed(complete_lines):
                    ln = raw_ln.strip()
                    if not ln:
                        continue
                    try:
                        obj = json.loads(ln.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        collected_rev.append(_sanitize_diag_record_reasons(obj))
                        if len(collected_rev) >= eff_limit:
                            break
                cursor = start
                chunk_size = min(eff_max_scan, chunk_size * 2)
        collected_rev.reverse()
        return collected_rev
    except Exception:
        return []


def merge_recent_results(
    mem_items: Sequence[Mapping[str, Any]],
    disk_items: Sequence[Mapping[str, Any]],
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Merge persisted diagnostic records with live in-memory ``recent_results`` without duplicates."""
    eff_limit = max(0, int(limit))
    if eff_limit <= 0:
        return []
    merged: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()

    def _dedupe_key(d: Mapping[str, Any]) -> tuple[Any, ...] | None:
        raw_id = d.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            return ("id", raw_id.strip())
        if d.get("ts") is not None:
            return ("ts_seq", d.get("ts"), d.get("seq_id"))
        return None

    for rec in disk_items:
        d = _sanitize_diag_record_reasons(dict(rec))
        key = _dedupe_key(d)
        if key is not None:
            seen.add(key)
        merged.append(d)
    for rec in mem_items:
        d = _sanitize_diag_record_reasons(dict(rec))
        key = _dedupe_key(d)
        if key is not None and key in seen:
            continue
        if key is not None:
            seen.add(key)
        merged.append(d)
    return merged[-eff_limit:]


def _has_window_fields(req: Mapping[str, Any]) -> bool:
    for k in _WINDOW_REQ_KEYS:
        val = req.get(k)
        if isinstance(val, str):
            if val.strip(_TITLE_ASCII_WS) if k == "title" else val.strip():
                return True
        elif val:
            return True
    return False


def _window_from_mapping(m: Mapping[str, Any]) -> ForegroundWindow:
    raw_ax = m.get("ax_trusted")
    raw_inst = m.get("app_instances")
    if isinstance(raw_inst, bool):
        app_instances = 0
    else:
        try:
            app_instances = max(0, int(raw_inst or 0))
        except (TypeError, ValueError):
            app_instances = 0
    return ForegroundWindow(
        hwnd=int(m.get("hwnd") or 0),
        process=str(m.get("process") or ""),
        title=str(m.get("title") or ""),
        bundle_id=str(m.get("bundle_id") or ""),
        surface_id=str(m.get("surface_id") or ""),
        tty=str(m.get("tty") or m.get("tmux_client_tty") or ""),
        cwd=str(m.get("cwd") or ""),
        pid=int(m.get("pid") or 0),
        ax_trusted=raw_ax if isinstance(raw_ax, bool) else None,
        tmux_socket=str(m.get("tmux_socket") or ""),
        tmux_pane=str(m.get("tmux_pane") or ""),
        document=str(m.get("document") or ""),
        page_url=str(m.get("page_url") or ""),
        app_instances=app_instances,
        raw_ax_title=str(m.get("ax_title") or m.get("raw_ax_title") or "").strip(_TITLE_ASCII_WS),
    )


def _resolve_control_origin_window(req: Mapping[str, Any]) -> ForegroundWindow | None:
    if _has_window_fields(req):
        return _window_from_mapping(req)
    if req.get("use_live_window") is True:
        return None
    return ForegroundWindow()


def _parse_optional_seq_id(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError(f"seq_id must be a positive integer, got {raw!r}")
    return raw


def _parse_optional_timeout_sec(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("timeout_sec must be a finite non-negative number")
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("timeout_sec out of range") from exc
    if not math.isfinite(val) or val < 0.0 or val > CONTROL_MAX_TIMEOUT_SEC:
        raise ValueError(f"timeout_sec must be between 0 and {CONTROL_MAX_TIMEOUT_SEC:g}")
    return val


def _is_control_peer_disconnected(conn: socket.socket | None) -> bool:
    if conn is None:
        return False
    try:
        fd = conn.fileno()
        if fd < 0:
            return True
        unix_family = getattr(socket, "AF_UNIX", -1)
        if getattr(conn, "family", unix_family) in (socket.AF_INET, socket.AF_INET6):
            # Private Windows loopback-TCP control contract: only self-controlled local clients
            # connect here, strictly one request -> one response without calling SHUT_WR before
            # reading the reply. A readable socket whose MSG_PEEK returns b"" (or raises) means
            # the peer has disconnected.
            rlist, _, xlist = select.select([conn], [], [conn], 0.0)
            if xlist:
                return True
            if not rlist:
                return False
            return conn.recv(1, socket.MSG_PEEK) == b""
        kqueue_factory = getattr(select, "kqueue", None)
        kevent_factory = getattr(select, "kevent", None)
        use_kqueue = callable(kqueue_factory) and callable(kevent_factory)
        poll_factory = None if use_kqueue else getattr(select, "poll", None)
        if not use_kqueue and not callable(poll_factory):
            return False
        if use_kqueue:
            # BSD/macOS poll() sets POLLHUP on peer SHUT_WR; KQ_FILTER_WRITE
            # only raises KQ_EV_EOF once the peer closes its read side too.
            kq = kqueue_factory()
            try:
                ev = kevent_factory(
                    fd,
                    filter=select.KQ_FILTER_WRITE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                )
                eof_mask = select.KQ_EV_EOF | select.KQ_EV_ERROR
                return any(bool(r.flags & eof_mask) for r in kq.control([ev], 1, 0))
            finally:
                kq.close()
        assert callable(poll_factory)
        hangup_mask = (
            getattr(select, "POLLHUP", 0)
            | getattr(select, "POLLERR", 0)
            | getattr(select, "POLLNVAL", 0)
        )
        poller = poll_factory()
        poller.register(fd, hangup_mask)
        return any(bool(revents & hangup_mask) for _, revents in poller.poll(0))
    except (InterruptedError, BlockingIOError, TimeoutError, socket.timeout):
        return False
    except (OSError, ValueError):
        return True


def _recv_control_request_line(
    conn: socket.socket,
    *,
    max_bytes: int = CONTROL_REQUEST_MAX_BYTES,
    timeout_sec: float = CONTROL_REQUEST_READ_TIMEOUT_SEC,
) -> str:
    buf = bytearray()
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    while True:
        nl = buf.find(b"\n")
        if nl >= 0:
            if nl + 1 > max_bytes:
                raise ValueError(f"control request exceeds {max_bytes} bytes")
            return bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
        if len(buf) > max_bytes:
            raise ValueError(f"control request exceeds {max_bytes} bytes")
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise socket.timeout("timed out reading control request")
        conn.settimeout(rem)
        chunk = conn.recv(min(16384, max_bytes - len(buf) + 1))
        if not chunk:
            break
        buf.extend(chunk)
    if len(buf) > max_bytes:
        raise ValueError(f"control request exceeds {max_bytes} bytes")
    return bytes(buf).decode("utf-8", errors="replace").strip()


def send_control_reply(conn: socket.socket, resp: Mapping[str, Any]) -> None:
    try:
        conn.settimeout(2.0)
        conn.sendall((json.dumps(dict(resp), ensure_ascii=False) + "\n").encode("utf-8"))
    except OSError:
        pass


_SAFE_HOTWORDS_STATUS_KEYS: tuple[str, ...] = (
    "total",
    "kept",
    "dropped_count",
    "used_chars",
    "max_items",
    "max_chars",
    "warnings_count",
)


def _sanitize_hotwords_status_counts(raw: Mapping[str, Any] | None) -> dict[str, int] | None:
    """Whitelist integer-only hotwords counters for daemon ``status`` (never leaks term text)."""
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, int] = {}
    for key in _SAFE_HOTWORDS_STATUS_KEYS:
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            out[key] = val
    # Normalize legacy/alias keys (e.g., callers passing summary.as_dict()) onto canonical contract keys
    for dst_key, src_keys in (
        ("total", ("total_input",)),
        ("kept", ("kept_count", "stage2_kept")),
        ("dropped_count", ("stage2_dropped",)),
    ):
        if dst_key not in out:
            for src_key in src_keys:
                val = raw.get(src_key)
                if isinstance(val, int) and not isinstance(val, bool):
                    out[dst_key] = val
                    break
    return out if out else None


def _sanitize_archive_status(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Whitelist boolean flags and numeric cap for daemon ``status`` (never leaks transcript text)."""
    if not isinstance(raw, Mapping):
        return None
    st_tr = raw.get("save_transcripts")
    st_au = raw.get("save_audio")
    st_max = raw.get("audio_max_count")
    if (
        not isinstance(st_tr, bool)
        or not isinstance(st_au, bool)
        or isinstance(st_max, bool)
        or not isinstance(st_max, int)
        or st_max < 0
    ):
        return None
    return {
        "save_transcripts": st_tr,
        "save_audio": st_au,
        "audio_max_count": st_max,
    }


def _sanitize_hotkey_status(raw: Mapping[str, Any] | str | None) -> dict[str, Any] | None:
    """Whitelist safe hotkey summary fields for daemon ``status``."""
    if isinstance(raw, str):
        key = raw.strip()
        return {"key": key} if key else None
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, Any] = {}
    for field in ("key", "cancel_key", "trigger_mode", "scope", "backend", "desktop", "session_kind"):
        val = raw.get(field)
        if isinstance(val, str) and val.strip():
            out[field] = val.strip()
    for bfield in (
        "configured",
        "manual_required",
        "live_queried",
        "command_valid",
        "cancel_command_valid",
        "query_failed",
    ):
        bval = raw.get(bfield)
        if isinstance(bval, bool):
            out[bfield] = bval
    return out if out else None


def build_daemon_status_response(
    *,
    runtime_dir: Path,
    req: Mapping[str, Any],
    build_id: str,
    state: str,
    seq_id: int,
    pending_count: int,
    active_pipeline: Mapping[str, Any],
    resolved_refiner_provider: str,
    shim_ok: bool,
    shim_error: str,
    last_result: Mapping[str, Any],
    remote_hosts: Mapping[str, Any] | None,
    mem_recent_results: Sequence[Mapping[str, Any]],
    hotwords: Mapping[str, Any] | None = None,
    archive: Mapping[str, Any] | None = None,
    hotkey: Mapping[str, Any] | str | None = None,
    config_sig: str = "",
    config_path: str = "",
    recent_deliveries_count: int | None = None,
) -> dict[str, Any]:
    """Assemble the JSON-serializable response payload for a ``status`` control command."""
    import copy

    raw_hist = req.get("history")
    want_hist = raw_hist is not None and not isinstance(raw_hist, bool)
    hist_limit = max(0, min(500, int(raw_hist))) if want_hist else 0
    resp: dict[str, Any] = {
        "ok": True,
        "version": __version__,
        "build_id": build_id,
        "pid": os.getpid(),
        "state": state,
        "seq_id": seq_id,
        "pending_count": pending_count,
        "asr_provider": active_pipeline["asr"]["provider"],
        "refiner_provider": resolved_refiner_provider,
        "pipeline": copy.deepcopy(dict(active_pipeline)),
        "shim_ok": shim_ok,
        "last_result": _sanitize_diag_record_reasons(dict(last_result)),
    }
    if config_sig:
        resp["config_sig"] = config_sig
    if config_path:
        resp["config_path"] = config_path
    if shim_error:
        resp["shim_error"] = shim_error
    if remote_hosts:
        resp["remote_hosts"] = dict(remote_hosts)
    safe_hw = _sanitize_hotwords_status_counts(hotwords)
    if safe_hw is not None:
        resp["hotwords"] = safe_hw
    safe_arch = _sanitize_archive_status(archive)
    if safe_arch is not None:
        resp["archive"] = safe_arch
    safe_hk = _sanitize_hotkey_status(hotkey)
    if safe_hk is not None:
        resp["hotkey"] = safe_hk
    if (
        recent_deliveries_count is not None
        and not isinstance(recent_deliveries_count, bool)
        and isinstance(recent_deliveries_count, int)
    ):
        resp["recent_deliveries_count"] = max(0, recent_deliveries_count)
    if want_hist:
        disk_items = read_diag_history(
            runtime_dir, limit=max(hist_limit, RECENT_RESULTS_MAXLEN)
        )
        merged = merge_recent_results(mem_recent_results, disk_items, limit=hist_limit)
        resp["recent_results"] = merged
        if not resp["last_result"] and merged:
            resp["last_result"] = dict(merged[-1])
    return resp


def compute_package_build_id(pkg_dir: Path | None = None) -> str:
    """Compute a lightweight deterministic 12-char SHA-256 fingerprint of package/vendored ``*.py`` and bridge assets."""
    root = pkg_dir if pkg_dir is not None else Path(__file__).resolve().parent
    h = hashlib.sha256()
    try:
        candidates: list[tuple[str, Path]] = [(p.name, p) for p in root.glob("*.py") if p.is_file()]
        vendor_dir = root / "_vendor"
        if vendor_dir.is_dir():
            for vp in vendor_dir.rglob("*.py"):
                if vp.is_file():
                    candidates.append((vp.relative_to(root).as_posix(), vp))
        for asset in _BRIDGE_ASSET_NAMES:
            ap = root / asset
            if ap.is_file():
                candidates.append((asset, ap))
        for subdir, pattern in _BRIDGE_ASSET_GLOBS:
            ad = root / subdir
            if ad.is_dir():
                for ap in ad.glob(pattern):
                    if ap.is_file():
                        candidates.append((ap.relative_to(root).as_posix(), ap))
        candidates.sort(key=lambda item: item[0])
        for rel_name, path in candidates:
            if not path.is_file():
                continue
            h.update(rel_name.encode("utf-8"))
            h.update(b"\0")
            h.update(path.read_bytes())
            h.update(b"\0")
    except OSError:
        return ""
    return h.hexdigest()[:12]


def _parse_version_tuple(ver: str) -> tuple[int, ...] | None:
    core = ver.strip().split("-", 1)[0].split("+", 1)[0]
    parts = core.split(".")
    if not parts or any(not p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def describe_daemon_drift(
    daemon_status: Mapping[str, Any],
    *,
    current_version: str = __version__,
    current_build_id: str | None = None,
    current_config_sig: str | None = None,
    current_config_path: str | None = None,
) -> dict[str, Any]:
    """Compare a running daemon's reported version/build_id (and optional config metadata) against the current CLI process."""
    run_ver = str(daemon_status.get("version") or "").strip()
    run_bid = str(daemon_status.get("build_id") or "").strip()
    cur_bid = current_build_id if current_build_id is not None else compute_package_build_id()
    ver_diff = bool(run_ver and run_ver != current_version)
    bid_diff = bool(run_bid and cur_bid and run_bid != cur_bid)
    drifted = ver_diff or bid_diff
    if ver_diff:
        rv = _parse_version_tuple(run_ver)
        cv = _parse_version_tuple(current_version)
        verb = "upgraded" if (rv is not None and cv is not None and cv > rv) else "changed"
        reason = f"version {verb} ({run_ver} -> {current_version})"
    elif bid_diff:
        reason = f"code updated on disk ({run_bid} -> {cur_bid})"
    else:
        reason = ""

    run_csig = str(daemon_status.get("config_sig") or "").strip()
    cur_csig = str(current_config_sig or "").strip()
    config_drift = bool(run_csig and cur_csig and run_csig != cur_csig)
    if config_drift:
        run_cpath = str(daemon_status.get("config_path") or "").strip()
        cur_cpath = str(current_config_path or "").strip()
        if run_cpath and cur_cpath and run_cpath != cur_cpath:
            config_drift_reason = "config source differs from running daemon"
        else:
            config_drift_reason = "config.toml/.env changed since daemon start"
    else:
        config_drift_reason = ""

    return {
        "drifted": drifted,
        "running_version": run_ver,
        "running_build_id": run_bid,
        "current_version": current_version,
        "current_build_id": cur_bid,
        "reason": reason,
        "config_drift": config_drift,
        "config_drift_reason": config_drift_reason,
    }


def _read_positive_pid(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        val = int(raw)
        return val if val > 0 else None
    except (OSError, ValueError):
        return None


def _inspect_daemon_lock_holder(runtime_dir: Path) -> tuple[bool, int | None]:
    """Return ``(lock_held, holder_pid)`` without creating or modifying ``daemon.lock``."""
    lock_path = runtime_dir / "daemon.lock"
    try:
        pre_st = os.lstat(lock_path)
    except OSError:
        return False, None
    if _os_compat.is_reparse_link(pre_st) or not stat.S_ISREG(pre_st.st_mode):
        return False, None
    flags = (
        os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(str(lock_path), flags)
    except OSError:
        return False, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not _os_compat.is_owned_by_current_user(st):
            return False, None
        try:
            with _zerokit_file_lock.fd_lock(fd, blocking=False):
                return False, None
        except _zerokit_file_lock.LockBusyError:
            os.lseek(fd, 0, os.SEEK_SET)
            raw_pid = os.read(fd, 64).decode("utf-8", errors="ignore").strip()
            holder_pid = (
                int(raw_pid)
                if (raw_pid.isdigit() and int(raw_pid) > 0)
                else _read_positive_pid(runtime_dir / "daemon.pid")
            )
            return True, holder_pid
        except OSError:
            return False, None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def acquire_daemon_lock(
    runtime_dir: Path, lock_path: Path, pid_path: Path
) -> _zerokit_file_lock.FileLock:
    """Acquire exclusive non-blocking ``daemon.lock`` (0600, O_NOFOLLOW, O_CLOEXEC) and write PID."""
    ensure_secure_dir(runtime_dir)
    try:
        lock = _zerokit_file_lock.acquire(lock_path, blocking=False, mode=0o600)
    except _zerokit_file_lock.LockBusyError:
        holder_pid = _read_positive_pid(lock_path) or _read_positive_pid(pid_path)
        raise DaemonAlreadyRunningError(holder_pid) from None
    try:
        fd = lock.fileno()
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except BaseException:
        try:
            lock.release()
        except OSError:
            pass
        raise
    return lock


def release_daemon_lock(lock_fd: _zerokit_file_lock.FileLock | None) -> None:
    """Truncate, unlock, and close ``daemon.lock`` without unlinking it (avoids inode races)."""
    if lock_fd is None:
        return
    try:
        os.ftruncate(lock_fd.fileno(), 0)
    except (OSError, ValueError):
        pass
    try:
        lock_fd.release()
    except OSError:
        pass


def write_daemon_pid_file(pid_path: Path) -> None:
    """Write the current process PID into ``daemon.pid`` with 0600 permissions and O_NOFOLLOW."""
    pid_fd = os.open(
        str(pid_path),
        os.O_WRONLY
        | os.O_CREAT
        | os.O_TRUNC
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0),
        0o600,
    )
    try:
        _os_compat.fchmod_private(pid_fd, 0o600)
        os.write(pid_fd, f"{os.getpid()}\n".encode("ascii"))
    finally:
        os.close(pid_fd)


def _exchange_control_socket(
    sock: socket.socket,
    wire: bytes,
    deadline: float,
    *,
    max_bytes: int = CONTROL_RESPONSE_MAX_BYTES,
) -> bytes:
    """Send ``wire`` and receive one newline-delimited response under a single monotonic ``deadline``."""
    view = memoryview(wire)
    total = len(view)
    sent = 0
    while sent < total:
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise TimeoutError("control IPC deadline exceeded")
        sock.settimeout(rem)
        n = sock.send(view[sent:])
        if n <= 0:
            raise OSError("control IPC socket closed while sending")
        sent += n
    buf = b""
    while b"\n" not in buf and len(buf) < max_bytes:
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            raise TimeoutError("control IPC deadline exceeded")
        sock.settimeout(rem)
        chunk = sock.recv(16384)
        if not chunk:
            break
        buf += chunk
    if b"\n" not in buf and len(buf) < max_bytes and time.monotonic() >= deadline:
        raise TimeoutError("control IPC deadline exceeded")
    return buf


class ControlServer:
    """Local daemon control listener (POSIX ``AF_UNIX`` ``control.sock``; Windows loopback TCP ``control.json``)."""

    def __init__(
        self,
        runtime_dir: Path,
        *,
        sock_path: Path | None = None,
        use_tcp: bool | None = None,
    ) -> None:
        self.runtime_dir = Path(runtime_dir)
        self._use_tcp = _os_compat.is_windows() if use_tcp is None else bool(use_tcp)
        self.sock_path = sock_path if sock_path is not None else (self.runtime_dir / "control.sock")
        self.endpoint_path = (
            self.runtime_dir / CONTROL_ENDPOINT_FILENAME if self._use_tcp else self.sock_path
        )
        self._sock: socket.socket | None = None
        self._token: str = ""
        self.port: int = 0

    @property
    def is_tcp(self) -> bool:
        return self._use_tcp

    @property
    def socket(self) -> socket.socket | None:
        return self._sock

    def validate_endpoint(self) -> None:
        if not self._use_tcp:
            _validate_unix_socket_path_length(self.sock_path)

    def cleanup_stale(self) -> None:
        try:
            self.endpoint_path.unlink(missing_ok=True)
        except OSError:
            pass

    def start(self) -> None:
        if self._use_tcp:
            ensure_secure_dir(self.runtime_dir)
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                if excl is not None:
                    srv.setsockopt(socket.SOL_SOCKET, excl, 1)
                srv.bind(("127.0.0.1", 0))
                srv.listen(8)
                srv.settimeout(0.3)
                port = int(srv.getsockname()[1])
                token = secrets.token_hex(32)
                ep_payload = json.dumps(
                    {"port": port, "token": token, "pid": os.getpid()},
                    separators=(",", ":"),
                ) + "\n"
                _zerokit_atomic_io.atomic_write_text(self.endpoint_path, ep_payload, mode=0o600)
                _os_compat.chmod_private(self.endpoint_path, 0o600)
            except BaseException:
                try:
                    srv.close()
                except OSError:
                    pass
                self.cleanup_stale()
                raise
            self._sock = srv
            self._token = token
            self.port = port
            return

        self.cleanup_stale()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(self.sock_path))
            os.chmod(self.sock_path, 0o600)
            srv.listen(8)
            srv.settimeout(0.3)
        except BaseException:
            try:
                srv.close()
            except OSError:
                pass
            raise
        self._sock = srv

    def accept(self) -> tuple[socket.socket, Any]:
        srv = self._sock
        if srv is None:
            raise OSError("control server is not started")
        timeout = srv.gettimeout()
        deadline = (time.monotonic() + timeout) if (timeout is not None and timeout > 0) else None
        while True:
            try:
                conn, addr = srv.accept()
                break
            except (ConnectionAbortedError, ConnectionResetError, InterruptedError):
                if self._sock is None:
                    raise OSError("control server closed") from None
                if deadline is not None and time.monotonic() >= deadline:
                    raise socket.timeout("timed out after transient accept error") from None
                continue
        if self._use_tcp:
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        return conn, addr

    def read_request(self, conn: socket.socket) -> dict[str, Any]:
        if not self._use_tcp:
            raw = _recv_control_request_line(
                conn,
                max_bytes=CONTROL_REQUEST_MAX_BYTES,
                timeout_sec=CONTROL_REQUEST_READ_TIMEOUT_SEC,
            )
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {}

        raw = _recv_control_request_line(
            conn,
            max_bytes=CONTROL_REQUEST_MAX_BYTES,
            timeout_sec=CONTROL_AUTH_TIMEOUT_SEC,
        )
        if not raw:
            raise ControlAuthError()
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise ControlAuthError() from None
        if not isinstance(parsed, dict):
            raise ControlAuthError()
        raw_token = parsed.get("auth_token")
        if (
            not isinstance(raw_token, str)
            or not raw_token.isascii()
            or not hmac.compare_digest(raw_token, self._token)
        ):
            raise ControlAuthError()
        return {k: v for k, v in parsed.items() if k != "auth_token"}

    def close(self, *, remove_endpoint: bool = True) -> None:
        srv, self._sock = self._sock, None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        if remove_endpoint:
            self.cleanup_stale()


def _read_control_endpoint(runtime_dir: Path) -> tuple[int, str, int]:
    """Read and validate Windows ``control.json`` (rejecting links, foreign owners, bad payloads, and dead PIDs)."""
    ep_path = runtime_dir / CONTROL_ENDPOINT_FILENAME
    try:
        _os_compat.verify_private_dir(runtime_dir, tighten=False)
    except FileNotFoundError:
        raise RuntimeError(f"daemon control endpoint not found at {ep_path}") from None
    except OSError as exc:
        raise RuntimeError(f"unsafe daemon runtime directory {runtime_dir}: {exc}") from None
    try:
        st = os.lstat(ep_path)
    except FileNotFoundError:
        raise RuntimeError(f"daemon control endpoint not found at {ep_path}") from None
    except OSError as exc:
        raise RuntimeError(f"cannot inspect daemon control endpoint {ep_path}: {exc}") from None
    if _os_compat.is_reparse_link(st) or not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"unsafe daemon control endpoint at {ep_path}")
    if not _os_compat.is_owned_by_current_user(st, path=ep_path):
        raise RuntimeError(f"unsafe daemon control endpoint owner at {ep_path}")
    if st.st_size <= 0 or st.st_size > _CONTROL_ENDPOINT_MAX_BYTES:
        raise RuntimeError(f"invalid daemon control endpoint size at {ep_path}")
    try:
        data = json.loads(ep_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"malformed daemon control endpoint at {ep_path}: {exc}") from None
    if not isinstance(data, dict):
        raise RuntimeError(f"malformed daemon control endpoint at {ep_path}")
    port = data.get("port")
    token = data.get("token")
    pid = data.get("pid")
    if (
        isinstance(port, bool)
        or not isinstance(port, int)
        or not (1 <= port <= 65535)
        or not isinstance(token, str)
        or not token
        or not token.isascii()
        or isinstance(pid, bool)
        or not isinstance(pid, int)
        or pid <= 0
    ):
        raise RuntimeError(f"invalid daemon control endpoint fields at {ep_path}")
    if not _os_compat.pid_is_alive(pid, treat_perm_as_alive=True):
        raise ConnectionRefusedError(f"stale daemon control endpoint (pid={pid} is not running)")
    return port, token, pid


def send_control_command(
    runtime_dir: Path, payload: Mapping[str, Any], timeout_sec: float = 8.0
) -> dict[str, Any]:
    eff_timeout = max(0.001, float(timeout_sec))
    deadline = deadline_after(eff_timeout)
    req_payload = dict(payload)
    if _os_compat.is_windows():
        port, token, _pid = _read_control_endpoint(runtime_dir)
        req_payload["auth_token"] = token
        sock_ctx = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        target_addr: Any = ("127.0.0.1", port)
        is_tcp = True
    else:
        sock_path = runtime_dir / "control.sock"
        if not sock_path.exists():
            raise RuntimeError(f"daemon socket not found at {sock_path}")
        sock_ctx = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        target_addr = str(sock_path)
        is_tcp = False

    with sock_ctx as s:
        if is_tcp:
            try:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        rem_conn = deadline - time.monotonic()
        if rem_conn <= 0.0:
            raise TimeoutError("control IPC deadline exceeded")
        s.settimeout(rem_conn)
        s.connect(target_addr)
        cmd_name = str(req_payload.get("cmd") or "")
        is_copy_last_write = (
            cmd_name == "copy_last"
            and req_payload.get("list_only") is not True
            and req_payload.get("print_text") is not True
        )
        if (
            (cmd_name == "selftest_wav" or is_copy_last_write)
            and "timeout_sec" not in req_payload
            and isinstance(timeout_sec, (int, float))
            and not isinstance(timeout_sec, bool)
            and math.isfinite(timeout_sec)
            and timeout_sec > 0
        ):
            rem_budget = max(0.01, deadline - time.monotonic())
            req_payload["timeout_sec"] = round(rem_budget, 4)
        wire = (json.dumps(req_payload, ensure_ascii=False) + "\n").encode("utf-8")
        buf = _exchange_control_socket(s, wire, deadline, max_bytes=CONTROL_RESPONSE_MAX_BYTES)
    if not buf.strip():
        raise _MalformedControlResponseError("empty control response (EOF)")
    return json.loads(buf.decode("utf-8", errors="replace").strip())


def probe_daemon_status(
    runtime_dir: Path,
    *,
    timeout_sec: float = 8.0,
    history: int | None = None,
) -> dict[str, Any]:
    """Query daemon status and distinguish genuinely ``stopped`` from live-but-``unresponsive``."""
    req: dict[str, Any] = {"cmd": "status"}
    if history is not None:
        req["history"] = history
    try:
        resp = send_control_command(runtime_dir, req, timeout_sec=timeout_sec)
        if (
            isinstance(resp, Mapping)
            and resp.get("ok") is True
            and isinstance(resp.get("state"), str)
            and resp["state"].strip()
        ):
            return dict(resp)
        err_detail = str(resp.get("error") or "") if isinstance(resp, Mapping) else ""
        raise _MalformedControlResponseError(
            err_detail or "malformed or error status response from daemon"
        )
    except Exception as exc:
        lock_held, holder_pid = _inspect_daemon_lock_holder(runtime_dir)
        sock_exists = has_control_endpoint(runtime_dir)
        is_timeout = isinstance(exc, (TimeoutError, socket.timeout))
        is_backlog_busy = isinstance(exc, OSError) and exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK)
        is_malformed = (
            isinstance(exc, (_MalformedControlResponseError, ValueError)) and sock_exists
        )
        if lock_held or is_timeout or is_backlog_busy or is_malformed:
            if holder_pid is None:
                cand_pid = _read_positive_pid(runtime_dir / "daemon.pid")
                if cand_pid is not None and _os_compat.pid_is_alive(
                    cand_pid, treat_perm_as_alive=True
                ):
                    holder_pid = cand_pid
            if is_timeout:
                err_msg = f"control socket timed out after {timeout_sec:.1f}s (daemon busy or hung)"
            elif lock_held:
                err_msg = f"daemon.lock is held but control socket is unreachable ({exc})"
            else:
                err_msg = f"control socket error ({exc})"
            out: dict[str, Any] = {
                "ok": False,
                "state": "unresponsive",
                "lock_held": lock_held,
                "error": err_msg,
            }
            if holder_pid is not None:
                out["pid"] = holder_pid
            return out
        is_offline_err = (
            isinstance(exc, (RuntimeError, FileNotFoundError, ConnectionRefusedError))
            or (
                isinstance(exc, OSError)
                and exc.errno in (errno.ENOENT, errno.ECONNREFUSED, errno.ENOTSOCK, errno.EPROTOTYPE)
            )
            or (isinstance(exc, (_MalformedControlResponseError, ValueError)) and not sock_exists)
        )
        if not is_offline_err:
            return {
                "ok": False,
                "state": "error",
                "lock_held": False,
                "error": f"control socket error ({exc})",
            }
        return {"ok": False, "state": "stopped"}
