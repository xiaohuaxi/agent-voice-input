"""High-density cross-window concurrent & pending-mailbox end-to-end journey tests (v0.27.14).

Covers all 10 user journeys from the v0.27.14 convergent architecture spec with strict
event-driven synchronization (zero fixed ``time.sleep`` timing guesses), a stateful
virtual-clock clipboard + 1.2s async restore simulator, and full Windows Channel 2 /
macOS Channel 1 / Linux boundary verification. Pure Python & cross-platform (Windows CI ready).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import io
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agent_voice_input._tmux import TmuxBufferDeliveryResult
from agent_voice_input.asr_base import AsrResult, BaseAsrProvider
from agent_voice_input.cancel import CancelToken, OperationCancelled
from agent_voice_input.config import Config, DeliveryConfig
from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance
from agent_voice_input.deferred_paste import (
    PendingDeliveryMailbox,
    build_deferred_target_key,
    extract_windows_title_anchor,
    normalize_explicit_windows_shell_title,
    windows_deferred_target_key,
    windows_probe_matches_target_key,
)
from agent_voice_input.platform_common import (
    DeferredProbeResult,
    ForegroundWindow,
    PasteOutcome,
    _ShimWriteTimeout,
)
from agent_voice_input.platform_macos import MacOSPlatform
from agent_voice_input.platform_win_shim import (
    WIN_CLIP_RESTORE_DELAY_SEC,
    WinShimPlatformBase,
    _build_win_paste_title_guards,
)
from agent_voice_input.refiner_core import NoopRefiner


# ---------------------------------------------------------------------------
# Virtual clock & stateful OS/clipboard/1.2s-restore simulator
# ---------------------------------------------------------------------------


class _VirtualClock:
    """Thread-safe manual monotonic + wall clock with post-advance listeners."""

    def __init__(self, mono_start: float = 1000.0, wall_start: float = 1_750_000_000.0) -> None:
        self._lock = threading.Lock()
        self._mono = float(mono_start)
        self._wall = float(wall_start)
        self._listeners: list = []

    def mono(self) -> float:
        with self._lock:
            return self._mono

    def wall(self) -> float:
        with self._lock:
            return self._wall

    def add_listener(self, cb) -> None:
        with self._lock:
            self._listeners.append(cb)

    def advance(self, mono_dt: float = 0.0, *, wall_dt: float | None = None) -> float:
        with self._lock:
            self._mono += float(mono_dt)
            self._wall += float(mono_dt if wall_dt is None else wall_dt)
            now = self._mono
            listeners = list(self._listeners)
        for cb in listeners:
            cb(now)
        return now

    def jump_wall(self, wall_dt: float) -> float:
        return self.advance(0.0, wall_dt=wall_dt)

    def sleep(self, dt: float) -> None:
        if dt > 0.0:
            self.advance(dt)


@dataclass
class _RestoreTask:
    due_mono: float
    transient_seq: int
    clear_only: bool
    restore_text: str
    restore_is_fallback_plain: bool
    saved_fallback_id: int
    restore_has_markers: bool


class StatefulSimulatedPlatform:
    """Stateful Windows/macOS/Linux platform simulator with 5-field fallback_id & 1.2s restore."""

    def __init__(
        self,
        *,
        platform_kind: str = "windows",
        clock: _VirtualClock | None = None,
        initial_fg: ForegroundWindow | None = None,
        shim_instance_id: int = 1,
    ) -> None:
        self._deferred_platform_kind = platform_kind
        self.clipboard_paste_settle_sec: float = (
            WIN_CLIP_RESTORE_DELAY_SEC if platform_kind in ("windows", "wsl") else 0.0
        )
        self._clock = clock or _VirtualClock()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self.shim_instance_id = shim_instance_id
        self.fg: ForegroundWindow = initial_fg or ForegroundWindow()

        # Clipboard & 5-field native fallback_id state (mirrors ClipboardGuard.cs/.swift)
        self.clip_seq: int = 100
        self.clip_text: str = ""
        self.clip_has_hidden_markers: bool = False
        self.clip_is_transient: bool = False
        self.current_fallback_id: int = 0
        self.current_fallback_seq: int = 0
        self.saved_fallback_id: int = 0
        self._consumed_ring: deque[int] = deque(maxlen=8)
        self._pending_restore: _RestoreTask | None = None

        # Input state
        self.key_down_count: int = 10
        self.key_count_available: bool = True
        self.paste_shortcut_seq: int = 0
        self.mouse_buttons_down: bool = False
        self.modifiers_down: bool = False
        self.recording: bool = False

        # Fault injection & observability
        self.deliver_fault: str = ""  # "", "unrestorable_snapshot", "input_held", "key_activity", "paste_shortcut_activity", "send_input_partial"
        self.consumed_faults: list[str] = []
        self.clear_clip_raises: bool = False
        self.probe_count: int = 0
        self.completed_pasted_count: int = 0
        self.deliver_calls: list[dict] = []
        self.pasted_by_target: list[tuple[str, str, str]] = []  # (channel, title_or_surface, text)
        self.clear_clip_calls: list[tuple[int, bool]] = []
        self.hud_calls: list[tuple[str, str]] = []
        self.beeps: list[str] = []
        self._deliver_hook = None
        self._clock.add_listener(self._on_clock_tick)

    def _on_clock_tick(self, now_mono: float) -> None:
        with self._lock:
            self._tick_restore_locked(now_mono)
            self._cond.notify_all()

    def _tick_restore_locked(self, now_mono: float) -> None:
        rt = self._pending_restore
        if rt is None or now_mono < rt.due_mono:
            return
        self._pending_restore = None
        # Only restore/clear if user hasn't overwritten clipboard during the 1.2s transient window
        if self.clip_seq != rt.transient_seq:
            self.saved_fallback_id = 0
            return
        self.clip_seq += 1
        self.clip_is_transient = False
        if rt.clear_only:
            self.clip_text = ""
            self.clip_has_hidden_markers = False
            self.current_fallback_id = 0
            self.current_fallback_seq = 0
            self.saved_fallback_id = 0
        elif rt.restore_is_fallback_plain and rt.saved_fallback_id > 0:
            # Pure-text restore with zero hidden markers + continuous logical fallback_id rebinding!
            self.clip_text = rt.restore_text
            self.clip_has_hidden_markers = False
            self.current_fallback_id = rt.saved_fallback_id
            self.current_fallback_seq = self.clip_seq
            self.saved_fallback_id = 0
        else:
            self.clip_text = rt.restore_text
            self.clip_has_hidden_markers = rt.restore_has_markers
            self.current_fallback_id = 0
            self.current_fallback_seq = 0
            self.saved_fallback_id = 0

    def set_fg(self, win: ForegroundWindow) -> None:
        with self._lock:
            self.fg = win
            self._cond.notify_all()

    def user_copy(self, text: str) -> int:
        with self._lock:
            self._tick_restore_locked(self._clock.mono())
            self.clip_seq += 1
            self.clip_text = text
            self.clip_is_transient = False
            self.clip_has_hidden_markers = False
            self.current_fallback_id = 0
            self.current_fallback_seq = 0
            self.saved_fallback_id = 0
            self._cond.notify_all()
            return self.clip_seq

    def physical_paste_shortcut(self) -> tuple[bool, int]:
        """Simulate physical Ctrl+V / Cmd+V press; returns (consumed_fallback, consumed_id)."""
        with self._lock:
            self._tick_restore_locked(self._clock.mono())
            self.key_down_count += 1
            self.paste_shortcut_seq += 1
            if self.current_fallback_id > 0 and self.clip_seq == self.current_fallback_seq:
                cid = self.current_fallback_id
                if cid not in self._consumed_ring:
                    self._consumed_ring.append(cid)
                self.current_fallback_id = 0
                self.current_fallback_seq = 0
                self._cond.notify_all()
                return True, cid
            self._cond.notify_all()
            return False, 0

    def physical_keydown(self, count: int = 1) -> None:
        with self._lock:
            self.key_down_count += count
            self._cond.notify_all()

    def _write_persistent_fallback_locked(self, text: str) -> tuple[int, tuple[int, ...]]:
        self._tick_restore_locked(self._clock.mono())
        self.clip_seq += 1
        self.clip_text = text
        self.clip_is_transient = False
        self.clip_has_hidden_markers = False
        self._pending_restore = None
        self.saved_fallback_id = 0
        self.current_fallback_id = self.clip_seq
        self.current_fallback_seq = self.clip_seq
        return self.clip_seq, tuple(self._consumed_ring)

    def _begin_transient_paste_locked(
        self, text: str, *, clear_after_paste_if_fallback_id: int = 0
    ) -> None:
        now = self._clock.mono()
        self._tick_restore_locked(now)
        hit_clear = (
            clear_after_paste_if_fallback_id > 0
            and self.current_fallback_id == clear_after_paste_if_fallback_id
            and self.clip_seq == self.current_fallback_seq
        )
        if hit_clear:
            clear_only = True
            prev_text = ""
            prev_fb_plain = False
            saved_fb = 0
            prev_markers = False
        else:
            clear_only = False
            prev_text = self.clip_text
            if self.current_fallback_id > 0 and self.clip_seq == self.current_fallback_seq:
                prev_fb_plain = True
                saved_fb = self.current_fallback_id
                prev_markers = False
            else:
                prev_fb_plain = False
                saved_fb = 0
                prev_markers = self.clip_has_hidden_markers

        # Clear active binding during transient paste overlay
        self.current_fallback_id = 0
        self.current_fallback_seq = 0
        self.saved_fallback_id = saved_fb
        self.clip_seq += 1
        self.clip_text = text
        self.clip_is_transient = True
        self.clip_has_hidden_markers = True  # transient privacy markers only
        self._pending_restore = _RestoreTask(
            due_mono=now + WIN_CLIP_RESTORE_DELAY_SEC,
            transient_seq=self.clip_seq,
            clear_only=clear_only,
            restore_text=prev_text,
            restore_is_fallback_plain=prev_fb_plain,
            saved_fallback_id=saved_fb,
            restore_has_markers=prev_markers,
        )

    def note_deferred_paste_completed(self) -> None:
        with self._lock:
            self.completed_pasted_count += 1
            self._cond.notify_all()

    def wait_for_pasted_count(self, expected: int, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self.completed_pasted_count < expected or len(self.pasted_by_target) < expected:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._cond.wait(timeout=rem)
            return True

    def wait_for_probes(self, min_count: int, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while self.probe_count < min_count:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._cond.wait(timeout=rem)
            return True

    # ---- Platform interface used by VoiceInputDaemon ----

    def is_shim_ok(self) -> bool:
        return True

    def start_recording(self, runtime_dir: Path, **kw) -> None:
        del runtime_dir, kw
        self.recording = True

    def stop_recording(self, **kw) -> tuple[bytes, str]:
        del kw
        self.recording = False
        return b"", "sim"

    def cancel_recording(self) -> None:
        self.recording = False

    def beep(self, kind: str) -> None:
        self.beeps.append(kind)

    def hud(self, state: str, text: str = "", duration_ms: int = 0, **kw) -> None:
        del duration_ms, kw
        self.hud_calls.append((state, text))

    def get_foreground_window(self, **kw) -> ForegroundWindow:
        del kw
        with self._lock:
            return self.fg

    def capture_lightweight_origin(self, **kw) -> ForegroundWindow:
        return self.get_foreground_window(**kw)

    def _same_origin_matches_fg_locked(self, origin: ForegroundWindow | None) -> bool:
        if origin is None or origin.origin_drifted:
            return False
        cur = self.fg
        if self._deferred_platform_kind in ("windows", "wsl"):
            if cur.hwnd != origin.hwnd or cur.pid != origin.pid:
                return False
            if origin.process.lower() != cur.process.lower():
                return False
            # Terminal multi-tab check via anchor
            o_key = windows_deferred_target_key(origin)
            if o_key is not None:
                return extract_windows_title_anchor(cur.title) == (o_key[4], o_key[5])
            return cur.title == origin.title
        if self._deferred_platform_kind == "macos":
            if origin.surface_id and not origin.tmux_pane:
                return cur.bundle_id == origin.bundle_id and cur.hwnd == origin.hwnd and cur.surface_id == origin.surface_id
            if origin.tmux_pane:
                return cur.bundle_id == origin.bundle_id and cur.hwnd == origin.hwnd and cur.tmux_pane == origin.tmux_pane
            return cur.bundle_id == origin.bundle_id and cur.hwnd == origin.hwnd
        return cur.hwnd == origin.hwnd and cur.title == origin.title

    def deliver_text(
        self,
        text: str,
        seq_id: int,
        target_hwnd: int = 0,
        *,
        origin_window: ForegroundWindow | None = None,
        suppress_beep=False,
        is_cancelled=None,
        before_clipboard_write=None,
        before_commit=None,
        same_window_verifier=None,
        clipboard_only: bool = False,
    ) -> PasteOutcome:
        del target_hwnd, suppress_beep, same_window_verifier
        if is_cancelled and is_cancelled():
            return PasteOutcome(False, False, "cancelled", "")
        if before_clipboard_write is not None:
            before_clipboard_write()
        if before_commit is not None and not before_commit():
            return PasteOutcome(False, False, "cancelled", "")

        with self._lock:
            self.deliver_calls.append(
                {
                    "seq_id": seq_id,
                    "text": text,
                    "origin_title": origin_window.title if origin_window else "",
                    "clipboard_only": clipboard_only,
                }
            )
            if clipboard_only or not self._same_origin_matches_fg_locked(origin_window):
                fb_seq, consumed = self._write_persistent_fallback_locked(text)
                reason = "clipboard_only" if clipboard_only else "focus_changed"
                sid = self.shim_instance_id if self._deferred_platform_kind != "linux" else 0
                self._cond.notify_all()
                return PasteOutcome(
                    False,
                    True,
                    reason,
                    self.fg.process,
                    used_clipboard_paste=False,
                    clipboard_seq=fb_seq if sid > 0 else None,
                    shim_instance_id=sid,
                    paste_shortcut_seq=self.paste_shortcut_seq if sid > 0 else None,
                    consumed_fallback_ids=consumed if sid > 0 else (),
                )

            # Live direct paste into matching foreground window
            used_clip = self._deferred_platform_kind in ("windows", "wsl")
            if used_clip:
                self._begin_transient_paste_locked(text, clear_after_paste_if_fallback_id=0)
            target_id = (origin_window.surface_id or origin_window.title) if origin_window else self.fg.title
            self.pasted_by_target.append(("live", target_id, text))
            self.completed_pasted_count += 1
            self._cond.notify_all()
            return PasteOutcome(True, used_clip, "ok", self.fg.process, used_clipboard_paste=used_clip)

    def clear_clip_if_fallback_id(self, fallback_id: int, *, shim_instance_id: int = 0) -> bool:
        if self.clear_clip_raises:
            raise RuntimeError("simulated clear_clip RPC error")
        with self._lock:
            self._tick_restore_locked(self._clock.mono())
            if (
                fallback_id > 0
                and (shim_instance_id <= 0 or shim_instance_id == self.shim_instance_id)
                and self.current_fallback_id == fallback_id
                and self.clip_seq == self.current_fallback_seq
            ):
                self.clip_seq += 1
                self.clip_text = ""
                self.clip_has_hidden_markers = False
                self.current_fallback_id = 0
                self.current_fallback_seq = 0
                self.clear_clip_calls.append((fallback_id, True))
                self._cond.notify_all()
                return True
            self.clear_clip_calls.append((fallback_id, False))
            return False

    def deferred_paste_probe(self, shim_instance_id: int, **kw) -> DeferredProbeResult | None:
        with self._lock:
            self._tick_restore_locked(self._clock.mono())
            self.probe_count += 1
            self._cond.notify_all()
            if shim_instance_id != self.shim_instance_id:
                return None
            if self._deferred_platform_kind == "macos":
                want_hwnd = int(kw.get("want_title_for_hwnd") or 0)
                want_hwnds = tuple(
                    int(h) for h in (kw.get("want_title_for_hwnds") or ()) if int(h) > 0
                )
                title_requested = (want_hwnd > 0 and want_hwnd == self.fg.hwnd) or (
                    self.fg.hwnd in want_hwnds
                )
                probe_title = self.fg.title if title_requested else ""
            elif self._deferred_platform_kind in ("windows", "wsl"):
                want_hwnds = tuple(int(h) for h in (kw.get("want_hwnds") or ()) if int(h) > 0)
                probe_title = (
                    self.fg.title if (not want_hwnds or self.fg.hwnd in want_hwnds) else ""
                )
            else:
                probe_title = self.fg.title
            return DeferredProbeResult(
                bundle_id=self.fg.bundle_id,
                app_pid=self.fg.pid,
                hwnd=self.fg.hwnd,
                title=probe_title,
                clipboard_seq=self.clip_seq,
                mouse_buttons_down=self.mouse_buttons_down,
                modifiers_down=self.modifiers_down,
                key_down_count=self.key_down_count if self.key_count_available else None,
                key_count_available=self.key_count_available,
                paste_shortcut_seq=self.paste_shortcut_seq,
                app_instances=self.fg.app_instances or 1,
                process=self.fg.process,
                current_fallback_id=self.current_fallback_id,
                consumed_fallback_ids=tuple(self._consumed_ring),
                restore_pending=self._pending_restore is not None,
            )

    def deferred_paste_deliver(
        self,
        text: str,
        origin_win: ForegroundWindow,
        *,
        seq_id: int,
        expected_fallback_id: int = 0,
        shim_instance_id: int = 0,
        expected_key_down_count: int | None = None,
        expected_paste_shortcut_seq: int | None = None,
        pre_commit_check=None,
        on_consumed_fallback_ids=None,
        **kw,
    ) -> tuple[str, bool]:
        del kw
        if self._deliver_hook is not None:
            self._deliver_hook(seq_id, text, origin_win)
        if pre_commit_check is not None and not pre_commit_check():
            return "aborted", False

        consumed_snap: tuple[int, ...] = ()
        paste_shortcut_hit = False
        with self._lock:
            self._tick_restore_locked(self._clock.mono())
            if shim_instance_id != self.shim_instance_id:
                return "aborted", False
            if self.deliver_fault:
                fault = self.deliver_fault
                self.deliver_fault = ""
                self.consumed_faults.append(fault)
                if fault == "paste_shortcut_activity":
                    consumed_snap = tuple(self._consumed_ring)
                    paste_shortcut_hit = True
                elif fault in (
                    "unrestorable_snapshot",
                    "input_held",
                    "key_activity",
                    "focus_changed",
                    "hotkey_held",
                    "clipboard_open_failed",
                    "paste_deadline_exceeded",
                    "send_input_failed",
                    "clipboard_changed",
                ):
                    return "retry_later", False
                else:
                    return "aborted", False
            if not paste_shortcut_hit:
                if expected_key_down_count is not None and self.key_down_count != expected_key_down_count:
                    return "retry_later", False
                if expected_paste_shortcut_seq is not None and self.paste_shortcut_seq != expected_paste_shortcut_seq:
                    consumed_snap = tuple(self._consumed_ring)
                    paste_shortcut_hit = True
            if not paste_shortcut_hit:
                if not self._same_origin_matches_fg_locked(origin_win):
                    return "retry_later" if self._deferred_platform_kind in ("windows", "wsl") else "wrong_target", False

                if self._deferred_platform_kind in ("windows", "wsl"):
                    self._begin_transient_paste_locked(
                        text, clear_after_paste_if_fallback_id=expected_fallback_id
                    )
                    self.pasted_by_target.append(("deferred_ch2", origin_win.title, text))
                    return "pasted", True

                # macOS Channel 1: zero-clipboard direct delivery + best-effort conditional clear
                target_id = origin_win.tmux_pane or origin_win.surface_id or origin_win.title
                self.pasted_by_target.append(("deferred_ch1", target_id, text))

        if paste_shortcut_hit:
            if consumed_snap and on_consumed_fallback_ids is not None:
                on_consumed_fallback_ids(consumed_snap)
            if expected_fallback_id > 0 and expected_fallback_id in consumed_snap:
                return "aborted", False
            return "retry_later", False

        if expected_fallback_id > 0:
            try:
                self.clear_clip_if_fallback_id(
                    expected_fallback_id, shim_instance_id=shim_instance_id
                )
            except Exception:
                pass
        return "pasted", False

    def close(self, deadline=None) -> None:
        del deadline


# ---------------------------------------------------------------------------
# Helpers & fixtures
# ---------------------------------------------------------------------------


class _StubAsr(BaseAsrProvider):
    provider_name = "stub"

    def __init__(self) -> None:
        pass

    def transcribe(self, wav_bytes: bytes, **kwargs) -> AsrResult:
        del wav_bytes, kwargs
        return AsrResult(text="stub", provider="stub", model="m1")


def _wt_win(
    title: str,
    *,
    hwnd: int = 5001,
    pid: int = 9001,
    process: str = "WindowsTerminal.exe",
    origin_drifted: bool = False,
) -> ForegroundWindow:
    return ForegroundWindow(
        hwnd=hwnd,
        process=process,
        title=title,
        pid=pid,
        origin_drifted=origin_drifted,
    )


def _gui_win_windows(title: str = "GitHub - Chrome", *, hwnd: int = 7777, pid: int = 4444) -> ForegroundWindow:
    return ForegroundWindow(hwnd=hwnd, process="chrome.exe", title=title, pid=pid)


def _ghostty_win(
    *,
    hwnd: int = 101,
    title: str = "codex [#aaaa1111]",
    raw_ax_title: str = "codex [#aaaa1111]",
    surface_id: str = "surf-A",
    tmux_socket: str = "",
    tmux_pane: str = "",
) -> ForegroundWindow:
    return ForegroundWindow(
        hwnd=hwnd,
        process="Ghostty",
        title=title,
        raw_ax_title=raw_ax_title,
        bundle_id="com.mitchellh.ghostty",
        surface_id=surface_id,
        tty="/dev/ttys001",
        tmux_socket=tmux_socket,
        tmux_pane=tmux_pane,
        app_instances=1,
    )


def _make_daemon(
    tmpdir: str,
    plat: StatefulSimulatedPlatform,
    *,
    timeout_sec: int = 300,
    clock: _VirtualClock | None = None,
    settle_sec: float = 0.0,
) -> VoiceInputDaemon:
    cfg = Config(delivery=DeliveryConfig(deferred_paste_timeout_sec=timeout_sec))
    cfg.refiner.provider = "off"
    cfg.ui.language = "zh"
    clk = clock or plat._clock
    d = VoiceInputDaemon(
        cfg,
        env={"HOME": tmpdir},
        runtime_dir=Path(tmpdir) / "rt",
        platform=plat,
        asr_provider=_StubAsr(),
        refiner=NoopRefiner(),
        clock_fn=clk.mono,
        sleep_fn=clk.sleep,
    )
    d._deferred_paste._wall_clock_fn = clk.wall
    d._deferred_paste._poll_interval_sec = 0.008
    d._deferred_paste._settle_sec = settle_sec
    d._deferred_paste._input_release_step_sec = 0.005
    d._deferred_paste._input_release_max_sec = 0.02
    orig_on_pasted_after = d._deferred_paste._on_pasted_after

    def _wrapped_on_pasted_after(seq_id: int, origin_win: ForegroundWindow) -> None:
        if orig_on_pasted_after is not None:
            orig_on_pasted_after(seq_id, origin_win)
        plat.note_deferred_paste_completed()

    d._deferred_paste._on_pasted_after = _wrapped_on_pasted_after
    clk.add_listener(lambda _now: d._deferred_paste.wake())
    return d


class _ConcreteTestWinShim(WinShimPlatformBase):
    """Minimal concrete WinShimPlatformBase subclass for offline Channel 2 contract testing."""

    def _resolve_powershell_exe(self) -> str | None:
        return None


class _FakeShimProc:
    def __init__(self, instance_id: int) -> None:
        self._shim_instance_id = instance_id
        self.stdin = object()

    def poll(self):
        return None


class _FakeShimWriter:
    def __init__(self, proc: _FakeShimProc, *, is_open: bool = True) -> None:
        self.proc = proc
        self.is_open = is_open


def _attach_fake_win_shim(plat: WinShimPlatformBase, *, instance_id: int = 7) -> _FakeShimWriter:
    proc = _FakeShimProc(instance_id)
    writer = _FakeShimWriter(proc, is_open=True)
    with plat._shim_lock:
        plat._shim = proc  # type: ignore[assignment]
        plat._spawned_shim = proc  # type: ignore[assignment]
        plat._spawned_ready = True
        plat._shim_caps = {"deferred_paste", "paste_clip"}
        plat._shim_writer = writer  # type: ignore[assignment]
    return writer


# ---------------------------------------------------------------------------
# Journey 1: Classic A -> B -> A & disabled-mode zero-concat guarantee
# ---------------------------------------------------------------------------


class TestJourney01ClassicABAConcurrent(unittest.TestCase):
    def test_classic_a_to_b_to_a_zero_concat_and_1200ms_residual_clear(self) -> None:
        """WT Codex tab A -> switch to agy tab B -> B pastes directly -> A enqueues -> return A auto-pastes & clears at 1.2s."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_b = _wt_win("agy [#bbbb2222]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_a)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                # 1) User records A in Codex tab, switches to agy tab B while A is refining
                plat.set_fg(win_b)

                # 2) User dictates B in agy tab -> direct paste into B (zero A contamination!)
                d.seq_id = 2
                task_b = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_b)
                out_b = d._deliver_for_utterance(task_b, "utterance B for agy", win_b)
                self.assertTrue(out_b.pasted)
                self.assertFalse(task_b.deferred_armed)
                self.assertEqual(plat.pasted_by_target, [("live", win_b.title, "utterance B for agy")])

                # 3) A finishes refining while user is still on B -> focus_changed -> clean single fallback "utterance A"
                task_a = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a)
                out_a = d._deliver_for_utterance(task_a, "utterance A for codex", win_a)
                self.assertFalse(out_a.pasted)
                self.assertTrue(out_a.clipboard)
                self.assertEqual(out_a.reason, "focus_changed")
                self.assertTrue(task_a.deferred_armed)
                # Clipboard has ONLY clean single A (zero "A\n\nB", zero hidden markers!)
                self.assertEqual(plat.clip_text, "utterance A for codex")
                self.assertFalse(plat.clip_has_hidden_markers)
                self.assertEqual(plat.current_fallback_id, out_a.clipboard_seq)
                self.assertEqual(d._deferred_paste.pending_count(), 1)

                # 4) User switches back to Codex tab A -> mailbox auto-delivers A via Channel 2
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(2, timeout=3.0))
                self.assertEqual(
                    plat.pasted_by_target[1],
                    ("deferred_ch2", win_a.title, "utterance A for codex"),
                )
                self.assertFalse(d._deferred_paste.is_armed())

                # 5) 1199ms after paste: transient clipboard still holds A & restore_pending=True
                clock.advance(1.199)
                self.assertEqual(plat.clip_text, "utterance A for codex")
                self.assertIsNotNone(plat._pending_restore)

                # 6) At 1200ms: ClearOnly fires and residual clipboard is cleanly emptied!
                clock.advance(0.002)
                self.assertEqual(plat.clip_text, "")
                self.assertIsNone(plat._pending_restore)
                self.assertEqual(plat.current_fallback_id, 0)
            finally:
                d.close()

    def test_disabled_mode_zero_thread_zero_probe_zero_cross_window_concat(self) -> None:
        """deferred_paste_timeout_sec=0 spawns zero worker threads, zero probes, and never concatenates A\\n\\nB."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_b = _wt_win("agy [#bbbb2222]")
        win_c = _wt_win("bash [#cccc3333]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_c)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=0, clock=clock)
            try:
                t_a = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a)
                t_b = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_b)
                d._deliver_for_utterance(t_a, "text A", win_a)
                d._deliver_for_utterance(t_b, "text B", win_b)
                self.assertFalse(t_a.deferred_armed)
                self.assertFalse(t_b.deferred_armed)
                self.assertFalse(d._deferred_paste.has_worker_thread())
                self.assertEqual(plat.probe_count, 0)
                # Clipboard holds ONLY the latest clean single text (zero "text A\n\ntext B")
                self.assertEqual(plat.clip_text, "text B")
                self.assertNotIn("\n\n", plat.clip_text)
            finally:
                d.close()


# ---------------------------------------------------------------------------
# Journey 2: Multi-hop restore 102->104->106, 4-slot/4-item/8-global LRU, dual-clock TTL
# ---------------------------------------------------------------------------


class TestJourney02MultiHopRestoreLRUAndDualClockTTL(unittest.TestCase):
    def test_multi_hop_1200ms_restore_rebinds_fallback_id_102_104_106(self) -> None:
        """A(101) -> C(102) -> A borrows clip (restores C pure text 104, id=102) -> B borrows clip (106, id=102) -> C auto-pastes & clears."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_b = _wt_win("agy [#bbbb2222]")
        win_c = _wt_win("claude [#cccc3333]")
        win_other = _wt_win("other [#dddd4444]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_other)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                # A enqueues (fallback_id=101), then C enqueues (fallback_id=102, overwrites clipboard)
                out_a = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "payload A",
                    win_a,
                )
                out_c = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_c),
                    "payload C",
                    win_c,
                )
                self.assertEqual(out_a.clipboard_seq, 101)
                self.assertEqual(out_c.clipboard_seq, 102)
                self.assertEqual(plat.current_fallback_id, 102)

                # Switch to A -> A borrows clipboard (does NOT clear C!)
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[0], ("deferred_ch2", win_a.title, "payload A"))
                # Advance 1.2s -> C restored as PURE TEXT with zero hidden markers, seq=104, logical ID STILL 102!
                clock.advance(1.201)
                self.assertEqual(plat.clip_text, "payload C")
                self.assertFalse(plat.clip_has_hidden_markers)
                self.assertEqual(plat.clip_seq, 104)
                self.assertEqual(plat.current_fallback_id, 102)
                self.assertEqual(plat.current_fallback_seq, 104)

                # Switch to B -> B live-pastes -> borrows clipboard again
                plat.set_fg(win_b)
                out_b = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=3, raw_wav=b"", audio_source="winmm", origin_win=win_b),
                    "payload B",
                    win_b,
                )
                self.assertTrue(out_b.pasted)
                clock.advance(1.201)
                # C restored AGAIN as pure text at seq=106 while keeping logical fallback_id=102!
                self.assertEqual(plat.clip_text, "payload C")
                self.assertFalse(plat.clip_has_hidden_markers)
                self.assertEqual(plat.clip_seq, 106)
                self.assertEqual(plat.current_fallback_id, 102)
                self.assertEqual(plat.current_fallback_seq, 106)

                # Switch to C -> C auto-pastes with clear_after_paste_if_fallback_id=102 -> matches 102 -> clears at 1.2s!
                plat.set_fg(win_c)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(3, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[2], ("deferred_ch2", win_c.title, "payload C"))
                clock.advance(1.201)
                self.assertEqual(plat.clip_text, "")
                self.assertEqual(plat.current_fallback_id, 0)
            finally:
                d.close()

    def test_multi_hop_restore_followed_by_manual_ctrl_v_disarms_c(self) -> None:
        """After 102 -> 104 restore chain, manual Ctrl+V in C consumes logical ID 102 and revokes C."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_c = _wt_win("claude [#cccc3333]")
        win_other = _wt_win("other [#dddd4444]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_other)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "A",
                    win_a,
                )
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_c),
                    "C",
                    win_c,
                )
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                clock.advance(1.201)
                self.assertEqual(plat.current_fallback_id, 102)
                self.assertEqual(plat.clip_seq, 104)

                # User switches to C and manually presses Ctrl+V -> consumes logical ID 102!
                consumed, cid = plat.physical_paste_shortcut()
                self.assertTrue(consumed)
                self.assertEqual(cid, 102)
                plat.set_fg(win_c)
                d._deferred_paste.wake()
                disarm_done = threading.Event()
                # Wait until worker thread processes probe with consumed_fallback_ids=(102,)
                deadline = time.monotonic() + 3.0
                while d._deferred_paste.is_armed() and time.monotonic() < deadline:
                    d._deferred_paste.wake()
                    disarm_done.wait(0.01)
                self.assertFalse(d._deferred_paste.is_armed())
                # C was NOT double-pasted!
                self.assertEqual(len(plat.pasted_by_target), 1)
            finally:
                d.close()

    def test_capacity_4_slots_4_per_slot_8_global_lru_and_inflight_protection(self) -> None:
        """Enforce MAX_TARGETS=4, MAX_ITEMS_PER_TARGET=4, MAX_TOTAL_ITEMS=8; skip inflight; log reason=evicted without text."""
        clock = _VirtualClock()
        logs: list[str] = []
        in_deliver = threading.Event()
        release_deliver = threading.Event()
        win_away = _wt_win("away [#99999999]")
        targets = [_wt_win(f"codex [#0000000{i}]") for i in range(1, 6)]

        def _probe(sid, **kw):
            del sid, kw
            return DeferredProbeResult(
                app_pid=win_away.pid,
                hwnd=win_away.hwnd,
                process=win_away.process,
                title=win_away.title,
                key_down_count=1,
                key_count_available=True,
            )

        def _deliver(txt, origin_win, **kw):
            del txt, origin_win, kw
            in_deliver.set()
            release_deliver.wait(timeout=3.0)
            return "pasted", True

        mb = PendingDeliveryMailbox(
            platform_kind="windows",
            deliver_lock=threading.Lock(),
            probe_fn=_probe,
            deliver_fn=_deliver,
            root_cancel_token=CancelToken(),
            log_fn=logs.append,
            clock_fn=clock.mono,
            wall_clock_fn=clock.wall,
            poll_interval_sec=60.0,
            settle_sec=0.0,
        )
        try:
            # 1) 4-target LRU: add T1..T4, then add T5 -> T1 evicted (no speech text leaked in logs)
            for idx, w in enumerate(targets[:4], start=1):
                clock.advance(1.0)
                self.assertTrue(
                    mb.enqueue(origin_win=w, text=f"SECRET_{idx}", seq_id=idx, fallback_id=100 + idx, shim_instance_id=1, timeout_sec=300)
                )
            self.assertEqual(mb.pending_count(), 4)
            clock.advance(1.0)
            self.assertTrue(
                mb.enqueue(origin_win=targets[4], text="SECRET_5", seq_id=5, fallback_id=105, shim_instance_id=1, timeout_sec=300)
            )
            self.assertEqual(mb.pending_count(), 4)
            self.assertFalse(mb.has_live_items(windows_deferred_target_key(targets[0])))
            self.assertTrue(any("seq=1, reason=evicted" in ln for ln in logs))
            self.assertFalse(any("SECRET_" in ln for ln in logs))

            # 2) Per-slot max 4 items + inflight head protection:
            #    Mark T2's head item as inflight, push 4 more items into T2 -> index 1 evicted (head preserved!)
            t2_key = windows_deferred_target_key(targets[1])
            assert t2_key is not None
            with mb._dp_lock:
                mb._inflight_key = t2_key
                mb._inflight_item = mb._slots[t2_key].items[0]
            for seq in (11, 12, 13, 14):
                clock.advance(1.0)
                self.assertTrue(
                    mb.enqueue(origin_win=targets[1], text=f"T2_{seq}", seq_id=seq, fallback_id=200 + seq, shim_instance_id=1, timeout_sec=300)
                )
            with mb._dp_lock:
                t2_seqs = [it.seq_id for it in mb._slots[t2_key].items]
                # Head (seq=2, inflight) survived; seq=11 was evicted!
                self.assertEqual(t2_seqs, [2, 12, 13, 14])
                # Also test MAX_TARGETS skips _inflight_key when evicting LRU
                mb._slots.move_to_end(t2_key, last=False)
            clock.advance(1.0)
            self.assertTrue(
                mb.enqueue(origin_win=targets[0], text="T1_new", seq_id=15, fallback_id=215, shim_instance_id=1, timeout_sec=300)
            )
            # T2 (inflight) was NOT evicted; next non-inflight LRU slot (T3, seq=3) was evicted!
            self.assertTrue(mb.has_live_items(t2_key))
            self.assertFalse(mb.has_live_items(windows_deferred_target_key(targets[2])))

            # 3) Global MAX_TOTAL_ITEMS=8 eviction removes globally oldest non-inflight item & cleans empty slot
            with mb._dp_lock:
                mb._inflight_key = None
                mb._inflight_item = None
            for seq in (20, 21, 22):
                clock.advance(1.0)
                self.assertTrue(
                    mb.enqueue(origin_win=targets[0], text=f"fill_{seq}", seq_id=seq, fallback_id=300 + seq, shim_instance_id=1, timeout_sec=300)
                )
            self.assertLessEqual(mb.pending_count(), PendingDeliveryMailbox.MAX_TOTAL_ITEMS)
            # Oldest item (seq=2) and/or seq=4 (single-item slot) evicted cleanly without leaving empty slots
            with mb._dp_lock:
                self.assertTrue(all(len(s.items) > 0 for s in mb._slots.values()))
        finally:
            release_deliver.set()
            mb.close()

    def test_real_blocking_inflight_delivery_protects_head_and_slot_during_eviction(self) -> None:
        """O4: Real worker thread blocked inside deliver_fn protects in-flight head & slot during capacity eviction."""
        clock = _VirtualClock()
        targets = [_wt_win(f"codex [#0000000{i}]", hwnd=5100 + i, pid=9100) for i in range(1, 6)]
        in_deliver = threading.Event()
        release_deliver = threading.Event()
        delivered_evt = threading.Event()
        delivered_seqs: list[int] = []
        fg = {"win": targets[0]}

        def _probe(*a, **kw):
            w = fg["win"]
            return DeferredProbeResult(
                app_pid=w.pid, hwnd=w.hwnd, process=w.process, title=w.title,
                key_down_count=1, key_count_available=True,
            )

        def _deliver(txt, origin_win, seq_id=0, **kw):
            del txt, origin_win, kw
            if seq_id == 1:
                in_deliver.set()
                release_deliver.wait(timeout=3.0)
            delivered_seqs.append(seq_id)
            return "pasted", True

        mb = PendingDeliveryMailbox(
            platform_kind="windows",
            deliver_lock=threading.Lock(),
            probe_fn=_probe,
            deliver_fn=_deliver,
            root_cancel_token=CancelToken(),
            on_pasted_after=lambda seq_id, _w: delivered_evt.set() if seq_id == 1 else None,
            clock_fn=clock.mono,
            wall_clock_fn=clock.wall,
            poll_interval_sec=0.008,
            settle_sec=0.0,
        )
        try:
            self.assertTrue(mb.enqueue(origin_win=targets[0], text="T1_head", seq_id=1, fallback_id=101, shim_instance_id=1, timeout_sec=300))
            self.assertTrue(in_deliver.wait(timeout=3.0))
            fg["win"] = _wt_win("away [#99999999]", hwnd=9999, pid=9100)
            for seq in (11, 12, 13, 14):
                clock.advance(1.0)
                self.assertTrue(mb.enqueue(origin_win=targets[0], text=f"T1_{seq}", seq_id=seq, fallback_id=200 + seq, shim_instance_id=1, timeout_sec=300))
            for idx, w in enumerate(targets[1:], start=2):
                clock.advance(1.0)
                self.assertTrue(mb.enqueue(origin_win=w, text=f"T{idx}", seq_id=20 + idx, fallback_id=300 + idx, shim_instance_id=1, timeout_sec=300))
            t1_key = windows_deferred_target_key(targets[0])
            self.assertTrue(mb.has_live_items(t1_key))
            self.assertFalse(mb.has_live_items(windows_deferred_target_key(targets[1])))
            release_deliver.set()
            self.assertTrue(delivered_evt.wait(timeout=3.0))
            self.assertEqual(delivered_seqs, [1])
        finally:
            release_deliver.set()
            mb.close()

    def test_dual_clock_ttl_monotonic_wall_jump_and_no_ttl_extension(self) -> None:
        """Both monotonic & wall-clock jumps expire items; enqueuing A2 NEVER extends A1's independent TTL."""
        clock = _VirtualClock()
        logs: list[str] = []
        win_a = _wt_win("codex [#aaaa1111]")
        win_b = _wt_win("agy [#bbbb2222]")
        mb = PendingDeliveryMailbox(
            platform_kind="windows",
            deliver_lock=threading.Lock(),
            probe_fn=lambda *a, **kw: DeferredProbeResult(
                app_pid=win_b.pid, hwnd=win_b.hwnd, process=win_b.process, title="other [#99999999]",
                key_down_count=1, key_count_available=True,
            ),
            deliver_fn=lambda *a, **kw: ("pasted", True),
            root_cancel_token=CancelToken(),
            log_fn=logs.append,
            clock_fn=clock.mono,
            wall_clock_fn=clock.wall,
            poll_interval_sec=60.0,
            settle_sec=0.0,
        )
        try:
            # A1 at t=0 (TTL=30s)
            self.assertTrue(mb.enqueue(origin_win=win_a, text="A1", seq_id=1, fallback_id=101, shim_instance_id=1, timeout_sec=30))
            # A2 at t=20s (TTL=30s -> expires at t=50s; MUST NOT renew A1's t=30s deadline!)
            clock.advance(20.0)
            self.assertTrue(mb.enqueue(origin_win=win_a, text="A2", seq_id=2, fallback_id=102, shim_instance_id=1, timeout_sec=30))
            self.assertEqual(mb.pending_count(), 2)

            # Advance 11s (t=31s): A1 expires independently while A2 stays live!
            clock.advance(11.0)
            self.assertTrue(mb.has_live_items(windows_deferred_target_key(win_a)))
            self.assertEqual(mb.pending_count(), 1)
            self.assertTrue(any("seq=1, reason=expired" in ln for ln in logs))

            # Wall-clock jump +60s (sleep/NTP jump while mono unchanged) expires A2 immediately!
            clock.jump_wall(60.0)
            self.assertFalse(mb.has_live_items(windows_deferred_target_key(win_a)))
            self.assertEqual(mb.pending_count(), 0)
            self.assertTrue(any("seq=2, reason=expired" in ln for ln in logs))
        finally:
            mb.close()


# ---------------------------------------------------------------------------
# Journey 3: Same-slot anti-line-jumping strict FIFO & consumed_fallback_ids race
# ---------------------------------------------------------------------------


class TestJourney03SameSlotAntiLineJumpFIFO(unittest.TestCase):
    def test_a2_fast_completion_never_line_jumps_a1_delivers_strict_fifo_with_settle(self) -> None:
        """A1 in slot -> return to A -> A2 finishes fast -> clipboard_only=True tails slot -> strict A1 then A2 with 1.2s settle."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_away = _wt_win("away [#99999999]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_away)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                # 1) A1 enqueues while user is away
                out1 = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "first A1",
                    win_a,
                )
                self.assertFalse(out1.pasted)
                self.assertTrue(d._deferred_paste.has_live_items(windows_deferred_target_key(win_a)))

                # 2) User switches back to A while recording A2 (paused -> A1 stays in slot)
                with d._lock:
                    d._recording_active = True
                plat.set_fg(win_a)

                # 3) A2 finishes ultra-fast before A1 is delivered -> daemon detects same_slot_queued=True!
                out2 = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "second A2",
                    win_a,
                )
                # A2 MUST NOT line-jump paste ahead of A1; must use clipboard_only=True & single clean text!
                self.assertFalse(out2.pasted)
                self.assertEqual(out2.reason, "clipboard_only")
                self.assertTrue(plat.deliver_calls[-1]["clipboard_only"])
                self.assertEqual(plat.clip_text, "second A2")
                self.assertNotIn("\n\n", plat.clip_text)
                self.assertEqual(d._deferred_paste.pending_count(), 2)

                # 4) Recording stops -> mailbox unpauses and delivers A1 first!
                with d._lock:
                    d._recording_active = False
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[0], ("deferred_ch2", win_a.title, "first A1"))

                # 5) Before 1.2s settle elapses, A2 yields (clipboard_busy_until + restore_pending)!
                clock.advance(0.6)
                self.assertEqual(len(plat.pasted_by_target), 1)
                self.assertEqual(d._deferred_paste.pending_count(), 1)

                # 6) After 1.2s settle, A2 auto-delivers strictly second!
                clock.advance(0.605)
                self.assertTrue(plat.wait_for_pasted_count(2, timeout=3.0))
                self.assertEqual(
                    [txt for _, _, txt in plat.pasted_by_target],
                    ["first A1", "second A2"],
                )
                # After final 1.2s clear, clipboard is empty (A2 matched clear_after_paste_if_fallback_id)
                clock.advance(1.201)
                self.assertEqual(plat.clip_text, "")
            finally:
                d.close()

    def test_a2_reply_piggybacks_a1_consumed_fallback_id_revokes_a1_delivers_only_a2(self) -> None:
        """Race: user manually pasted A1 just before A2 writes clipboard_only -> A1 revoked, ONLY A2 delivered."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_away = _wt_win("away [#99999999]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_away)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                # Pause delivery while setting up race
                with d._lock:
                    d._recording_active = True
                out1 = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "first A1",
                    win_a,
                )
                self.assertEqual(out1.clipboard_seq, 101)

                # User physically presses Ctrl+V (consumes A1=101) right before A2 finishes
                consumed, cid = plat.physical_paste_shortcut()
                self.assertTrue(consumed)
                self.assertEqual(cid, 101)

                # A2 finishes while A1 still appears live in mailbox -> clipboard_only reply carries consumed=(101,)
                out2 = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "second A2",
                    win_a,
                )
                self.assertIn(101, out2.consumed_fallback_ids)
                # Daemon immediately called note_consumed_fallback_ids -> A1 revoked, ONLY A2 remains!
                self.assertEqual(d._deferred_paste.pending_count(), 1)

                # Unpause and switch to A -> ONLY A2 is delivered!
                with d._lock:
                    d._recording_active = False
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertEqual([txt for _, _, txt in plat.pasted_by_target], ["second A2"])
            finally:
                d.close()

    def test_manual_paste_a2_or_targeted_cancel_a1_preserves_other_segment(self) -> None:
        """Manual paste of A2 revokes ONLY A2 (A1 stays); cancel(seq_id=A1) cancels ONLY A1 (A2 stays)."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_away = _wt_win("away [#99999999]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_away)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                # Case 1: A1 (101) & A2 (102) queued; user manually pastes A2 -> ONLY A2 revoked, A1 delivers!
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "seg A1",
                    win_a,
                )
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "seg A2",
                    win_a,
                )
                self.assertEqual(d._deferred_paste.pending_count(), 2)
                consumed, cid = plat.physical_paste_shortcut()
                self.assertTrue(consumed and cid == 102)
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertEqual([txt for _, _, txt in plat.pasted_by_target], ["seg A1"])
                self.assertFalse(d._deferred_paste.is_armed())

                # Case 2: A3 & A4 queued; targeted cancel(seq_id=3) cancels ONLY A3 -> A4 delivers!
                clock.advance(1.205)
                plat.set_fg(win_away)
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=3, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "seg A3",
                    win_a,
                )
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=4, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "seg A4",
                    win_a,
                )
                resp = d._exec_cancel_on_lane(seq_id=3)
                self.assertTrue(resp.get("ok") and resp.get("cancelled_deferred"))
                self.assertEqual(d._deferred_paste.pending_count(), 1)
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(2, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[1][2], "seg A4")
            finally:
                d.close()


# ---------------------------------------------------------------------------
# Journey 4: Physical manual paste attribution & user-copy / poll-window races
# ---------------------------------------------------------------------------


class TestJourney04ManualPasteAttributionAndUserCopyProtection(unittest.TestCase):
    def test_manual_paste_b_revokes_only_b_preserves_a(self) -> None:
        """A(101) & B(102) armed -> physical Ctrl+V consumes 102 (B) -> A stays armed & delivers on return."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_b = _wt_win("agy [#bbbb2222]")
        win_away = _wt_win("other [#99999999]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_away)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "slot A text",
                    win_a,
                )
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_b),
                    "slot B text",
                    win_b,
                )
                consumed, cid = plat.physical_paste_shortcut()
                self.assertTrue(consumed and cid == 102)
                # Poll processes consumed_fallback_ids=(102,) -> B revoked, A intact
                probes_before = plat.probe_count
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_probes(probes_before + 1, timeout=3.0))
                self.assertFalse(d._deferred_paste.has_live_items(windows_deferred_target_key(win_b)))
                self.assertTrue(d._deferred_paste.has_live_items(windows_deferred_target_key(win_a)))

                plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[0], ("deferred_ch2", win_a.title, "slot A text"))
            finally:
                d.close()

    def test_poll_window_races_ctrl_v_ctrl_c_ctrl_v_double_consume_and_identical_user_copy(self) -> None:
        """All 400ms poll-window races: V(A)->C(X)->V(X), C(X)->V(X), V(A)->C->V(C), and copying identical text X==A."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_b = _wt_win("agy [#bbbb2222]")
        win_c = _wt_win("claude [#cccc3333]")
        win_away = _wt_win("other [#99999999]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_away)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                # 1) Ctrl+V(A) -> Ctrl+C(X) -> Ctrl+V(X): A revoked, B preserved, X untouched!
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_b),
                    "keep B",
                    win_b,
                )
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "consume A",
                    win_a,
                )
                c1, id1 = plat.physical_paste_shortcut()  # Ctrl+V(A)
                self.assertTrue(c1 and id1 == 102)
                plat.user_copy("USER_SECRET_X")  # Ctrl+C(X)
                c2, id2 = plat.physical_paste_shortcut()  # Ctrl+V(X)
                self.assertFalse(c2 and id2 != 0)
                probes_before = plat.probe_count
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_probes(probes_before + 1, timeout=3.0))
                self.assertFalse(d._deferred_paste.has_live_items(windows_deferred_target_key(win_a)))
                self.assertTrue(d._deferred_paste.has_live_items(windows_deferred_target_key(win_b)))
                self.assertEqual(plat.clip_text, "USER_SECRET_X")

                # 2) Ctrl+C(X) -> Ctrl+V(X) while B is armed: NEVER revokes B; B delivers and restores X after 1.2s!
                plat.set_fg(win_b)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[0], ("deferred_ch2", win_b.title, "keep B"))
                clock.advance(1.201)
                self.assertEqual(plat.clip_text, "USER_SECRET_X")

                # 3) Same poll window: Ctrl+V(A2) -> C overwrites clipboard -> Ctrl+V(C): BOTH revoked!
                plat.set_fg(win_away)
                with d._lock:
                    d._recording_active = True  # pause polling inside same window
                out_a2 = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=3, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "A2",
                    win_a,
                )
                ok_a2, cid_a2 = plat.physical_paste_shortcut()
                self.assertTrue(ok_a2 and cid_a2 == out_a2.clipboard_seq)
                out_c = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=4, raw_wav=b"", audio_source="winmm", origin_win=win_c),
                    "C2",
                    win_c,
                )
                ok_c, cid_c = plat.physical_paste_shortcut()
                self.assertTrue(ok_c and cid_c == out_c.clipboard_seq)
                with d._lock:
                    d._recording_active = False
                probes_before = plat.probe_count
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_probes(probes_before + 1, timeout=3.0))
                self.assertFalse(d._deferred_paste.is_armed())

                # 4) User manually copies string X byte-identical to A3 -> NOT claimed, NOT disarmed, X restored after 1.2s!
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=5, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "identical text",
                    win_a,
                )
                plat.user_copy("identical text")  # new physical seq != current_fallback_seq
                self.assertEqual(plat.current_fallback_id, 0)
                c_ident, _ = plat.physical_paste_shortcut()
                self.assertFalse(c_ident)
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(2, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[1][2], "identical text")
                clock.advance(1.201)
                # User's own copy was restored, NOT cleared!
                self.assertEqual(plat.clip_text, "identical text")

                # 5) note_consumed_fallback_ids ignores empty/bool/non-positive values
                self.assertEqual(d._deferred_paste.note_consumed_fallback_ids([0, -1, True, False]), 0)
            finally:
                d.close()


# ---------------------------------------------------------------------------
# Journey 5: WSL2 / Windows multi-tab precise anchoring (Codex vs agy vs @devbox)
# ---------------------------------------------------------------------------


class TestJourney05WindowsMultiTabAnchoring(unittest.TestCase):
    def test_windows_terminal_codex_vs_agy_vs_remote_host_and_fail_closed_matrix(self) -> None:
        # 1) Same hwnd & pid: Codex tab vs agy tab -> distinct keys & guards
        codex_local = _wt_win("codex [#a1b2c3d4]", hwnd=5001, pid=9001)
        agy_local = _wt_win("agy [#e5f60718]", hwnd=5001, pid=9001)
        codex_remote = _wt_win("codex [#a1b2c3d4] [@devbox]", hwnd=5001, pid=9001)
        k_codex = windows_deferred_target_key(codex_local)
        k_agy = windows_deferred_target_key(agy_local)
        k_remote = windows_deferred_target_key(codex_remote)
        self.assertIsNotNone(k_codex)
        self.assertIsNotNone(k_agy)
        self.assertIsNotNone(k_remote)
        self.assertNotEqual(k_codex, k_agy)
        self.assertNotEqual(k_codex, k_remote)  # host_tag "" vs "devbox"!

        # Guards match exact host_tag & CLI identity distinction (M5)
        self.assertEqual(
            _build_win_paste_title_guards(codex_local),
            (True, {"expect_session_token": "a1b2c3d4", "expect_host_tag": "", "expect_cli": "codex"}),
        )
        self.assertEqual(
            _build_win_paste_title_guards(codex_remote),
            (True, {"expect_session_token": "a1b2c3d4", "expect_host_tag": "devbox", "expect_cli": "codex"}),
        )
        agy_same_tok = _wt_win("agy [#a1b2c3d4]", hwnd=5001, pid=9001)
        self.assertNotEqual(windows_deferred_target_key(codex_local), windows_deferred_target_key(agy_same_tok))
        self.assertEqual(
            _build_win_paste_title_guards(agy_same_tok),
            (True, {"expect_session_token": "a1b2c3d4", "expect_host_tag": "", "expect_cli": "agy"}),
        )
        # M5a: Ambiguous/malformed host tags MUST fail closed (never collapse to host_tag="" local!)
        ambig_multi = _wt_win("codex [#a1b2c3d4] [@devbox] [@prod]", hwnd=5001, pid=9001)
        ambig_bad = _wt_win("codex [#a1b2c3d4] [@bad host]", hwnd=5001, pid=9001)
        for amb in (ambig_multi, ambig_bad):
            self.assertIsNone(extract_windows_title_anchor(amb.title))
            self.assertIsNone(windows_deferred_target_key(amb))
            _, g = _build_win_paste_title_guards(amb)
            self.assertEqual(g.get("expect_host_tag"), "__ambiguous__")

        # 2) windows_probe_matches_target_key enforces pid, hwnd, process, token & host_tag
        assert k_codex is not None and k_remote is not None
        probe_codex = DeferredProbeResult(app_pid=9001, hwnd=5001, process="WindowsTerminal.exe", title="codex [#a1b2c3d4]")
        probe_agy = DeferredProbeResult(app_pid=9001, hwnd=5001, process="WindowsTerminal.exe", title="agy [#e5f60718]")
        probe_remote = DeferredProbeResult(app_pid=9001, hwnd=5001, process="WindowsTerminal.exe", title="codex [#a1b2c3d4] [@devbox]")
        probe_wrong_pid = DeferredProbeResult(app_pid=9999, hwnd=5001, process="WindowsTerminal.exe", title="codex [#a1b2c3d4]")
        probe_wrong_proc = DeferredProbeResult(app_pid=9001, hwnd=5001, process="cmd.exe", title="codex [#a1b2c3d4]")
        self.assertTrue(windows_probe_matches_target_key(probe_codex, k_codex))
        self.assertFalse(windows_probe_matches_target_key(probe_agy, k_codex))
        self.assertFalse(windows_probe_matches_target_key(probe_remote, k_codex))
        self.assertTrue(windows_probe_matches_target_key(probe_remote, k_remote))
        self.assertFalse(windows_probe_matches_target_key(probe_codex, k_remote))
        self.assertFalse(windows_probe_matches_target_key(probe_wrong_pid, k_codex))
        self.assertFalse(windows_probe_matches_target_key(probe_wrong_proc, k_codex))
        self.assertFalse(windows_probe_matches_target_key(probe_codex, ("macos_ghostty", "x")))

        # 3) Explicit Windows shell title preserves [1/2] vs [2/2] tab index & normalizes slashes
        sh1 = _wt_win(r"[1/2] PS C:\Users\dev\repo")
        sh2 = _wt_win(r"[2/2] PS C:\Users\dev\repo")
        self.assertEqual(normalize_explicit_windows_shell_title(sh1.title), "[1/2] ps c:/users/dev/repo")
        self.assertEqual(extract_windows_title_anchor(sh1.title)[0], "shell")  # type: ignore[index]
        self.assertNotEqual(windows_deferred_target_key(sh1), windows_deferred_target_key(sh2))
        self.assertEqual(_build_win_paste_title_guards(sh1), (True, {"expect_shell_title": "[1/2] ps c:/users/dev/repo"}))

        # 4) Generic terminal title strips Administrator/spinner while keeping tab indices
        t1 = _wt_win("Administrator: ⠋ [1/2] bash")
        t2 = _wt_win("[2/2] bash")
        self.assertEqual(extract_windows_title_anchor(t1.title), ("title", "[1/2] bash"))
        self.assertNotEqual(windows_deferred_target_key(t1), windows_deferred_target_key(t2))
        self.assertEqual(_build_win_paste_title_guards(t1), (True, {"expect_title": "[1/2] bash"}))

        # 5) Codex 0.180.0 bracketed blink prefixes on 85-char truncated UUID titles stay stable
        trunc_body = "Action Required | agent-voice-input | fix-grokbot-kblob-and-blink | 01a2a3b4-56"
        blink_origin = _wt_win(f"[ . ] {trunc_body}", hwnd=5002, pid=9002)
        self.assertEqual(len(blink_origin.title), 85)
        k_blink = windows_deferred_target_key(blink_origin)
        self.assertIsNotNone(k_blink)
        assert k_blink is not None
        self.assertEqual(extract_windows_title_anchor(blink_origin.title), ("title", trunc_body))
        self.assertEqual(_build_win_paste_title_guards(blink_origin), (True, {"expect_title": trunc_body}))
        for cur_t in (
            f"[ ! ] {trunc_body}",
            f"[ .. ] {trunc_body}",
            f"[ * ] {trunc_body}",
            f"[ \u00b7 ] {trunc_body}",
            f"[ \u2022 ] {trunc_body}",
            trunc_body,
        ):
            probe_blink = DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title=cur_t)
            self.assertTrue(windows_probe_matches_target_key(probe_blink, k_blink), msg=repr(cur_t))
        # Different non-blink bracket tabs/branches still reject
        probe_other_tab = DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title=f"[1/2] {trunc_body}")
        self.assertFalse(windows_probe_matches_target_key(probe_other_tab, k_blink))
        k_tmux01 = windows_deferred_target_key(_wt_win("[0:1] [ . ] proj", hwnd=5002, pid=9002))
        k_main = windows_deferred_target_key(_wt_win("[main] repo", hwnd=5002, pid=9002))
        assert k_tmux01 is not None and k_main is not None
        self.assertTrue(windows_probe_matches_target_key(DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title="[0:1] [ ! ] proj"), k_tmux01))
        self.assertFalse(windows_probe_matches_target_key(DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title="[0:2] [ ! ] proj"), k_tmux01))
        self.assertTrue(windows_probe_matches_target_key(DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title="[main] repo"), k_main))
        self.assertFalse(windows_probe_matches_target_key(DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title="[dev] repo"), k_main))
        # Compact alert tags & pure/spinner-combined blink titles must NOT collide or lose title guard
        k_alert_prod = windows_deferred_target_key(_wt_win("[!] prod", hwnd=5002, pid=9002))
        k_double_bang = windows_deferred_target_key(_wt_win("[!!] prod", hwnd=5002, pid=9002))
        k_pure_blink = windows_deferred_target_key(_wt_win("[ . ]", hwnd=5002, pid=9002))
        k_blink_spin = windows_deferred_target_key(_wt_win("[ . ] \u280b", hwnd=5002, pid=9002))
        k_blink_star = windows_deferred_target_key(_wt_win("[ ! ] *", hwnd=5002, pid=9002))
        assert k_alert_prod is not None and k_double_bang is not None and k_pure_blink is not None
        assert k_blink_spin is not None and k_blink_star is not None
        self.assertEqual(_build_win_paste_title_guards(_wt_win("[!] prod", hwnd=5002, pid=9002)), (True, {"expect_title": "[!] prod"}))
        self.assertEqual(_build_win_paste_title_guards(_wt_win("[ . ]", hwnd=5002, pid=9002)), (True, {"expect_title": "[ . ]"}))
        self.assertEqual(_build_win_paste_title_guards(_wt_win("[ . ] \u280b", hwnd=5002, pid=9002)), (True, {"expect_title": "[ . ]"}))
        self.assertEqual(_build_win_paste_title_guards(_wt_win("[ ! ] *", hwnd=5002, pid=9002)), (True, {"expect_title": "[ ! ] *"}))
        self.assertFalse(windows_probe_matches_target_key(DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title="prod"), k_alert_prod))
        self.assertFalse(windows_probe_matches_target_key(DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title="[!*] prod"), k_double_bang))
        self.assertFalse(windows_probe_matches_target_key(DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title="[2/2] other"), k_pure_blink))
        self.assertFalse(windows_probe_matches_target_key(DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title="[2/2] other"), k_blink_spin))
        self.assertFalse(windows_probe_matches_target_key(DeferredProbeResult(app_pid=9002, hwnd=5002, process="WindowsTerminal.exe", title="[2/2] other"), k_blink_star))
        # Outer NBSP / ideographic space roundtrip across parse_deferred_probe_reply & target matching
        from agent_voice_input.platform_common import parse_deferred_probe_reply
        for edge_title in ("proj\u00a0", "\u00a0proj", "proj\u3000", "\u3000proj\u3000"):
            k_edge = windows_deferred_target_key(_wt_win(edge_title, hwnd=5002, pid=9002))
            assert k_edge is not None, repr(edge_title)
            self.assertEqual(_build_win_paste_title_guards(_wt_win(edge_title, hwnd=5002, pid=9002)), (True, {"expect_title": edge_title}))
            parsed_probe = parse_deferred_probe_reply(
                {"app_pid": 9002, "hwnd": 5002, "process": "WindowsTerminal.exe", "title": edge_title}
            )
            self.assertEqual(parsed_probe.title, edge_title)
            self.assertTrue(windows_probe_matches_target_key(parsed_probe, k_edge), msg=repr(edge_title))

        # 5) Dedicated SSH client accepted; empty title / pure spinner / drifted / missing pid/hwnd / GUI fail-closed!
        ssh_win = _wt_win("dev@prod - PuTTY", process="putty.exe")
        self.assertIsNotNone(windows_deferred_target_key(ssh_win))
        for bad in (
            _wt_win(""),
            _wt_win("   "),
            _wt_win("⠋"),
            _wt_win("codex [#a1b2c3d4]", origin_drifted=True),
            _wt_win("codex [#a1b2c3d4]", hwnd=0),
            _wt_win("codex [#a1b2c3d4]", pid=0),
            _gui_win_windows("Chrome"),
        ):
            self.assertIsNone(windows_deferred_target_key(bad), msg=f"should reject {bad!r}")
        self.assertEqual(_build_win_paste_title_guards(None), (False, {}))
        self.assertEqual(_build_win_paste_title_guards(_wt_win("")), (True, {}))
        self.assertEqual(_build_win_paste_title_guards(_gui_win_windows("Chrome")), (False, {}))

        # 6) End-to-end: armed for Codex tab -> sitting on adjacent agy tab NEVER pastes -> switch to Codex pastes once!
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=agy_local)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=codex_local),
                    "only for codex",
                    codex_local,
                )
                probes_before = plat.probe_count
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_probes(probes_before + 2, timeout=3.0))
                # Adjacent agy tab received ZERO pastes; remote devbox tab also receives ZERO pastes!
                self.assertEqual(plat.pasted_by_target, [])
                plat.set_fg(codex_remote)
                probes_before = plat.probe_count
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_probes(probes_before + 2, timeout=3.0))
                self.assertEqual(plat.pasted_by_target, [])

                # Finally return to local Codex tab -> pastes cleanly!
                plat.set_fg(codex_local)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[0], ("deferred_ch2", codex_local.title, "only for codex"))
            finally:
                d.close()


# ---------------------------------------------------------------------------
# Journey 6: Windows Channel 2 full contract boundaries (WinShimPlatformBase)
# ---------------------------------------------------------------------------


class TestJourney06WindowsChannel2Contract(unittest.TestCase):
    def test_win_shim_deferred_paste_probe_and_deliver_full_contract(self) -> None:
        """Directly test WinShimPlatformBase.deferred_paste_probe & deferred_paste_deliver across all branches."""
        plat = _ConcreteTestWinShim(Config(), env={}, use_wasapi=False)
        writer = _attach_fake_win_shim(plat, instance_id=7)
        win = _wt_win("codex [#a1b2c3d4] [@devbox]", hwnd=5001, pid=9001)

        # 1) deferred_paste_probe deduplicates/sorts hwnds, skips bool/<=0, parses new fields, handles None
        sent_reqs: list[dict] = []

        def _rpc_probe(payload, **kw):
            sent_reqs.append(dict(payload))
            self.assertIs(kw.get("target_writer"), writer)
            return {
                "ok": True,
                "hwnd": 5001,
                "app_pid": 9001,
                "process": "WindowsTerminal.exe",
                "title": "codex [#a1b2c3d4] [@devbox]",
                "clipboard_seq": 108,
                "key_down_count": 42,
                "key_count_available": True,
                "paste_shortcut_seq": 3,
                "current_fallback_id": 102,
                "consumed_fallback_ids": [99, 101],
                "restore_pending": True,
            }

        with mock.patch.object(plat, "_shim_rpc", side_effect=_rpc_probe):
            res = plat.deferred_paste_probe(7, want_hwnds=[5002, 5001, 5001, 0, -3, True])  # type: ignore[list-item]
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(sent_reqs[-1], {"cmd": "deferred_probe", "want_hwnds": [5001, 5002]})
        self.assertEqual(res.process, "WindowsTerminal.exe")
        self.assertEqual(res.current_fallback_id, 102)
        self.assertEqual(res.consumed_fallback_ids, (99, 101))
        self.assertTrue(res.restore_pending)

        with mock.patch.object(plat, "_shim_rpc", return_value={"ok": False}):
            self.assertIsNone(plat.deferred_paste_probe(7, want_hwnds=(5001,)))
        # Wrong shim instance returns None immediately
        self.assertIsNone(plat.deferred_paste_probe(999, want_hwnds=(5001,)))

        # 2) deferred_paste_deliver happy path verifies full Channel 2 payload contract
        deliver_reqs: list[dict] = []

        def _rpc_ok(payload, **kw):
            deliver_reqs.append(dict(payload))
            self.assertIs(kw.get("target_writer"), writer)
            self.assertTrue(kw.get("raise_not_sent"))
            return {"ok": True, "pasted": True, "clipboard": True}

        with mock.patch.object(plat, "_shim_rpc", side_effect=_rpc_ok):
            st, used_clip = plat.deferred_paste_deliver(
                "hello win ch2",
                win,
                seq_id=11,
                shim_instance_id=7,
                expected_fallback_id=102,
                expected_key_down_count=42,
                expected_paste_shortcut_seq=3,
                pre_commit_check=lambda: True,
                cancel_token=CancelToken(),
            )
        self.assertEqual((st, used_clip), ("pasted", True))
        self.assertGreater(plat._last_clipboard_paste_mono, 0.0)
        req = deliver_reqs[-1]
        self.assertEqual(req["cmd"], "paste")
        self.assertTrue(req["no_fallback_write"])
        self.assertTrue(req["suppress_beep"])
        self.assertEqual(req["expect_pid"], 9001)
        self.assertEqual(req["target_hwnd"], 5001)
        self.assertEqual(req["expect_session_token"], "a1b2c3d4")
        self.assertEqual(req["expect_host_tag"], "devbox")
        self.assertEqual(req["expect_cli"], "codex")
        self.assertEqual(req["clear_after_paste_if_fallback_id"], 102)
        self.assertEqual(req["expected_key_down_count"], 42)
        self.assertEqual(req["expected_paste_shortcut_seq"], 3)
        self.assertEqual(req["deadline_ms"], 3800)

        # 2b) M10: Near-TTL native deadline stays strictly below Python RPC timeout with headroom; tiny TTL aborts with ZERO RPC
        near_reqs: list[tuple[dict, float]] = []

        def _rpc_capture(payload, **kw):
            near_reqs.append((dict(payload), float(kw["timeout_sec"])))
            return {"ok": True, "pasted": True, "clipboard": True}

        with mock.patch.object(plat, "_shim_rpc", side_effect=_rpc_capture):
            st_near, _ = plat.deferred_paste_deliver(
                "near ttl", win, seq_id=111, shim_instance_id=7, deadline=time.monotonic() + 1.0,
            )
        self.assertEqual(st_near, "pasted")
        self.assertEqual(len(near_reqs), 1)
        near_req, near_timeout = near_reqs[0]
        self.assertGreaterEqual(near_req["deadline_ms"], 200)
        self.assertLessEqual(near_req["deadline_ms"], int(near_timeout * 1000) - 250)

        with mock.patch.object(plat, "_shim_rpc") as m_rpc_ttl:
            for tiny_rem in (0.15, 0.45):
                self.assertEqual(
                    plat.deferred_paste_deliver(
                        "too late", win, seq_id=112, shim_instance_id=7, deadline=time.monotonic() + tiny_rem,
                    ),
                    ("aborted", False),
                )
            m_rpc_ttl.assert_not_called()

        # 2c) R3: Budget is computed AFTER pre_commit_check() returns so blocking pre_commit_check never inverts headroom
        from agent_voice_input import platform_win_shim as _pws_mod

        vclock_r3 = _VirtualClock(mono_start=1000.0)
        r3_reqs: list[tuple[dict, float, float]] = []

        def _rpc_r3_capture(payload, **kw):
            r3_reqs.append((dict(payload), float(kw["timeout_sec"]), float(kw["deadline"])))
            return {"ok": True, "pasted": True, "clipboard": True}

        def _slow_pre_commit_350ms() -> bool:
            vclock_r3.advance(0.35)
            return True

        with (
            mock.patch.object(_pws_mod.time, "monotonic", side_effect=vclock_r3.mono),
            mock.patch.object(plat, "_shim_rpc", side_effect=_rpc_r3_capture),
        ):
            st_r3, _ = plat.deferred_paste_deliver(
                "slow pre_commit",
                win,
                seq_id=113,
                shim_instance_id=7,
                pre_commit_check=_slow_pre_commit_350ms,
                deadline=vclock_r3.mono() + 1.0,
            )
        self.assertEqual(st_r3, "pasted")
        self.assertEqual(len(r3_reqs), 1)
        r3_req, r3_to, r3_dl = r3_reqs[0]
        self.assertIn(r3_req["deadline_ms"], (349, 350))
        self.assertAlmostEqual(r3_to, 0.65, places=6)
        self.assertAlmostEqual(r3_dl - vclock_r3.mono(), 0.65, places=6)
        self.assertGreaterEqual(r3_req["deadline_ms"], 200)
        self.assertGreaterEqual(r3_to - (r3_req["deadline_ms"] / 1000.0), 0.30)

        # If pre_commit_check() consumes enough budget that native_deadline_ms < 200ms -> aborted with ZERO RPC
        def _slow_pre_commit_550ms() -> bool:
            vclock_r3.advance(0.55)
            return True

        with (
            mock.patch.object(_pws_mod.time, "monotonic", side_effect=vclock_r3.mono),
            mock.patch.object(plat, "_shim_rpc") as m_rpc_r3_short,
        ):
            self.assertEqual(
                plat.deferred_paste_deliver(
                    "exhausted in pre_commit",
                    win,
                    seq_id=114,
                    shim_instance_id=7,
                    pre_commit_check=_slow_pre_commit_550ms,
                    deadline=vclock_r3.mono() + 1.0,
                ),
                ("aborted", False),
            )
            m_rpc_r3_short.assert_not_called()

        # 3) All retryable reasons -> ("retry_later", False), while zero-injection send_input_failed -> ("retry_backoff", False) (D2)
        for retry_reply in (
            {"ok": True, "pasted": False, "reason": "focus_changed"},
            {"ok": True, "pasted": False, "reason": "hotkey_held"},
            {"ok": True, "pasted": False, "reason": "input_held"},
            {"ok": True, "pasted": False, "reason": "key_activity"},
            {"ok": True, "pasted": False, "reason": "unrestorable_snapshot"},
            {"ok": True, "pasted": False, "reason": "clipboard_open_failed"},
            {"ok": True, "pasted": False, "reason": "paste_deadline_exceeded"},
            {"ok": True, "pasted": False, "reason": "clipboard_changed"},
        ):
            with mock.patch.object(plat, "_shim_rpc", return_value=retry_reply):
                self.assertEqual(
                    plat.deferred_paste_deliver("x", win, seq_id=12, shim_instance_id=7),
                    ("retry_later", False),
                    msg=f"expected retry_later for {retry_reply!r}",
                )
        for backoff_reply in (
            {"ok": True, "pasted": False, "reason": "send_input_failed"},
            {"ok": True, "pasted": False, "reason": "send_input_failed", "send_input_sent": 0, "send_input_expected": 4},
        ):
            with mock.patch.object(plat, "_shim_rpc", return_value=backoff_reply):
                self.assertEqual(
                    plat.deferred_paste_deliver("x", win, seq_id=12, shim_instance_id=7),
                    ("retry_backoff", False),
                    msg=f"expected retry_backoff for {backoff_reply!r}",
                )

        # M7: paste_shortcut_activity carries consumed_fallback_ids -> revokes consumed ID, retries if current item A wasn't consumed!
        seen_consumed: list[tuple[int, ...]] = []
        with mock.patch.object(
            plat, "_shim_rpc",
            return_value={"ok": True, "pasted": False, "reason": "paste_shortcut_activity", "consumed_fallback_ids": [999]},
        ):
            self.assertEqual(
                plat.deferred_paste_deliver(
                    "x", win, seq_id=12, shim_instance_id=7,
                    expected_fallback_id=102,
                    on_consumed_fallback_ids=seen_consumed.append,
                ),
                ("retry_later", False),
            )
        self.assertEqual(seen_consumed, [(999,)])

        # M7: paste_shortcut_activity when CURRENT item (102) IS in consumed_fallback_ids -> revokes and returns aborted!
        seen_consumed.clear()
        with mock.patch.object(
            plat, "_shim_rpc",
            return_value={"ok": True, "pasted": False, "reason": "paste_shortcut_activity", "consumed_fallback_ids": [102]},
        ):
            self.assertEqual(
                plat.deferred_paste_deliver(
                    "x", win, seq_id=12, shim_instance_id=7,
                    expected_fallback_id=102,
                    on_consumed_fallback_ids=seen_consumed.append,
                ),
                ("aborted", False),
            )
        self.assertEqual(seen_consumed, [(102,)])

        # 4) Non-retryable reasons: partial send arms 1.2s clipboard busy ("aborted", True) (B4); errors/lost reply -> ("aborted", False)
        for partial_reply in (
            {"ok": True, "pasted": False, "reason": "send_input_partial"},
            {"ok": True, "pasted": False, "reason": "send_input_failed", "send_input_sent": 1, "send_input_expected": 4},
        ):
            plat._last_clipboard_paste_mono = 0.0
            with mock.patch.object(plat, "_shim_rpc", return_value=partial_reply):
                self.assertEqual(
                    plat.deferred_paste_deliver("x", win, seq_id=13, shim_instance_id=7),
                    ("aborted", True),
                    msg=f"expected ('aborted', True) for {partial_reply!r}",
                )
            self.assertGreater(plat._last_clipboard_paste_mono, 0.0)
        for abort_reply in (
            {"ok": False, "error": "boom"},
            None,
        ):
            with mock.patch.object(plat, "_shim_rpc", return_value=abort_reply):
                self.assertEqual(
                    plat.deferred_paste_deliver("x", win, seq_id=13, shim_instance_id=7),
                    ("aborted", False),
                )

        # M5a / R2: Ambiguous, empty, unclosed, and trailing-unclosed host tags all fail closed with ZERO RPC
        local_key = windows_deferred_target_key(_wt_win("codex [#a1b2c3d4]"))
        remote_key = windows_deferred_target_key(_wt_win("codex [#a1b2c3d4] [@devbox]"))
        self.assertIsNotNone(local_key)
        self.assertIsNotNone(remote_key)
        assert local_key is not None and remote_key is not None
        with mock.patch.object(plat, "_shim_rpc") as m_rpc_amb:
            for bad_title in (
                "codex [#a1b2c3d4] [@devbox] [@prod]",
                "codex [#a1b2c3d4] [@bad host]",
                "codex [#a1b2c3d4] [@]",
                "codex [#a1b2c3d4] [@devbox",
                "codex [#a1b2c3d4] [@devbox] [@trunc",
            ):
                bad_win = _wt_win(bad_title)
                self.assertIsNone(windows_deferred_target_key(bad_win), msg=bad_title)
                bad_probe = DeferredProbeResult(
                    app_pid=bad_win.pid, hwnd=bad_win.hwnd, process=bad_win.process, title=bad_title,
                    key_down_count=1, key_count_available=True,
                )
                self.assertFalse(windows_probe_matches_target_key(bad_probe, local_key), msg=bad_title)
                self.assertFalse(windows_probe_matches_target_key(bad_probe, remote_key), msg=bad_title)
                self.assertEqual(
                    plat.deferred_paste_deliver("x", bad_win, seq_id=131, shim_instance_id=7),
                    ("aborted", False),
                    msg=bad_title,
                )
            m_rpc_amb.assert_not_called()

        # 5) Transport exceptions: not_sent -> retry_later; partial / cancelled / BrokenPipe / RuntimeError -> aborted
        with mock.patch.object(plat, "_shim_rpc", side_effect=_ShimWriteTimeout("t", write_status="not_sent")):
            self.assertEqual(
                plat.deferred_paste_deliver("x", win, seq_id=14, shim_instance_id=7),
                ("retry_later", False),
            )
        for exc in (
            _ShimWriteTimeout("t", write_status="partial"),
            OperationCancelled("c"),
            BrokenPipeError("eof"),
            RuntimeError("other"),
        ):
            with mock.patch.object(plat, "_shim_rpc", side_effect=exc):
                self.assertEqual(
                    plat.deferred_paste_deliver("x", win, seq_id=15, shim_instance_id=7),
                    ("aborted", False),
                )

        # 6) Pre-commit / deadline / empty text / cancelled / missing writer / empty title guards -> aborted with ZERO RPC
        tok_cancelled = CancelToken()
        tok_cancelled.cancel("user")
        with mock.patch.object(plat, "_shim_rpc") as m_rpc:
            self.assertEqual(plat.deferred_paste_deliver("", win, seq_id=16, shim_instance_id=7), ("aborted", False))
            self.assertEqual(
                plat.deferred_paste_deliver("x", win, seq_id=16, shim_instance_id=7, deadline=time.monotonic() + 0.01),
                ("aborted", False),
            )
            self.assertEqual(
                plat.deferred_paste_deliver("x", win, seq_id=16, shim_instance_id=7, cancel_token=tok_cancelled),
                ("aborted", False),
            )
            self.assertEqual(
                plat.deferred_paste_deliver("x", win, seq_id=16, shim_instance_id=7, pre_commit_check=lambda: False),
                ("aborted", False),
            )
            self.assertEqual(plat.deferred_paste_deliver("x", win, seq_id=16, shim_instance_id=999), ("aborted", False))
            self.assertEqual(
                plat.deferred_paste_deliver("x", _wt_win(""), seq_id=16, shim_instance_id=7),
                ("aborted", False),
            )
            m_rpc.assert_not_called()

    def test_channel2_retry_later_busy_yield_lock_busy_and_paste_shortcut_abort(self) -> None:
        """Mailbox honors unrestorable_snapshot/input_held/key_activity retry_later, _deliver_lock busy, 1.2s busy yield, and paste_shortcut abort."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_away = _wt_win("other [#99999999]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_away)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "retry then paste",
                    win_a,
                )
                # 1) Hold _deliver_lock -> mailbox skips without disarming!
                #    M11: Arm deliver_fault BEFORE releasing _deliver_lock so fault consumption is deterministic!
                with d._deliver_lock:
                    plat.set_fg(win_a)
                    probes_before = plat.probe_count
                    d._deferred_paste.wake()
                    self.assertTrue(plat.wait_for_probes(probes_before + 2, timeout=3.0))
                    self.assertTrue(d._deferred_paste.is_armed())
                    self.assertEqual(plat.pasted_by_target, [])
                    plat.deliver_fault = "unrestorable_snapshot"

                # 2) Injected unrestorable_snapshot turns into retry_later (slot preserved!) then succeeds on next cycle!
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertIn("unrestorable_snapshot", plat.consumed_faults)
                self.assertEqual(plat.pasted_by_target[0][2], "retry then paste")
                # Channel 2 delivery advanced daemon._clipboard_busy_until by 1.2s!
                self.assertAlmostEqual(d._get_clipboard_busy_until(), clock.mono() + WIN_CLIP_RESTORE_DELAY_SEC, places=3)

                # 2b) M8: clipboard_open_failed also retries cleanly and recovers!
                clock.advance(1.25)
                plat.set_fg(win_away)
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=20, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "retry after open fail",
                    win_a,
                )
                with d._deliver_lock:
                    plat.deliver_fault = "clipboard_open_failed"
                    plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(2, timeout=3.0))
                self.assertIn("clipboard_open_failed", plat.consumed_faults)
                self.assertEqual(plat.pasted_by_target[1][2], "retry after open fail")

                # 3) Arm seq=2 while clipboard_busy_until is active -> mailbox deterministically observes busy & yields!
                plat.set_fg(win_away)
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "yields for 1.2s",
                    win_a,
                )
                with d._lock:
                    d._clipboard_busy_until = clock.mono() + 1.2
                probes_before = plat.probe_count
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                # Wait until worker thread actually probes win_a while busy_rem == 1.2 > 0
                self.assertTrue(plat.wait_for_probes(probes_before + 1, timeout=3.0))
                self.assertEqual(len(plat.pasted_by_target), 2)
                self.assertTrue(d._deferred_paste.is_armed())
                clock.advance(0.5)
                self.assertEqual(len(plat.pasted_by_target), 2)
                # Advance past 1.2s -> immediately wakes and delivers!
                clock.advance(0.75)
                self.assertTrue(plat.wait_for_pasted_count(3, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[2][2], "yields for 1.2s")

                # 3b) Also verify enqueue refuses item whose own fallback_id is already in consumed_fallback_ids
                self.assertFalse(
                    d._deferred_paste.enqueue(
                        origin_win=win_a,
                        text="already consumed",
                        seq_id=99,
                        fallback_id=777,
                        shim_instance_id=1,
                        timeout_sec=300,
                        consumed_fallback_ids=(777,),
                    )
                )

                # 4) M7 / R4: Trigger physical_paste_shortcut INSIDE _deliver_hook (strictly after probes pass)
                #    so deliver_fault="paste_shortcut_activity" really runs and revokes ONLY slot B while keeping A!
                win_b = _wt_win("agy [#bbbb2222]")
                key_b = windows_deferred_target_key(win_b)
                self.assertIsNotNone(key_b)
                clock.advance(1.25)
                plat.set_fg(win_away)
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=3, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "slot A survives B manual paste",
                    win_a,
                )
                out_b = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=4, raw_wav=b"", audio_source="winmm", origin_win=win_b),
                    "slot B manually pasted",
                    win_b,
                )
                self.assertIsNotNone(out_b.clipboard_seq)
                b_alive_at_deliver_entry: list[bool] = []

                def _hook_paste_other_b(hook_seq: int, _txt: str, _win: ForegroundWindow) -> None:
                    if hook_seq == 3:
                        b_alive_at_deliver_entry.append(d._deferred_paste.has_live_items(key_b))
                        plat._deliver_hook = None
                        plat.physical_paste_shortcut()
                        plat.deliver_fault = "paste_shortcut_activity"

                plat._deliver_hook = _hook_paste_other_b
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(4, timeout=3.0))
                self.assertEqual(b_alive_at_deliver_entry, [True])
                self.assertEqual(plat.consumed_faults.count("paste_shortcut_activity"), 1)
                self.assertEqual(plat.deliver_fault, "")
                self.assertEqual(plat.pasted_by_target[3][2], "slot A survives B manual paste")
                self.assertFalse(d._deferred_paste.has_live_items(key_b))
                self.assertEqual(d._deferred_paste.pending_count(), 0)

                # 4b) M7 / R4: Trigger physical_paste_shortcut INSIDE _deliver_hook for CURRENT slot A itself
                #     -> deliver_fault="paste_shortcut_activity" really runs, revokes A, and aborts without retry!
                disarm_evt = threading.Event()
                orig_log = d._deferred_paste._log_fn

                def _watch_log(msg: str) -> None:
                    if orig_log is not None:
                        orig_log(msg)
                    if "seq=5" in msg and "disarmed" in msg and "reason=paste_shortcut" in msg:
                        disarm_evt.set()

                d._deferred_paste._log_fn = _watch_log
                clock.advance(1.25)
                plat.set_fg(win_away)
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=5, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "self manually pasted",
                    win_a,
                )
                self_hook_fired = threading.Event()

                def _hook_paste_self_a(hook_seq: int, _txt: str, _win: ForegroundWindow) -> None:
                    if hook_seq == 5:
                        plat._deliver_hook = None
                        plat.physical_paste_shortcut()
                        plat.deliver_fault = "paste_shortcut_activity"
                        self_hook_fired.set()

                plat._deliver_hook = _hook_paste_self_a
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                self.assertTrue(self_hook_fired.wait(timeout=3.0))
                self.assertTrue(disarm_evt.wait(timeout=3.0))
                self.assertEqual(plat.consumed_faults.count("paste_shortcut_activity"), 2)
                self.assertEqual(plat.deliver_fault, "")
                self.assertFalse(d._deferred_paste.is_armed())
                self.assertEqual(len(plat.pasted_by_target), 4)
            finally:
                d.close()

    def test_r1_same_slot_a1_a2_zero_injection_failures_preserve_a1_fifo_order(self) -> None:
        """R1: Same-slot A1/A2 hitting zero-injection send_input_failed or pre-inject clipboard_changed preserves A1 and delivers A1 -> A2; send_input_partial aborts A1."""
        win_a = _wt_win("codex [#aaaa1111]")
        for first_fault_reply, expected_pasted, expected_attempts in (
            (
                {"ok": True, "pasted": False, "reason": "send_input_failed", "send_input_sent": 0, "send_input_expected": 4},
                ["A1", "A2"],
                ["A1", "A1", "A2"],
            ),
            (
                {"ok": True, "pasted": False, "reason": "clipboard_changed"},
                ["A1", "A2"],
                ["A1", "A1", "A2"],
            ),
            (
                {"ok": True, "pasted": False, "reason": "send_input_partial", "send_input_sent": 2, "send_input_expected": 4},
                ["A2"],
                ["A1", "A2"],
            ),
        ):
            with self.subTest(reason=first_fault_reply["reason"]):
                plat = _ConcreteTestWinShim(Config(), env={}, use_wasapi=False)
                _attach_fake_win_shim(plat, instance_id=7)

                attempted: list[str] = []
                pasted: list[str] = []
                done_evt = threading.Event()
                injected_once = [False]

                def _rpc_side_effect(payload: dict, **_kw: object) -> dict:
                    txt = str(payload.get("text") or "")
                    attempted.append(txt)
                    if not injected_once[0] and txt == "A1":
                        injected_once[0] = True
                        return dict(first_fault_reply)
                    pasted.append(txt)
                    if len(pasted) >= len(expected_pasted):
                        done_evt.set()
                    return {"ok": True, "pasted": True, "clipboard": True}

                mb = PendingDeliveryMailbox(
                    platform_kind="windows",
                    deliver_lock=threading.Lock(),
                    probe_fn=lambda _sid, **_kw: DeferredProbeResult(
                        app_pid=win_a.pid,
                        hwnd=win_a.hwnd,
                        process=win_a.process,
                        title=win_a.title,
                        key_down_count=5,
                        key_count_available=True,
                    ),
                    deliver_fn=plat.deferred_paste_deliver,
                    root_cancel_token=CancelToken(),
                    poll_interval_sec=0.005,
                    settle_sec=0.0,
                    send_input_backoff_sec=0.01,
                )
                try:
                    with mock.patch.object(plat, "_shim_rpc", side_effect=_rpc_side_effect):
                        self.assertTrue(
                            mb.enqueue(origin_win=win_a, text="A1", seq_id=1, fallback_id=101, shim_instance_id=7, timeout_sec=60)
                        )
                        self.assertTrue(
                            mb.enqueue(origin_win=win_a, text="A2", seq_id=2, fallback_id=102, shim_instance_id=7, timeout_sec=60)
                        )
                        mb.wake()
                        self.assertTrue(done_evt.wait(timeout=3.0))
                        # Wait briefly for mailbox to pop the final delivered item
                        dl = time.monotonic() + 2.0
                        while mb.pending_count() > 0 and time.monotonic() < dl:
                            time.sleep(0.005)
                    self.assertEqual(pasted, expected_pasted)
                    self.assertEqual(attempted, expected_attempts)
                    self.assertEqual(mb.pending_count(), 0)
                finally:
                    mb.close()


# ---------------------------------------------------------------------------
# Journey 7: macOS Channel 1 zero-clipboard direct delivery & multi-slot selection
# ---------------------------------------------------------------------------


class TestJourney07MacOSChannel1ZeroClipboardDirect(unittest.TestCase):
    def test_macos_ghostty_and_tmux_direct_delivery_with_conditional_clear_and_best_effort(self) -> None:
        """Channel 1 delivers even after C overwrote clipboard, conditionally clears matching fallback_id, and swallows clear errors."""
        win_g = _ghostty_win(hwnd=101, title="codex [#aaaa1111]", raw_ax_title="codex [#aaaa1111]", surface_id="surf-A")
        win_t = _ghostty_win(
            hwnd=202, title="tmux-work", raw_ax_title="tmux-work", surface_id="",
            tmux_socket="/tmp/tmux-501/default", tmux_pane="%5",
        )
        win_safari = ForegroundWindow(hwnd=900, process="Safari", bundle_id="com.apple.Safari", title="Docs")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="macos", clock=clock, initial_fg=win_safari)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                # 1) Ghostty A enqueues (fallback_id=101); then user copies X -> clipboard belongs to X, NOT A!
                out_a = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="mic", origin_win=win_g),
                    "ghostty zero clip",
                    win_g,
                )
                self.assertEqual(out_a.clipboard_seq, 101)
                plat.user_copy("KEEP_MY_CLIPBOARD")

                # Return to Ghostty -> Channel 1 STILL delivers (no clipboard_seq lock!) and leaves user's X untouched!
                plat.set_fg(win_g)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[0], ("deferred_ch1", "surf-A", "ghostty zero clip"))
                self.assertEqual(plat.clip_text, "KEEP_MY_CLIPBOARD")
                self.assertEqual(plat.clear_clip_calls[-1], (101, False))
                # Channel 1 does NOT advance _clipboard_busy_until!
                self.assertLess(d._get_clipboard_busy_until(), 0.0)

                # 2) tmux pane B enqueues and clipboard STILL belongs to B -> Channel 1 clears clipboard on success!
                plat.set_fg(win_safari)
                out_t = d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="mic", origin_win=win_t),
                    "tmux zero clip",
                    win_t,
                )
                self.assertEqual(plat.current_fallback_id, out_t.clipboard_seq)
                plat.set_fg(win_t)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(2, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[1], ("deferred_ch1", "%5", "tmux zero clip"))
                self.assertEqual(plat.clip_text, "")
                self.assertEqual(plat.clear_clip_calls[-1], (out_t.clipboard_seq, True))

                # 3) Best-effort clear failure NEVER causes re-paste or failure!
                plat.set_fg(win_safari)
                plat.clear_clip_raises = True
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=3, raw_wav=b"", audio_source="mic", origin_win=win_g),
                    "clear error swallowed",
                    win_g,
                )
                plat.set_fg(win_g)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(3, timeout=3.0))
                self.assertFalse(d._deferred_paste.is_armed())
            finally:
                d.close()

    def test_real_macos_platform_calls_clear_clip_if_fallback_id_after_ghostty_and_tmux_direct(self) -> None:
        """Real MacOSPlatform.deferred_paste_direct calls clear_clip_if_fallback_id best-effort on both Ghostty & tmux."""
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td))
            try:
                g_win = _ghostty_win()
                t_win = _ghostty_win(
                    hwnd=202, title="tmux", raw_ax_title="tmux", surface_id="",
                    tmux_socket="/tmp/tmux-501/default", tmux_pane="%3",
                )
                g_probe = DeferredProbeResult(
                    bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=999,  # changed clipboard still allowed!
                    key_down_count=5, key_count_available=True, app_instances=1,
                )
                with (
                    mock.patch.object(plat, "_query_ghostty_terminal_ex", return_value=("ok_front", ("surf-A", "codex [#aaaa1111]", "/dev/ttys001", "/tmp", 1))),
                    mock.patch.object(plat, "deferred_paste_probe", return_value=g_probe),
                    mock.patch.object(plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "ok\n", "")),
                    mock.patch.object(plat, "clear_clip_if_fallback_id", return_value=True) as m_clear,
                ):
                    res = plat.deferred_paste_deliver(
                        "hi ghostty", g_win, seq_id=1, expected_fallback_id=77,
                        shim_instance_id=4, expected_key_down_count=5,
                    )
                self.assertEqual(res, ("pasted", False))
                m_clear.assert_called_once()
                self.assertEqual(m_clear.call_args.args[0], 77)

                t_probe = DeferredProbeResult(
                    bundle_id="com.mitchellh.ghostty", hwnd=202, clipboard_seq=888,
                    key_down_count=6, key_count_available=True, app_instances=1,
                )
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=t_win),
                    mock.patch.object(plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")),
                    mock.patch.object(plat, "deferred_paste_probe", return_value=t_probe),
                    mock.patch.object(plat, "_invoke_tmux_buffer_delivery", return_value=TmuxBufferDeliveryResult("ok")),
                    mock.patch.object(plat, "clear_clip_if_fallback_id", side_effect=RuntimeError("ignore")) as m_clear_t,
                ):
                    res_t = plat.deferred_paste_deliver(
                        "hi tmux", t_win, seq_id=2, expected_fallback_id=88,
                        shim_instance_id=4, expected_key_down_count=6,
                    )
                self.assertEqual(res_t, ("pasted", False))
                m_clear_t.assert_called_once()
            finally:
                plat.close()

    def test_macos_multi_slot_same_ghostty_window_selection_by_token_title_and_fallback(self) -> None:
        """_select_macos_slot_for_probe picks at most 1 matching slot on same hwnd by token, title, or fallback."""
        s1 = _ghostty_win(hwnd=101, title="codex [#1111aaaa]", raw_ax_title="tab-one", surface_id="surf-1")
        s2 = _ghostty_win(hwnd=101, title="agy [#2222bbbb]", raw_ax_title="tab-two", surface_id="surf-2")
        s3 = _ghostty_win(hwnd=101, title="zsh-alpha", raw_ax_title="zsh-alpha", surface_id="surf-3")
        s4 = _ghostty_win(hwnd=101, title="zsh-beta", raw_ax_title="zsh-beta", surface_id="surf-4")
        mb = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=lambda *a, **kw: DeferredProbeResult(
                bundle_id="com.apple.Safari", hwnd=0, key_down_count=1, key_count_available=True
            ),
            deliver_fn=lambda *a, **kw: ("pasted", False),
            root_cancel_token=CancelToken(),
            poll_interval_sec=60.0,
        )
        try:
            for idx, w in enumerate((s1, s2, s3, s4), start=1):
                self.assertTrue(mb.enqueue(origin_win=w, text=f"t{idx}", seq_id=idx, fallback_id=idx, shim_instance_id=1, timeout_sec=60))
            with mb._dp_lock:
                snap = [(k, s.items[0], s.mode, s.away_title) for k, s in mb._slots.items()]
            k1 = build_deferred_target_key(s1, platform_kind="macos")
            k2 = build_deferred_target_key(s2, platform_kind="macos")
            k4 = build_deferred_target_key(s4, platform_kind="macos")

            # Match by session token
            p_tok = DeferredProbeResult(bundle_id="com.mitchellh.ghostty", hwnd=101, title="agy [#2222bbbb]")
            self.assertEqual(mb._select_macos_slot_for_probe(p_tok, snap), k2)
            # Match by normalized title
            p_title = DeferredProbeResult(bundle_id="com.mitchellh.ghostty", hwnd=101, title="zsh-beta")
            self.assertEqual(mb._select_macos_slot_for_probe(p_title, snap), k4)
            # Fallback to first ready slot when title does not match any
            p_other = DeferredProbeResult(bundle_id="com.mitchellh.ghostty", hwnd=101, title="unrecognized-tab")
            self.assertEqual(mb._select_macos_slot_for_probe(p_other, snap), k1)
        finally:
            mb.close()


# ---------------------------------------------------------------------------
# Journey 8: Three-tier layered cancel(seq_id=None)
# ---------------------------------------------------------------------------


class TestJourney08ThreeTierLayeredCancel(unittest.TestCase):
    def test_three_tier_cancel_recording_then_pipeline_then_idle_clears_mailbox(self) -> None:
        """Tier 1 (recording) -> cancels rec only; Tier 2 (pipeline) -> cancels task only; Tier 3 (idle) -> clears mailbox."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_b = _wt_win("agy [#bbbb2222]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_b)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                # Arm A in mailbox
                d.seq_id = 1
                d._deliver_for_utterance(
                    _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a),
                    "pending A",
                    win_a,
                )
                self.assertTrue(d._deferred_paste.is_armed())

                # Tier 1: Recording active in B -> cancel(seq_id=None, from_hold_cancel=True) cancels ONLY B recording!
                res_start = d._exec_trigger_on_lane("ptt_start", win_b, from_hotkey=False, arrival_ts=clock.mono())
                self.assertTrue(res_start.get("ok"))
                rec_seq = d._recording_seq_id
                resp_t1 = d._exec_cancel_on_lane(seq_id=None, from_hold_cancel=True)
                self.assertTrue(resp_t1.get("ok"))
                self.assertEqual(resp_t1.get("cancelled_recording"), rec_seq)
                self.assertTrue(d._deferred_paste.is_armed(), "Tier 1 recording cancel MUST NOT kill mailbox A!")

                # Tier 2: Not recording, active pipeline task B -> cancel(seq_id=None) cancels ONLY task B!
                d.seq_id += 1
                task_b = _QueuedUtterance(seq_id=d.seq_id, raw_wav=b"", audio_source="winmm", origin_win=win_b)
                task_b.stage = "refining"
                task_b.claimed = True
                with d._commit_cv:
                    d._pipeline_tasks.append(task_b)
                    d._recompute_state_locked()
                resp_t2 = d._exec_cancel_on_lane(seq_id=None)
                self.assertTrue(resp_t2.get("ok"))
                self.assertEqual(resp_t2.get("cancelled_ids"), [task_b.seq_id])
                self.assertTrue(d._deferred_paste.is_armed(), "Tier 2 pipeline cancel MUST NOT kill mailbox A!")

                # only_inflight=True in idle state MUST NOT clear mailbox A
                resp_only = d._exec_cancel_on_lane(seq_id=None, only_inflight=True)
                self.assertFalse(resp_only.get("ok"))
                self.assertEqual(resp_only.get("ignored"), "not_inflight")
                self.assertTrue(d._deferred_paste.is_armed())

                # Tier 3: Truly idle -> cancel(seq_id=None) clears mailbox A & returns cancelled_deferred=True!
                resp_t3 = d._exec_cancel_on_lane(seq_id=None)
                self.assertTrue(resp_t3.get("ok"))
                self.assertTrue(resp_t3.get("cancelled_deferred"))
                self.assertFalse(d._deferred_paste.is_armed())
            finally:
                d.close()


# ---------------------------------------------------------------------------
# Journey 9: Lock screen, sleep/wake, shim disconnect/restart, invalidate_through & resilience
# ---------------------------------------------------------------------------


class TestJourney09GlobalInvalidationAndFaultResilience(unittest.TestCase):
    def test_session_inactive_power_resume_shim_disconnect_and_invalidate_through_fence(self) -> None:
        """Each global clear empties mailbox and sets invalid_through_seq fence: <=seq rejected, >seq accepted."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_away = _wt_win("other [#99999999]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_away)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                cur_seq = 10
                for event_name in ("session_inactive", "power_resume", "shim_disconnected"):
                    cur_seq += 1
                    d.seq_id = cur_seq
                    t = _QueuedUtterance(seq_id=cur_seq, raw_wav=b"", audio_source="winmm", origin_win=win_a)
                    d._deliver_for_utterance(t, f"before {event_name}", win_a)
                    self.assertTrue(t.deferred_armed)
                    self.assertTrue(d._deferred_paste.is_armed())

                    if event_name == "shim_disconnected":
                        d._on_platform_event({"event": "shim_disconnected", "_shim_instance_id": 1}, wait=True)
                    else:
                        d._on_platform_event({"event": event_name}, wait=True)
                    self.assertFalse(d._deferred_paste.is_armed())

                    # Late stale utterance with seq_id <= cur_seq MUST be rejected!
                    t_late = _QueuedUtterance(seq_id=cur_seq, raw_wav=b"", audio_source="winmm", origin_win=win_a)
                    d._deliver_for_utterance(t_late, "stale late", win_a)
                    self.assertFalse(t_late.deferred_armed)
                    self.assertFalse(d._deferred_paste.is_armed())

                    # Fresh utterance with seq_id > cur_seq MUST enqueue normally!
                    cur_seq += 1
                    d.seq_id = cur_seq
                    t_new = _QueuedUtterance(seq_id=cur_seq, raw_wav=b"", audio_source="winmm", origin_win=win_a)
                    d._deliver_for_utterance(t_new, f"fresh after {event_name}", win_a)
                    self.assertTrue(t_new.deferred_armed)
                    self.assertTrue(d._deferred_paste.is_armed())
                    d._deferred_paste.cancel_matching(cur_seq, reason="cleanup")

                # Shim restart (new shim_instance_id=2 with same fallback_id=101) evicts old shim_id=1 item!
                cur_seq += 1
                d.seq_id = cur_seq
                t_old_shim = _QueuedUtterance(seq_id=cur_seq, raw_wav=b"", audio_source="winmm", origin_win=win_a)
                d._deliver_for_utterance(t_old_shim, "old shim item", win_a)
                self.assertEqual(d._deferred_paste.pending_count(), 1)
                plat.shim_instance_id = 2
                plat.clip_seq = 100
                cur_seq += 1
                d.seq_id = cur_seq
                t_new_shim = _QueuedUtterance(seq_id=cur_seq, raw_wav=b"", audio_source="winmm", origin_win=_wt_win("agy [#bbbb2222]"))
                d._deliver_for_utterance(t_new_shim, "new shim item", t_new_shim.origin_win)
                self.assertFalse(d._deferred_paste.has_live_items(windows_deferred_target_key(win_a)))
                self.assertTrue(d._deferred_paste.has_live_items(windows_deferred_target_key(t_new_shim.origin_win)))
            finally:
                d.close()

    def test_mailbox_callback_and_probe_fault_resilience(self) -> None:
        """Mailbox safely handles probe_fn/deliver_fn/callback exceptions, key_count_unavailable, and close()."""
        win_a = _wt_win("codex [#aaaa1111]")
        logs: list[str] = []
        disarm_evt = threading.Event()
        deliver_done = threading.Event()

        def _log(msg: str) -> None:
            logs.append(msg)
            if "deferred_paste disarmed" in msg:
                disarm_evt.set()
            if "deferred_paste delivered" in msg:
                deliver_done.set()

        # 1) probe_fn raising -> probe_failed disarm
        mb1 = PendingDeliveryMailbox(
            platform_kind="windows",
            deliver_lock=threading.Lock(),
            probe_fn=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("probe boom")),
            deliver_fn=lambda *a, **kw: ("pasted", True),
            root_cancel_token=CancelToken(),
            is_paused_fn=lambda: (_ for _ in ()).throw(RuntimeError("pause boom")),
            clipboard_busy_until_fn=lambda: (_ for _ in ()).throw(RuntimeError("busy boom")),
            log_fn=_log,
            poll_interval_sec=0.005,
            settle_sec=0.0,
        )
        try:
            self.assertTrue(mb1.enqueue(origin_win=win_a, text="x", seq_id=1, fallback_id=10, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(disarm_evt.wait(timeout=3.0))
            self.assertFalse(mb1.is_armed())
            self.assertTrue(any("reason=probe_failed" in ln for ln in logs))
            # _filter_items_locked with absent only_key & _pop_head_locked mismatch are safe no-ops
            mb1._disarm_where(lambda _it: True, "noop", only_key=("win_term", 0, 0, "x", "title", "none"))
            with mb1._dp_lock:
                self.assertFalse(mb1._pop_head_locked(("win_term", 0, 0, "x", "title", "none"), None))  # type: ignore[arg-type]
        finally:
            mb1.close()

        # 2) key_count_available=False -> key_count_unavailable disarm
        disarm_evt.clear()
        logs.clear()
        mb2 = PendingDeliveryMailbox(
            platform_kind="windows",
            deliver_lock=threading.Lock(),
            probe_fn=lambda *a, **kw: DeferredProbeResult(
                app_pid=win_a.pid, hwnd=win_a.hwnd, process=win_a.process, title=win_a.title,
                key_down_count=None, key_count_available=False,
            ),
            deliver_fn=lambda *a, **kw: ("pasted", True),
            root_cancel_token=CancelToken(),
            log_fn=_log,
            poll_interval_sec=0.005,
            settle_sec=0.0,
        )
        try:
            self.assertTrue(mb2.enqueue(origin_win=win_a, text="x", seq_id=2, fallback_id=11, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(disarm_evt.wait(timeout=3.0))
            self.assertTrue(any("reason=key_count_unavailable" in ln for ln in logs))
        finally:
            mb2.close()

        # 3) deliver_fn raising -> aborted disarm; on_pasted_locked / on_pasted_after exceptions swallowed
        disarm_evt.clear()
        logs.clear()
        mb3 = PendingDeliveryMailbox(
            platform_kind="windows",
            deliver_lock=threading.Lock(),
            probe_fn=lambda *a, **kw: DeferredProbeResult(
                app_pid=win_a.pid, hwnd=win_a.hwnd, process=win_a.process, title=win_a.title,
                key_down_count=3, key_count_available=True,
            ),
            deliver_fn=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("deliver crash")),
            root_cancel_token=CancelToken(),
            log_fn=_log,
            poll_interval_sec=0.005,
            settle_sec=0.0,
        )
        try:
            self.assertTrue(mb3.enqueue(origin_win=win_a, text="x", seq_id=3, fallback_id=12, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(disarm_evt.wait(timeout=3.0))
            self.assertTrue(any("reason=aborted" in ln for ln in logs))
        finally:
            mb3.close()

        deliver_done.clear()
        mb4 = PendingDeliveryMailbox(
            platform_kind="windows",
            deliver_lock=threading.Lock(),
            probe_fn=lambda *a, **kw: DeferredProbeResult(
                app_pid=win_a.pid, hwnd=win_a.hwnd, process=win_a.process, title=win_a.title,
                key_down_count=3, key_count_available=True,
            ),
            deliver_fn=lambda *a, **kw: ("pasted", True),
            root_cancel_token=CancelToken(),
            on_pasted_locked=lambda _u: (_ for _ in ()).throw(RuntimeError("locked hook boom")),
            on_pasted_after=lambda _s, _w: (_ for _ in ()).throw(RuntimeError("after hook boom")),
            log_fn=_log,
            poll_interval_sec=0.005,
            settle_sec=0.0,
        )
        try:
            self.assertTrue(mb4.enqueue(origin_win=win_a, text="ok", seq_id=4, fallback_id=13, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(deliver_done.wait(timeout=3.0))
            self.assertFalse(mb4.is_armed())
        finally:
            mb4.close()
        # Enqueue after close() is rejected
        self.assertFalse(mb4.enqueue(origin_win=win_a, text="after close", seq_id=5, fallback_id=14, shim_instance_id=1, timeout_sec=60))


# ---------------------------------------------------------------------------
# Journey 10: Ordinary GUI & Linux honest boundary (zero auto-defer, zero A\n\nB concat)
# ---------------------------------------------------------------------------


class TestJourney10OrdinaryGUIAndLinuxHonestBoundary(unittest.TestCase):
    def test_windows_ordinary_gui_never_enqueues_and_is_preserved_by_terminal_borrow(self) -> None:
        """Chrome fallback writes single clean text (never enqueues); Terminal A auto-paste restores Chrome text after 1.2s."""
        win_term = _wt_win("codex [#aaaa1111]")
        win_chrome = _gui_win_windows("PR #42 - Google Chrome")
        win_notepad = _gui_win_windows("notes.txt - Notepad", hwnd=8888, pid=5555)
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_notepad)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                self.assertIsNone(build_deferred_target_key(win_chrome, platform_kind="windows"))
                self.assertFalse(d._deferred_paste.has_live_items(None))

                # Terminal A enqueues
                t_term = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_term)
                d._deliver_for_utterance(t_term, "terminal A", win_term)
                self.assertTrue(t_term.deferred_armed)

                # Chrome focus-changed fallback writes ONLY clean single text (NO "terminal A\n\nchrome text"!) and does NOT arm
                t_gui = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_chrome)
                out_gui = d._deliver_for_utterance(t_gui, "chrome comment", win_chrome)
                self.assertFalse(out_gui.pasted)
                self.assertTrue(out_gui.clipboard)
                self.assertFalse(t_gui.deferred_armed)
                self.assertEqual(plat.clip_text, "chrome comment")
                self.assertNotIn("\n\n", plat.clip_text)
                self.assertEqual(d._deferred_paste.pending_count(), 1)

                # Switch back to Terminal A -> A pastes & 1.2s later restores Chrome fallback text intact!
                plat.set_fg(win_term)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertEqual(plat.pasted_by_target[0][2], "terminal A")
                clock.advance(1.201)
                self.assertEqual(plat.clip_text, "chrome comment")
                self.assertFalse(plat.clip_has_hidden_markers)
            finally:
                d.close()

    def test_macos_gui_and_linux_honest_boundary_zero_worker_zero_concat(self) -> None:
        """macOS GUI & Linux never start deferred auto-paste; Linux leaves only latest single clean clipboard text."""
        self.assertIsNone(
            build_deferred_target_key(
                ForegroundWindow(hwnd=1, process="Safari", bundle_id="com.apple.Safari", title="Docs"),
                platform_kind="macos",
            )
        )
        win_linux_a = ForegroundWindow(hwnd=10, process="kitty", title="codex [#aaaa1111]", tmux_pane="%1", tmux_socket="/tmp/s")
        win_linux_b = ForegroundWindow(hwnd=20, process="kitty", title="agy [#bbbb2222]")
        win_linux_c = ForegroundWindow(hwnd=30, process="firefox", title="Browser")
        self.assertIsNone(build_deferred_target_key(win_linux_a, platform_kind="linux"))

        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="linux", clock=clock, initial_fg=win_linux_c)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                t1 = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="pulse", origin_win=win_linux_a)
                t2 = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="pulse", origin_win=win_linux_b)
                d._deliver_for_utterance(t1, "linux A", win_linux_a)
                d._deliver_for_utterance(t2, "linux B", win_linux_b)
                self.assertFalse(t1.deferred_armed)
                self.assertFalse(t2.deferred_armed)
                self.assertFalse(d._deferred_paste.has_worker_thread())
                self.assertEqual(plat.probe_count, 0)
                # Clipboard has ONLY latest single clean text (zero "linux A\n\nlinux B"!)
                self.assertEqual(plat.clip_text, "linux B")
                self.assertNotIn("\n\n", plat.clip_text)
            finally:
                d.close()


# ---------------------------------------------------------------------------
# Journey 11: Healthcheck seam regressions (B1, B2, B3, B4, D2)
# ---------------------------------------------------------------------------


class TestJourney11HealthcheckSeamRegressions(unittest.TestCase):
    def test_b1_generic_bare_shell_titles_rejected_while_codex_project_and_indexed_accepted(self) -> None:
        """B1: Generic bare-shell titles fall back to regular clipboard; Codex/project/[#token]/[1/2] still enqueue."""
        for bare_title in (
            "Windows PowerShell",
            "Administrator: Windows PowerShell",
            "powershell",
            "PowerShell 7",
            "pwsh",
            "pwsh.exe",
            "Command Prompt",
            "cmd",
            "cmd.exe",
            "命令提示符",
            "bash",
            "Administrator: ⠋ bash",
            "zsh",
            "fish",
            "sh",
            "Ubuntu",
            "Ubuntu-22.04",
            "Ubuntu-24.04",
            "Ubuntu 24.04 LTS",
            "Debian",
            "WSL",
            "Windows Terminal",
            "Terminal",
            "mintty",
            "Git Bash",
            "MINGW64",
            "conhost.exe",
        ):
            self.assertIsNone(extract_windows_title_anchor(bare_title), msg=f"bare title must be rejected: {bare_title!r}")
            self.assertIsNone(windows_deferred_target_key(_wt_win(bare_title)), msg=f"bare win must be rejected: {bare_title!r}")

        # Live immediate paste still preserves expect_title drift protection for bare-shell origins!
        self.assertEqual(
            _build_win_paste_title_guards(_wt_win("Windows PowerShell")),
            (True, {"expect_title": "Windows PowerShell"}),
        )

        # Codex / Claude / project / path / [#token] / [1/2] / explicit shell titles stay accepted!
        for valid_title in (
            "codex · agent-voice-input",
            "claude · ~/repos/agent-voice-input",
            "Claude Code",
            "xhx@win: ~/repos/agent-voice-input",
            "codex [#a1b2c3d4]",
            "codex [#a1b2c3d4] [@devbox]",
            "[1/2] bash",
            "0:0.1 zsh",
            "pwsh | C:/repo",
            r"[1/2] PS C:\Users\dev\repo",
        ):
            self.assertIsNotNone(extract_windows_title_anchor(valid_title), msg=f"valid title must be accepted: {valid_title!r}")
            self.assertIsNotNone(windows_deferred_target_key(_wt_win(valid_title)), msg=f"valid win must be accepted: {valid_title!r}")

        # End-to-end: bare-shell focus_changed stays on clipboard without arming; Codex title enqueues!
        clock = _VirtualClock()
        win_bare = _wt_win("Windows PowerShell")
        win_codex = _wt_win("codex · agent-voice-input")
        win_other = _gui_win_windows("Notepad")
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_other)
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                t_bare = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_bare)
                out_bare = d._deliver_for_utterance(t_bare, "bare fallback only", win_bare)
                self.assertFalse(out_bare.pasted)
                self.assertTrue(out_bare.clipboard)
                self.assertFalse(t_bare.deferred_armed)
                self.assertEqual(d._deferred_paste.pending_count(), 0)

                t_codex = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_codex)
                d._deliver_for_utterance(t_codex, "codex deferred", win_codex)
                self.assertTrue(t_codex.deferred_armed)
                self.assertEqual(d._deferred_paste.pending_count(), 1)
            finally:
                d.close()

    def test_b2_paused_skips_probe_and_transient_350ms_timeout_preserves_all_slots(self) -> None:
        """B2: Paused loop sends zero probes; transient 350ms RPC timeout preserves A/B slots and delivers on recovery."""
        # 1) Direct platform contract: WinShimPlatformBase (_shim_graceful=False) & MacOSPlatform (_shim_graceful=True)
        win_plat = _ConcreteTestWinShim(Config(), env={}, use_wasapi=False)
        win_writer = _attach_fake_win_shim(win_plat, instance_id=7)
        with mock.patch.object(win_plat, "_shim_rpc", side_effect=queue.Empty):
            p_empty = win_plat.deferred_paste_probe(7, want_hwnds=(5001,))
        self.assertIsNotNone(p_empty)
        assert p_empty is not None
        self.assertTrue(p_empty.transient_busy)

        with mock.patch.object(win_plat, "_shim_rpc", side_effect=_ShimWriteTimeout("busy", write_status="not_sent")):
            p_notsent = win_plat.deferred_paste_probe(7, want_hwnds=(5001,))
        self.assertIsNotNone(p_notsent)
        assert p_notsent is not None
        self.assertTrue(p_notsent.transient_busy)

        # Partial write timeout or dead writer still returns None (definite bridge failure)!
        with mock.patch.object(win_plat, "_shim_rpc", side_effect=_ShimWriteTimeout("poison", write_status="partial")):
            self.assertIsNone(win_plat.deferred_paste_probe(7, want_hwnds=(5001,)))
        win_writer.is_open = False
        with mock.patch.object(win_plat, "_shim_rpc", side_effect=queue.Empty):
            self.assertIsNone(win_plat.deferred_paste_probe(7, want_hwnds=(5001,)))
        win_writer.is_open = True

        # MacOSPlatform (_shim_graceful=True) passes raise_timeout=True and surfaces transient_busy on queue.Empty
        with tempfile.TemporaryDirectory() as td:
            mac_plat = MacOSPlatform(Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td))
            try:
                fake_mac_proc = mock.MagicMock()
                fake_mac_proc.poll.return_value = None
                fake_mac_proc._shim_instance_id = 4
                fake_mac_writer = mock.MagicMock()
                fake_mac_writer.proc = fake_mac_proc
                fake_mac_writer.is_open = True
                mac_plat._shim = fake_mac_proc
                mac_plat._shim_writer = fake_mac_writer
                mac_plat._shim_caps = frozenset({"deferred_paste"})
                seen_raise_timeout: list[bool] = []

                def _mac_rpc_timeout(payload, **kw):
                    seen_raise_timeout.append(bool(kw.get("raise_timeout")))
                    raise queue.Empty()

                with mock.patch.object(mac_plat, "_shim_rpc", side_effect=_mac_rpc_timeout):
                    mac_res = mac_plat.deferred_paste_probe(4, want_bundle_id="com.mitchellh.ghostty")
                self.assertEqual(seen_raise_timeout, [True])
                self.assertIsNotNone(mac_res)
                assert mac_res is not None
                self.assertTrue(mac_res.transient_busy)
            finally:
                mac_plat._shim = None
                mac_plat._shim_writer = None
                mac_plat.close()

        # 2) Real PendingDeliveryMailbox + real WinShimPlatformBase.deferred_paste_probe:
        #    A & B armed -> paused skips probes -> non-paused 350ms timeout preserves both A & B -> recovery delivers both!
        win_a = _wt_win("codex [#aaaa1111]", hwnd=5001, pid=9001)
        win_b = _wt_win("agy [#bbbb2222]", hwnd=5002, pid=9001)
        paused = {"flag": True}
        pause_checks_evt = threading.Event()
        pause_check_cnt = {"n": 0}
        timeout_hit_evt = threading.Event()
        timeout_calls = {"n": 0}
        probe_phase = {"mode": "timeout"}  # "timeout" -> "focus_a" -> "focus_b"
        delivered: list[str] = []
        delivered_evt = threading.Event()

        def _is_paused() -> bool:
            if paused["flag"]:
                pause_check_cnt["n"] += 1
                if pause_check_cnt["n"] >= 3:
                    pause_checks_evt.set()
            return paused["flag"]

        def _rpc_probe_or_deliver(payload: dict, **kw: object) -> dict:
            if payload.get("cmd") == "deferred_probe":
                if paused["flag"]:
                    raise AssertionError("deferred_probe must not be called while paused")
                mode = probe_phase["mode"]
                if mode == "timeout":
                    timeout_calls["n"] += 1
                    if timeout_calls["n"] >= 2:
                        timeout_hit_evt.set()
                    raise queue.Empty()
                target = win_a if mode == "focus_a" else win_b
                return {
                    "ok": True,
                    "hwnd": target.hwnd,
                    "app_pid": target.pid,
                    "process": target.process,
                    "title": target.title,
                    "key_down_count": 7,
                    "key_count_available": True,
                    "paste_shortcut_seq": 0,
                }
            delivered.append(str(payload.get("text") or ""))
            if len(delivered) == 1:
                probe_phase["mode"] = "focus_b"
            elif len(delivered) >= 2:
                delivered_evt.set()
            return {"ok": True, "pasted": True, "clipboard": True}

        mb = PendingDeliveryMailbox(
            platform_kind="windows",
            deliver_lock=threading.Lock(),
            probe_fn=win_plat.deferred_paste_probe,
            deliver_fn=win_plat.deferred_paste_deliver,
            root_cancel_token=CancelToken(),
            is_paused_fn=_is_paused,
            poll_interval_sec=0.008,
            settle_sec=0.0,
        )
        try:
            with mock.patch.object(win_plat, "_shim_rpc", side_effect=_rpc_probe_or_deliver):
                self.assertTrue(mb.enqueue(origin_win=win_a, text="slot A", seq_id=1, fallback_id=101, shim_instance_id=7, timeout_sec=60))
                self.assertTrue(mb.enqueue(origin_win=win_b, text="slot B", seq_id=2, fallback_id=102, shim_instance_id=7, timeout_sec=60))
                # Phase 1: paused -> worker cycles with ZERO probes, both A and B intact!
                self.assertTrue(pause_checks_evt.wait(timeout=3.0))
                self.assertEqual(mb.pending_count(), 2)
                self.assertEqual(timeout_calls["n"], 0)

                # Phase 2: unpause with 350ms transient RPC timeout -> BOTH A and B remain intact!
                paused["flag"] = False
                mb.wake()
                self.assertTrue(timeout_hit_evt.wait(timeout=3.0))
                self.assertEqual(mb.pending_count(), 2)
                self.assertEqual(delivered, [])

                # Phase 3: bridge recovers -> both A and B deliver cleanly!
                probe_phase["mode"] = "focus_a"
                mb.wake()
                self.assertTrue(delivered_evt.wait(timeout=3.0))
                self.assertEqual(delivered, ["slot A", "slot B"])
        finally:
            mb.close()

    def test_b3_real_shim_reader_eof_non_ptt_fences_inflight_and_stale_old_disconnect_preserves_new(self) -> None:
        """B3: Real JsonlShimMixin._shim_reader EOF in tap_toggle & post-PTT emits shim_disconnected; stale old disconnect never wipes new shim."""

        class _PipeProc:
            def __init__(self, lines: list[dict], instance_id: int) -> None:
                self.stdin = io.StringIO()
                self.stdout = io.StringIO("".join(json.dumps(x) + "\n" for x in lines))
                self._shim_instance_id = instance_id
                self._rc: int | None = None

            def poll(self) -> int | None:
                return self._rc

            def kill(self) -> None:
                self._rc = -9

            def wait(self, timeout: float | None = None) -> int:
                self._rc = 0 if self._rc is None else self._rc
                return self._rc

        for mode_name, event_seq in (
            ("tap_toggle", [{"event": "ready", "caps": ["deferred_paste"]}, {"event": "toggle"}, {"event": "toggle"}]),
            ("post_ptt_stop", [{"event": "ready", "caps": ["deferred_paste"]}, {"event": "ptt_start"}, {"event": "ptt_stop"}]),
        ):
            with self.subTest(eof_mode=mode_name):
                real_plat = _ConcreteTestWinShim(Config(), env={}, use_wasapi=False)
                received: list[dict] = []
                got_disc = threading.Event()

                def _on_ev(msg: dict, _rec=received, _ev=got_disc) -> None:
                    _rec.append(dict(msg))
                    if msg.get("event") == "shim_disconnected":
                        _ev.set()

                real_plat._on_event = _on_ev
                real_plat._ensure_event_worker()
                try:
                    proc = _PipeProc(event_seq, instance_id=1)
                    real_plat._shim = proc  # type: ignore[assignment]
                    real_plat._spawned_shim = proc  # type: ignore[assignment]
                    proc_ready = threading.Event()
                    with mock.patch.object(real_plat, "_respawn_shim_bg", return_value=None):
                        real_plat._shim_reader(proc, proc_ready)  # type: ignore[arg-type]
                    self.assertTrue(got_disc.wait(timeout=3.0), f"expected shim_disconnected for {mode_name}, got {received!r}")
                    disc_events = [m for m in received if m.get("event") == "shim_disconnected"]
                    self.assertEqual(len(disc_events), 1)
                    self.assertEqual(disc_events[0].get("_shim_instance_id"), 1)
                    self.assertFalse(disc_events[0].get("ptt_active"))
                finally:
                    real_plat.close()

        # Full daemon seam: non-PTT EOF fences in-flight Stage 2 seq=2; new shim #2 seq=3 enqueues;
        # late stale shim_disconnected(shim_id=1) MUST NOT clear shim #2's seq=3 or fence seq=4!
        win_a = _wt_win("codex [#aaaa1111]")
        win_b = _wt_win("agy [#bbbb2222]")
        win_away = _wt_win("other [#99999999]")
        clock = _VirtualClock()
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_away)
        # Expose current_shim_instance_id like real JsonlShimMixin
        plat.current_shim_instance_id = lambda: plat.shim_instance_id  # type: ignore[attr-defined]
        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
            try:
                # Seq 1 armed on shim #1; seq 2 started in-flight (Stage 2) before shim #1 EOF
                d.seq_id = 1
                t1 = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="winmm", origin_win=win_a)
                d._deliver_for_utterance(t1, "armed on shim 1", win_a)
                self.assertTrue(t1.deferred_armed)
                d.seq_id = 2  # in-flight Stage 2 started on shim #1

                # Real _shim_reader EOF in non-PTT mode delivers shim_disconnected(1) into daemon
                shim_bridge = _ConcreteTestWinShim(Config(), env={}, use_wasapi=False)
                disc_handled = threading.Event()

                def _forward_ev(m: dict) -> None:
                    if m.get("event") == "shim_disconnected":
                        plat.shim_instance_id = 0  # shim #1 dead before respawn
                        d._on_platform_event(m, wait=True)
                        disc_handled.set()

                shim_bridge._on_event = _forward_ev
                shim_bridge._ensure_event_worker()
                try:
                    p1 = _PipeProc(
                        [{"event": "ready", "caps": ["deferred_paste"]}, {"event": "toggle"}, {"event": "toggle"}],
                        instance_id=1,
                    )
                    shim_bridge._shim = p1  # type: ignore[assignment]
                    shim_bridge._spawned_shim = p1  # type: ignore[assignment]
                    with mock.patch.object(shim_bridge, "_respawn_shim_bg", return_value=None):
                        shim_bridge._shim_reader(p1, threading.Event())  # type: ignore[arg-type]
                    self.assertTrue(disc_handled.wait(timeout=3.0))
                finally:
                    shim_bridge.close()

                # Seq 1 cleared; shim #2 respawns; in-flight old seq 2 gets fresh shim #2 receipt -> MUST NOT enqueue!
                self.assertFalse(d._deferred_paste.is_armed())
                plat.shim_instance_id = 2
                t2_stale = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_a)
                d._deliver_for_utterance(t2_stale, "stale stage2 from shim 1", win_a)
                self.assertFalse(t2_stale.deferred_armed)
                self.assertFalse(d._deferred_paste.is_armed())

                # Fresh seq 3 started on shim #2 enqueues cleanly!
                d.seq_id = 3
                t3_new = _QueuedUtterance(seq_id=3, raw_wav=b"", audio_source="winmm", origin_win=win_b)
                d._deliver_for_utterance(t3_new, "fresh on shim 2", win_b)
                self.assertTrue(t3_new.deferred_armed)
                self.assertEqual(d._deferred_paste.pending_count(), 1)

                # Late stale shim_disconnected(shim_id=1) arrives AFTER shim #2 armed seq 3 -> MUST NOT wipe seq 3 or fence seq 4!
                d._on_platform_event({"event": "shim_disconnected", "_shim_instance_id": 1}, wait=True)
                self.assertTrue(d._deferred_paste.has_live_items(windows_deferred_target_key(win_b)))
                self.assertEqual(d._deferred_paste.pending_count(), 1)

                d.seq_id = 4
                t4_new = _QueuedUtterance(seq_id=4, raw_wav=b"", audio_source="winmm", origin_win=win_a)
                d._deliver_for_utterance(t4_new, "second fresh on shim 2", win_a)
                self.assertTrue(t4_new.deferred_armed)
                self.assertEqual(d._deferred_paste.pending_count(), 2)
            finally:
                d.close()

    def test_b4_win_send_input_partial_bumps_clipboard_busy_window_without_retry_or_hud(self) -> None:
        """B4: Windows send_input_partial aborts without retry/HUD yet raises daemon _clipboard_busy_until by >= 1.2s."""
        win_a = _wt_win("codex [#aaaa1111]")
        win_away = _wt_win("other [#99999999]")
        clock = _VirtualClock(mono_start=500.0)
        win_plat = _ConcreteTestWinShim(Config(), env={}, use_wasapi=False)
        _attach_fake_win_shim(win_plat, instance_id=7)

        deliver_rpcs: list[dict] = []
        disarm_evt = threading.Event()
        probe_fg = {"win": win_away}
        hud_calls: list[tuple[str, str]] = []

        def _rpc_side_effect(payload: dict, **kw: object) -> dict:
            if payload.get("cmd") == "deferred_probe":
                cur = probe_fg["win"]
                return {
                    "ok": True,
                    "hwnd": cur.hwnd,
                    "app_pid": cur.pid,
                    "process": cur.process,
                    "title": cur.title,
                    "key_down_count": 5,
                    "key_count_available": True,
                    "paste_shortcut_seq": 0,
                }
            deliver_rpcs.append(dict(payload))
            return {
                "ok": True,
                "pasted": False,
                "clipboard": False,
                "reason": "send_input_partial",
                "send_input_sent": 2,
                "send_input_expected": 4,
            }

        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, win_plat, timeout_sec=300, clock=clock)
            orig_log = d._log_info
            d._log_info = lambda msg: (orig_log(msg), disarm_evt.set() if "deferred_paste disarmed" in msg else None)  # type: ignore[method-assign]
            d._deferred_paste._log_fn = d._log_info
            win_plat.hud = lambda st, txt="", *a, **kw: hud_calls.append((st, txt))  # type: ignore[method-assign]
            try:
                with mock.patch.object(win_plat, "_shim_rpc", side_effect=_rpc_side_effect):
                    self.assertTrue(
                        d._deferred_paste.enqueue(
                            origin_win=win_a, text="partial text", seq_id=1, fallback_id=101, shim_instance_id=7, timeout_sec=60
                        )
                    )
                    self.assertLess(d._get_clipboard_busy_until(), 0.0)

                    # Return to A -> send_input_partial aborts once (no retry, no success HUD) AND bumps busy window >= 1.2s!
                    probe_fg["win"] = win_a
                    d._deferred_paste.wake()
                    self.assertTrue(disarm_evt.wait(timeout=3.0))
                    self.assertEqual(len(deliver_rpcs), 1)
                    self.assertEqual(d._deferred_paste.pending_count(), 0)
                    self.assertEqual(hud_calls, [])
                    busy_until = d._get_clipboard_busy_until()
                    self.assertGreaterEqual(busy_until - clock.mono(), WIN_CLIP_RESTORE_DELAY_SEC - 1e-6)

                    # Follow-up normal pipeline delivery observes the 1.2s settle window before writing clipboard!
                    waited_secs: list[float] = []
                    d.sleep_fn = lambda sec: (waited_secs.append(float(sec)), clock.advance(float(sec)))  # type: ignore[method-assign]
                    with mock.patch.object(
                        win_plat, "deliver_text",
                        side_effect=lambda *a, before_clipboard_write=None, **kw: (
                            before_clipboard_write() if before_clipboard_write else None,
                            PasteOutcome(True, True, "ok", "windowsterminal", used_clipboard_paste=True),
                        )[1],
                    ):
                        d._deliver_for_utterance(
                            _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="winmm", origin_win=win_away),
                            "next normal sentence",
                            win_away,
                        )
                    self.assertTrue(waited_secs, "normal pipeline delivery must yield during 1.2s partial-paste restore window")
                    self.assertGreaterEqual(sum(waited_secs), WIN_CLIP_RESTORE_DELAY_SEC - 1e-6)
            finally:
                win_plat._shim = None
                win_plat._shim_writer = None
                win_plat._live_writers.clear()
                d.close()

    def test_d2_zero_injection_send_input_failed_backs_off_and_resets_on_focus_leave_or_expiry(self) -> None:
        """D2: Zero-injection send_input_failed backs off (>=5s) instead of 400ms tight-looping; retries on expiry or focus leave."""
        win_a = _wt_win("codex [#aaaa1111]", hwnd=5001, pid=9001)
        win_b = _wt_win("agy [#bbbb2222]", hwnd=5002, pid=9001)
        win_away = _wt_win("other [#99999999]", hwnd=5003, pid=9001)
        clock = _VirtualClock(mono_start=100.0)
        plat = _ConcreteTestWinShim(Config(), env={}, use_wasapi=False)
        _attach_fake_win_shim(plat, instance_id=7)

        probe_fg = {"win": win_a}
        probe_count = {"n": 0}
        probe_evt = threading.Event()
        probe_target = {"n": 0}
        deliver_attempts: list[str] = []
        fail_next = {"flag": True}
        delivered_evt = threading.Event()

        def _wait_probes(n: int) -> bool:
            probe_target["n"] = n
            probe_evt.clear()
            if probe_count["n"] >= n:
                return True
            return probe_evt.wait(timeout=3.0)

        def _rpc(payload: dict, **kw: object) -> dict:
            if payload.get("cmd") == "deferred_probe":
                cur = probe_fg["win"]
                probe_count["n"] += 1
                if probe_target["n"] > 0 and probe_count["n"] >= probe_target["n"]:
                    probe_evt.set()
                return {
                    "ok": True,
                    "hwnd": cur.hwnd,
                    "app_pid": cur.pid,
                    "process": cur.process,
                    "title": cur.title,
                    "key_down_count": 3,
                    "key_count_available": True,
                    "paste_shortcut_seq": 0,
                }
            txt = str(payload.get("text") or "")
            deliver_attempts.append(txt)
            if fail_next["flag"]:
                fail_next["flag"] = False
                return {
                    "ok": True,
                    "pasted": False,
                    "reason": "send_input_failed",
                    "send_input_sent": 0,
                    "send_input_expected": 4,
                }
            delivered_evt.set()
            return {"ok": True, "pasted": True, "clipboard": True}

        mb = PendingDeliveryMailbox(
            platform_kind="windows",
            deliver_lock=threading.Lock(),
            probe_fn=plat.deferred_paste_probe,
            deliver_fn=plat.deferred_paste_deliver,
            root_cancel_token=CancelToken(),
            clock_fn=clock.mono,
            wall_clock_fn=clock.wall,
            poll_interval_sec=0.008,
            settle_sec=0.0,
            send_input_backoff_sec=5.0,
        )
        def _wait_backoff_state(key: object, *, armed: bool) -> float:
            dl_b = time.monotonic() + 3.0
            while time.monotonic() < dl_b:
                with mb._dp_lock:
                    slot = mb._slots.get(key)  # type: ignore[arg-type]
                    if slot is not None and mb._inflight_item is None:
                        if armed and slot.backoff_until > 0.0:
                            return slot.backoff_until
                        if (not armed) and slot.backoff_until == 0.0:
                            return 0.0
                time.sleep(0.005)
            return -1.0

        try:
            with mock.patch.object(plat, "_shim_rpc", side_effect=_rpc):
                # Part 1: Backoff suppresses tight-loop retries until 5.0s elapses
                key_a = windows_deferred_target_key(win_a)
                self.assertIsNotNone(key_a)
                self.assertTrue(mb.enqueue(origin_win=win_a, text="admin A", seq_id=1, fallback_id=101, shim_instance_id=7, timeout_sec=60))
                # Wait until first attempt fails AND slot.backoff_until > 0 is actually published under _dp_lock
                self.assertGreater(_wait_backoff_state(key_a, armed=True), 0.0)
                self.assertEqual(deliver_attempts, ["admin A"])
                self.assertEqual(mb.pending_count(), 1)

                # Advance 2.0s (< 5.0s) and let worker run 5+ probes -> ZERO extra deliver calls!
                clock.advance(2.0)
                before_p = probe_count["n"]
                self.assertTrue(_wait_probes(before_p + 5))
                self.assertEqual(deliver_attempts, ["admin A"])
                self.assertEqual(mb.pending_count(), 1)

                # Advance past 5.0s -> retries and delivers cleanly!
                clock.advance(3.1)
                mb.wake()
                self.assertTrue(delivered_evt.wait(timeout=3.0))
                self.assertEqual(deliver_attempts, ["admin A", "admin A"])

                # Part 2: Focus leaving resets backoff early so returning retries immediately (< 5.0s)!
                delivered_evt.clear()
                fail_next["flag"] = True
                probe_fg["win"] = win_b
                key_b = windows_deferred_target_key(win_b)
                self.assertIsNotNone(key_b)
                self.assertTrue(mb.enqueue(origin_win=win_b, text="admin B", seq_id=2, fallback_id=102, shim_instance_id=7, timeout_sec=60))
                self.assertGreater(_wait_backoff_state(key_b, armed=True), 0.0)
                self.assertEqual(deliver_attempts[-1], "admin B")

                # Focus leaves win_b -> backoff clears
                clock.advance(0.5)
                probe_fg["win"] = win_away
                before_p = probe_count["n"]
                mb.wake()
                self.assertTrue(_wait_probes(before_p + 2))
                self.assertEqual(_wait_backoff_state(key_b, armed=False), 0.0)

                # Focus returns to win_b at +0.6s (< 5.0s) -> retries immediately and delivers!
                clock.advance(0.1)
                probe_fg["win"] = win_b
                mb.wake()
                self.assertTrue(delivered_evt.wait(timeout=3.0))
                self.assertEqual(deliver_attempts, ["admin A", "admin A", "admin B", "admin B"])
        finally:
            mb.close()

    def test_r2_b2_macos_final_probe_transient_busy_returns_retry_later_and_preserves_head_fifo(self) -> None:
        """R2-B2: macOS Ghostty & tmux final probe transient_busy returns retry_later, cleans tmux buffer, preserves A1 before A2."""
        with tempfile.TemporaryDirectory() as td:
            mac_plat = MacOSPlatform(Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td))
            fake_proc = _FakeShimProc(instance_id=4)
            fake_writer = _FakeShimWriter(fake_proc, is_open=True)
            mac_plat._shim = fake_proc  # type: ignore[assignment]
            mac_plat._shim_writer = fake_writer  # type: ignore[assignment]
            mac_plat._shim_caps = frozenset({"deferred_paste"})
            try:
                # 1) Ghostty: A1 & A2 queued -> final direct probe hits 350ms transient timeout ->
                #    returns ("retry_later", False), ZERO osascript calls, A1 stays head -> recovers A1 then A2!
                g_win = _ghostty_win(hwnd=101, title="codex [#aaaa1111]", raw_ax_title="codex [#aaaa1111]", surface_id="surf-A")
                g_away_probe = {
                    "ok": True,
                    "bundle_id": "com.apple.Safari",
                    "hwnd": 999,
                    "title": "Safari",
                    "app_instances": 1,
                    "key_down_count": 5,
                    "key_count_available": True,
                    "paste_shortcut_seq": 0,
                }
                g_focus_probe = {
                    "ok": True,
                    "bundle_id": "com.mitchellh.ghostty",
                    "hwnd": 101,
                    "title": "codex [#aaaa1111]",
                    "app_instances": 1,
                    "key_down_count": 5,
                    "key_count_available": True,
                    "paste_shortcut_seq": 0,
                }
                # Direct contract check: final probe transient_busy -> ("retry_later", False), no osascript
                with mock.patch.object(mac_plat, "_query_ghostty_terminal_ex", return_value=("ok_front", ("surf-A", "codex [#aaaa1111]"))), mock.patch.object(
                    mac_plat, "_shim_rpc", side_effect=queue.Empty
                ), mock.patch.object(mac_plat, "_run_osascript") as m_osa:
                    self.assertEqual(
                        mac_plat.deferred_paste_deliver(
                            "A1", g_win, seq_id=1, expected_fallback_id=101, shim_instance_id=4, expected_key_down_count=5
                        ),
                        ("retry_later", False),
                    )
                    m_osa.assert_not_called()

                # Direct contract check: external osascript already issued & failed -> ("aborted", False) (never retry!)
                with mock.patch.object(mac_plat, "_query_ghostty_terminal_ex", return_value=("ok_front", ("surf-A", "codex [#aaaa1111]"))), mock.patch.object(
                    mac_plat, "_shim_rpc", return_value=g_focus_probe
                ), mock.patch.object(
                    mac_plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 1, "", "err")
                ):
                    self.assertEqual(
                        mac_plat.deferred_paste_deliver(
                            "A1", g_win, seq_id=1, expected_fallback_id=101, shim_instance_id=4, expected_key_down_count=5
                        ),
                        ("aborted", False),
                    )

                # Full mailbox FIFO test for Ghostty: inject queue.Empty ONLY on the 3rd probe (final probe inside deliver)
                g_probe_n = {"n": 0}
                g_injected = threading.Event()
                g_delivered: list[str] = []
                g_done_evt = threading.Event()
                g_phase = {"focused": False}

                def _g_rpc(payload: dict, **kw: object) -> dict:
                    if payload.get("cmd") == "clear_clip_if_fallback_id":
                        return {"ok": True, "cleared": True}
                    if not g_phase["focused"]:
                        return dict(g_away_probe)
                    g_probe_n["n"] += 1
                    # Probe #1: worker loop tick; Probe #2: post-settle check; Probe #3: final probe inside deferred_paste_direct!
                    if g_probe_n["n"] == 3:
                        g_injected.set()
                        raise queue.Empty()
                    return dict(g_focus_probe)

                def _g_osa(args, **kw):
                    g_delivered.append(str(kw.get("input_text") or ""))
                    if len(g_delivered) >= 2:
                        g_done_evt.set()
                    return subprocess.CompletedProcess(["osascript", *args], 0, "ok\n", "")

                mb_g = PendingDeliveryMailbox(
                    platform_kind="macos",
                    deliver_lock=threading.Lock(),
                    probe_fn=mac_plat.deferred_paste_probe,
                    deliver_fn=mac_plat.deferred_paste_deliver,
                    root_cancel_token=CancelToken(),
                    poll_interval_sec=0.008,
                    settle_sec=0.0,
                )
                try:
                    with mock.patch.object(mac_plat, "_shim_rpc", side_effect=_g_rpc), mock.patch.object(
                        mac_plat, "_query_ghostty_terminal_ex", return_value=("ok_front", ("surf-A", "codex [#aaaa1111]"))
                    ), mock.patch.object(mac_plat, "_run_osascript", side_effect=_g_osa):
                        self.assertTrue(mb_g.enqueue(origin_win=g_win, text="A1", seq_id=1, fallback_id=101, shim_instance_id=4, timeout_sec=60))
                        self.assertTrue(mb_g.enqueue(origin_win=g_win, text="A2", seq_id=2, fallback_id=102, shim_instance_id=4, timeout_sec=60, force_same_slot=True))
                        g_phase["focused"] = True
                        mb_g.wake()
                        self.assertTrue(g_injected.wait(timeout=3.0))
                        self.assertTrue(g_done_evt.wait(timeout=3.0))
                        self.assertEqual(g_delivered, ["A1", "A2"])
                finally:
                    mb_g.close()

                # 2) tmux: pre-load AND post-load/pre-paste final probe transient_busy ->
                #    returns ("retry_later", False), deletes loaded buffer, preserves A1 before A2;
                #    post-paste-buffer failure still returns ("aborted", False)!
                t_win = ForegroundWindow(
                    hwnd=202,
                    process="Terminal",
                    title="claude [#bbbb2222]",
                    raw_ax_title="claude [#bbbb2222]",
                    bundle_id="com.apple.Terminal",
                    tty="/dev/ttys002",
                    tmux_socket="/tmp/tmux-501/default",
                    tmux_pane="%3",
                    app_instances=1,
                )
                t_away_probe = {
                    "ok": True,
                    "bundle_id": "com.apple.Safari",
                    "hwnd": 999,
                    "title": "Safari",
                    "app_instances": 1,
                    "key_down_count": 8,
                    "key_count_available": True,
                    "paste_shortcut_seq": 0,
                }
                t_focus_probe = {
                    "ok": True,
                    "bundle_id": "com.apple.Terminal",
                    "hwnd": 202,
                    "title": "claude [#bbbb2222]",
                    "app_instances": 1,
                    "key_down_count": 8,
                    "key_count_available": True,
                    "paste_shortcut_seq": 0,
                }

                # 2a) tmux pre-load final probe transient_busy -> ("retry_later", False), zero tmux subprocess calls
                with mock.patch.object(mac_plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
                    mac_plat, "_query_paste_foreground_window", return_value=t_win
                ), mock.patch.object(
                    mac_plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
                ), mock.patch.object(
                    mac_plat, "_shim_rpc", side_effect=queue.Empty
                ), mock.patch("agent_voice_input.platform_macos.subprocess.run") as m_sub:
                    self.assertEqual(
                        mac_plat.deferred_paste_deliver(
                            "T1", t_win, seq_id=10, expected_fallback_id=201, shim_instance_id=4, expected_key_down_count=8
                        ),
                        ("retry_later", False),
                    )
                    m_sub.assert_not_called()

                # 2b) tmux post-load / pre-paste final probe transient_busy ->
                #     load-buffer runs, paste-buffer skipped, delete-buffer cleans temp buffer, returns ("retry_later", False)
                t_cmds_2b: list[list[str]] = []
                t_rpc_calls_2b = {"n": 0}

                def _t_rpc_2b(payload: dict, **kw: object) -> dict:
                    t_rpc_calls_2b["n"] += 1
                    if t_rpc_calls_2b["n"] == 1:
                        return dict(t_focus_probe)
                    raise queue.Empty()

                def _t_run_2b(cmd, **kw):
                    t_cmds_2b.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                with mock.patch.object(mac_plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
                    mac_plat, "_query_paste_foreground_window", return_value=t_win
                ), mock.patch.object(
                    mac_plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
                ), mock.patch.object(
                    mac_plat, "_shim_rpc", side_effect=_t_rpc_2b
                ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_t_run_2b):
                    self.assertEqual(
                        mac_plat.deferred_paste_deliver(
                            "T1", t_win, seq_id=11, expected_fallback_id=202, shim_instance_id=4, expected_key_down_count=8
                        ),
                        ("retry_later", False),
                    )
                self.assertTrue(any("load-buffer" in c for c in t_cmds_2b))
                self.assertFalse(any("paste-buffer" in c for c in t_cmds_2b))
                self.assertTrue(any("delete-buffer" in c for c in t_cmds_2b))

                # 2c) tmux paste-buffer already issued and timed out -> ("aborted", False) (never retry!)
                def _t_run_2c(cmd, **kw):
                    if "paste-buffer" in cmd:
                        raise subprocess.TimeoutExpired(cmd, 0.5)
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                with mock.patch.object(mac_plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
                    mac_plat, "_query_paste_foreground_window", return_value=t_win
                ), mock.patch.object(
                    mac_plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
                ), mock.patch.object(
                    mac_plat, "_shim_rpc", return_value=t_focus_probe
                ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_t_run_2c):
                    self.assertEqual(
                        mac_plat.deferred_paste_deliver(
                            "T1", t_win, seq_id=12, expected_fallback_id=203, shim_instance_id=4, expected_key_down_count=8
                        ),
                        ("aborted", False),
                    )

                # 2d) Full mailbox FIFO test for tmux: inject queue.Empty on post-load final probe (probe #4) ->
                #     temp buffer cleaned, A1 stays head, next tick delivers A1 then A2 in order!
                t_probe_n = {"n": 0}
                t_injected = threading.Event()
                t_loaded_bufs: dict[str, str] = {}
                t_deleted_bufs: list[str] = []
                t_pasted_texts: list[str] = []
                t_done_evt = threading.Event()
                t_phase = {"focused": False}

                def _t_rpc_mb(payload: dict, **kw: object) -> dict:
                    if payload.get("cmd") == "clear_clip_if_fallback_id":
                        return {"ok": True, "cleared": True}
                    if not t_phase["focused"]:
                        return dict(t_away_probe)
                    t_probe_n["n"] += 1
                    # #1: worker loop; #2: post-settle; #3: pre-load final probe; #4: post-load/pre-paste final probe!
                    if t_probe_n["n"] == 4:
                        t_injected.set()
                        raise queue.Empty()
                    return dict(t_focus_probe)

                def _t_run_mb(cmd, **kw):
                    buf_name = cmd[cmd.index("-b") + 1] if "-b" in cmd else ""
                    if "load-buffer" in cmd:
                        t_loaded_bufs[buf_name] = str(kw.get("input") or "")
                    elif "delete-buffer" in cmd:
                        t_deleted_bufs.append(buf_name)
                        t_loaded_bufs.pop(buf_name, None)
                    elif "paste-buffer" in cmd:
                        t_pasted_texts.append(t_loaded_bufs.pop(buf_name, ""))
                        if len(t_pasted_texts) >= 2:
                            t_done_evt.set()
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                mb_t = PendingDeliveryMailbox(
                    platform_kind="macos",
                    deliver_lock=threading.Lock(),
                    probe_fn=mac_plat.deferred_paste_probe,
                    deliver_fn=mac_plat.deferred_paste_deliver,
                    root_cancel_token=CancelToken(),
                    poll_interval_sec=0.008,
                    settle_sec=0.0,
                )
                try:
                    with mock.patch.object(mac_plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
                        mac_plat, "_query_paste_foreground_window", return_value=t_win
                    ), mock.patch.object(
                        mac_plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
                    ), mock.patch.object(
                        mac_plat, "_shim_rpc", side_effect=_t_rpc_mb
                    ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_t_run_mb):
                        self.assertTrue(mb_t.enqueue(origin_win=t_win, text="T1", seq_id=21, fallback_id=301, shim_instance_id=4, timeout_sec=60))
                        self.assertTrue(mb_t.enqueue(origin_win=t_win, text="T2", seq_id=22, fallback_id=302, shim_instance_id=4, timeout_sec=60, force_same_slot=True))
                        t_phase["focused"] = True
                        mb_t.wake()
                        self.assertTrue(t_injected.wait(timeout=3.0))
                        self.assertTrue(t_done_evt.wait(timeout=3.0))
                        self.assertEqual(t_pasted_texts, ["T1", "T2"])
                        self.assertTrue(t_deleted_bufs, "expected delete-buffer cleanup after post-load transient_busy")
                        self.assertEqual(t_loaded_bufs, {}, "all temporary tmux buffers must be cleaned or pasted")
                finally:
                    mb_t.close()
            finally:
                mac_plat._shim = None
                mac_plat._shim_writer = None
                mac_plat.close()

    def test_r2_b3_respawn_before_late_eof_fences_old_inflight_utterance_win_and_macos(self) -> None:
        """R2-B3: Respawn to shim #2 while shim #1 stop_recording blocks & late EOF arrives still fences shim #1 task and allows shim #2."""
        for plat_kind in ("windows", "macos"):
            with self.subTest(platform_kind=plat_kind):
                if plat_kind == "windows":
                    win_a = _wt_win("codex [#aaaa1111]", hwnd=5001, pid=9001)
                    win_old_slot = _wt_win("agy [#bbbb2222]", hwnd=5002, pid=9001)
                    win_away = _wt_win("other [#99999999]", hwnd=5003, pid=9001)
                else:
                    win_a = _ghostty_win(hwnd=101, title="codex [#aaaa1111]", raw_ax_title="codex [#aaaa1111]", surface_id="surf-A")
                    win_old_slot = _ghostty_win(hwnd=102, title="agy [#bbbb2222]", raw_ax_title="agy [#bbbb2222]", surface_id="surf-B")
                    win_away = ForegroundWindow(hwnd=999, process="Safari", title="Safari", bundle_id="com.apple.Safari", app_instances=1)

                clock = _VirtualClock()
                plat = StatefulSimulatedPlatform(platform_kind=plat_kind, clock=clock, initial_fg=win_a, shim_instance_id=1)
                plat.current_shim_instance_id = lambda: plat.shim_instance_id  # type: ignore[attr-defined]

                stop_entered = threading.Event()
                release_stop = threading.Event()
                block_next_stop = {"flag": False}

                def _blocking_stop(**kw) -> tuple[bytes, str]:
                    del kw
                    if block_next_stop["flag"]:
                        block_next_stop["flag"] = False
                        stop_entered.set()
                        self.assertTrue(release_stop.wait(timeout=3.0))
                    plat.recording = False
                    return b"", "sim"

                plat.stop_recording = _blocking_stop  # type: ignore[method-assign]

                with tempfile.TemporaryDirectory() as td:
                    d = _make_daemon(td, plat, timeout_sec=300, clock=clock)
                    captured_tasks: list[_QueuedUtterance] = []
                    dp_logs: list[str] = []
                    orig_log = d._deferred_paste._log_fn
                    d._deferred_paste._log_fn = lambda msg: (dp_logs.append(msg), orig_log(msg) if orig_log else None)
                    try:
                        # Pre-existing waiting slot on shim #1 (must still be cleaned by disarm_shim_through(1))
                        plat.set_fg(win_away)
                        self.assertTrue(
                            d._deferred_paste.enqueue(
                                origin_win=win_old_slot,
                                text="stale waiting slot on shim 1",
                                seq_id=1,
                                fallback_id=101,
                                shim_instance_id=1,
                                timeout_sec=300,
                            )
                        )
                        d.seq_id = 1
                        self.assertEqual(d._deferred_paste.pending_count(), 1)

                        # Intercept pipeline enqueue so we control exact delivery timing after stop_recording
                        def _capture_task_only(task: _QueuedUtterance) -> None:
                            captured_tasks.append(task)

                        with mock.patch.object(d, "_enqueue_utterance_locked", side_effect=_capture_task_only):
                            # 1) Start recording on shim #1 with focus on win_a
                            plat.set_fg(win_a)
                            start_resp = d._enqueue_trigger_cmd("toggle", win_a, from_hotkey=True, shim_instance_id=1, wait=True)
                            self.assertTrue(start_resp.get("ok"), f"start failed: {start_resp!r}")
                            self.assertEqual(d._recording_origin_shim_id, 1)

                            # 2) Trigger stop on a background thread so capture lane blocks inside stop_recording()
                            clock.advance(1.0)
                            block_next_stop["flag"] = True
                            stop_res_box: dict = {}
                            stop_done = threading.Event()

                            def _do_stop() -> None:
                                stop_res_box["resp"] = d._enqueue_trigger_cmd("toggle", win_a, from_hotkey=True, shim_instance_id=1, wait=True)
                                stop_done.set()

                            stop_th = threading.Thread(target=_do_stop, daemon=True)
                            stop_th.start()
                            self.assertTrue(stop_entered.wait(timeout=3.0))

                            # 3) While stop_recording() is blocked:
                            #    (a) shim #1 EOF enqueues shim_disconnected(1) behind blocked stop;
                            #    (b) recovery thread beats the queued EOF and respawns shim #2!
                            d._on_platform_event({"event": "shim_disconnected", "_shim_instance_id": 1}, wait=False)
                            plat.shim_instance_id = 2

                            # 4) Release stop_recording() -> old utterance task captured with origin_shim_instance_id=1
                            release_stop.set()
                            self.assertTrue(stop_done.wait(timeout=3.0))
                            stop_th.join(timeout=3.0)
                            self.assertTrue(stop_res_box.get("resp", {}).get("ok"))
                            self.assertEqual(len(captured_tasks), 1)
                            old_task = captured_tasks[0]
                            self.assertEqual(old_task.origin_shim_instance_id, 1)

                            # Barrier on capture lane so queued late shim_disconnected(1) has definitely finished
                            d._on_platform_event({"event": "shim_disconnected", "_shim_instance_id": 1}, wait=True)
                            # Pre-existing shim #1 waiting slot MUST be cleaned by disarm_shim_through(1)
                            self.assertEqual(d._deferred_paste.pending_count(), 0)

                            # 5) Old shim #1 utterance finishes while away -> writes clipboard on shim #2,
                            #    but MUST be rejected from enqueue() by origin_shim_instance_id (1 != 2)!
                            plat.set_fg(win_away)
                            out_old = d._deliver_for_utterance(old_task, "old shim 1 utterance", win_a)
                            self.assertTrue(out_old.clipboard)
                            self.assertEqual(out_old.shim_instance_id, 2)
                            self.assertFalse(old_task.deferred_armed)
                            self.assertEqual(d._deferred_paste.pending_count(), 0)
                            self.assertTrue(
                                any("origin_shim_changed" in line for line in dp_logs),
                                f"expected origin_shim_changed log, got {dp_logs!r}",
                            )

                            # 6) New utterance started on shim #2 -> origin_shim_instance_id=2 -> enqueues & auto-pastes cleanly!
                            plat.set_fg(win_a)
                            clock.advance(1.0)
                            start2 = d._enqueue_trigger_cmd("toggle", win_a, from_hotkey=True, shim_instance_id=2, wait=True)
                            self.assertTrue(start2.get("ok"), f"start2 failed: {start2!r}")
                            self.assertEqual(d._recording_origin_shim_id, 2)
                            clock.advance(1.0)
                            stop2 = d._enqueue_trigger_cmd("toggle", win_a, from_hotkey=True, shim_instance_id=2, wait=True)
                            self.assertTrue(stop2.get("ok"), f"stop2 failed: {stop2!r}")
                            self.assertEqual(len(captured_tasks), 2)
                            new_task = captured_tasks[1]
                            self.assertEqual(new_task.origin_shim_instance_id, 2)

                            plat.set_fg(win_away)
                            out_new = d._deliver_for_utterance(new_task, "fresh shim 2 utterance", win_a)
                            self.assertTrue(out_new.clipboard)
                            self.assertEqual(out_new.shim_instance_id, 2)
                            self.assertTrue(new_task.deferred_armed)
                            self.assertEqual(d._deferred_paste.pending_count(), 1)

                            # Even another late shim_disconnected(1) must NOT wipe shim #2's slot!
                            d._on_platform_event({"event": "shim_disconnected", "_shim_instance_id": 1}, wait=True)
                            self.assertEqual(d._deferred_paste.pending_count(), 1)

                            # User returns to win_a -> shim #2 utterance auto-pastes cleanly!
                            plat.set_fg(win_a)
                            d._deferred_paste.wake()
                            self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                            self.assertEqual([t for _, _, t in plat.pasted_by_target], ["fresh shim 2 utterance"])
                    finally:
                        d.close()

    def test_copy_last_disarms_matching_mailbox_slot_without_affecting_other_window(self) -> None:
        """Cross-window journey: copy-last #2 disarms Window A's mailbox slot (preventing double paste) while Window B still auto-pastes."""
        win_a = ForegroundWindow(hwnd=1001, process="WindowsTerminal.exe", title="codex [codex:#aaaaaaaa]", pid=1111)
        win_b = ForegroundWindow(hwnd=2002, process="WindowsTerminal.exe", title="claude [claude:#bbbbbbbb]", pid=2222)
        win_away = ForegroundWindow(hwnd=3003, process="chrome.exe", title="Browser", pid=3333)
        clock = _VirtualClock(mono_start=200.0)
        plat = StatefulSimulatedPlatform(platform_kind="windows", clock=clock, initial_fg=win_away)

        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=120, clock=clock)
            dp_logs: list[str] = []
            orig_log = d._deferred_paste._log_fn
            d._deferred_paste._log_fn = lambda msg: (dp_logs.append(msg), orig_log(msg) if orig_log else None)
            try:
                # 1) Dictate in Window A, switch away -> fallback clipboard + mailbox armed for seq 1
                t1 = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="live", origin_win=win_a)
                out1 = d._deliver_for_utterance(t1, "window A draft", win_a)
                self.assertTrue(out1.clipboard and t1.deferred_armed)
                with d._lock:
                    d._recent_deliveries.record(
                        "window A draft",
                        seq_id=1,
                        ts="2026-12-29T13:00:01+08:00",
                        mode="agent",
                        target_app="WindowsTerminal",
                        delivery_status="copied",
                    )

                # 2) Dictate in Window B, still away -> fallback clipboard + mailbox armed for seq 2
                t2 = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="live", origin_win=win_b)
                out2 = d._deliver_for_utterance(t2, "window B draft", win_b)
                self.assertTrue(out2.clipboard and t2.deferred_armed)
                with d._lock:
                    d._recent_deliveries.record(
                        "window B draft",
                        seq_id=2,
                        ts="2026-12-29T13:00:02+08:00",
                        mode="agent",
                        target_app="WindowsTerminal",
                        delivery_status="copied",
                    )
                self.assertEqual(d._deferred_paste.pending_count(), 2)

                # 3) User runs copy-last 2 (Window A, seq 1) -> writes Window A text to clipboard & disarms seq 1 only!
                resp = d.handle_control({"cmd": "copy_last", "index": 2})
                self.assertTrue(resp.get("ok"), resp)
                self.assertNotIn("text", resp)
                self.assertEqual(plat.clip_text, "window A draft")
                self.assertEqual(d._deferred_paste.pending_count(), 1)
                self.assertTrue(
                    any("seq=1" in line and "reason=copy_last" in line for line in dp_logs),
                    f"expected seq=1 reason=copy_last disarm log, got {dp_logs!r}",
                )

                # 4) Returning to Window A MUST NOT double-paste!
                plat.set_fg(win_a)
                d._deferred_paste.wake()
                time.sleep(0.06)
                self.assertEqual(plat.pasted_by_target, [])

                # 5) Returning to Window B still auto-pastes Window B's queued utterance cleanly!
                plat.set_fg(win_b)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(1, timeout=3.0))
                self.assertEqual([t for _, _, t in plat.pasted_by_target], ["window B draft"])
            finally:
                d.close()

    def test_g5_session_conflict_interleaved_with_focus_changed_and_8hex_uuidv4_alias_fifo(self) -> None:
        """G5: Interleaved focus_changed (8-hex <-> UUIDv4 compatible slot) and same-surface session_conflict
        (no zombie slot, no cross-session bleed, normal compatible FIFO slot still delivers on return).
        """
        uuid_v4 = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
        win_a_short = ForegroundWindow(
            hwnd=501,
            pid=5001,
            process="Ghostty",
            bundle_id="com.mitchellh.ghostty",
            surface_id="surf-A",
            title="claude [#a1b2c3d4] · repo",
        )
        win_a_full = ForegroundWindow(
            hwnd=501,
            pid=5001,
            process="Ghostty",
            bundle_id="com.mitchellh.ghostty",
            surface_id="surf-A",
            title=f"claude [#{uuid_v4}] · repo",
        )
        # Distinct Ghostty surface surf-B inside the same window (hwnd=501):
        # isolates surf-A's queued away slot via real mac_shim/Ghostty `wrong_target` -> `same_window_away`
        # while verifying `session_conflict` on surf-B never arms a zombie slot or bleeds into surf-A.
        win_b_third_sess = ForegroundWindow(
            hwnd=501,
            pid=5001,
            process="Ghostty",
            bundle_id="com.mitchellh.ghostty",
            surface_id="surf-B",
            title="claude [#77776666] · repo",
        )
        win_b_other_sess = ForegroundWindow(
            hwnd=501,
            pid=5001,
            process="Ghostty",
            bundle_id="com.mitchellh.ghostty",
            surface_id="surf-B",
            title="claude [#99998888] · repo",
        )
        win_away = ForegroundWindow(
            hwnd=602,
            pid=6002,
            process="Safari",
            bundle_id="com.apple.Safari",
            title="Docs",
        )

        class _ConflictAwareMacPlatform(StatefulSimulatedPlatform):
            """Minimal local override distinguishing same-surface session switch as session_conflict
            and recording probe title-request adherence + actual foreground session at delivery time.
            """

            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.probe_history: list[tuple[tuple[int, ...], str]] = []
                self.delivered_fg_records: list[tuple[str, str, str]] = []

            def deferred_paste_probe(self, shim_instance_id: int, **kw) -> DeferredProbeResult | None:
                res = super().deferred_paste_probe(shim_instance_id, **kw)
                want_hwnds = tuple(
                    int(h) for h in (kw.get("want_title_for_hwnds") or ()) if int(h) > 0
                )
                with self._lock:
                    self.probe_history.append((want_hwnds, res.title if res is not None else ""))
                return res

            def deferred_paste_deliver(self, text: str, origin_win: ForegroundWindow, **kw) -> tuple[str, bool]:
                status, used_clip = super().deferred_paste_deliver(text, origin_win, **kw)
                if status == "pasted":
                    with self._lock:
                        self.delivered_fg_records.append((self.fg.surface_id, self.fg.title, text))
                return status, used_clip

            def deliver_text(self, text: str, seq_id: int, target_hwnd: int = 0, **kw) -> PasteOutcome:
                origin = kw.get("origin_window")
                if (
                    not kw.get("clipboard_only")
                    and origin is not None
                    and self.fg.bundle_id == origin.bundle_id
                    and self.fg.hwnd == origin.hwnd
                    and self.fg.surface_id == origin.surface_id
                    and origin.title != self.fg.title
                    and "#99998888" in self.fg.title
                ):
                    with self._lock:
                        fb_seq, consumed = self._write_persistent_fallback_locked(text)
                        self._cond.notify_all()
                        return PasteOutcome(
                            False,
                            True,
                            "session_conflict",
                            self.fg.process,
                            used_clipboard_paste=False,
                            clipboard_seq=fb_seq,
                            shim_instance_id=self.shim_instance_id,
                            paste_shortcut_seq=self.paste_shortcut_seq,
                            consumed_fallback_ids=consumed,
                        )
                return super().deliver_text(text, seq_id, target_hwnd, **kw)

        clock = _VirtualClock(mono_start=300.0)
        plat = _ConflictAwareMacPlatform(platform_kind="macos", clock=clock, initial_fg=win_away)

        with tempfile.TemporaryDirectory() as td:
            d = _make_daemon(td, plat, timeout_sec=120, clock=clock)
            wrong_target_settled = threading.Event()
            orig_dp_log = d._deferred_paste._log

            def _tracked_dp_log(msg: str) -> None:
                orig_dp_log(msg)
                if "deferred_paste wrong_target" in msg:
                    wrong_target_settled.set()

            d._deferred_paste._log = _tracked_dp_log
            try:
                # 1) Utterance 1 from 8-hex session on surf-A while away -> focus_changed arms slot
                t1 = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="live", origin_win=win_a_short)
                out1 = d._deliver_for_utterance(t1, "utterance A1 short", win_a_short)
                self.assertEqual(out1.reason, "focus_changed")
                self.assertTrue(t1.deferred_armed)
                self.assertEqual(d._deferred_paste.pending_count(), 1)

                # 2) Utterance 2 from resumed full RFC 4122 UUIDv4 on surf-A while still away ->
                #    same_slot_queued forces clipboard_only anti-line-jump and merges into the SAME
                #    compatible slot via 8-hex <-> UUIDv4 guard equivalence!
                t2 = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="live", origin_win=win_a_full)
                out2 = d._deliver_for_utterance(t2, "utterance A2 resumed", win_a_full)
                self.assertEqual(out2.reason, "clipboard_only")
                self.assertTrue(t2.deferred_armed)
                self.assertEqual(d._deferred_paste.pending_count(), 2)
                with d._deferred_paste._dp_lock:
                    self.assertEqual(len(d._deferred_paste._slots), 1)

                # 3) User returns to the same Ghostty window (hwnd=501) on a DIFFERENT surface surf-B
                #    whose session has switched to #99998888:
                #    Utterance 3 from surf-B's old session #77776666 hits session_conflict ->
                #    clipboard fallback ONLY, ZERO zombie slot, and surf-A's 2-item slot stays intact!
                plat.set_fg(win_b_other_sess)
                t3 = _QueuedUtterance(seq_id=3, raw_wav=b"", audio_source="live", origin_win=win_b_third_sess)
                out3 = d._deliver_for_utterance(t3, "utterance B3 conflicted", win_b_third_sess)
                self.assertEqual(out3.reason, "session_conflict")
                self.assertTrue(out3.clipboard and not out3.pasted)
                self.assertFalse(t3.deferred_armed)
                self.assertEqual(plat.clip_text, "utterance B3 conflicted")
                self.assertEqual(d._deferred_paste.pending_count(), 2)

                # Deterministic completion barrier on the real macOS path:
                # Single away slot probes WITHOUT requesting AX title (probe.title == ""), enters
                # deferred_paste_deliver -> Ghostty surface mismatch returns "wrong_target" ->
                # _classify_macos_window_state requests hwnd=501 title and transitions slot to
                # same_window_away without mis-delivering A1/A2 into surf-B!
                d._deferred_paste.wake()
                self.assertTrue(
                    wrong_target_settled.wait(timeout=3.0),
                    "mailbox did not finish wrong_target classification barrier on surf-B",
                )
                self.assertEqual(plat.pasted_by_target, [])
                self.assertEqual(plat.delivered_fg_records, [])
                self.assertEqual(d._deferred_paste.pending_count(), 2)
                with d._deferred_paste._dp_lock:
                    slot = next(iter(d._deferred_paste._slots.values()))
                    self.assertEqual(slot.mode, "same_window_away")
                    self.assertEqual(slot.wrong_target_count, 1)
                    self.assertTrue(slot.away_title)
                with plat._lock:
                    probe_hist_snap = list(plat.probe_history)
                # Confirm probe honored title-request contract: away probe omitted title; classify probe fetched it
                self.assertTrue(
                    any(hwnds == () and title == "" for hwnds, title in probe_hist_snap),
                    f"expected single-away probe with empty title, got {probe_hist_snap!r}",
                )
                self.assertTrue(
                    any(501 in hwnds and title == win_b_other_sess.title for hwnds, title in probe_hist_snap),
                    f"expected title-requested probe returning surf-B title, got {probe_hist_snap!r}",
                )

                # 4) User switches back to surf-A (resumed UUIDv4 session) ->
                #    same_window_away probe requests hwnd=501 title, detects surf-A, and auto-pastes
                #    both A1 (8-hex) and A2 (UUIDv4) in strict FIFO order into surf-A; B3 never bleeds in!
                plat.set_fg(win_a_full)
                d._deferred_paste.wake()
                self.assertTrue(plat.wait_for_pasted_count(2, timeout=3.0))
                self.assertEqual(
                    [t for _, _, t in plat.pasted_by_target],
                    ["utterance A1 short", "utterance A2 resumed"],
                )
                self.assertEqual(
                    plat.delivered_fg_records,
                    [
                        ("surf-A", win_a_full.title, "utterance A1 short"),
                        ("surf-A", win_a_full.title, "utterance A2 resumed"),
                    ],
                )
                self.assertEqual(d._deferred_paste.pending_count(), 0)
            finally:
                d.close()


if __name__ == "__main__":
    unittest.main()
