"""Minimal macOS deferred auto-paste controller (single leaf lock, lazy single thread)."""
from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Callable

from .app_scope import GHOSTTY_BUNDLE_ID, MACOS_TERMINAL_BUNDLE_IDS, MACOS_TERMINALS
from .cancel import CancelToken
from .platform_common import DeferredProbeResult, ForegroundWindow


def is_deferred_paste_eligible(origin_win: ForegroundWindow, *, platform_kind: str) -> bool:
    """Return True iff ``origin_win`` matches the macOS Ghostty / tmux direct-paste allowlist."""
    if (platform_kind != "macos" or origin_win.origin_drifted or origin_win.tty_ambiguous
            or origin_win.ghostty_window_fallback or origin_win.hwnd <= 0):
        return False
    bid = (origin_win.bundle_id or "").strip().lower()
    if not bid:
        return False
    proc = (origin_win.process or "").strip().lower()
    if proc.endswith(".app"):
        proc = proc[:-4]
    if bid not in MACOS_TERMINAL_BUNDLE_IDS and proc not in MACOS_TERMINALS:
        return False
    orig_pane = (origin_win.tmux_pane or "").strip()
    orig_sock = (origin_win.tmux_socket or "").strip()
    if orig_pane:
        return bool(orig_sock)
    if (origin_win.surface_id or "").strip() and (bid == GHOSTTY_BUNDLE_ID or proc == "ghostty"):
        return origin_win.app_instances <= 1
    return False


@dataclass(slots=True)
class _DeferredSlot:
    gen: int; seq_id: int; origin_win: ForegroundWindow; text: str
    clipboard_seq: int; shim_instance_id: int
    mono_deadline: float; wall_deadline: float
    mode: str; away_title: str = ""; arm_paste_shortcut_seq: int = 0
    wrong_target_count: int = 0


class DeferredPasteController:
    """Single-slot deferred auto-paste state machine with generation guard and one-shot delivery."""

    POLL_INTERVAL_SEC = 0.40
    INPUT_RELEASE_STEP_SEC = 0.10
    INPUT_RELEASE_MAX_SEC = 0.80
    SETTLE_QUIET_SEC = 0.35
    DELIVER_BUDGET_SEC = 2.50
    MAX_WRONG_TARGET_TITLE_RETRIES = 8

    def __init__(
        self, *, platform_kind: str, deliver_lock: threading.Lock,
        probe_fn: Callable[..., DeferredProbeResult | None], deliver_fn: Callable[..., bool | str],
        root_cancel_token: CancelToken, on_pasted_locked: Callable[[], None] | None = None,
        on_pasted_after: Callable[[int, ForegroundWindow], None] | None = None,
        clock_fn: Callable[[], float] = time.monotonic, wall_clock_fn: Callable[[], float] = time.time,
        poll_interval_sec: float = POLL_INTERVAL_SEC, input_release_step_sec: float = INPUT_RELEASE_STEP_SEC,
        input_release_max_sec: float = INPUT_RELEASE_MAX_SEC, settle_sec: float = SETTLE_QUIET_SEC,
        deliver_budget_sec: float = DELIVER_BUDGET_SEC,
    ) -> None:
        self._platform_kind, self._deliver_lock = platform_kind, deliver_lock
        self._probe_fn, self._deliver_fn = probe_fn, deliver_fn
        self._root_cancel_token = root_cancel_token
        self._on_pasted_locked, self._on_pasted_after = on_pasted_locked, on_pasted_after
        self._clock_fn, self._wall_clock_fn = clock_fn, wall_clock_fn
        self._poll_interval_sec = max(0.005, float(poll_interval_sec))
        self._input_release_step_sec = max(0.002, float(input_release_step_sec))
        self._input_release_max_sec = max(0.0, float(input_release_max_sec))
        self._settle_sec = max(0.0, float(settle_sec))
        self._deliver_budget_sec = max(0.2, float(deliver_budget_sec))
        # Leaf lock (strictly below _deliver_lock / _hud_lock / _lock): never hold across RPC/I/O/sleep.
        self._dp_lock = threading.Lock()
        self._dp_cv = threading.Condition(self._dp_lock)
        self._gen = 0
        self._slot: _DeferredSlot | None = None
        self._inflight: tuple[int, int] | None = None
        self._rearm_allowed = False
        self._closed = False
        self._thread: threading.Thread | None = None

    def current_generation(self) -> int:
        with self._dp_lock:
            return self._gen

    def is_generation_stale(self, expected_gen: int) -> bool:
        with self._dp_lock:
            return self._closed or expected_gen <= 0 or self._gen != expected_gen

    def is_armed(self) -> bool:
        with self._dp_lock:
            return not self._closed and self._slot is not None

    def has_worker_thread(self) -> bool:
        with self._dp_lock:
            return self._thread is not None

    def bump_generation(self, reason: str = "") -> int:
        del reason
        with self._dp_lock:
            self._gen += 1; self._slot = None; self._rearm_allowed = False; self._dp_cv.notify_all()
            return self._gen

    def cancel_matching(self, seq_id: int | None = None, *, reason: str = "") -> bool:
        """Disarm & bump generation iff ``seq_id is None`` or it matches the active armed/in-flight ``seq_id``."""
        del reason
        with self._dp_lock:
            if seq_id is None:
                had_active = self._slot is not None or (self._inflight is not None and self._inflight[1] == self._gen)
                self._gen += 1; self._slot = None; self._rearm_allowed = False; self._dp_cv.notify_all()
                return had_active
            if (self._slot is not None and self._slot.seq_id == seq_id) or self._inflight == (seq_id, self._gen):
                self._gen += 1; self._slot = None; self._rearm_allowed = False; self._dp_cv.notify_all()
                return True
            return False

    def disarm(self, reason: str = "") -> bool:
        del reason
        with self._dp_lock:
            had_slot = self._slot is not None
            self._slot = None
            self._rearm_allowed = False
            if had_slot:
                self._dp_cv.notify_all()
            return had_slot

    def shutdown(self) -> threading.Thread | None:
        with self._dp_lock:
            self._closed = True; self._gen += 1; self._slot = None; self._rearm_allowed = False; th = self._thread
            self._dp_cv.notify_all()
            return th

    def close(self, timeout_sec: float = 2.0) -> None:
        th = self.shutdown()
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=max(0.05, float(timeout_sec)))

    def _safe_probe(self, shim_id: int, *, want_bundle_id: str, want_title_for_hwnd: int) -> DeferredProbeResult | None:
        try:
            return self._probe_fn(shim_id, want_bundle_id=want_bundle_id, want_title_for_hwnd=want_title_for_hwnd, timeout_sec=0.35, cancel_token=self._root_cancel_token)
        except Exception:
            return None

    def try_arm(
        self, *, capture_gen: int, origin_win: ForegroundWindow, text: str, seq_id: int,
        clipboard_seq: int | None, shim_instance_id: int | None, timeout_sec: int,
        paste_shortcut_seq: int | None = None,
    ) -> bool:
        if (timeout_sec <= 0 or not text or clipboard_seq is None or shim_instance_id is None
                or shim_instance_id <= 0 or not is_deferred_paste_eligible(origin_win, platform_kind=self._platform_kind)
                or self.is_generation_stale(capture_gen)):
            return False
        orig_bundle = origin_win.bundle_id.strip().lower()
        probe = self._safe_probe(shim_instance_id, want_bundle_id=orig_bundle, want_title_for_hwnd=origin_win.hwnd)
        if (probe is None or probe.clipboard_seq != clipboard_seq
                or not probe.key_count_available or probe.key_down_count is None):
            return False
        if paste_shortcut_seq is not None and probe.paste_shortcut_seq != paste_shortcut_seq:
            return False
        if not (origin_win.tmux_pane or "").strip() and orig_bundle == GHOSTTY_BUNDLE_ID and probe.app_instances > 1:
            return False
        orig_ax_title = (origin_win.raw_ax_title or "").strip()
        if probe.bundle_id.lower() != orig_bundle or probe.hwnd != origin_win.hwnd:
            mode, away_title = "away", ""
        else:
            cur_title = (probe.title or "").strip()
            if orig_ax_title and cur_title and cur_title != orig_ax_title:
                mode, away_title = "same_window_away", cur_title
            else:
                return False
        arm_paste_seq = paste_shortcut_seq if paste_shortcut_seq is not None else probe.paste_shortcut_seq
        slot = _DeferredSlot(
            gen=capture_gen, seq_id=seq_id, origin_win=origin_win, text=text,
            clipboard_seq=clipboard_seq, shim_instance_id=shim_instance_id,
            mono_deadline=self._clock_fn() + float(timeout_sec),
            wall_deadline=self._wall_clock_fn() + float(timeout_sec),
            mode=mode, away_title=away_title,
            arm_paste_shortcut_seq=arm_paste_seq,
        )
        with self._dp_lock:
            if self._closed or self._gen != capture_gen:
                return False
            self._slot = slot
            if self._thread is None:
                self._thread = threading.Thread(target=self._worker_loop, name="avi-deferred-paste", daemon=True)
                self._thread.start()
            self._dp_cv.notify_all()
            return True

    def _remaining_sec(self, slot: _DeferredSlot) -> float:
        return min(
            slot.mono_deadline - self._clock_fn(),
            slot.wall_deadline - self._wall_clock_fn(),
        )

    def _is_expired(self, slot: _DeferredSlot) -> bool:
        return self._remaining_sec(slot) <= 0.0

    def _clear_slot_if_same(self, slot: _DeferredSlot) -> None:
        with self._dp_lock:
            if self._slot is slot:
                self._slot = None; self._dp_cv.notify_all()

    def _wait_interruptible(self, slot: _DeferredSlot, duration_sec: float) -> bool:
        end_ts = self._clock_fn() + max(0.0, duration_sec)
        with self._dp_lock:
            while True:
                if self._closed or self._slot is not slot or self._gen != slot.gen:
                    return False
                if self._is_expired(slot):
                    self._slot = None
                    return False
                if (rem := end_ts - self._clock_fn()) <= 0.0:
                    return True
                self._dp_cv.wait(timeout=rem)

    @staticmethod
    def _matches_target(probe: DeferredProbeResult | None, slot: _DeferredSlot) -> bool:
        orig_bundle = slot.origin_win.bundle_id.strip().lower()
        if (probe is None or probe.clipboard_seq != slot.clipboard_seq
                or not probe.key_count_available or probe.key_down_count is None
                or probe.paste_shortcut_seq != slot.arm_paste_shortcut_seq
                or probe.bundle_id.lower() != orig_bundle
                or probe.hwnd != slot.origin_win.hwnd):
            return False
        if not (slot.origin_win.tmux_pane or "").strip() and orig_bundle == GHOSTTY_BUNDLE_ID and probe.app_instances > 1:
            return False
        if slot.mode == "same_window_away" and slot.away_title:
            cur_title = probe.title.strip()
            return bool(cur_title) and cur_title != slot.away_title
        return True

    def _probe_slot(self, slot: _DeferredSlot) -> DeferredProbeResult | None:
        want_title = slot.origin_win.hwnd if (slot.mode == "same_window_away" and slot.away_title) else 0
        return self._safe_probe(
            slot.shim_instance_id,
            want_bundle_id=slot.origin_win.bundle_id.strip().lower(),
            want_title_for_hwnd=want_title,
        )

    def _consume_and_deliver(self, slot: _DeferredSlot, initial_probe: DeferredProbeResult) -> None:
        pasted = False
        rearmed = False
        deliver_status = "aborted"
        try:
            cur = initial_probe
            if cur.mouse_buttons_down or cur.modifiers_down:
                rel_dl = self._clock_fn() + self._input_release_max_sec
                while True:
                    if (rem := rel_dl - self._clock_fn()) <= 0.0:
                        return
                    if not self._wait_interruptible(slot, min(self._input_release_step_sec, rem)):
                        return
                    cur = self._probe_slot(slot)
                    if self._clock_fn() >= rel_dl:
                        return
                    if not self._matches_target(cur, slot):
                        return
                    assert cur is not None
                    if not cur.mouse_buttons_down and not cur.modifiers_down:
                        break
            base_key = cur.key_down_count
            if base_key is None or not cur.key_count_available:
                return
            if not self._wait_interruptible(slot, self._settle_sec):
                return
            post = self._probe_slot(slot)
            if (not self._matches_target(post, slot) or post is None or post.mouse_buttons_down or post.modifiers_down
                    or post.key_down_count != base_key):
                return
            if not self._deliver_lock.acquire(blocking=False):
                return
            try:
                with self._dp_lock:
                    rem_sec = self._remaining_sec(slot)
                    valid = not self._closed and self._slot is slot and self._gen == slot.gen and rem_sec > 0.0
                    if self._slot is slot:
                        self._slot = None
                    if valid:
                        self._inflight = (slot.seq_id, slot.gen)
                        self._rearm_allowed = True
                if not valid:
                    return
                eff_budget = min(self._deliver_budget_sec, rem_sec)
                if eff_budget <= 0.0:
                    return
                def _pre_commit_ok() -> bool:
                    return (
                        not self.is_generation_stale(slot.gen)
                        and not self._root_cancel_token.is_cancelled()
                        and self._remaining_sec(slot) > 0.0
                    )
                try:
                    raw_res = self._deliver_fn(
                        slot.text, slot.origin_win, seq_id=slot.seq_id,
                        expected_clipboard_seq=slot.clipboard_seq, shim_instance_id=slot.shim_instance_id,
                        expected_key_down_count=base_key,
                        expected_paste_shortcut_seq=slot.arm_paste_shortcut_seq,
                        is_aborted=lambda: not _pre_commit_ok(),
                        remaining_sec=eff_budget,
                        pre_commit_check=_pre_commit_ok,
                        cancel_token=self._root_cancel_token,
                        deadline=time.monotonic() + eff_budget,
                    )
                except Exception:
                    raw_res = "aborted"
                if raw_res is True or raw_res == "pasted":
                    deliver_status = "pasted"
                    pasted = True
                elif raw_res == "wrong_target":
                    deliver_status = "wrong_target"
                if pasted and self._on_pasted_locked is not None:
                    try: self._on_pasted_locked()
                    except Exception: pass
            finally:
                self._deliver_lock.release()
            if deliver_status == "wrong_target":
                orig_bundle = slot.origin_win.bundle_id.strip().lower()
                is_ghostty_only = (not (slot.origin_win.tmux_pane or "").strip()) and orig_bundle == GHOSTTY_BUNDLE_ID
                reprobe = self._safe_probe(
                    slot.shim_instance_id, want_bundle_id=orig_bundle, want_title_for_hwnd=slot.origin_win.hwnd
                )
                if (reprobe is not None and reprobe.clipboard_seq == slot.clipboard_seq
                        and reprobe.key_count_available and reprobe.key_down_count is not None
                        and reprobe.paste_shortcut_seq == slot.arm_paste_shortcut_seq
                        and not (is_ghostty_only and reprobe.app_instances > 1)):
                    same_win = reprobe.bundle_id.lower() == orig_bundle and reprobe.hwnd == slot.origin_win.hwnd
                    if not same_win:
                        next_mode, next_away_title = "away", ""
                    else:
                        cur_title = (reprobe.title or "").strip()
                        orig_ax_title = (slot.origin_win.raw_ax_title or "").strip()
                        can_distinguish = (
                            bool(cur_title)
                            and (not orig_ax_title or cur_title != orig_ax_title)
                            and slot.wrong_target_count < self.MAX_WRONG_TARGET_TITLE_RETRIES
                        )
                        next_mode = "same_window_away"
                        next_away_title = cur_title if can_distinguish else ""
                    with self._dp_lock:
                        if (self._rearm_allowed and not self._closed and self._gen == slot.gen
                                and self._slot is None and not self._is_expired(slot)
                                and not self._root_cancel_token.is_cancelled()):
                            slot.mode = next_mode
                            slot.away_title = next_away_title
                            slot.wrong_target_count += 1
                            self._slot = slot
                            rearmed = True
                            self._dp_cv.notify_all()
        finally:
            with self._dp_lock:
                if self._inflight == (slot.seq_id, slot.gen):
                    self._inflight = None
                self._rearm_allowed = False
                if not rearmed and self._slot is slot:
                    self._slot = None; self._dp_cv.notify_all()
        if pasted and self._on_pasted_after is not None:
            try: self._on_pasted_after(slot.seq_id, slot.origin_win)
            except Exception: pass

    def _worker_loop(self) -> None:
        while True:
            with self._dp_lock:
                while not self._closed and self._slot is None:
                    self._dp_cv.wait()
                if self._closed:
                    return
                slot = self._slot
                assert slot is not None
                if self._is_expired(slot):
                    self._slot = None; continue
                self._dp_cv.wait(timeout=self._poll_interval_sec)
                if self._closed:
                    return
                if self._slot is not slot or self._gen != slot.gen:
                    continue
                if self._is_expired(slot):
                    self._slot = None; continue
                cur_mode, cur_away_title = slot.mode, slot.away_title
                orig_bundle, orig_hwnd = slot.origin_win.bundle_id.strip().lower(), slot.origin_win.hwnd
                exp_cseq = slot.clipboard_seq
                exp_paste_seq = slot.arm_paste_shortcut_seq
                is_ghostty_only = (not (slot.origin_win.tmux_pane or "").strip()) and orig_bundle == GHOSTTY_BUNDLE_ID
            probe = self._probe_slot(slot)
            if (probe is None or probe.clipboard_seq != exp_cseq
                    or not probe.key_count_available or probe.key_down_count is None
                    or probe.paste_shortcut_seq != exp_paste_seq
                    or (is_ghostty_only and probe.app_instances > 1)):
                self._clear_slot_if_same(slot)
                continue
            same_win = probe.bundle_id.lower() == orig_bundle and probe.hwnd == orig_hwnd
            if cur_mode == "away":
                if not same_win:
                    continue
                self._consume_and_deliver(slot, probe)
            else:
                if not same_win:
                    with self._dp_lock:
                        if self._slot is slot and self._gen == slot.gen:
                            slot.mode = "away"
                            slot.away_title = ""
                    continue
                cur_title = probe.title.strip()
                if cur_away_title and cur_title and cur_title != cur_away_title:
                    self._consume_and_deliver(slot, probe)
