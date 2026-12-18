"""Unified non-blocking 3-state shim frame writer and single-owner reverse-TCP shim transport."""
from __future__ import annotations

import hmac
import json
import os
import secrets
import select
import socket
import subprocess
import threading
import time
from typing import Any, Callable, Mapping

from .cancel import CancelToken

_AUTH_LINE_MAX_BYTES: int = 4096
_AUTH_READ_TIMEOUT_SEC: float = 0.5
_READ_POLL_INTERVAL_SEC: float = 0.2


class ShimHandshakeError(RuntimeError):
    """Raised when a reverse-TCP shim exits early, aborts, or cannot complete handshake."""


def write_nonblocking_frame(
    target: int | socket.socket,
    raw: bytes,
    deadline: float,
    abort_evt: threading.Event,
    *,
    nonblocking_start: bool = False,
    cancel_token: CancelToken | None = None,
    send_fn: Callable[[memoryview], int] | None = None,
) -> tuple[str, str]:
    """Write ``raw`` to a non-blocking POSIX pipe fd or socket with 3-state receipt.

    Returns ``(status, reason)`` where ``status`` is strictly ``"sent"``, ``"not_sent"``,
    or ``"partial"``. Re-checks abort, cancellation, and deadline both before and after
    ``select()`` wakes.
    """
    view = memoryview(raw)
    total = len(view)
    written = 0
    eff_deadline = deadline
    writer_fn: Callable[[memoryview], int]
    if send_fn is not None:
        writer_fn = send_fn
    elif isinstance(target, int):
        fd_num = target
        writer_fn = lambda chunk: os.write(fd_num, chunk)
    else:
        writer_fn = target.send

    while written < total:
        if abort_evt.is_set():
            return ("partial", "aborted") if written > 0 else ("not_sent", "closed")
        if written == 0 and cancel_token is not None and cancel_token.is_cancelled():
            return "not_sent", "cancelled"
        if written == 0 and nonblocking_start:
            wait_s = 0.0
        else:
            rem = eff_deadline - time.monotonic()
            if rem <= 0.0:
                return ("partial", "timeout") if written > 0 else ("not_sent", "timeout")
            wait_s = min(rem, 0.02)
        try:
            _, ready_w, _ = select.select([], [target], [], wait_s)
        except (OSError, ValueError):
            return ("partial", "broken") if written > 0 else ("not_sent", "broken")
        if not ready_w:
            if written == 0 and nonblocking_start:
                return "not_sent", "busy"
            continue
        if abort_evt.is_set():
            return ("partial", "aborted") if written > 0 else ("not_sent", "closed")
        if written == 0 and cancel_token is not None and cancel_token.is_cancelled():
            return "not_sent", "cancelled"
        if not (written == 0 and nonblocking_start) and time.monotonic() >= eff_deadline:
            return ("partial", "timeout") if written > 0 else ("not_sent", "timeout")
        try:
            n = writer_fn(view[written:])
        except BlockingIOError:
            if written == 0 and nonblocking_start:
                return "not_sent", "busy"
            continue
        except OSError:
            return ("partial", "broken") if written > 0 else ("not_sent", "broken")
        if n <= 0:
            return ("partial", "broken") if written > 0 else ("not_sent", "broken")
        if written == 0 and nonblocking_start and n < total:
            eff_deadline = time.monotonic() + 0.005
        written += n
    return "sent", ""


class ReverseTcpShimTransport:
    """Single-owner non-blocking loopback TCP transport + ``proc.stdin`` parent-death fuse."""

    def __init__(
        self,
        sock: socket.socket,
        *,
        stdin_fuse: Any = None,
        initial_bytes: bytes = b"",
        read_poll_sec: float = _READ_POLL_INTERVAL_SEC,
    ) -> None:
        sock.setblocking(False)
        self._sock: socket.socket | None = sock
        self._stdin_fuse: Any = stdin_fuse
        self._read_buf = bytearray(initial_bytes)
        self._read_eof: bool = False
        self._closed: bool = False
        self._poisoned: bool = False
        self._close_requested: bool = False
        self._active_ops: int = 0
        self._read_poll_sec = max(0.05, float(read_poll_sec))
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        return self._closed

    def _release_sock_op(self) -> None:
        sock_to_close: socket.socket | None = None
        with self._lock:
            self._active_ops -= 1
            if self._active_ops == 0 and self._close_requested and self._sock is not None:
                sock_to_close, self._sock = self._sock, None
        if sock_to_close is not None:
            try:
                sock_to_close.close()
            except OSError:
                pass

    def readline(self) -> str:
        """Read one newline-terminated UTF-8 JSONL frame (returns ``""`` on EOF/close)."""
        if self._poisoned:
            return ""
        nl = self._read_buf.find(b"\n")
        if nl >= 0:
            raw_line = bytes(self._read_buf[: nl + 1])
            del self._read_buf[: nl + 1]
            return raw_line.decode("utf-8", errors="replace")
        with self._lock:
            if self._closed or self._close_requested or self._read_eof or self._sock is None:
                return ""
            sock = self._sock
            self._active_ops += 1
        try:
            while True:
                if self._closed or self._close_requested or self._read_eof:
                    self._read_eof = True
                    return ""
                try:
                    rlist, _, xlist = select.select([sock], [], [sock], self._read_poll_sec)
                except (OSError, ValueError):
                    self._read_eof = True
                    return ""
                if self._closed or self._close_requested:
                    self._read_eof = True
                    return ""
                if not rlist and not xlist:
                    continue
                try:
                    chunk = sock.recv(16384)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    self._read_eof = True
                    return ""
                if not chunk:
                    self._read_eof = True
                    return ""
                scan_from = len(self._read_buf)
                self._read_buf.extend(chunk)
                nl = self._read_buf.find(b"\n", scan_from)
                if nl >= 0:
                    raw_line = bytes(self._read_buf[: nl + 1])
                    del self._read_buf[: nl + 1]
                    return raw_line.decode("utf-8", errors="replace")
        finally:
            self._release_sock_op()

    def write_line(
        self,
        line: str,
        deadline: float,
        abort_evt: threading.Event,
        *,
        nonblocking_start: bool = False,
        cancel_token: CancelToken | None = None,
    ) -> tuple[str, str]:
        """Write one JSONL line with 3-state receipt (``sent`` / ``not_sent`` / ``partial``)."""
        with self._lock:
            sock = None if (self._closed or self._close_requested) else self._sock
            if sock is not None:
                self._active_ops += 1
        if sock is None:
            return "not_sent", "closed"
        try:
            raw = line.encode("utf-8", errors="replace")
            return write_nonblocking_frame(
                sock,
                raw,
                deadline,
                abort_evt,
                nonblocking_start=nonblocking_start,
                cancel_token=cancel_token,
            )
        finally:
            self._release_sock_op()

    def send_quit_and_half_close(
        self, deadline: float, abort_evt: threading.Event
    ) -> tuple[str, str]:
        """Send ``{"cmd":"quit"}\\n`` and half-close write side while keeping stdin fuse open for ``proc.wait()``."""
        status, reason = self.write_line('{"cmd":"quit"}\n', deadline, abort_evt)
        if status == "sent":
            with self._lock:
                sock = None if self._close_requested else self._sock
                if sock is not None:
                    self._active_ops += 1
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                finally:
                    self._release_sock_op()
        return status, reason

    def _request_close(self, *, poisoned: bool) -> None:
        with self._lock:
            if poisoned:
                self._poisoned = True
            self._closed = True
            self._close_requested = True
            fuse, self._stdin_fuse = self._stdin_fuse, None
            sock = self._sock
            if sock is not None:
                self._active_ops += 1
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            finally:
                self._release_sock_op()
        if fuse is not None:
            try:
                fuse.close()
            except Exception:
                pass

    def poison(self) -> None:
        """Mark poisoned, wake any blocked reader via ``SHUT_RDWR`` (never concurrent ``closesocket``), and close fuse."""
        self._request_close(poisoned=True)

    def close(self) -> None:
        """Idempotently shut down and release the TCP socket (once no op is active) and ``proc.stdin`` EOF fuse."""
        self._request_close(poisoned=False)


def _recv_handshake_auth_line(
    conn: socket.socket,
    *,
    max_bytes: int = _AUTH_LINE_MAX_BYTES,
    timeout_sec: float = _AUTH_READ_TIMEOUT_SEC,
) -> tuple[bytes, bytes] | None:
    buf = bytearray()
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    while True:
        nl = buf.find(b"\n")
        if nl >= 0:
            if nl + 1 > max_bytes:
                return None
            return bytes(buf[:nl]), bytes(buf[nl + 1 :])
        if len(buf) >= max_bytes:
            return None
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            return None
        conn.settimeout(rem)
        try:
            chunk = conn.recv(4096)
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)


def _cleanup_failed_spawn(
    proc: subprocess.Popen[str] | None,
    conn: socket.socket | None,
) -> None:
    if conn is not None:
        try:
            conn.close()
        except OSError:
            pass
    if proc is None:
        return
    if proc.stdin is not None:
        try:
            proc.stdin.close()
        except Exception:
            pass
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=1.0)
    except Exception:
        pass
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except Exception:
            pass


def spawn_reverse_tcp_shim_transport(
    cmd_builder: Callable[[int], list[str]],
    *,
    env: Mapping[str, str] | None = None,
    handshake_timeout_sec: float = 8.0,
    stop_evt: threading.Event | None = None,
    popen_fn: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
) -> tuple[subprocess.Popen[str], ReverseTcpShimTransport]:
    """Spawn a shim subprocess and complete its authenticated loopback reverse-TCP handshake.

    Listens on ``127.0.0.1:0`` with ``SO_EXCLUSIVEADDRUSE`` (never ``SO_REUSEADDR``), writes
    a one-time 64-hex token to ``proc.stdin`` (never argv/env), validates ``{"auth":"<token>"}``,
    closes the listener immediately, and transfers any coalesced bytes to ``ReverseTcpShimTransport``.
    """
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    proc: subprocess.Popen[str] | None = None
    conn: socket.socket | None = None
    try:
        excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if excl is not None:
            srv.setsockopt(socket.SOL_SOCKET, excl, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = int(srv.getsockname()[1])
        token = secrets.token_hex(32)
        cmd = cmd_builder(port)
        proc = popen_fn(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=dict(env) if env is not None else None,
        )
        if proc.stdin is None:
            raise ShimHandshakeError("shim subprocess missing stdin pipe for auth token")
        try:
            proc.stdin.write(f"{token}\n")
            proc.stdin.flush()
        except OSError:
            raise ShimHandshakeError("shim stdin closed during TCP authentication") from None

        deadline = time.monotonic() + max(0.1, float(handshake_timeout_sec))
        while True:
            if stop_evt is not None and stop_evt.is_set():
                raise ShimHandshakeError("shim tcp handshake aborted")
            if proc.poll() is not None:
                raise ShimHandshakeError(
                    f"shim exited before tcp handshake completed (rc={proc.returncode})"
                )
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                raise TimeoutError("timed out waiting for shim tcp handshake")
            srv.settimeout(min(0.1, rem))
            try:
                cand, _addr = srv.accept()
            except (socket.timeout, ConnectionAbortedError, ConnectionResetError, InterruptedError):
                continue
            conn = cand
            auth_res = _recv_handshake_auth_line(
                conn,
                max_bytes=_AUTH_LINE_MAX_BYTES,
                timeout_sec=min(_AUTH_READ_TIMEOUT_SEC, max(0.05, deadline - time.monotonic())),
            )
            valid = False
            leftover = b""
            if auth_res is not None:
                first_line, leftover = auth_res
                try:
                    obj = json.loads(first_line.decode("utf-8", errors="replace").strip())
                except ValueError:
                    obj = None
                if isinstance(obj, dict):
                    raw_auth = obj.get("auth")
                    if (
                        isinstance(raw_auth, str)
                        and raw_auth.isascii()
                        and hmac.compare_digest(raw_auth, token)
                    ):
                        valid = True
            if not valid:
                try:
                    conn.close()
                except OSError:
                    pass
                conn = None
                continue
            try:
                srv.close()
            except OSError:
                pass
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            transport = ReverseTcpShimTransport(
                conn,
                stdin_fuse=proc.stdin,
                initial_bytes=leftover,
            )
            conn = None
            return proc, transport
    except BaseException:
        _cleanup_failed_spawn(proc, conn)
        raise
    finally:
        try:
            srv.close()
        except OSError:
            pass


__all__ = [
    "ReverseTcpShimTransport",
    "ShimHandshakeError",
    "spawn_reverse_tcp_shim_transport",
    "write_nonblocking_frame",
]
