"""Minimal macOS deferred auto-paste controller (single leaf lock, lazy single thread)."""
from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Callable

from .app_scope import GHOSTTY_BUNDLE_ID, MACOS_TERMINAL_BUNDLE_IDS, MACOS_TERMINALS
from .cancel import CancelToken
from .platform_common import DeferredProbeResult, ForegroundWindow, normalize_title_for_drift


def _deferred_target_label(origin_win: ForegroundWindow) -> str:
    return "tmux" if (origin_win.tmux_pane or "").strip() else "Ghostty"


def _normalize_external_reason(reason: str, default: str) -> str:
    clean = (reason or "").strip()
    if not clean:
        return default
    return "manual_cancel" if clean == "cancel" else clean


def is_deferred_target_multi_instance(
    origin_win: ForegroundWindow,
    *,
    current_bundle_id: str = "",
    current_app_instances: int = 0,
) -> bool:
    """Return True iff the deferred target app is known to have multiple running instances."""
    if origin_win.app_instances > 1:
        return True
    orig_bundle = (origin_win.bundle_id or "").strip().lower()
    cur_bundle = (current_bundle_id or "").strip().lower()
    return bool(orig_bundle and cur_bundle == orig_bundle and current_app_instances > 1)


def is_deferred_paste_eligible(origin_win: ForegroundWindow, *, platform_kind: str) -> bool:
    """Return True iff ``origin_win`` matches the macOS Ghostty / tmux direct-paste allowlist."""
    if (platform_kind != "macos" or origin_win.origin_drifted or origin_win.tty_ambiguous
            or origin_win.ghostty_window_fallback or origin_win.hwnd <= 0
            or is_deferred_target_multi_instance(origin_win)):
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
        return True
    return False


@dataclass(slots=True)
class _DeferredSlot:
    gen: int; seq_id: int; origin_win: ForegroundWindow; text: str
    clipboard_seq: int; shim_instance_id: int
    mono_deadline: float; wall_deadline: float; armed_mono: float
    mode: str; away_title: str = ""; arm_paste_shortcut_seq: int = 0
    wrong_target_count: int = 0; cancel_reason: str = ""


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
        log_fn: Callable[[str], None] | None = None,
        clock_fn: Callable[[], float] = time.monotonic, wall_clock_fn: Callable[[], float] = time.time,
        poll_interval_sec: float = POLL_INTERVAL_SEC, input_release_step_sec: float = INPUT_RELEASE_STEP_SEC,
        input_release_max_sec: float = INPUT_RELEASE_MAX_SEC, settle_sec: float = SETTLE_QUIET_SEC,
        deliver_budget_sec: float = DELIVER_BUDGET_SEC,
    ) -> None:
        self._platform_kind, self._deliver_lock = platform_kind, deliver_lock
        self._probe_fn, self._deliver_fn = probe_fn, deliver_fn
        self._root_cancel_token = root_cancel_token
        self._on_pasted_locked, self._on_pasted_after = on_pasted_locked, on_pasted_after
        self._log_fn = log_fn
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
        self._inflight_slot: _DeferredSlot | None = None
        self._rearm_allowed = False
        self._closed = False
        self._thread: threading.Thread | None = None

    def _log(self, message: str) -> None:
        if self._log_fn is not None:
            try: self._log_fn(message)
            except Exception: pass

    def _log_disarmed(self, seq_id: int, reason: str) -> None:
        self._log(f"deferred_paste disarmed (seq={seq_id}, reason={reason})")

    @staticmethod
    def _probe_failure_reason(
        probe: DeferredProbeResult | None, slot: _DeferredSlot, *, check_target: bool = False
    ) -> str | None:
        if probe is None:
            return "probe_failed"
        if probe.clipboard_seq != slot.clipboard_seq:
            return "clipboard_changed"
        if probe.paste_shortcut_seq != slot.arm_paste_shortcut_seq:
            return "paste_shortcut"
        if not probe.key_count_available or probe.key_down_count is None:
            return "key_count_unavailable"
        orig_bundle = slot.origin_win.bundle_id.strip().lower()
        if is_deferred_target_multi_instance(
            slot.origin_win,
            current_bundle_id=probe.bundle_id,
            current_app_instances=probe.app_instances,
        ):
            return "multi_instance"
        if not check_target:
            return None
        if probe.bundle_id.lower() != orig_bundle or probe.hwnd != slot.origin_win.hwnd:
            return "focus_changed"
        if slot.mode == "same_window_away" and slot.away_title:
            cur_title = normalize_title_for_drift(probe.title)
            if not cur_title or cur_title == slot.away_title:
                return "focus_changed"
        return None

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

    def _invalidate_locked(
        self, *, seq_id: int | None, reason: str, bump_gen: bool, close: bool = False
    ) -> tuple[bool, int | None]:
        """Invalidate waiting or in-flight slot under ``_dp_lock``.

        Waiting ``_slot`` is cleared immediately (caller logs ``disarmed`` outside lock).
        In-flight ``_inflight_slot`` only records its first ``cancel_reason`` so
        ``_consume_and_deliver`` remains the single owner of its terminal log.
        """
        slot = self._slot
        inflight = self._inflight_slot if (self._inflight_slot is not None and self._inflight_slot.gen == self._gen) else None
        hit_slot = slot if (slot is not None and (seq_id is None or slot.seq_id == seq_id)) else None
        hit_inflight = inflight if (inflight is not None and (seq_id is None or inflight.seq_id == seq_id)) else None
        matched = hit_slot is not None or hit_inflight is not None
        disarmed_seq: int | None = None
        if hit_slot is not None:
            disarmed_seq = hit_slot.seq_id
            self._slot = None
        if hit_inflight is not None and not hit_inflight.cancel_reason:
            hit_inflight.cancel_reason = reason
        if close:
            self._closed = True
        did_bump = bump_gen and (seq_id is None or matched)
        if did_bump:
            self._gen += 1
        if seq_id is None or matched or not bump_gen:
            self._rearm_allowed = False
        if close or did_bump or hit_slot is not None:
            self._dp_cv.notify_all()
        return matched, disarmed_seq

    def bump_generation(self, reason: str = "") -> int:
        eff_reason = _normalize_external_reason(reason, "generation_bumped")
        with self._dp_lock:
            _, disarmed_seq = self._invalidate_locked(seq_id=None, reason=eff_reason, bump_gen=True)
            new_gen = self._gen
        if disarmed_seq is not None:
            self._log_disarmed(disarmed_seq, eff_reason)
        return new_gen

    def cancel_matching(self, seq_id: int | None = None, *, reason: str = "") -> bool:
        """Disarm & bump generation iff ``seq_id is None`` or it matches the active armed/in-flight ``seq_id``."""
        eff_reason = _normalize_external_reason(reason, "manual_cancel")
        with self._dp_lock:
            matched, disarmed_seq = self._invalidate_locked(seq_id=seq_id, reason=eff_reason, bump_gen=True)
        if disarmed_seq is not None:
            self._log_disarmed(disarmed_seq, eff_reason)
        return matched

    def disarm(self, reason: str = "") -> bool:
        eff_reason = _normalize_external_reason(reason, "disarmed")
        with self._dp_lock:
            _, disarmed_seq = self._invalidate_locked(seq_id=None, reason=eff_reason, bump_gen=False)
        if disarmed_seq is not None:
            self._log_disarmed(disarmed_seq, eff_reason)
        return disarmed_seq is not None

    def shutdown(self) -> threading.Thread | None:
        with self._dp_lock:
            _, disarmed_seq = self._invalidate_locked(seq_id=None, reason="close", bump_gen=True, close=True)
            th = self._thread
        if disarmed_seq is not None:
            self._log_disarmed(disarmed_seq, "close")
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
        if is_deferred_target_multi_instance(
            origin_win,
            current_bundle_id=probe.bundle_id,
            current_app_instances=probe.app_instances,
        ):
            return False
        orig_ax_title = normalize_title_for_drift(origin_win.raw_ax_title or "")
        if probe.bundle_id.lower() != orig_bundle or probe.hwnd != origin_win.hwnd:
            mode, away_title = "away", ""
        else:
            cur_title = normalize_title_for_drift(probe.title or "")
            if orig_ax_title and cur_title and cur_title != orig_ax_title:
                mode, away_title = "same_window_away", cur_title
            else:
                return False
        arm_paste_seq = paste_shortcut_seq if paste_shortcut_seq is not None else probe.paste_shortcut_seq
        now_mono = self._clock_fn()
        slot = _DeferredSlot(
            gen=capture_gen, seq_id=seq_id, origin_win=origin_win, text=text,
            clipboard_seq=clipboard_seq, shim_instance_id=shim_instance_id,
            mono_deadline=now_mono + float(timeout_sec),
            wall_deadline=self._wall_clock_fn() + float(timeout_sec),
            armed_mono=now_mono, mode=mode, away_title=away_title,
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
        self._log(
            f"deferred_paste armed (seq={seq_id}, target={_deferred_target_label(origin_win)}, "
            f"timeout_sec={timeout_sec}, mode={mode})"
        )
        return True

    def _remaining_sec(self, slot: _DeferredSlot) -> float:
        return min(
            slot.mono_deadline - self._clock_fn(),
            slot.wall_deadline - self._wall_clock_fn(),
        )

    def _is_expired(self, slot: _DeferredSlot) -> bool:
        return self._remaining_sec(slot) <= 0.0

    def _clear_slot_if_same(self, slot: _DeferredSlot, *, reason: str = "") -> None:
        disarmed_seq: int | None = None
        with self._dp_lock:
            if self._slot is slot:
                self._slot = None; self._dp_cv.notify_all()
                if reason:
                    disarmed_seq = slot.seq_id
        if disarmed_seq is not None:
            self._log_disarmed(disarmed_seq, reason)

    def _wait_interruptible(self, slot: _DeferredSlot, duration_sec: float) -> bool:
        end_ts = self._clock_fn() + max(0.0, duration_sec)
        expired_seq: int | None = None
        with self._dp_lock:
            while True:
                if self._closed or self._slot is not slot or self._gen != slot.gen:
                    return False
                if self._is_expired(slot):
                    self._slot = None; expired_seq = slot.seq_id
                    break
                if (rem := end_ts - self._clock_fn()) <= 0.0:
                    return True
                self._dp_cv.wait(timeout=rem)
        if expired_seq is not None:
            self._log_disarmed(expired_seq, "expired")
        return False

    @staticmethod
    def _matches_target(probe: DeferredProbeResult | None, slot: _DeferredSlot) -> bool:
        return DeferredPasteController._probe_failure_reason(probe, slot, check_target=True) is None

    def _probe_slot(self, slot: _DeferredSlot) -> DeferredProbeResult | None:
        want_title = slot.origin_win.hwnd if (slot.mode == "same_window_away" and slot.away_title) else 0
        return self._safe_probe(
            slot.shim_instance_id,
            want_bundle_id=slot.origin_win.bundle_id.strip().lower(),
            want_title_for_hwnd=want_title,
        )

    def _consume_and_deliver(self, slot: _DeferredSlot, initial_probe: DeferredProbeResult) -> None:
        result = "aborted"
        rearmed = False
        disarm_reason = "aborted"
        elapsed_ms = 0
        wrong_target_log = ""
        orig_bundle = slot.origin_win.bundle_id.strip().lower()
        try:
            cur = initial_probe
            if cur.mouse_buttons_down or cur.modifiers_down:
                rel_dl = self._clock_fn() + self._input_release_max_sec
                while True:
                    if (rem := rel_dl - self._clock_fn()) <= 0.0:
                        disarm_reason = "input_held"; return
                    if not self._wait_interruptible(slot, min(self._input_release_step_sec, rem)):
                        return
                    cur = self._probe_slot(slot)
                    if self._clock_fn() >= rel_dl:
                        disarm_reason = "input_held"; return
                    if (reason := self._probe_failure_reason(cur, slot, check_target=True)) is not None:
                        disarm_reason = reason; return
                    assert cur is not None
                    if not cur.mouse_buttons_down and not cur.modifiers_down:
                        break
            base_key = cur.key_down_count
            if base_key is None or not cur.key_count_available:
                disarm_reason = "key_count_unavailable"; return
            if not self._wait_interruptible(slot, self._settle_sec):
                return
            post = self._probe_slot(slot)
            if (reason := self._probe_failure_reason(post, slot, check_target=True)) is not None:
                disarm_reason = reason; return
            assert post is not None
            if post.key_down_count != base_key:
                disarm_reason = "key_activity"; return
            if post.mouse_buttons_down or post.modifiers_down:
                disarm_reason = "input_held"; return
            if not self._deliver_lock.acquire(blocking=False):
                disarm_reason = "deliver_lock_busy"; return
            try:
                with self._dp_lock:
                    rem_sec = self._remaining_sec(slot)
                    valid = not self._closed and self._slot is slot and self._gen == slot.gen and rem_sec > 0.0
                    if valid:
                        self._slot = None
                        self._inflight_slot = slot
                        self._rearm_allowed = True
                    elif rem_sec <= 0.0:
                        disarm_reason = "expired"
                if not valid:
                    return
                eff_budget = min(self._deliver_budget_sec, rem_sec)
                if eff_budget <= 0.0:
                    disarm_reason = "expired"; return
                def _pre_commit_ok() -> bool:
                    return (
                        not self.is_generation_stale(slot.gen)
                        and not self._root_cancel_token.is_cancelled()
                        and self._remaining_sec(slot) > 0.0
                    )
                try:
                    res = self._deliver_fn(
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
                    res = "aborted"
                if res is True or res == "pasted":
                    result = "pasted"
                    elapsed_ms = max(0, int(round((self._clock_fn() - slot.armed_mono) * 1000.0)))
                    if self._on_pasted_locked is not None:
                        try: self._on_pasted_locked()
                        except Exception: pass
                elif res == "wrong_target":
                    result = "wrong_target"
                elif self._is_expired(slot):
                    disarm_reason = "expired"
            finally:
                self._deliver_lock.release()
            if result == "wrong_target":
                reprobe = self._safe_probe(
                    slot.shim_instance_id, want_bundle_id=orig_bundle, want_title_for_hwnd=slot.origin_win.hwnd
                )
                if (reason := self._probe_failure_reason(reprobe, slot)) is not None:
                    disarm_reason = reason
                else:
                    assert reprobe is not None
                    same_win = reprobe.bundle_id.lower() == orig_bundle and reprobe.hwnd == slot.origin_win.hwnd
                    parked_reason = ""
                    if not same_win:
                        next_mode, next_away_title = "away", ""
                    else:
                        cur_title = normalize_title_for_drift(reprobe.title or "")
                        orig_ax_title = normalize_title_for_drift(slot.origin_win.raw_ax_title or "")
                        next_mode = "same_window_away"
                        if slot.wrong_target_count >= self.MAX_WRONG_TARGET_TITLE_RETRIES:
                            next_away_title, parked_reason = "", "retry_limit"
                        elif not cur_title:
                            next_away_title, parked_reason = "", "empty_title"
                        elif orig_ax_title and cur_title == orig_ax_title:
                            next_away_title, parked_reason = "", "title_indistinguishable"
                        else:
                            next_away_title = cur_title
                    with self._dp_lock:
                        if (self._rearm_allowed and not self._closed and self._gen == slot.gen
                                and self._slot is None and not self._is_expired(slot)
                                and not self._root_cancel_token.is_cancelled()):
                            was_first = slot.wrong_target_count == 0
                            mode_changed = next_mode != slot.mode
                            became_parked = bool(parked_reason) and not (slot.mode == "same_window_away" and not slot.away_title)
                            slot.mode, slot.away_title = next_mode, next_away_title
                            slot.wrong_target_count += 1
                            self._slot, self._inflight_slot, self._rearm_allowed = slot, None, False
                            rearmed = True
                            self._dp_cv.notify_all()
                            if was_first or mode_changed or became_parked:
                                wt_used = min(slot.wrong_target_count, self.MAX_WRONG_TARGET_TITLE_RETRIES)
                                reason_sfx = f", reason={parked_reason}" if parked_reason else ""
                                wrong_target_log = (
                                    f"deferred_paste wrong_target (seq={slot.seq_id}, "
                                    f"target={_deferred_target_label(slot.origin_win)}, "
                                    f"retries={wt_used}/{self.MAX_WRONG_TARGET_TITLE_RETRIES}, "
                                    f"mode={next_mode}, parked={'true' if parked_reason else 'false'}{reason_sfx})"
                                )
                        elif self._is_expired(slot):
                            disarm_reason = "expired"
        finally:
            emit_disarm_reason = ""
            with self._dp_lock:
                was_inflight = self._inflight_slot is slot
                if was_inflight:
                    self._inflight_slot = None
                self._rearm_allowed = False
                cleared_waiting = (not rearmed) and (self._slot is slot)
                if cleared_waiting:
                    self._slot = None; self._dp_cv.notify_all()
                if result != "pasted" and not rearmed and (was_inflight or cleared_waiting):
                    emit_disarm_reason = slot.cancel_reason or disarm_reason
            if wrong_target_log:
                self._log(wrong_target_log)
            if emit_disarm_reason:
                self._log_disarmed(slot.seq_id, emit_disarm_reason)
        if result == "pasted":
            self._log(
                f"deferred_paste delivered (seq={slot.seq_id}, "
                f"target={_deferred_target_label(slot.origin_win)}, elapsed_ms={elapsed_ms})"
            )
            if self._on_pasted_after is not None:
                try: self._on_pasted_after(slot.seq_id, slot.origin_win)
                except Exception: pass

    def _worker_loop(self) -> None:
        while True:
            expired_seq: int | None = None
            with self._dp_lock:
                while not self._closed and self._slot is None:
                    self._dp_cv.wait()
                if self._closed:
                    return
                slot = self._slot
                assert slot is not None
                if not self._is_expired(slot):
                    self._dp_cv.wait(timeout=self._poll_interval_sec)
                if self._closed:
                    return
                if self._slot is not slot or self._gen != slot.gen:
                    continue
                if self._is_expired(slot):
                    self._slot = None; expired_seq = slot.seq_id
                else:
                    cur_mode, cur_away_title = slot.mode, slot.away_title
                    orig_bundle, orig_hwnd = slot.origin_win.bundle_id.strip().lower(), slot.origin_win.hwnd
            if expired_seq is not None:
                self._log_disarmed(expired_seq, "expired")
                continue
            probe = self._probe_slot(slot)
            if (disarm_reason := self._probe_failure_reason(probe, slot)) is not None:
                self._clear_slot_if_same(slot, reason=disarm_reason)
                continue
            assert probe is not None
            same_win = probe.bundle_id.lower() == orig_bundle and probe.hwnd == orig_hwnd
            if cur_mode == "away":
                if same_win:
                    self._consume_and_deliver(slot, probe)
            elif not same_win:
                with self._dp_lock:
                    if self._slot is slot and self._gen == slot.gen:
                        slot.mode, slot.away_title = "away", ""
            else:
                cur_title = normalize_title_for_drift(probe.title)
                if cur_away_title and cur_title and cur_title != cur_away_title:
                    self._consume_and_deliver(slot, probe)
