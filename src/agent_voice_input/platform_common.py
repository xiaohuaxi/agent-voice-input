"""Cross-platform window/paste models and JsonlShimMixin bridge."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import errno
import io
import json
import math
import os
import queue
import re
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Protocol

from ._remote_probe import (
    _extract_effective_title_cli_raw,
    is_uuid_v4_short_pair,
    session_tokens_equivalent_for_guard,
    session_tokens_match,
)
from ._shim_transport import (
    ReverseTcpShimTransport,
    ShimHandshakeError,
    write_nonblocking_frame,
)
from .cancel import CancelToken, OperationCancelled, deadline_after, step_timeout, wait_event
from .config import Config, ConfigError, normalize_ui_position, redact_secrets
from .hud import (
    default_hud_duration_ms,
    format_hud_text,
    hud_layer_for_state,
    is_center_hud_state,
    recording_countdown_warn_sec,
    resolve_ui_language,
)


_TRANSIENT_SHIM_SPAWN_ERRNOS: frozenset[int] = frozenset(
    {
        errno.EAGAIN,
        errno.ENOMEM,
        errno.EMFILE,
        errno.ENFILE,
        errno.EINTR,
        errno.EWOULDBLOCK,
    }
)


def _is_transient_shim_oserror(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and exc.errno in _TRANSIENT_SHIM_SPAWN_ERRNOS


def _extract_transient_shim_oserror(exc: BaseException) -> OSError | None:
    if isinstance(exc, OSError) and exc.errno in _TRANSIENT_SHIM_SPAWN_ERRNOS:
        return exc
    inner = exc.__cause__ if exc.__cause__ is not None else exc.__context__
    if isinstance(inner, OSError) and inner.errno in _TRANSIENT_SHIM_SPAWN_ERRNOS:
        return inner
    return None


@dataclass(frozen=True)
class ForegroundWindow:
    # Core cross-platform foreground identity (compared by foreground_identity_matches).
    hwnd: int = 0
    process: str = ""
    title: str = ""
    bundle_id: str = ""
    # Terminal, process, accessibility, and workspace metadata (platform-specific subset).
    surface_id: str = ""
    tty: str = ""
    cwd: str = ""
    pid: int = 0
    ax_trusted: bool | None = None
    tmux_socket: str = ""
    tmux_pane: str = ""
    document: str = ""
    page_url: str = ""  # Also part of foreground_identity_matches (e.g. Claude Desktop).
    # Cross-platform fail-closed / ambiguity guards (orthogonal; both may be True simultaneously).
    origin_drifted: bool = False
    tty_ambiguous: bool = False
    # macOS multi-instance terminal & title-provenance flags (not part of foreground_identity_matches).
    # app_instances == 0 means unknown (no shim / legacy probe).
    # ghostty_window_fallback is granted locally only after verified not_frontmost + live recheck.
    app_instances: int = 0
    ghostty_window_fallback: bool = False
    # Unpolluted native macOS AXTitle captured at origin (never appended with tmux/AppleScript titles).
    raw_ax_title: str = ""
    # True only when Terminal.app / iTerm2 appended a client_tty-scoped tmux pane title onto an untagged title.
    tmux_title_appended: bool = False

    @property
    def app_name(self) -> str:
        return self.process


def foreground_identity_matches(expected: ForegroundWindow, current: ForegroundWindow) -> bool:
    """Compare lightweight foreground window identity fields without re-running DB/session queries."""
    if current.origin_drifted:
        return False
    return (
        expected.hwnd,
        expected.process,
        expected.bundle_id,
        expected.title,
        expected.page_url,
    ) == (
        current.hwnd,
        current.process,
        current.bundle_id,
        current.title,
        current.page_url,
    )


_TITLE_ASCII_WS = " \t\r\n\x0b\x0c"
_TITLE_MULTI_WS_RE = re.compile(r"[ \t\r\n\x0b\x0c]+")
_TERMINAL_TITLE_INDEX_PREFIX_RE = re.compile(
    r"^(\[[0-9]+/[0-9]+\]|\[[0-9]+:[0-9]+(?:\.[0-9]+)?\*?\]|[0-9]+:[0-9]+(?:\.[0-9]+)?\*?)(?:[ \t\r\n\x0b\x0c]+|$)"
)
_TERMINAL_TITLE_ELEVATION_PREFIX_RE = re.compile(
    r"^(?:Administrator:(?:[ \t\r\n\x0b\x0c]+|$)|\u7ba1\u7406\u5458:[ \t\r\n\x0b\x0c]*)",
    re.IGNORECASE,
)
_TERMINAL_TITLE_BRACKET_BLINK_PREFIX_RE = re.compile(
    r"^\[ (?:!|\.{1,3}|[\u00b7\u2022*]) \][ \t\r\n\x0b\x0c]+"
)
_TERMINAL_TITLE_SPINNER_PREFIX_RE = re.compile(
    r"^[\u2800-\u28ff\u25d0-\u25d3\u2733\u2734\u2722\u2736\u273b\u273d\u00b7\u2022\u25cf* \t\r\n\x0b\x0c]+"
)
_TERMINAL_TITLE_SPINNER_INLINE_RE = re.compile(
    r"[\u2800-\u28ff\u25d0-\u25d3\u2733\u2734\u2722\u2736\u273b\u273d]+[ \t\r\n\x0b\x0c]*"
)


def normalize_terminal_title_for_drift(title: str) -> str:
    """Normalize terminal titles for same-window drift guards.

    Preserves distinguishable tab/tmux index prefixes (e.g. ``[1/2]``, ``[0:1]``, ``0:0.1``,
    ``1:2*``), strips elevation prefixes (``Administrator:``, ``管理员:``), space-padded
    bracketed blink status prefixes followed by a non-empty remainder (e.g. ``[ . ]``,
    ``[ ! ]``, ``[ .. ]``, ``[ ... ]``, ``[ * ]``), and TUI spinner glyphs, and collapses
    ASCII whitespace.
    """
    body = (title or "").strip(_TITLE_ASCII_WS)
    if not body:
        return ""
    preserved_prefixes: list[str] = []
    blink_fallback: str | None = None
    while body:
        m_idx = _TERMINAL_TITLE_INDEX_PREFIX_RE.match(body)
        if m_idx is not None:
            preserved_prefixes.append(m_idx.group(1))
            blink_fallback = None
            body = body[m_idx.end():].strip(_TITLE_ASCII_WS)
            continue
        nxt = _TERMINAL_TITLE_ELEVATION_PREFIX_RE.sub("", body).strip(_TITLE_ASCII_WS)
        if nxt != body:
            body = nxt
            continue
        nxt = _TERMINAL_TITLE_BRACKET_BLINK_PREFIX_RE.sub("", body).strip(_TITLE_ASCII_WS)
        if nxt != body and nxt:
            if blink_fallback is None:
                blink_fallback = body
            body = nxt
            continue
        nxt = _TERMINAL_TITLE_SPINNER_PREFIX_RE.sub("", body).strip(_TITLE_ASCII_WS)
        if nxt != body:
            body = nxt
            continue
        break
    body = _TERMINAL_TITLE_SPINNER_INLINE_RE.sub("", body)
    body = _TITLE_MULTI_WS_RE.sub(" ", body).strip(_TITLE_ASCII_WS)
    if not body and blink_fallback is not None:
        body = _TERMINAL_TITLE_SPINNER_INLINE_RE.sub("", blink_fallback)
        body = _TITLE_MULTI_WS_RE.sub(" ", body).strip(_TITLE_ASCII_WS)
    if preserved_prefixes:
        return f"{' '.join(preserved_prefixes)} {body}" if body else " ".join(preserved_prefixes)
    return body


def normalize_title_for_drift(title: str) -> str:
    """Alias delegating to :func:`normalize_terminal_title_for_drift` (single cleaning truth)."""
    return normalize_terminal_title_for_drift(title)


def is_terminal_title_drifted(
    origin_title: str,
    current_title: str,
    *,
    origin_token: str = "",
    current_token: str = "",
    origin_cli: str = "",
    current_cli: str = "",
) -> bool:
    """Return True when terminal title identity drifted (unified fail-closed truth table).

    Callers parse session tokens externally (avoiding ``platform_common`` <-> ``session_model``
    cycles) and pass them via ``origin_token`` / ``current_token``:
    - Origin has neither token nor normalized title -> ``False`` (allow untitled terminals).
    - Origin has a session token -> require guard-equivalent non-empty ``current_token``
      (fail-closed), rejecting explicit cross-CLI conflicts on 8-hex <-> RFC 4122 UUIDv4 pairs.
    - Origin has normalized title only -> fail-closed if ``current_token`` appears or
      ``current_title`` normalizes to empty (empty / timeout / pure spinner); otherwise
      compare normalized titles.
    """
    o_tok = (origin_token or "").strip().lower()
    c_tok = (current_token or "").strip().lower()
    if o_tok:
        if not c_tok or not session_tokens_equivalent_for_guard(o_tok, c_tok):
            return True
        if not session_tokens_match(o_tok, c_tok) and is_uuid_v4_short_pair(o_tok, c_tok):
            o_cli = (origin_cli or "").strip().lower() or _extract_effective_title_cli_raw(origin_title)
            c_cli = (current_cli or "").strip().lower() or _extract_effective_title_cli_raw(current_title)
            return bool(o_cli and c_cli and o_cli != c_cli)
        return False
    o_norm = normalize_terminal_title_for_drift(origin_title)
    if not o_norm:
        return False
    if c_tok:
        return True
    c_norm = normalize_terminal_title_for_drift(current_title)
    if not c_norm:
        return True
    return o_norm != c_norm


def parse_optional_int(val: Any) -> int | None:
    """Return ``val`` iff it is an exact ``int`` (excluding ``bool``)."""
    return val if (isinstance(val, int) and not isinstance(val, bool)) else None


def parse_consumed_fallback_ids(raw: Any) -> tuple[int, ...]:
    """Parse positive integer fallback IDs from a native shim reply (list or single int)."""
    if raw is None:
        return ()
    seq_in: list[Any]
    if isinstance(raw, (list, tuple)):
        seq_in = list(raw)
    elif isinstance(raw, int) and not isinstance(raw, bool):
        seq_in = [raw]
    else:
        return ()
    out: list[int] = []
    seen: set[int] = set()
    for item in seq_in:
        val = parse_optional_int(item)
        if val is not None and val > 0 and val not in seen:
            seen.add(val)
            out.append(val)
    return tuple(out)


@dataclass(frozen=True)
class PasteOutcome:
    pasted: bool; clipboard: bool; reason: str = "ok"; fg_process: str = ""; used_clipboard_paste: bool = False
    clipboard_seq: int | None = None; shim_instance_id: int = 0; paste_shortcut_seq: int | None = None
    consumed_fallback_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class DeferredProbeResult:
    bundle_id: str = ""; app_pid: int = 0; hwnd: int = 0; title: str = ""
    clipboard_seq: int | None = None; mouse_buttons_down: bool = False; modifiers_down: bool = False; key_down_count: int | None = None
    key_count_available: bool = False; paste_shortcut_seq: int = 0; app_instances: int = 0
    process: str = ""; current_fallback_id: int = 0; consumed_fallback_ids: tuple[int, ...] = (); restore_pending: bool = False
    transient_busy: bool = False


def parse_deferred_probe_reply(res: Mapping[str, Any]) -> DeferredProbeResult:
    """Parse a validated native ``deferred_probe`` JSON reply into :class:`DeferredProbeResult`."""
    if res.get("_transient_busy") is True:
        return DeferredProbeResult(transient_busy=True)
    raw_hwnd = parse_optional_int(res.get("hwnd"))
    raw_pid = parse_optional_int(res.get("app_pid"))
    raw_paste_seq = parse_optional_int(res.get("paste_shortcut_seq"))
    raw_inst = parse_optional_int(res.get("app_instances"))
    raw_fb_id = parse_optional_int(res.get("current_fallback_id"))
    return DeferredProbeResult(
        bundle_id=str(res.get("bundle_id") or "").strip(),
        app_pid=raw_pid if (raw_pid is not None and raw_pid > 0) else 0,
        hwnd=raw_hwnd if (raw_hwnd is not None and raw_hwnd > 0) else 0,
        title=str(res.get("title") or "").strip(_TITLE_ASCII_WS),
        clipboard_seq=parse_optional_int(res.get("clipboard_seq")),
        mouse_buttons_down=bool(res.get("mouse_buttons_down")),
        modifiers_down=bool(res.get("modifiers_down")),
        key_down_count=parse_optional_int(res.get("key_down_count")),
        key_count_available=bool(res.get("key_count_available") is True),
        paste_shortcut_seq=raw_paste_seq if (raw_paste_seq is not None and raw_paste_seq >= 0) else 0,
        app_instances=raw_inst if (raw_inst is not None and raw_inst >= 0) else 0,
        process=str(res.get("process") or "").strip(),
        current_fallback_id=raw_fb_id if (raw_fb_id is not None and raw_fb_id > 0) else 0,
        consumed_fallback_ids=parse_consumed_fallback_ids(res.get("consumed_fallback_ids")),
        restore_pending=bool(res.get("restore_pending")),
    )


class NoMicrophoneError(RuntimeError):
    """Raised when no usable microphone / audio input device can be opened."""

    reason_code: str = "no_mic"
    hud_state: str = "no_mic"


class MicrophoneUnavailableError(RuntimeError):
    """Raised when a microphone exists but cannot be opened (busy, switching, or permission denied)."""

    def __init__(
        self,
        message: str,
        *,
        reason_code: str = "mic_unavailable",
        hud_state: str = "mic_unavailable",
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.hud_state = hud_state


PASTE_KEY_STATE_UNAVAIL_TIMEOUT_SEC: float = 4.0


def silence_peak_threshold(floor_dbfs: float = -50.0) -> int:
    """Convert dBFS floor threshold into a 16-bit signed PCM peak amplitude threshold."""
    db = float(floor_dbfs)
    if not math.isfinite(db):
        db = -50.0
    db = max(-120.0, min(0.0, db))
    return max(1, min(32767, int(round(32768.0 * (10.0 ** (db / 20.0))))))


def idle_paste_hold_timeout_sec(cfg: Config) -> float:
    return max(5.0, (cfg.hotkey.effective_hold_cancel_ms() / 1000.0) + 2.0)


def effective_paste_hold_timeout_sec(
    cfg: Config,
    override: float | None = None,
) -> float:
    if override is not None:
        return max(0.0, float(override))
    if cfg.hotkey.trigger_mode != "ptt":
        return idle_paste_hold_timeout_sec(cfg)
    return max(15.0, float(cfg.audio.max_duration_sec) + 2.0)


class PasteHoldDeadlineTracker:
    """Shared dual-mode key-release deadline tracker for macOS and WSL2.

    - Active PTT recording allows long holds up to ``max_duration_sec + 2s``.
    - Once idle (or in non-PTT modes), enforces a short idle window (``>=5.0s``).
    - Consecutive unreadable key-state polls cap at ``unavail_timeout_sec`` (``4.0s``)
      and reset as soon as a concrete boolean key state is observed.
    """

    def __init__(
        self,
        *,
        start_ts: float,
        hold_timeout_sec: float,
        ptt_dynamic_idle: bool,
        idle_timeout_sec: float,
        unavail_timeout_sec: float = PASTE_KEY_STATE_UNAVAIL_TIMEOUT_SEC,
    ) -> None:
        self.hold_timeout_sec = max(0.0, float(hold_timeout_sec))
        self.hold_deadline = float(start_ts) + self.hold_timeout_sec
        self.ptt_dynamic_idle = bool(ptt_dynamic_idle)
        self.idle_timeout_sec = max(0.0, float(idle_timeout_sec))
        self.unavail_timeout_sec = max(0.0, float(unavail_timeout_sec))
        self.idle_since: float | None = None
        self.unavail_since: float | None = None

    def mark_key_state_unavailable(self, since_ts: float) -> None:
        if self.unavail_since is None:
            self.unavail_since = float(since_ts)

    def clear_key_state_unavailable(self) -> None:
        self.unavail_since = None

    def effective_deadline(self, now_ts: float, *, is_recording: bool) -> float:
        eff = self.hold_deadline
        if self.ptt_dynamic_idle:
            if is_recording:
                self.idle_since = None
            else:
                if self.idle_since is None:
                    self.idle_since = float(now_ts)
                eff = min(eff, self.idle_since + self.idle_timeout_sec)
        if self.unavail_since is not None:
            eff = min(eff, self.unavail_since + self.unavail_timeout_sec)
        return eff

    def remaining(self, now_ts: float, *, is_recording: bool) -> float:
        return self.effective_deadline(now_ts, is_recording=is_recording) - float(now_ts)


class RecorderLostCallback(Protocol):
    def __call__(self, *, seq_id: int | None = None) -> Any: ...


class RecorderRecoveredCallback(Protocol):
    def __call__(self, gap_ms: int, *, seq_id: int | None = None) -> Any: ...


class SilenceAlertCallback(Protocol):
    def __call__(self, seq_id: int | None, state: str) -> Any: ...


def invoke_recorder_lost_callback(
    cb: RecorderLostCallback | Callable[..., Any] | None, seq_id: int | None = None
) -> None:
    if cb is None:
        return
    if seq_id is not None:
        cb(seq_id=seq_id)
        return
    cb()


def invoke_recorder_recovered_callback(
    cb: RecorderRecoveredCallback | Callable[..., Any] | None,
    gap_ms: int,
    seq_id: int | None = None,
) -> None:
    if cb is None:
        return
    if seq_id is not None:
        cb(gap_ms, seq_id=seq_id)
        return
    cb(gap_ms)


def invoke_silence_alert_callback(
    cb: SilenceAlertCallback | Callable[..., Any] | None,
    seq_id: int | None,
    state: str,
) -> None:
    if cb is None:
        return
    try:
        cb(seq_id, state)
    except Exception:
        pass


def invoke_max_duration_callback(
    cb: Callable[..., Any] | None,
    seq_id: int | None,
) -> None:
    if cb is None:
        return
    try:
        cb(seq_id)
    except Exception:
        pass


def invoke_same_window_verifier(
    verifier: Callable[..., bool] | None,
    cur_fg: ForegroundWindow,
    *,
    deadline: float | None = None,
) -> bool:
    """Invoke a ``same_window_verifier`` with deadline propagation and post-return expiry check."""
    if verifier is None:
        return True
    if deadline is not None and time.monotonic() >= deadline:
        return False
    try:
        if deadline is not None and getattr(verifier, "_accepts_deadline", False):
            ok = bool(verifier(cur_fg, deadline=deadline))
        else:
            ok = bool(verifier(cur_fg))
    except Exception:
        return False
    if not ok:
        return False
    if deadline is not None and time.monotonic() >= deadline:
        return False
    return True


class _ShimWriteTimeout(TimeoutError):
    """Raised when writing a JSONL command to shim stdin exceeds the RPC deadline.

    write_status is either:
    - "not_sent": zero bytes entered stdin (healthy shim kept alive);
    - "partial": a non-empty prefix entered the pipe before timeout (stdin closed & shim poisoned).
    """

    def __init__(self, message: str, *, write_status: str = "not_sent") -> None:
        super().__init__(message)
        self.write_status = write_status
        self.partial = write_status == "partial"
        self.written = self.partial


def _stream_pipe_fd(pipe: Any) -> int | None:
    """Return POSIX fd only for real pipes/sockets (leaving StringIO/files/mocks on .write())."""
    if os.name != "posix" or pipe is None:
        return None
    try:
        fd = pipe.fileno()
    except (AttributeError, io.UnsupportedOperation, OSError, ValueError):
        return None
    if not isinstance(fd, int) or fd < 0:
        return None
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return None
    return fd if (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)) else None


def _dump_jsonl(payload: Mapping[str, Any]) -> str:
    """Serialize one JSONL frame and replace lone UTF-16 surrogates so UTF-8 encoding never raises."""
    return (
        json.dumps(dict(payload), ensure_ascii=False)
        .encode("utf-8", errors="replace")
        .decode("utf-8")
        + "\n"
    )


def _write_line_to_pipe(
    pipe: Any,
    line: str,
    deadline: float,
    abort_evt: threading.Event,
    *,
    nonblocking_start: bool = False,
    cancel_token: CancelToken | None = None,
) -> tuple[str, str]:
    """Write one JSONL line to a shim stdin stream or transport with abortable poll deadline.

    Returns ``(status, reason)`` where ``status`` is strictly ``"sent"``, ``"not_sent"``,
    or ``"partial"``. Compatible with ``ReverseTcpShimTransport``, POSIX pipe fds, and in-memory streams.
    """
    if pipe is None or getattr(pipe, "closed", False):
        return "not_sent", "closed"
    write_line_fn = getattr(pipe, "write_line", None)
    if callable(write_line_fn):
        return write_line_fn(
            line,
            deadline,
            abort_evt,
            nonblocking_start=nonblocking_start,
            cancel_token=cancel_token,
        )
    raw = line.encode("utf-8", errors="replace")
    fd = _stream_pipe_fd(pipe)
    if fd is None:
        if abort_evt.is_set():
            return "not_sent", "closed"
        if cancel_token is not None and cancel_token.is_cancelled():
            return "not_sent", "cancelled"
        if not nonblocking_start and time.monotonic() >= deadline:
            return "not_sent", "timeout"
        try:
            pipe.write(raw.decode("utf-8"))
            pipe.flush()
        except (BrokenPipeError, OSError, ValueError):
            return "not_sent", "broken"
        return "sent", ""

    try:
        os.set_blocking(fd, False)
    except OSError:
        return "not_sent", "broken"
    return write_nonblocking_frame(
        fd,
        raw,
        deadline,
        abort_evt,
        nonblocking_start=nonblocking_start,
        cancel_token=cancel_token,
    )


@dataclass(slots=True)
class _WriterItem:
    line: str
    deadline: float | None
    is_rpc: bool = False
    is_hud: bool = False
    mergeable_hud: bool = False
    is_quit: bool = False
    state: str = "queued"
    cancelled: bool = False
    status: str = "not_sent"
    reason: str = ""
    done: threading.Event | None = None
    cancel_token: CancelToken | None = None


class _ShimWriter:
    """Single-owner writer thread for one shim subprocess stdin pipe.

    Owns all writes and the sole close() of ``proc.stdin``:
    - Ordered FIFO queue for RPC frames, HUD state frames, cleanup commands, and quit sentinel.
    - Single overwrite slot for ``hud_level`` (never blocks, never accumulates backlog).
    - Bounded HUD queue (evicts oldest mergeable intermediate stage updates before toasts/hide).
    """

    _HUD_QUEUE_MAXLEN: int = 64
    _TERMINAL_HUD_WRITE_TIMEOUT_SEC: float = 5.0

    def __init__(
        self,
        proc: subprocess.Popen[str],
        *,
        on_poison: Callable[[subprocess.Popen[str], _ShimWriter], None] | None = None,
        transport: ReverseTcpShimTransport | None = None,
    ) -> None:
        self.proc = proc
        self._transport = transport
        self._pipe: Any = transport if transport is not None else proc.stdin
        self._on_poison = on_poison
        self._cond = threading.Condition()
        self._fifo: deque[_WriterItem] = deque()
        self._hud_queued_count: int = 0
        self._pending_level: str | None = None
        self._closing: bool = False
        self._closed: bool = False
        self._poisoned: bool = False
        self._quit_sent: bool = False
        self._pipe_closed: bool = False
        self._poison_notified: bool = False
        self._abort_evt = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="avi-shim-writer", daemon=True
        )
        self._thread.start()
        try:
            setattr(proc, "_shim_writer_obj", self)
        except Exception:
            pass

    @property
    def is_open(self) -> bool:
        with self._cond:
            return not self._closed and not self._closing and not self._poisoned

    @property
    def poisoned(self) -> bool:
        with self._cond:
            return self._poisoned

    def _close_pipe_once(self, *, poison: bool = False) -> None:
        if self._pipe_closed:
            return
        self._pipe_closed = True
        if self._transport is not None:
            try:
                if poison:
                    self._transport.poison()
                else:
                    self._transport.close()
            except Exception:
                pass
            return
        if self._pipe is not None:
            try:
                self._pipe.close()
            except Exception:
                pass

    def _finish_item_locked(self, item: _WriterItem, status: str, reason: str) -> None:
        item.status = status
        item.reason = reason
        item.state = "done"
        if item.done is not None:
            item.done.set()

    def _drain_pending_locked(self, reason: str) -> None:
        while self._fifo:
            it = self._fifo.popleft()
            if it.is_hud:
                self._hud_queued_count = max(0, self._hud_queued_count - 1)
            if not it.cancelled and it.state != "done":
                self._finish_item_locked(it, "not_sent", reason)
        self._pending_level = None

    def _notify_poison_once(self) -> None:
        if self._poison_notified:
            return
        self._poison_notified = True
        cb = self._on_poison
        if cb is not None:
            try:
                cb(self.proc, self)
            except Exception:
                pass

    def write_sync(
        self,
        line: str,
        deadline: float,
        *,
        cancel_token: CancelToken | None = None,
    ) -> tuple[str, str]:
        """Enqueue a synchronous frame and wait for its 3-state receipt (sent/not_sent/partial)."""
        if cancel_token is not None and cancel_token.is_cancelled():
            return "not_sent", "cancelled"
        done_evt = threading.Event()
        item = _WriterItem(
            line=line,
            deadline=deadline,
            is_rpc=True,
            done=done_evt,
            cancel_token=cancel_token,
        )
        with self._cond:
            if self._closed or self._closing or self._poisoned:
                return "not_sent", "closed"
            if cancel_token is not None and cancel_token.is_cancelled():
                return "not_sent", "cancelled"
            if time.monotonic() >= deadline:
                return "not_sent", "timeout"
            self._fifo.append(item)
            self._cond.notify()

        rem = max(0.0, deadline - time.monotonic())
        if cancel_token is not None:
            completed = wait_event(done_evt, timeout=rem, cancel_token=cancel_token, slice_sec=0.01)
        else:
            completed = done_evt.wait(timeout=rem)
        if completed:
            return item.status, item.reason

        cancel_reason = (
            "cancelled"
            if (cancel_token is not None and cancel_token.is_cancelled())
            else "timeout"
        )
        with self._cond:
            if item.state == "done":
                return item.status, item.reason
            if item.state == "queued":
                item.cancelled = True
                self._finish_item_locked(item, "not_sent", cancel_reason)
                return "not_sent", cancel_reason
        # Writer already picked up this item and checks item.deadline every <=20ms.
        done_evt.wait()
        return item.status, item.reason

    def enqueue_async(
        self,
        line: str,
        *,
        deadline_sec: float | None = 0.5,
        is_hud: bool = False,
        mergeable_hud: bool = False,
    ) -> bool:
        """Non-blocking FIFO enqueue for HUD state updates and fire-and-forget cleanup."""
        eff_deadline = (
            None
            if deadline_sec is None
            else (time.monotonic() + max(0.01, float(deadline_sec)))
        )
        item = _WriterItem(
            line=line,
            deadline=eff_deadline,
            is_hud=is_hud,
            mergeable_hud=mergeable_hud,
        )
        with self._cond:
            if self._closed or self._closing or self._poisoned:
                return False
            if is_hud:
                while self._hud_queued_count >= self._HUD_QUEUE_MAXLEN:
                    evict_idx: int | None = None
                    fallback_idx: int | None = None
                    for idx, cand in enumerate(self._fifo):
                        if cand.is_hud and not cand.cancelled:
                            if fallback_idx is None:
                                fallback_idx = idx
                            if cand.mergeable_hud:
                                evict_idx = idx
                                break
                    drop_idx = evict_idx if evict_idx is not None else fallback_idx
                    if drop_idx is None:
                        break
                    del self._fifo[drop_idx]
                    self._hud_queued_count = max(0, self._hud_queued_count - 1)
                self._hud_queued_count += 1
            self._fifo.append(item)
            self._cond.notify()
            return True

    def submit_level(self, line: str) -> None:
        """Overwrite the single pending hud_level slot without ever blocking."""
        with self._cond:
            if self._closed or self._closing or self._poisoned:
                return
            self._pending_level = line
            self._cond.notify()

    def close(self, *, send_quit: bool = False, timeout_sec: float = 0.25) -> bool:
        """Stop the writer thread, optionally flushing queued frames + quit first.

        Returns True iff ``send_quit=True`` and the quit line was written completely.
        """
        eff_to = max(0.02, float(timeout_sec))
        with self._cond:
            already_closed = self._closed
            if not already_closed:
                if send_quit and not self._closing and not self._poisoned:
                    self._closing = True
                    self._pending_level = None
                    self._fifo.append(
                        _WriterItem(
                            line='{"cmd":"quit"}\n',
                            deadline=time.monotonic() + eff_to,
                            is_quit=True,
                        )
                    )
                else:
                    self._closing = True
                    self._pending_level = None
                    self._abort_evt.set()
                self._cond.notify_all()
        cur = threading.current_thread()
        if self._thread.is_alive() and self._thread is not cur:
            self._thread.join(timeout=eff_to if send_quit else 0.5)
            if self._thread.is_alive():
                self._abort_evt.set()
                with self._cond:
                    self._cond.notify_all()
                self._thread.join(timeout=0.5)
        if not send_quit:
            self._close_pipe_once()
        return self._quit_sent

    def _run(self) -> None:
        active_item: _WriterItem | None = None
        try:
            while True:
                item: _WriterItem | None = None
                level_line: str | None = None
                with self._cond:
                    while (
                        not self._fifo
                        and self._pending_level is None
                        and not self._closing
                        and not self._abort_evt.is_set()
                    ):
                        self._cond.wait()
                    if self._abort_evt.is_set():
                        self._drain_pending_locked("closed")
                        self._closed = True
                        break
                    while self._fifo:
                        cand = self._fifo.popleft()
                        if cand.is_hud:
                            self._hud_queued_count = max(0, self._hud_queued_count - 1)
                        if cand.cancelled:
                            continue
                        if self._closing and cand.is_rpc:
                            self._finish_item_locked(cand, "not_sent", "closed")
                            continue
                        cand.state = "writing"
                        item = cand
                        active_item = cand
                        break
                    if item is None:
                        if self._closing:
                            self._pending_level = None
                            self._closed = True
                            break
                        if self._pending_level is not None:
                            level_line = self._pending_level
                            self._pending_level = None

                if item is not None:
                    eff_deadline = (
                        item.deadline
                        if item.deadline is not None
                        else (time.monotonic() + self._TERMINAL_HUD_WRITE_TIMEOUT_SEC)
                    )
                    if item.is_quit and self._transport is not None:
                        status, reason = self._transport.send_quit_and_half_close(
                            eff_deadline, self._abort_evt
                        )
                    else:
                        status, reason = _write_line_to_pipe(
                            self._pipe,
                            item.line,
                            eff_deadline,
                            self._abort_evt,
                            cancel_token=item.cancel_token,
                        )
                    if item.is_quit:
                        with self._cond:
                            self._quit_sent = status == "sent"
                            self._finish_item_locked(item, status, reason)
                            active_item = None
                            self._drain_pending_locked("closed")
                            self._closed = True
                        break
                    if status == "partial":
                        self._close_pipe_once(poison=True)
                        with self._cond:
                            self._poisoned = True
                            self._closed = True
                            self._drain_pending_locked("closed")
                        if not self._abort_evt.is_set():
                            self._notify_poison_once()
                        with self._cond:
                            self._finish_item_locked(item, "partial", reason)
                            active_item = None
                        break
                    if reason == "broken":
                        self._close_pipe_once()
                        with self._cond:
                            self._closed = True
                            self._finish_item_locked(item, "not_sent", "broken")
                            active_item = None
                            self._drain_pending_locked("closed")
                        break
                    with self._cond:
                        self._finish_item_locked(item, status, reason)
                        active_item = None
                elif level_line is not None:
                    status, reason = _write_line_to_pipe(
                        self._pipe,
                        level_line,
                        time.monotonic() + 0.005,
                        self._abort_evt,
                        nonblocking_start=True,
                    )
                    if status == "partial":
                        self._close_pipe_once(poison=True)
                        with self._cond:
                            self._poisoned = True
                            self._closed = True
                            self._drain_pending_locked("closed")
                        if not self._abort_evt.is_set():
                            self._notify_poison_once()
                        break
                    if reason == "broken":
                        self._close_pipe_once()
                        with self._cond:
                            self._closed = True
                            self._drain_pending_locked("closed")
                        break
        finally:
            if not (self._quit_sent and self._transport is not None):
                self._close_pipe_once()
            with self._cond:
                self._closed = True
                if active_item is not None and active_item.state != "done":
                    self._finish_item_locked(active_item, "not_sent", "broken")
                self._drain_pending_locked("closed")
                self._cond.notify_all()


def _reap_shim_proc(
    proc: subprocess.Popen[str] | None,
    *,
    writer: _ShimWriter | None = None,
) -> None:
    if writer is None and proc is not None:
        attached = getattr(proc, "_shim_writer_obj", None)
        if isinstance(attached, _ShimWriter) and attached.proc is proc:
            writer = attached
    if writer is not None:
        writer.close(send_quit=False)
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=1.0)
    except Exception:
        pass
    if writer is None and proc.stdin is not None and not getattr(proc.stdin, "closed", False):
        try:
            proc.stdin.close()
        except Exception:
            pass
    reader_th = getattr(proc, "_shim_reader_th", None)
    if isinstance(reader_th, threading.Thread):
        if reader_th.is_alive() and reader_th is not threading.current_thread():
            reader_th.join(timeout=0.5)
        if not reader_th.is_alive() and proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
    elif proc.stdout is not None:
        try:
            proc.stdout.close()
        except Exception:
            pass


class JsonlShimMixin:
    _shim_graceful: bool = False
    _shim_ready_timeout: float = 8.0
    _shim_label: str = "shim"
    _shim_backoff_base: float = 0.5
    _shim_backoff_cap: float = 8.0
    _shim_respawn_delays: tuple[float, ...] = (0.3, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
    _hud_has_native_countdown_warn: bool = True
    cfg: Config
    env: dict[str, str]

    def _init_shim_bridge(self) -> None:
        self._closed = False
        self._close_evt = threading.Event()
        self._respawn_stop_evt = threading.Event()
        self._listener_stop_evt: threading.Event | None = None
        self._shim: subprocess.Popen[str] | None = None
        self._shim_writer: _ShimWriter | None = None
        self._live_writers: dict[int, _ShimWriter] = {}
        self._graceful_closing_proc: subprocess.Popen[str] | None = None
        self._shim_disabled = False
        self._shim_lock = threading.Lock()
        self._shim_cond = threading.Condition(self._shim_lock)
        self._shim_build_lock = threading.Lock()
        self._spawning_shim: bool = False
        self._spawned_shim: subprocess.Popen[str] | None = None
        self._spawned_ready: bool = False
        self._shim_caps: frozenset[str] = frozenset()
        self._shim_instance_id: int = 0
        self._rpc_tls = threading.local()
        self._shim_ever_ready: bool = False
        self._shim_fail_count: int = 0
        self._shim_retry_after: float = 0.0
        self._respawn_scheduled: bool = False
        self._bg_ensure_active: bool = False
        self._rpc_seq, self._pending, self._ready = 100, {}, threading.Event()
        self._event_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._event_worker: threading.Thread | None = None
        self._on_event: Callable[[dict[str, Any]], None] | None = None
        self._level_stop_evt: threading.Event | None = None
        self._level_thread: threading.Thread | None = None
        self._last_level_push_ts: float = 0.0
        self._win_ui_culture = ""
        self.last_shim_error = ""

    def _host_ui_culture(self) -> str | None:
        # Non-WSL platforms fall back to POSIX locale vars when the shim omits ui_culture.
        return self._win_ui_culture or None

    def _disable_shim_once(self, reason: str) -> None:
        self.last_shim_error = redact_secrets(reason, self.env, cfg=self.cfg)
        if not self._shim_disabled:
            self._shim_disabled = True
            if self.last_shim_error:
                print(
                    f"[agent-voice-input] {self._shim_label} unavailable ({self.last_shim_error}); "
                    "global hotkey & HUD disabled, 'toggle'/'once' remain available.",
                    file=sys.stderr, flush=True,
                )

    _INTERNAL_SHIM_EVENTS: frozenset[str] = frozenset(
        {
            "rec_lost",
            "rec_recovered",
            "rec_silent",
            "rec_audio_active",
            "rec_max_duration",
            "audio_devices_changed",
        }
    )

    def _has_managed_shim(self) -> bool:
        if self._closed or self._shim_disabled:
            return False
        if self._shim_graceful:
            return (self._shim is not None and self._shim.poll() is None) or self._on_event is not None
        return self._shim is not None or self._on_event is not None

    def is_shim_ok(self) -> bool:
        """Return True when the native shim bridge is healthy (ready when listening, no startup failure)."""
        if self._closed or self._shim_disabled:
            return False
        if self._on_event is not None:
            proc = self._shim
            writer = self._shim_writer
            return bool(
                proc is not None
                and proc.poll() is None
                and (proc is not self._spawned_shim or self._spawned_ready)
                and (writer is None or writer.proc is not proc or writer.is_open)
            )
        return self._shim_fail_count == 0 and not self.last_shim_error

    def _on_shim_internal_event(self, msg: dict[str, Any]) -> None:
        pass

    def _ensure_event_worker_locked(self) -> None:
        if self._closed:
            return
        if self._event_worker is None or not self._event_worker.is_alive():
            self._event_worker = threading.Thread(target=self._event_loop, daemon=True)
            self._event_worker.start()

    def _ensure_event_worker(self) -> None:
        with self._shim_lock:
            self._ensure_event_worker_locked()

    def _flush_shim_events(self, timeout_sec: float = 0.05) -> bool:
        if (
            self._event_worker is None
            or not self._event_worker.is_alive()
            or threading.current_thread() is self._event_worker
        ):
            return True
        done = threading.Event()
        self._event_q.put({"_sync_evt": done})
        return bool(done.wait(timeout=max(0.005, timeout_sec)))

    def _event_loop(self) -> None:
        while (msg := self._event_q.get()) is not None:
            if isinstance(sync_evt := msg.get("_sync_evt"), threading.Event):
                sync_evt.set()
                continue
            if str(msg.get("event") or "") in self._INTERNAL_SHIM_EVENTS:
                try:
                    self._on_shim_internal_event(msg)
                except Exception:
                    pass
                continue
            if (cb := self._on_event) is not None:
                try: cb(msg)
                except Exception: pass

    def _build_shim_cmd(
        self, *, stop_evt: threading.Event | None = None
    ) -> list[str] | None:
        raise NotImplementedError

    def _spawn_shim_transport(
        self,
        cmd: list[str],
        *,
        handshake_timeout_sec: float | None = None,
        stop_evt: threading.Event | None = None,
    ) -> tuple[subprocess.Popen[str], ReverseTcpShimTransport | None]:
        """Spawn the shim process (default: stdio pipes; subclasses may return a ``ReverseTcpShimTransport``)."""
        del handshake_timeout_sec, stop_evt
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=self.env if self._shim_graceful else None,
        )
        return proc, None

    def begin_shutdown(self) -> None:
        """Prevent new background shim spawns or respawns while daemon shutdown drains."""
        self._respawn_stop_evt.set()
        with self._shim_lock:
            self._shim_cond.notify_all()

    def _is_respawn_stopped(self, stop_evt: threading.Event | None = None) -> bool:
        listener_stop = self._listener_stop_evt
        return bool(
            self._closed
            or self._close_evt.is_set()
            or self._respawn_stop_evt.is_set()
            or (listener_stop is not None and listener_stop.is_set())
            or (stop_evt is not None and stop_evt.is_set())
        )

    def _start_respawn_thread(self) -> None:
        try:
            threading.Thread(target=self._respawn_shim_bg, daemon=True).start()
        except (RuntimeError, OSError):
            with self._shim_lock:
                self._respawn_scheduled = False
                self._shim_cond.notify_all()

    def _schedule_respawn_if_needed(self) -> None:
        start_bg = False
        with self._shim_lock:
            if (
                not self._is_respawn_stopped()
                and not self._shim_disabled
                and self._on_event is not None
                and not self._respawn_scheduled
                and not self._is_shim_ready_locked()
            ):
                self._respawn_scheduled = True
                start_bg = True
        if start_bg:
            self._start_respawn_thread()

    _RPC_CANCEL_SENTINEL: dict[str, Any] = {"_avi_rpc_cancelled": True}

    def _is_shim_ready_locked(self) -> bool:
        if self._shim is not None and self._shim.poll() is None:
            cur_w = self._shim_writer
            writer_ok = cur_w is None or cur_w.proc is not self._shim or cur_w.is_open
            if writer_ok and (self._shim is not self._spawned_shim or self._spawned_ready):
                return True
        return False

    def _start_bg_ensure_shim(self, *, ignore_cooldown: bool = False) -> None:
        def _run_bg_ensure() -> None:
            try:
                if not self._is_respawn_stopped() and not self._shim_disabled:
                    self._ensure_shim(
                        ignore_cooldown=ignore_cooldown,
                        stop_evt=self._listener_stop_evt,
                    )
            except Exception:
                pass
            finally:
                with self._shim_lock:
                    self._bg_ensure_active = False
                    self._shim_cond.notify_all()

        try:
            threading.Thread(
                target=_run_bg_ensure,
                name=f"avi-{self._shim_label}-bg-ensure",
                daemon=True,
            ).start()
        except Exception:
            with self._shim_lock:
                self._bg_ensure_active = False
                self._shim_cond.notify_all()

    def _ensure_shim(
        self,
        *,
        ignore_cooldown: bool = False,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
        stop_evt: threading.Event | None = None,
    ) -> bool:
        eff_stop_evt = stop_evt if stop_evt is not None else self._listener_stop_evt

        def _spawn_blocked() -> bool:
            return bool(
                self._is_respawn_stopped(eff_stop_evt)
                or (cancel_token is not None and cancel_token.is_cancelled())
            )

        if self._closed:
            if self._shim_graceful:
                return False
            raise RuntimeError(f"{type(self).__name__} is closed")
        if self._shim_disabled or (cancel_token is not None and cancel_token.is_cancelled()):
            return False

        if deadline is not None or cancel_token is not None:
            eff_deadline = (
                float(deadline)
                if deadline is not None
                else (time.monotonic() + max(0.2, float(self._shim_ready_timeout) + 0.5))
            )
            start_bg = False
            with self._shim_lock:
                if self._closed:
                    if self._shim_graceful:
                        return False
                    raise RuntimeError(f"{type(self).__name__} is closed")
                if self._shim_disabled or (cancel_token is not None and cancel_token.is_cancelled()):
                    return False
                if self._is_shim_ready_locked():
                    return True
                if _spawn_blocked():
                    return False
                if time.monotonic() >= eff_deadline:
                    return False
                if not self._spawning_shim and not self._bg_ensure_active:
                    if not ignore_cooldown and time.monotonic() < self._shim_retry_after:
                        return False
                    self._bg_ensure_active = True
                    start_bg = True
            if start_bg:
                self._start_bg_ensure_shim(ignore_cooldown=ignore_cooldown)

            def _wake_cond_nonblocking() -> None:
                if self._shim_lock.acquire(blocking=False):
                    try:
                        self._shim_cond.notify_all()
                    finally:
                        self._shim_lock.release()

            hook_id = cancel_token.register_abort(_wake_cond_nonblocking) if cancel_token is not None else 0
            try:
                with self._shim_lock:
                    while not self._closed and not self._shim_disabled:
                        if cancel_token is not None and cancel_token.is_cancelled():
                            return False
                        if self._is_shim_ready_locked():
                            return True
                        if _spawn_blocked():
                            return False
                        if not self._spawning_shim and not self._bg_ensure_active:
                            return False
                        rem_w = eff_deadline - time.monotonic()
                        if rem_w <= 0.0:
                            return False
                        wait_slice = (
                            min(rem_w, 0.02)
                            if (cancel_token is not None or eff_stop_evt is not None)
                            else rem_w
                        )
                        self._shim_cond.wait(timeout=wait_slice)
                    if self._closed:
                        if self._shim_graceful:
                            return False
                        raise RuntimeError(f"{type(self).__name__} is closed")
                    return False
            finally:
                if cancel_token is not None and hook_id:
                    cancel_token.unregister_abort(hook_id)

        dead: subprocess.Popen[str] | None = None
        proc_ready: threading.Event | None = None
        proc: subprocess.Popen[str] | None = None
        claimed_spawn = False
        spawn_started = False
        try:
            with self._shim_lock:
                wait_deadline = time.monotonic() + max(0.2, float(self._shim_ready_timeout) + 0.5)
                while self._spawning_shim and not self._closed and not self._shim_disabled:
                    if _spawn_blocked():
                        return False
                    rem_w = wait_deadline - time.monotonic()
                    if rem_w <= 0.0:
                        break
                    wait_slice = min(rem_w, 0.05) if eff_stop_evt is not None else rem_w
                    self._shim_cond.wait(timeout=wait_slice)
                if self._closed:
                    if self._shim_graceful:
                        return False
                    raise RuntimeError(f"{type(self).__name__} is closed")
                if self._shim_disabled:
                    return False
                if self._is_shim_ready_locked():
                    return True
                if _spawn_blocked():
                    return False
                if self._spawning_shim:
                    return False
                if not ignore_cooldown and time.monotonic() < self._shim_retry_after:
                    return False
                dead, self._shim = self._shim, None
                if self._shim_writer is not None and self._shim_writer.proc is dead:
                    self._shim_writer = None
                self._spawned_shim = None
                self._spawned_ready = False
                self._shim_caps = frozenset()
                self._spawning_shim = True
                claimed_spawn = True

            if dead is not None:
                self._reap_owned_shim(dead)
                dead = None

            cmd: list[str] | None = None
            build_config_err: str | None = None
            build_transient_err: str | None = None
            with self._shim_build_lock:
                if not self._closed and not self._shim_disabled and not _spawn_blocked():
                    try:
                        cmd = self._build_shim_cmd(stop_evt=eff_stop_evt)
                    except ConfigError as exc:
                        if (
                            self._shim_graceful
                            and self._shim_ever_ready
                            and _extract_transient_shim_oserror(exc) is not None
                        ):
                            build_transient_err = f"failed to prepare {self._shim_label}: {exc}"
                        else:
                            build_config_err = str(exc)
                    except OSError as exc:
                        if self._closed or _spawn_blocked():
                            return False
                        if self._shim_graceful and self._shim_ever_ready and _is_transient_shim_oserror(exc):
                            build_transient_err = f"failed to prepare {self._shim_label}: {exc}"
                        elif self._shim_graceful:
                            build_config_err = f"failed to prepare {self._shim_label}: {exc}"
                        else:
                            raise

            if build_transient_err is not None:
                if self._closed or _spawn_blocked():
                    return False
                with self._shim_lock:
                    self._spawning_shim = False
                    self._shim_cond.notify_all()
                    claimed_spawn = False
                    self._shim_fail_count += 1
                    backoff = min(
                        float(self._shim_backoff_cap),
                        float(self._shim_backoff_base) * (2 ** min(self._shim_fail_count, 4)),
                    )
                    self._shim_retry_after = time.monotonic() + backoff
                    self.last_shim_error = redact_secrets(
                        build_transient_err, self.env, cfg=self.cfg
                    )
                if not ignore_cooldown:
                    self._schedule_respawn_if_needed()
                return False

            with self._shim_lock:
                if self._closed:
                    if self._shim_graceful:
                        return False
                    raise RuntimeError(f"{type(self).__name__} is closed")
                if self._shim_disabled or _spawn_blocked():
                    return False
                if build_config_err is not None:
                    self._disable_shim_once(build_config_err)
                    return False
                if not cmd:
                    if self._shim_graceful or self._shim_disabled:
                        self._disable_shim_once(self.last_shim_error or f"{self._shim_label} unavailable")
                        return False
                    raise RuntimeError(self.last_shim_error or f"{self._shim_label} unavailable")
                self._ready.clear()

            # Spawn subprocess outside _shim_lock so slow cold Popen() never stalls
            # short-deadline probes or concurrent close().
            spawn_start = time.monotonic()
            ready_to = max(0.0, float(self._shim_ready_timeout))
            proc_ready = threading.Event()
            spawned_transport: ReverseTcpShimTransport | None = None
            spawn_failure_reason: str | None = None
            spawn_early_exit = False

            class _StopCheckProxy:
                @staticmethod
                def is_set() -> bool:
                    return _spawn_blocked()

            try:
                spawned_proc, spawned_transport = self._spawn_shim_transport(
                    cmd,
                    handshake_timeout_sec=ready_to,
                    stop_evt=_StopCheckProxy(),  # type: ignore[arg-type]
                )
            except (TimeoutError, ShimHandshakeError) as exc:
                if self._closed or _spawn_blocked():
                    return False
                spawn_failure_reason = str(exc) or f"{self._shim_label} handshake failed"
                spawn_early_exit = isinstance(exc, ShimHandshakeError)
            except OSError as exc:
                if self._shim_graceful:
                    if self._closed or _spawn_blocked():
                        return False
                    if self._shim_ever_ready and _is_transient_shim_oserror(exc):
                        spawn_failure_reason = f"failed to spawn {self._shim_label}: {exc}"
                    else:
                        with self._shim_lock:
                            self._disable_shim_once(f"failed to spawn {self._shim_label}: {exc}")
                        return False
                else:
                    raise
            if spawn_failure_reason is not None:
                with self._shim_lock:
                    self._spawning_shim = False
                    self._shim_cond.notify_all()
                    claimed_spawn = False
                    self._shim_fail_count += 1
                    backoff = min(
                        float(self._shim_backoff_cap),
                        float(self._shim_backoff_base) * (2 ** min(self._shim_fail_count, 4)),
                    )
                    self._shim_retry_after = time.monotonic() + backoff
                    self.last_shim_error = redact_secrets(
                        spawn_failure_reason, self.env, cfg=self.cfg
                    )
                    if self._shim_graceful and not self._shim_ever_ready:
                        if spawn_early_exit or self._shim_fail_count >= 3:
                            self._disable_shim_once(self.last_shim_error)
                if not ignore_cooldown:
                    self._schedule_respawn_if_needed()
                return False

            reap_unclaimed: subprocess.Popen[str] | None = None
            closed_after_popen = False
            start_exc: BaseException | None = None
            with self._shim_lock:
                if self._closed or self._shim_disabled or _spawn_blocked() or self._shim is not None:
                    self._spawning_shim = False
                    self._shim_cond.notify_all()
                    claimed_spawn = False
                    reap_unclaimed = spawned_proc
                    closed_after_popen = self._closed and not self._shim_graceful
                else:
                    try:
                        proc = spawned_proc
                        writer = _ShimWriter(
                            proc,
                            on_poison=self._on_writer_poison,
                            transport=spawned_transport,
                        )
                        self._live_writers[id(proc)] = writer
                        self._spawned_shim = proc
                        self._shim_writer = writer
                        self._shim = proc
                        self._shim_instance_id += 1
                        setattr(proc, "_shim_instance_id", self._shim_instance_id)
                        reader_th = threading.Thread(
                            target=self._shim_reader,
                            args=(proc, proc_ready, spawned_transport),
                            daemon=True,
                        )
                        setattr(proc, "_shim_reader_th", reader_th)
                        reader_th.start()
                        spawn_started = True
                    except Exception as exc:
                        if self._shim is spawned_proc:
                            self._shim = None
                        if self._shim_writer is not None and self._shim_writer.proc is spawned_proc:
                            self._shim_writer = None
                        if self._spawned_shim is spawned_proc:
                            self._spawned_shim = None
                        self._spawned_ready = False
                        self._shim_caps = frozenset()
                        self._spawning_shim = False
                        self._shim_cond.notify_all()
                        claimed_spawn = False
                        reap_unclaimed = spawned_proc
                        start_exc = exc
            if reap_unclaimed is not None:
                if spawned_transport is not None and not spawn_started:
                    spawned_transport.close()
                self._reap_owned_shim(reap_unclaimed)
                if start_exc is not None:
                    raise start_exc
                if closed_after_popen:
                    raise RuntimeError(f"{type(self).__name__} is closed")
                return False
        finally:
            if claimed_spawn and not spawn_started:
                with self._shim_lock:
                    self._spawning_shim = False
                    self._shim_cond.notify_all()
            if dead is not None:
                self._reap_owned_shim(dead)
        if not spawn_started:
            return False
        assert proc is not None and proc_ready is not None
        aborted_by_stop = False
        ready_end = max(spawn_start + ready_to, time.monotonic() + min(2.0, ready_to))
        while not proc_ready.is_set():
            if self._closed or _spawn_blocked():
                aborted_by_stop = True
                break
            rem_r = ready_end - time.monotonic()
            if rem_r <= 0.0:
                break
            proc_ready.wait(timeout=min(0.05, rem_r))
        if not aborted_by_stop and (self._closed or _spawn_blocked()):
            aborted_by_stop = True
        reap_failed: subprocess.Popen[str] | None = None
        closed_err = False
        with self._shim_lock:
            self._spawning_shim = False
            self._shim_cond.notify_all()
            if self._closed or aborted_by_stop:
                if self._shim is proc:
                    self._shim = None
                    self._shim_writer = None
                    self._spawned_shim = None
                    self._spawned_ready = False
                    self._shim_caps = frozenset()
                reap_failed = proc
                closed_err = self._closed and not self._shim_graceful
            else:
                ok = (
                    not self._shim_disabled
                    and self._shim is proc
                    and proc.poll() is None
                    and self._spawned_ready
                )
                if ok:
                    self._shim_ever_ready = True
                    self._shim_fail_count = 0
                    self._shim_retry_after = 0.0
                    self.last_shim_error = ""
                    return True
                if self._shim is proc:
                    self._shim = None
                    self._shim_writer = None
                    self._spawned_shim = None
                    self._spawned_ready = False
                    self._shim_caps = frozenset()
                reap_failed = proc
                self._shim_fail_count += 1
                backoff = min(
                    float(self._shim_backoff_cap),
                    float(self._shim_backoff_base) * (2 ** min(self._shim_fail_count, 4)),
                )
                self._shim_retry_after = time.monotonic() + backoff
                if not self.last_shim_error:
                    self.last_shim_error = f"{self._shim_label} failed to become ready"
                if self._shim_graceful and not self._shim_ever_ready:
                    # Fatal early exit / ok=false disables immediately; pure readiness timeout
                    # (proc still alive, e.g. macOS cold XProtect scan) gets up to 2 bg retries.
                    if proc.poll() is not None or self._shim_fail_count >= 3:
                        self._disable_shim_once(self.last_shim_error)
        self._reap_owned_shim(reap_failed)
        if closed_err:
            raise RuntimeError(f"{type(self).__name__} is closed")
        if not aborted_by_stop and not ignore_cooldown:
            self._schedule_respawn_if_needed()
        return False

    def _get_writer_locked(self, proc: subprocess.Popen[str] | None) -> _ShimWriter | None:
        if proc is None or self._closed or proc.stdin is None or proc.poll() is not None:
            return None
        w = self._shim_writer
        if w is not None and w.proc is proc:
            return w
        w = self._live_writers.get(id(proc))
        if w is not None and w.proc is proc:
            if self._shim is proc:
                self._shim_writer = w
            return w
        existing = getattr(proc, "_shim_writer_obj", None)
        if isinstance(existing, _ShimWriter) and existing.proc is proc:
            return existing
        if getattr(proc.stdin, "closed", False):
            return None
        w = _ShimWriter(proc, on_poison=self._on_writer_poison)
        self._live_writers[id(proc)] = w
        if self._shim is proc:
            self._shim_writer = w
        return w

    def _current_shim_writer(self) -> _ShimWriter | None:
        with self._shim_lock:
            return self._get_writer_locked(self._shim)

    def current_shim_instance_id(self) -> int:
        with self._shim_lock:
            if self._closed or self._shim is None or self._shim.poll() is not None:
                return 0
            return int(getattr(self._shim, "_shim_instance_id", 0) or 0)

    def _shim_supports_deferred_paste(self) -> bool:
        return self._has_managed_shim() and ("deferred_paste" in self._shim_caps)

    def _get_live_writer_for_instance(self, shim_instance_id: int) -> _ShimWriter | None:
        if shim_instance_id <= 0:
            return None
        with self._shim_lock:
            if (self._closed or self._shim_disabled or self._shim is None or self._shim.poll() is not None
                    or (self._shim is self._spawned_shim and not self._spawned_ready)):
                return None
            if int(getattr(self._shim, "_shim_instance_id", 0) or 0) != shim_instance_id:
                return None
            w = self._get_writer_locked(self._shim)
            return w if (w is not None and w.is_open) else None

    def _shim_instance_rpc(
        self,
        shim_instance_id: int,
        payload: dict[str, Any],
        *,
        timeout_sec: float = 0.35,
        cancel_token: CancelToken | None = None,
        deadline: float | None = None,
        transient_on_timeout: bool = False,
    ) -> dict[str, Any] | None:
        """Send a pinned-instance non-retrying RPC for deferred probe/cleanup (never respawns)."""
        if not self._shim_supports_deferred_paste():
            return None
        writer = self._get_live_writer_for_instance(shim_instance_id)
        if writer is None:
            return None
        rpc_kw: dict[str, Any] = {
            "timeout_sec": max(0.05, float(timeout_sec)),
            "allow_retry": False,
            "target_writer": writer,
            "deadline": deadline,
            "cancel_token": cancel_token,
        }
        if transient_on_timeout:
            rpc_kw["raise_timeout"] = True
        try:
            res = self._shim_rpc(payload, **rpc_kw)
        except _ShimWriteTimeout as exc:
            if (
                transient_on_timeout
                and exc.write_status == "not_sent"
                and self._get_live_writer_for_instance(shim_instance_id) is writer
            ):
                return {"ok": True, "_transient_busy": True}
            return None
        except (queue.Empty, TimeoutError):
            if (
                transient_on_timeout
                and self._get_live_writer_for_instance(shim_instance_id) is writer
            ):
                return {"ok": True, "_transient_busy": True}
            return None
        except (OperationCancelled, Exception):
            return None
        if not isinstance(res, dict) or res.get("ok") is not True:
            return None
        return res

    def clear_clip_if_fallback_id(
        self,
        fallback_id: int,
        *,
        shim_instance_id: int,
        timeout_sec: float = 0.35,
        cancel_token: CancelToken | None = None,
    ) -> bool:
        """Conditionally clear clipboard iff native shim still owns ``fallback_id`` unchanged."""
        if fallback_id <= 0 or shim_instance_id <= 0:
            return False
        res = self._shim_instance_rpc(
            shim_instance_id,
            {"cmd": "clear_clip_if_fallback_id", "fallback_id": int(fallback_id)},
            timeout_sec=timeout_sec,
            cancel_token=cancel_token,
        )
        return bool(res and res.get("cleared") is True)

    def deferred_paste_probe(self, shim_instance_id: int, **_: Any) -> DeferredProbeResult | None:
        return None

    def deferred_paste_direct(self, text: str, origin_win: ForegroundWindow, **_: Any) -> str:
        return "aborted"

    def deferred_paste_deliver(self, text: str, origin_win: ForegroundWindow, **kw: Any) -> tuple[str, bool]:
        return self.deferred_paste_direct(text, origin_win, **kw), False

    def _ready_shim_writer(self) -> _ShimWriter | None:
        """Return the current shim writer iff already alive & ready (never blocks or spawns)."""
        proc = self._shim
        if (
            self._closed
            or self._shim_disabled
            or self._spawning_shim
            or proc is None
            or proc.poll() is not None
            or (proc is self._spawned_shim and not self._spawned_ready)
            or not self._ready.is_set()
        ):
            return None
        writer = self._shim_writer
        if writer is None or writer.proc is not proc:
            attached = getattr(proc, "_shim_writer_obj", None)
            writer = attached if (isinstance(attached, _ShimWriter) and attached.proc is proc) else None
        if writer is not None:
            return writer if writer.is_open else None
        # Fallback for tests injecting a bare fake self._shim without a pre-attached writer;
        # short timeout prevents blocking on slow Popen() while avoiding first-init race drops.
        if not self._shim_lock.acquire(timeout=0.01):
            return None
        try:
            if (
                self._closed
                or self._shim_disabled
                or self._spawning_shim
                or self._shim is not proc
                or proc.poll() is not None
                or (proc is self._spawned_shim and not self._spawned_ready)
                or not self._ready.is_set()
            ):
                return None
            writer = self._get_writer_locked(proc)
            return writer if (writer is not None and writer.is_open) else None
        finally:
            self._shim_lock.release()

    def _on_writer_poison(self, proc: subprocess.Popen[str], writer: _ShimWriter) -> None:
        was_current = False
        with self._shim_lock:
            if self._shim is proc:
                was_current = True
                self._shim = None
                self._shim_writer = None
                self._spawned_shim = None
                self._spawned_ready = False
                self._shim_caps = frozenset()
                self._shim_cond.notify_all()
            elif self._shim_writer is writer:
                self._shim_writer = None
        try:
            if proc.poll() is None:
                proc.kill()
            reader_th = getattr(proc, "_shim_reader_th", None)
            if not isinstance(reader_th, threading.Thread) or not reader_th.is_alive():
                proc.wait(timeout=0.5)
        except Exception:
            pass
        if was_current and not self._closed and not self._shim_disabled:
            self._schedule_respawn_if_needed()

    def _poison_and_reap_writer(self, writer: _ShimWriter | None) -> None:
        if writer is None:
            return
        proc = writer.proc
        was_current = False
        with self._shim_lock:
            if self._shim is proc:
                was_current = True
                self._shim = None
                self._shim_writer = None
                self._spawned_shim = None
                self._spawned_ready = False
                self._shim_caps = frozenset()
                self._shim_cond.notify_all()
            elif self._shim_writer is writer:
                self._shim_writer = None
            self._live_writers[id(proc)] = writer
        self._reap_owned_shim(proc)
        if was_current and not self._closed and not self._shim_disabled:
            self._schedule_respawn_if_needed()

    def _reap_owned_shim(self, proc: subprocess.Popen[str] | None) -> None:
        eff_writer: _ShimWriter | None = None
        if proc is not None:
            with self._shim_lock:
                mapped = self._live_writers.get(id(proc))
                if mapped is not None and mapped.proc is proc:
                    eff_writer = mapped
                if self._shim_writer is not None and (
                    self._shim_writer is eff_writer or self._shim_writer.proc is proc
                ):
                    if eff_writer is None:
                        eff_writer = self._shim_writer
                    self._shim_writer = None
            if eff_writer is None:
                attached = getattr(proc, "_shim_writer_obj", None)
                if isinstance(attached, _ShimWriter) and attached.proc is proc:
                    eff_writer = attached
        _reap_shim_proc(proc, writer=eff_writer)
        if proc is not None and eff_writer is not None:
            with self._shim_lock:
                if self._live_writers.get(id(proc)) is eff_writer:
                    self._live_writers.pop(id(proc), None)

    def _respawn_shim_bg(self) -> None:
        succeeded = False
        try:
            for delay in self._shim_respawn_delays:
                wait_end = time.monotonic() + max(0.0, float(delay))
                while True:
                    if self._is_respawn_stopped():
                        return
                    rem = wait_end - time.monotonic()
                    if rem <= 0.0:
                        break
                    if self._respawn_stop_evt.wait(min(rem, 0.05)):
                        return
                if self._is_respawn_stopped() or self._shim_disabled or self._on_event is None:
                    return
                try:
                    if self._ensure_shim(
                        ignore_cooldown=True, stop_evt=self._listener_stop_evt
                    ):
                        succeeded = True
                        return
                except Exception:
                    pass
                if self._is_respawn_stopped() or self._shim_disabled or self._on_event is None:
                    return
        finally:
            restart_again = False
            with self._shim_lock:
                self._respawn_scheduled = False
                if (
                    succeeded
                    and not self._is_respawn_stopped()
                    and not self._shim_disabled
                    and self._on_event is not None
                    and (self._shim is None or self._shim.poll() is not None)
                ):
                    self._respawn_scheduled = True
                    restart_again = True
            if restart_again:
                self._start_respawn_thread()

    def _shim_reader(
        self,
        proc: subprocess.Popen[str],
        proc_ready: threading.Event | None = None,
        transport: ReverseTcpShimTransport | None = None,
    ) -> None:
        if transport is not None:
            read_fn: Callable[[], str] = transport.readline
        else:
            assert proc.stdout is not None
            read_fn = proc.stdout.readline
        managed_spawn = proc_ready is not None
        got_ready = False
        ptt_active_in_proc = False
        shim_id = int(getattr(proc, "_shim_instance_id", 0) or 0)
        if shim_id <= 0:
            with self._shim_lock:
                self._shim_instance_id += 1
                shim_id = self._shim_instance_id
                try:
                    setattr(proc, "_shim_instance_id", shim_id)
                except Exception:
                    pass
        try:
            for raw in iter(read_fn, ""):
                if not raw.strip():
                    continue
                try: msg = json.loads(raw)
                except ValueError: continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("event") == "ready":
                    is_current = False
                    with self._shim_lock:
                        if self._shim is proc or (not managed_spawn and self._shim is None):
                            is_current = True
                            got_ready = True
                            if self._shim is proc:
                                self._spawned_ready = True
                            raw_caps = msg.get("caps")
                            if isinstance(raw_caps, list):
                                self._shim_caps = frozenset(
                                    str(c).strip()
                                    for c in raw_caps
                                    if isinstance(c, str) and str(c).strip()
                                )
                            else:
                                self._shim_caps = frozenset()
                            self._win_ui_culture = str(msg.get("ui_culture") or "").strip()
                    if is_current:
                        if "audio_status" in msg and isinstance(msg.get("audio_status"), dict):
                            try:
                                self._on_shim_internal_event({"event": "audio_devices_changed", **msg["audio_status"]})
                            except Exception:
                                pass
                        self._ready.set()
                    if proc_ready is not None:
                        proc_ready.set()
                elif "event" in msg and (
                    self._on_event is not None
                    or str(msg.get("event") or "") in self._INTERNAL_SHIM_EVENTS
                ):
                    with self._shim_lock:
                        stale_proc = (
                            (self._shim is not proc)
                            if managed_spawn
                            else (self._shim is not None and self._shim is not proc)
                        )
                        if not stale_proc and not self._closed:
                            ev_name = str(msg.get("event") or "")
                            if ev_name == "ptt_start":
                                ptt_active_in_proc = True
                            elif ev_name in ("ptt_stop", "ptt_cancel"):
                                ptt_active_in_proc = False
                            if ev_name not in self._INTERNAL_SHIM_EVENTS:
                                msg = {**msg, "_shim_instance_id": shim_id}
                            self._ensure_event_worker_locked()
                            self._event_q.put(msg)
                elif "reply" in msg or msg.get("type") == "reply":
                    with self._shim_lock:
                        entry = self._pending.get(int(msg.get("seq_id") or 0))
                    if entry is not None:
                        owner_proc, wait_q = entry if isinstance(entry, tuple) else (proc, entry)
                        if owner_proc is proc:
                            try: wait_q.put_nowait(msg)
                            except queue.Full: pass
                elif not got_ready and msg.get("ok") is False:
                    err_msg = str(msg.get("error") or f"{self._shim_label} startup failed")
                    with self._shim_lock:
                        is_cur_err = self._shim is proc or (not managed_spawn and self._shim is None)
                    if is_cur_err:
                        if self._shim_graceful:
                            self._disable_shim_once(err_msg)
                        else:
                            self.last_shim_error = redact_secrets(err_msg, self.env, cfg=self.cfg)
                        self._ready.set()
                    if proc_ready is not None:
                        proc_ready.set()
        except (OSError, ValueError, RuntimeError):
            pass
        finally:
            if transport is None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            if proc_ready is not None:
                proc_ready.set()
            need_respawn = False
            skip_reap = False
            stale_queues: list[queue.Queue[dict[str, Any]]] = []
            seen_q_ids: set[int] = set()
            with self._shim_lock:
                skip_reap = self._graceful_closing_proc is proc
                for k_sid, val in list(self._pending.items()):
                    owner_proc, wait_q = val if isinstance(val, tuple) else (proc, val)
                    if owner_proc is proc:
                        if id(wait_q) not in seen_q_ids:
                            seen_q_ids.add(id(wait_q))
                            stale_queues.append(wait_q)
                        self._pending.pop(k_sid, None)
                is_unexpected_managed_eof = (
                    not self._closed
                    and not skip_reap
                    and self._on_event is not None
                    and (got_ready or ptt_active_in_proc or (not managed_spawn and self._shim is proc))
                )
                if is_unexpected_managed_eof:
                    # Enqueue under _shim_lock so close() serializes _closed + None sentinel cleanly;
                    # ensures tap_toggle / idle / post-PTT EOF also establishes mailbox invalidation fences.
                    self._ensure_event_worker_locked()
                    self._event_q.put(
                        {
                            "event": "shim_disconnected",
                            "_shim_instance_id": shim_id,
                            "ptt_active": ptt_active_in_proc,
                        }
                    )
                if self._shim is proc:
                    self._shim = None
                    self._shim_writer = None
                    self._spawned_shim = None
                    self._spawned_ready = False
                    self._shim_caps = frozenset()
                    self._ready.set()
                    if not got_ready and self._shim_graceful and not self._closed and not self._shim_ever_ready:
                        self._disable_shim_once(self.last_shim_error or f"{self._shim_label} exited before ready")
                    if (
                        got_ready
                        and not self._closed
                        and not self._shim_disabled
                        and self._on_event is not None
                        and not self._respawn_scheduled
                    ):
                        self._respawn_scheduled = True
                        need_respawn = True
            if not skip_reap:
                self._reap_owned_shim(proc)
            for q in stale_queues:
                try: q.put_nowait({"error": "shim_eof"})
                except queue.Full: pass
            if need_respawn:
                self._start_respawn_thread()

    def _shim_rpc(
        self,
        payload: dict[str, Any],
        timeout_sec: float = 5.0,
        *,
        allow_retry: bool = False,
        target_writer: _ShimWriter | None = None,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
        raise_not_sent: bool = False,
        raise_timeout: bool = False,
        on_sent: Callable[[_ShimWriter], None] | None = None,
    ) -> dict[str, Any] | None:
        if cancel_token is not None:
            cancel_token.checkpoint()
        rpc_deadline = deadline_after(max(0.0, float(timeout_sec)), clock=time.monotonic)
        if deadline is not None:
            rpc_deadline = min(rpc_deadline, float(deadline))
        max_attempts = 1 if target_writer is not None else (2 if allow_retry else 1)
        registered: list[tuple[subprocess.Popen[str], int]] = []
        last_exc: Exception | None = None

        def _unregister_registered_locked() -> None:
            for reg_proc, reg_sid in registered:
                cur_entry = self._pending.get(reg_sid)
                if cur_entry is not None:
                    owner_p = cur_entry[0] if isinstance(cur_entry, tuple) else reg_proc
                    if owner_p is reg_proc:
                        self._pending.pop(reg_sid, None)
            registered.clear()

        def _unregister_all() -> None:
            if not registered:
                return
            with self._shim_lock:
                _unregister_registered_locked()

        try:
            for attempt in range(max_attempts):
                if cancel_token is not None:
                    cancel_token.checkpoint()
                if attempt > 0 and time.monotonic() >= rpc_deadline:
                    if self._shim_graceful:
                        return None
                    if last_exc is not None:
                        raise last_exc
                    raise queue.Empty()
                if target_writer is None:
                    if not self._ensure_shim(
                        deadline=rpc_deadline,
                        cancel_token=cancel_token,
                    ):
                        if cancel_token is not None:
                            cancel_token.checkpoint()
                        if raise_not_sent:
                            raise _ShimWriteTimeout(
                                self.last_shim_error or f"{self._shim_label} unavailable",
                                write_status="not_sent",
                            )
                        if self._shim_graceful:
                            return None
                        raise RuntimeError(self.last_shim_error or f"{self._shim_label} unavailable")
                sent_proc: subprocess.Popen[str] | None = None
                sent_writer: _ShimWriter | None = None
                broken: subprocess.Popen[str] | None = None
                try:
                    with self._shim_lock:
                        if target_writer is not None:
                            proc = target_writer.proc
                            writer = target_writer
                            if self._closed or proc is None or proc.poll() is not None or not writer.is_open:
                                if proc is not None and self._shim is proc:
                                    broken, self._shim = proc, None
                                    if self._shim_writer is not None and self._shim_writer.proc is proc:
                                        self._shim_writer = None
                                    self._spawned_shim = None
                                    self._spawned_ready = False
                                    self._shim_caps = frozenset()
                                raise BrokenPipeError("shim_not_running")
                        else:
                            proc = self._shim
                            writer = self._get_writer_locked(proc)
                            if proc is None or writer is None or not writer.is_open:
                                broken, self._shim = proc, None
                                if self._shim_writer is not None and self._shim_writer.proc is proc:
                                    self._shim_writer = None
                                self._spawned_shim = None
                                self._spawned_ready = False
                                self._shim_caps = frozenset()
                                raise BrokenPipeError("shim_not_running")
                        _unregister_registered_locked()
                        req_q: queue.Queue[dict[str, Any]] = queue.Queue()
                        sent_proc = proc
                        sent_writer = writer
                        self._rpc_seq += 1
                        sid = self._rpc_seq
                        self._pending[sid] = (proc, req_q)
                        registered.append((proc, sid))
                    if cancel_token is not None:
                        cancel_token.checkpoint()
                    line = _dump_jsonl({**payload, "seq_id": sid})
                    write_status, write_reason = sent_writer.write_sync(
                        line, rpc_deadline, cancel_token=cancel_token
                    )
                    if write_status == "partial":
                        self._reap_owned_shim(sent_proc)
                        raise _ShimWriteTimeout(
                            "shim_stdin_partial_write_timeout", write_status="partial"
                        )
                    if write_status == "not_sent":
                        if write_reason == "cancelled" and cancel_token is not None:
                            cancel_token.checkpoint()
                        if write_reason == "timeout":
                            raise _ShimWriteTimeout(
                                "shim_stdin_write_timeout", write_status="not_sent"
                            )
                        raise BrokenPipeError(f"shim_stdin_{write_reason or 'closed'}")
                    self._rpc_tls.last_sent_shim_id = int(getattr(sent_proc, "_shim_instance_id", 0) or 0)
                    if on_sent is not None:
                        on_sent(sent_writer)
                    if cancel_token is not None:
                        cancel_token.checkpoint()
                    rem_reply = rpc_deadline - time.monotonic()
                    if rem_reply <= 0.0:
                        raise queue.Empty()
                    if cancel_token is not None:
                        def _signal_cancel_q(q: queue.Queue[dict[str, Any]] = req_q) -> None:
                            try:
                                q.put_nowait(self._RPC_CANCEL_SENTINEL)
                            except queue.Full:
                                pass

                        with cancel_token.on_cancel(_signal_cancel_q):
                            res = req_q.get(timeout=rem_reply)
                    else:
                        res = req_q.get(timeout=rem_reply)
                    if res is self._RPC_CANCEL_SENTINEL:
                        if cancel_token is not None:
                            cancel_token.checkpoint()
                        raise OperationCancelled("cancelled")
                    if (
                        res.get("error") == "shim_eof"
                        and (attempt + 1) < max_attempts
                        and not self._closed
                        and not self._shim_disabled
                        and time.monotonic() < rpc_deadline
                    ):
                        last_exc = RuntimeError(str(res["error"]))
                        _unregister_all()
                        continue
                    if "error" in res:
                        if self._shim_graceful:
                            return None
                        raise RuntimeError(str(res["error"]))
                    return res
                except _ShimWriteTimeout as exc:
                    _unregister_all()
                    if self._shim_graceful and not ((raise_not_sent or raise_timeout) and exc.write_status == "not_sent"):
                        return None
                    raise
                except queue.Empty:
                    # Reply wait timed out after the request was written: NEVER re-send.
                    _unregister_all()
                    if self._shim_graceful and not raise_timeout:
                        return None
                    raise
                except (BrokenPipeError, OSError) as exc:
                    if broken is not None:
                        self._reap_owned_shim(broken)
                        if not self._closed and not self._shim_disabled:
                            self._schedule_respawn_if_needed()
                    _unregister_all()
                    if (
                        (attempt + 1) < max_attempts
                        and not self._closed
                        and not self._shim_disabled
                        and time.monotonic() < rpc_deadline
                    ):
                        last_exc = exc
                        continue
                    if self._shim_graceful and not raise_not_sent:
                        return None
                    raise
            if self._shim_graceful:
                return None
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("shim_rpc exhausted retries")
        finally:
            _unregister_all()

    def start_event_listener(
        self,
        on_hotkey_event: Callable[[dict[str, Any]], None],
        *,
        stop_evt: threading.Event | None = None,
    ) -> None:
        self._closed = False
        self._close_evt.clear()
        self._respawn_stop_evt.clear()
        self._listener_stop_evt = stop_evt
        self._shim_disabled = False
        self._on_event = on_hotkey_event
        self._ensure_event_worker()
        if not self._ensure_shim(stop_evt=stop_evt):
            if stop_evt is None or not stop_evt.is_set():
                self._schedule_respawn_if_needed()

    def hud(
        self,
        state: str,
        text: str = "",
        duration_ms: int = 0,
        *,
        layer: str | None = None,
        clear_main: bool | None = None,
        clear_toast: bool | None = None,
        bg_count: int = 0,
    ) -> None:
        if not self._has_managed_shim():
            return
        writer = self._ready_shim_writer()
        if writer is None:
            return
        st = (state or "").strip().lower()
        try:
            req: dict[str, Any] = {"cmd": "hud", "state": state, "seq_id": 0}
            eff_text = text
            eff_duration_ms = duration_ms if duration_ms > 0 else 0
            base_layer = hud_layer_for_state(st)
            eff_layer = ""
            if base_layer != "control":
                exp_layer = (layer or "").strip().lower()
                eff_layer = exp_layer if exp_layer in ("main", "toast") else base_layer
                req["layer"] = eff_layer
                req["position"] = (
                    "center"
                    if (eff_layer == "toast" and is_center_hud_state(st))
                    else normalize_ui_position(self.cfg.ui.position)
                )
                if st == "recording" and eff_layer == "main":
                    if bg_count > 0:
                        req["bg_count"] = int(bg_count)
                    max_dur = float(self.cfg.audio.max_duration_sec)
                    if math.isfinite(max_dur) and max_dur > 0:
                        req["max_duration_sec"] = max(1, int(math.ceil(max_dur)))
                        req["warn_remain_sec"] = recording_countdown_warn_sec(max_dur)
                if not eff_text:
                    lang = resolve_ui_language(
                        self.cfg.ui.language,
                        env=self.env,
                        win_ui_culture=self._host_ui_culture(),
                    )
                    eff_text = format_hud_text(
                        st,
                        lang,
                        hotkey=self.cfg.hotkey.key,
                        trigger_mode=self.cfg.hotkey.trigger_mode,
                    )
                if eff_duration_ms <= 0:
                    eff_duration_ms = default_hud_duration_ms(st)
                if clear_toast is None and st == "recording" and eff_layer == "main":
                    clear_toast = True
            if clear_main is not None:
                req["clear_main"] = bool(clear_main)
            if clear_toast is not None:
                req["clear_toast"] = bool(clear_toast)
            if eff_text:
                req["text"] = eff_text
            if eff_duration_ms > 0:
                req["duration_ms"] = eff_duration_ms
            mergeable = (
                st in ("recording", "recognizing", "processing", "refining")
                and eff_layer != "toast"
            )
            self._enqueue_shim_async(
                req,
                deadline_sec=0.5 if mergeable else None,
                is_hud=True,
                mergeable_hud=mergeable,
                writer=writer,
            )
        except Exception:
            pass

    def _write_shim_command(
        self,
        payload: Mapping[str, Any],
        *,
        writer: _ShimWriter | None = None,
        timeout_sec: float = 0.25,
    ) -> str:
        """Write one fire-and-forget JSONL command synchronously via the shim's single writer.

        Returns ``"sent"``, ``"not_sent"``, or ``"partial"``.
        """
        if self._closed:
            return "not_sent"
        target_writer = writer
        if target_writer is None:
            if not self._has_managed_shim():
                return "not_sent"
            target_writer = self._ready_shim_writer()
        if target_writer is None or not target_writer.is_open:
            return "not_sent"
        line = _dump_jsonl(payload)
        status, _ = target_writer.write_sync(line, time.monotonic() + max(0.0, float(timeout_sec)))
        return status

    def _enqueue_shim_async(
        self,
        payload: Mapping[str, Any],
        *,
        deadline_sec: float | None = 0.5,
        is_hud: bool = False,
        mergeable_hud: bool = False,
        writer: _ShimWriter | None = None,
    ) -> bool:
        if self._closed:
            return False
        target_writer = writer
        if target_writer is None:
            if not self._has_managed_shim():
                return False
            target_writer = self._ready_shim_writer()
        if target_writer is None or not target_writer.is_open:
            return False
        line = _dump_jsonl(payload)
        return target_writer.enqueue_async(
            line,
            deadline_sec=deadline_sec,
            is_hud=is_hud,
            mergeable_hud=mergeable_hud,
        )

    def hud_level(self, level: float) -> None:
        if not self._has_managed_shim():
            return
        writer = self._ready_shim_writer()
        if writer is None:
            return
        clamped = round(max(0.0, min(1.0, float(level))), 3)
        line = _dump_jsonl({"cmd": "hud_level", "level": clamped})
        writer.submit_level(line)

    def _on_recorder_level(self, level: float) -> None:
        if self._closed or not self._has_managed_shim():
            return
        now = time.monotonic()
        if (now - self._last_level_push_ts) < 0.045:
            return
        self._last_level_push_ts = now
        self.hud_level(level)

    def _start_level_streamer(self, source_fn: Callable[[], float]) -> None:
        self._stop_level_streamer()
        if not self._has_managed_shim():
            return
        stop_evt = threading.Event()

        def _stream_loop() -> None:
            while not stop_evt.wait(0.075):
                if self._closed or not self._has_managed_shim():
                    break
                if (time.monotonic() - self._last_level_push_ts) < 0.07:
                    continue
                try:
                    lvl = float(source_fn())
                except Exception:
                    lvl = 0.0
                self.hud_level(lvl)

        worker = threading.Thread(target=_stream_loop, daemon=True)
        self._level_stop_evt = stop_evt
        self._level_thread = worker
        worker.start()

    def _stop_level_streamer(self) -> None:
        evt, worker = self._level_stop_evt, self._level_thread
        self._level_stop_evt, self._level_thread = None, None
        self._last_level_push_ts = 0.0
        if evt is not None:
            evt.set()
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=0.5)

    def _cancel_recording_for_close(self, deadline: float | None) -> None:
        del deadline
        if (cancel := getattr(self, "cancel_recording", None)) is not None:
            cancel()

    def close(self, *, deadline: float | None = None) -> None:
        with self._shim_lock:
            self._closed = True
            self._close_evt.set()
            self._respawn_stop_evt.set()
            self._on_event = None
            ev_worker = self._event_worker
            self._event_q.put(None)
        self._stop_level_streamer()
        if ev_worker is not None and ev_worker.is_alive() and ev_worker is not threading.current_thread():
            ev_join_to = (step_timeout(1.0, deadline, min_sec=0.05) or 0.05) if deadline is not None else 1.0
            ev_worker.join(timeout=ev_join_to)
        self._cancel_recording_for_close(deadline)
        with self._shim_lock:
            proc, self._shim = self._shim, None
            writer, self._shim_writer = self._shim_writer, None
            if proc is not None:
                mapped_w = self._live_writers.get(id(proc))
                if writer is None or writer.proc is not proc:
                    writer = mapped_w
                if writer is not None:
                    self._live_writers[id(proc)] = writer
            stragglers = [
                sw for pid_k, sw in list(self._live_writers.items()) if proc is None or pid_k != id(proc)
            ]
            will_graceful_quit = proc is not None and proc.poll() is None and writer is not None
            if will_graceful_quit:
                self._graceful_closing_proc = proc
            self._spawned_shim = None
            self._spawned_ready = False
            self._shim_caps = frozenset()
            self._shim_cond.notify_all()
        if will_graceful_quit:
            assert proc is not None and writer is not None
            try:
                quit_to = (step_timeout(0.25, deadline, min_sec=0.02) or 0.02) if deadline is not None else 0.25
                if writer.close(send_quit=True, timeout_sec=quit_to):
                    wait_to = step_timeout(2.0, deadline, min_sec=0.05) if deadline is not None else 2.0
                    if wait_to is not None:
                        try:
                            proc.wait(timeout=wait_to)
                        except Exception:
                            pass
            finally:
                with self._shim_lock:
                    if self._graceful_closing_proc is proc:
                        self._graceful_closing_proc = None
        self._reap_owned_shim(proc)
        for sw in stragglers:
            if sw is not writer:
                sw.close(send_quit=False)
                with self._shim_lock:
                    if self._live_writers.get(id(sw.proc)) is sw:
                        self._live_writers.pop(id(sw.proc), None)


def make_once_commit_guard(
    cancelled_fn: Callable[[], bool],
    before_commit: Callable[[], bool] | None,
) -> Callable[[], bool]:
    checked = False
    allowed = True

    def _confirm() -> bool:
        nonlocal checked, allowed
        if not checked:
            checked = True
            allowed = (
                False
                if cancelled_fn()
                else (True if before_commit is None else bool(before_commit()))
            )
        return allowed

    return _confirm


def stream_key_test_proc(
    cmd: list[str],
    *,
    env: Mapping[str, str] | None = None,
    extra_popen_kwargs: Mapping[str, Any] | None = None,
) -> int:
    """Spawn a key-test subprocess, stream its stdout lines, and terminate cleanly on exit."""
    popen_kw: dict[str, Any] = dict(extra_popen_kwargs) if extra_popen_kwargs else {}
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=None if env is None else dict(env),
        **popen_kw,
    )
    try:
        assert proc.stdout is not None
        for ln in iter(proc.stdout.readline, ""):
            if ln.strip():
                print(ln.strip(), flush=True)
        return proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
