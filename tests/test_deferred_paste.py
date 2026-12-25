"""Unit & integration tests for macOS deferred auto-paste (Phase 1: Ghostty + tmux)."""
from __future__ import annotations

import io
import json
from pathlib import Path
import re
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
from agent_voice_input.cancel import CancelToken
from agent_voice_input.config import (
    Config,
    ConfigError,
    DeliveryConfig,
    load_config,
)
from agent_voice_input.config_toml import _parse_simple_toml
from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance, _Stage1State
from agent_voice_input.deferred_paste import (
    PendingDeliveryMailbox,
    is_deferred_paste_eligible,
    is_deferred_target_multi_instance,
)
from agent_voice_input.hud import (
    format_copied_hud_text,
    format_deferred_pasted_hud_text,
)
from agent_voice_input.platform_common import (
    DeferredProbeResult,
    ForegroundWindow,
    PasteOutcome,
)
from agent_voice_input.platform_macos import _GHOSTTY_INPUT_SCRIPT, MacOSPlatform
from agent_voice_input.refiner_core import NoopRefiner


def _ghostty_win(
    *,
    hwnd: int = 101,
    title: str = "tab-1",
    raw_ax_title: str = "",
    surface_id: str = "surf-uuid-1",
    tmux_socket: str = "",
    tmux_pane: str = "",
    origin_drifted: bool = False,
    tty_ambiguous: bool = False,
    app_instances: int = 1,
    ghostty_window_fallback: bool = False,
) -> ForegroundWindow:
    return ForegroundWindow(
        hwnd=hwnd,
        process="Ghostty",
        title=title,
        bundle_id="com.mitchellh.ghostty",
        surface_id=surface_id,
        tty="/dev/ttys001",
        tmux_socket=tmux_socket,
        tmux_pane=tmux_pane,
        origin_drifted=origin_drifted,
        tty_ambiguous=tty_ambiguous,
        app_instances=app_instances,
        ghostty_window_fallback=ghostty_window_fallback,
        raw_ax_title=raw_ax_title,
    )


def _terminal_tmux_win(
    *,
    hwnd: int = 202,
    title: str = "tmux-1",
    raw_ax_title: str = "",
    tmux_socket: str = "/tmp/tmux-501/default",
    tmux_pane: str = "%3",
    app_instances: int = 1,
) -> ForegroundWindow:
    return ForegroundWindow(
        hwnd=hwnd,
        process="Terminal",
        title=title,
        bundle_id="com.apple.Terminal",
        tty="/dev/ttys002",
        tmux_socket=tmux_socket,
        tmux_pane=tmux_pane,
        app_instances=app_instances,
        raw_ax_title=raw_ax_title,
    )


def _probe_res(
    *,
    bundle_id: str = "com.apple.Safari",
    app_pid: int = 0,
    hwnd: int = 0,
    title: str = "",
    clipboard_seq: int | None = 10,
    mouse_buttons_down: bool = False,
    modifiers_down: bool = False,
    key_down_count: int | None = 5,
    key_count_available: bool = True,
    paste_shortcut_seq: int = 0,
    app_instances: int = 1,
    process: str = "",
    current_fallback_id: int = 0,
    consumed_fallback_ids: tuple[int, ...] = (),
    restore_pending: bool = False,
) -> DeferredProbeResult:
    return DeferredProbeResult(
        bundle_id=bundle_id,
        app_pid=app_pid,
        hwnd=hwnd,
        title=title,
        clipboard_seq=clipboard_seq,
        mouse_buttons_down=mouse_buttons_down,
        modifiers_down=modifiers_down,
        key_down_count=key_down_count,
        key_count_available=key_count_available,
        paste_shortcut_seq=paste_shortcut_seq,
        app_instances=app_instances,
        process=process,
        current_fallback_id=current_fallback_id,
        consumed_fallback_ids=consumed_fallback_ids,
        restore_pending=restore_pending,
    )


class _DummyAsr(BaseAsrProvider):
    provider_name = "dummy"

    def __init__(self) -> None:
        pass

    def transcribe(self, wav_bytes: bytes, **kwargs):
        del wav_bytes, kwargs
        return AsrResult(text="hello deferred", provider="dummy", model="m1")


class TestDeferredPasteConfigAndHud(unittest.TestCase):
    def test_default_disabled_and_valid_bounds_tomllib_and_py310_parser(self) -> None:
        cfg_def = Config()
        self.assertEqual(cfg_def.delivery.deferred_paste_timeout_sec, 0)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            for val in (0, 10, 120, 600):
                toml_txt = f"[delivery]\ndeferred_paste_timeout_sec = {val}\n"
                p.write_text(toml_txt, encoding="utf-8")
                cfg, _ = load_config(config_path=p, env={"HOME": td}, load_default_env_files=False)
                self.assertEqual(cfg.delivery.deferred_paste_timeout_sec, val)
                parsed_310 = _parse_simple_toml(toml_txt)
                self.assertEqual(parsed_310["delivery"]["deferred_paste_timeout_sec"], val)

    def test_invalid_delivery_config_values_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.toml"
            bad_cases = [
                "[delivery]\ndeferred_paste_timeout_sec = -1\n",
                "[delivery]\ndeferred_paste_timeout_sec = 1\n",
                "[delivery]\ndeferred_paste_timeout_sec = 9\n",
                "[delivery]\ndeferred_paste_timeout_sec = 601\n",
                "[delivery]\ndeferred_paste_timeout_sec = true\n",
                "[delivery]\ndeferred_paste_timeout_sec = 30.5\n",
                '[delivery]\ndeferred_paste_timeout_sec = "abc"\n',
                "[delivery]\nunknown_key = 1\n",
                'delivery = "bad"\n',
            ]
            for raw in bad_cases:
                p.write_text(raw, encoding="utf-8")
                with self.assertRaises(ConfigError, msg=f"expected ConfigError for {raw!r}"):
                    load_config(config_path=p, env={"HOME": td}, load_default_env_files=False)

    def test_hud_bilingual_copy(self) -> None:
        self.assertEqual(format_copied_hud_text("deferred_armed", "zh"), "✓ 已复制 · 切回自动填入")
        self.assertEqual(format_copied_hud_text("deferred_armed", "en"), "✓ Copied · auto-paste on return")
        self.assertEqual(format_copied_hud_text("focus_changed", "zh"), "✓ 已复制(窗口已切换)")
        self.assertEqual(format_deferred_pasted_hud_text("zh"), "✓ 已自动填入")
        self.assertEqual(format_deferred_pasted_hud_text("en"), "✓ Auto-pasted")


class TestDeferredPasteEligibility(unittest.TestCase):
    def test_allowlist_positive_and_negative(self) -> None:
        self.assertTrue(is_deferred_paste_eligible(_ghostty_win(), platform_kind="macos"))
        self.assertTrue(is_deferred_paste_eligible(_terminal_tmux_win(), platform_kind="macos"))
        self.assertTrue(
            is_deferred_paste_eligible(
                _ghostty_win(tmux_socket="/tmp/tmux-501/default", tmux_pane="%9"),
                platform_kind="macos",
            )
        )
        # Non-macOS rejected
        self.assertFalse(is_deferred_paste_eligible(_ghostty_win(), platform_kind="wsl"))
        self.assertFalse(is_deferred_paste_eligible(_ghostty_win(), platform_kind="linux"))
        self.assertFalse(is_deferred_paste_eligible(_ghostty_win(), platform_kind=""))
        # Multi-instance Ghostty (including primary instance with valid surface_id) / drifted / ambiguous / missing hwnd rejected
        self.assertFalse(
            is_deferred_paste_eligible(
                _ghostty_win(app_instances=2),
                platform_kind="macos",
            )
        )
        # Ghostty with non-empty tmux_pane but empty tmux_socket strictly rejected (never falls back to Ghostty surface!)
        self.assertFalse(
            is_deferred_paste_eligible(
                _ghostty_win(tmux_pane="%9", tmux_socket=""),
                platform_kind="macos",
            )
        )
        self.assertFalse(
            is_deferred_paste_eligible(
                _terminal_tmux_win(tmux_pane="%3", tmux_socket=""),
                platform_kind="macos",
            )
        )
        self.assertFalse(
            is_deferred_paste_eligible(
                _ghostty_win(surface_id="", ghostty_window_fallback=True),
                platform_kind="macos",
            )
        )
        self.assertFalse(
            is_deferred_paste_eligible(_ghostty_win(ghostty_window_fallback=True), platform_kind="macos")
        )
        self.assertFalse(
            is_deferred_paste_eligible(_ghostty_win(origin_drifted=True), platform_kind="macos")
        )
        self.assertFalse(
            is_deferred_paste_eligible(_ghostty_win(tty_ambiguous=True), platform_kind="macos")
        )
        self.assertFalse(
            is_deferred_paste_eligible(_ghostty_win(hwnd=0), platform_kind="macos")
        )
        # Terminal.app without tmux rejected (no Cmd+V channel in Phase 1)
        self.assertFalse(
            is_deferred_paste_eligible(
                ForegroundWindow(hwnd=202, process="Terminal", bundle_id="com.apple.Terminal", tty="/dev/ttys002"),
                platform_kind="macos",
            )
        )
        # Non-terminal apps rejected (Safari, WeChat, Grok Bot, VS Code)
        for proc, bid in (
            ("Safari", "com.apple.Safari"),
            ("WeChat", "com.tencent.xinWeChat"),
            ("Grok Bot", "com.grokbot.desktop"),
            ("Code", "com.microsoft.VSCode"),
        ):
            self.assertFalse(
                is_deferred_paste_eligible(
                    ForegroundWindow(hwnd=303, process=proc, bundle_id=bid, surface_id="x", tmux_pane="%1", tmux_socket="/tmp/s"),
                    platform_kind="macos",
                )
            )


class TestPendingDeliveryMailbox(unittest.TestCase):
    def _make_controller(
        self,
        *,
        probe_fn,
        deliver_fn=None,
        deliver_lock: threading.Lock | None = None,
        clock_fn=time.monotonic,
        wall_clock_fn=time.time,
        on_pasted_locked=None,
        on_pasted_after=None,
        log_fn=None,
        poll_interval_sec: float = 0.015,
        input_release_step_sec: float = 0.01,
        input_release_max_sec: float = 0.08,
        settle_sec: float = 0.025,
    ) -> PendingDeliveryMailbox:
        return PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=deliver_lock or threading.Lock(),
            probe_fn=probe_fn,
            deliver_fn=deliver_fn or (lambda *a, **kw: True),
            root_cancel_token=CancelToken(),
            on_pasted_locked=on_pasted_locked,
            on_pasted_after=on_pasted_after,
            log_fn=log_fn,
            clock_fn=clock_fn,
            wall_clock_fn=wall_clock_fn,
            poll_interval_sec=poll_interval_sec,
            input_release_step_sec=input_release_step_sec,
            input_release_max_sec=input_release_max_sec,
            settle_sec=settle_sec,
        )

    def test_disabled_zero_threads_created(self) -> None:
        ctrl = self._make_controller(probe_fn=lambda *a, **kw: None)
        self.assertFalse(
            ctrl.enqueue(
                origin_win=_ghostty_win(),
                text="hi",
                seq_id=1,
                fallback_id=10,
                shim_instance_id=1,
                timeout_sec=0,
            )
        )
        self.assertFalse(ctrl.has_worker_thread())
        self.assertFalse(ctrl.is_armed())
        ctrl.close()

    @staticmethod
    def _make_disarm_logger(logs: list[str] | None = None):
        evt = threading.Event()

        def _log(msg: str) -> None:
            if logs is not None:
                logs.append(msg)
            if "deferred_paste disarmed" in msg:
                evt.set()

        return evt, _log

    def test_cross_app_return_auto_pastes_once(self) -> None:
        win = _ghostty_win()
        state = {"in_origin": False}
        delivered: list[tuple[str, int, int, int | None]] = []
        done_evt = threading.Event()
        second_deliver_evt = threading.Event()
        after_events: list[int] = []
        locked_cleared: list[bool] = []

        def _probe(shim_id: int, **kw):
            self.assertEqual(shim_id, 7)
            if not state["in_origin"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=42, key_down_count=5)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=5)

        def _deliver(text, origin_win, *, seq_id, expected_fallback_id, shim_instance_id, expected_key_down_count, **kw):
            delivered.append((text, seq_id, expected_fallback_id, expected_key_down_count))
            if len(delivered) > 1:
                second_deliver_evt.set()
            return True

        ctrl = self._make_controller(
            probe_fn=_probe,
            deliver_fn=_deliver,
            on_pasted_locked=lambda _clip=False: locked_cleared.append(True),
            on_pasted_after=lambda sid, w: (after_events.append(sid), done_evt.set()),
        )
        try:
            armed = ctrl.enqueue(
                origin_win=win, text="deploy now", seq_id=3,
                fallback_id=42, shim_instance_id=7, timeout_sec=60,
            )
            self.assertTrue(armed)
            self.assertTrue(ctrl.has_worker_thread())
            self.assertTrue(ctrl.is_armed())
            state["in_origin"] = True
            self.assertTrue(done_evt.wait(timeout=3.0))
            self.assertEqual(delivered, [("deploy now", 3, 42, 5)])
            self.assertEqual(locked_cleared, [True])
            self.assertEqual(after_events, [3])
            self.assertFalse(ctrl.is_armed())
            # Stays disarmed (one-shot)
            self.assertFalse(second_deliver_evt.wait(timeout=0.06))
            self.assertEqual(len(delivered), 1)
        finally:
            ctrl.close()

    def test_same_window_tab_switch_away_and_return_via_ax_title(self) -> None:
        # Polluted title (e.g. with tmux pane appended) differs from raw_ax_title; controller compares raw_ax_title only!
        win = _ghostty_win(title="claude-code extra-pane", raw_ax_title="claude-code")
        phase = {"cur": "tab2"}  # tab2 -> safari -> tab2 -> tab1
        counts = {"tab2_init": 0, "tab2_after_rearm": 0}
        delivered: list[str] = []
        deliver_attempts: list[str] = []
        tab2_init_polled = threading.Event()
        safari_away_evt = threading.Event()
        tab2_rearmed_evt = threading.Event()
        tab2_no_spam_evt = threading.Event()
        done_evt = threading.Event()
        seen_title_hwnds: list[int] = []

        def _probe(shim_id: int, *, want_bundle_id="", want_title_for_hwnd=0, **kw):
            seen_title_hwnds.append(want_title_for_hwnd)
            cur = phase["cur"]
            if cur == "safari":
                if want_title_for_hwnd == 0:
                    safari_away_evt.set()
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, title="", clipboard_seq=9, key_down_count=2)
            if cur == "tab2":
                if not safari_away_evt.is_set():
                    counts["tab2_init"] += 1
                    if counts["tab2_init"] >= 3:
                        tab2_init_polled.set()
                elif tab2_rearmed_evt.is_set() and want_title_for_hwnd == 101:
                    counts["tab2_after_rearm"] += 1
                    if counts["tab2_after_rearm"] >= 2:
                        tab2_no_spam_evt.set()
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="other-tab", clipboard_seq=9, key_down_count=2)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="claude-code", clipboard_seq=9, key_down_count=2)

        def _deliver(txt, *a, **kw):
            deliver_attempts.append(phase["cur"])
            if phase["cur"] != "tab1":
                return "wrong_target"
            delivered.append(txt)
            return "pasted"

        def _log(msg: str) -> None:
            if "deferred_paste wrong_target" in msg:
                tab2_rearmed_evt.set()

        ctrl = self._make_controller(
            probe_fn=_probe,
            deliver_fn=_deliver,
            on_pasted_after=lambda sid, w: done_evt.set(),
            log_fn=_log,
        )
        try:
            self.assertTrue(
                ctrl.enqueue(
                    origin_win=win, text="tab return ok", seq_id=5,
                    fallback_id=9, shim_instance_id=2, timeout_sec=60,
                )
            )
            self.assertTrue(tab2_init_polled.wait(timeout=3.0))
            self.assertEqual(delivered, [])
            self.assertEqual(deliver_attempts, [])
            # Leave window to Safari -> switches mode to "away" without disarming
            phase["cur"] = "safari"
            self.assertTrue(safari_away_evt.wait(timeout=3.0))
            self.assertTrue(ctrl.is_armed())
            # Return to Ghostty Tab 2 (wrong surface) -> single wrong_target check transitions back to same_window_away (no spam!)
            phase["cur"] = "tab2"
            self.assertTrue(tab2_rearmed_evt.wait(timeout=3.0))
            self.assertTrue(tab2_no_spam_evt.wait(timeout=3.0))
            self.assertTrue(ctrl.is_armed())
            self.assertEqual(delivered, [])
            self.assertEqual(deliver_attempts.count("tab2"), 1)
            # Switch back to Tab 1 -> triggers delivery!
            phase["cur"] = "tab1"
            self.assertTrue(done_evt.wait(timeout=3.0))
            self.assertEqual(delivered, ["tab return ok"])
            self.assertIn(101, seen_title_hwnds)
        finally:
            ctrl.close()

    def test_cross_app_return_to_wrong_tab_preserves_slot_until_right_tab(self) -> None:
        win = _ghostty_win(title="surface-A", raw_ax_title="tab-A")
        phase = {"cur": "safari"}
        counts = {"tabB_after_rearm": 0}
        delivered: list[str] = []
        attempts: list[str] = []
        tabB_rearmed_evt = threading.Event()
        tabB_no_spam_evt = threading.Event()
        done_evt = threading.Event()

        def _probe(*a, **kw):
            cur = phase["cur"]
            if cur == "safari":
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, title="", clipboard_seq=12, key_down_count=3)
            if cur == "tabB":
                if tabB_rearmed_evt.is_set():
                    counts["tabB_after_rearm"] += 1
                    if counts["tabB_after_rearm"] >= 2:
                        tabB_no_spam_evt.set()
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="tab-B", clipboard_seq=12, key_down_count=3)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="tab-A", clipboard_seq=12, key_down_count=3)

        def _deliver(txt, *a, **kw):
            attempts.append(phase["cur"])
            if phase["cur"] != "tabA":
                return "wrong_target"
            delivered.append(txt)
            return "pasted"

        def _log(msg: str) -> None:
            if "deferred_paste wrong_target" in msg:
                tabB_rearmed_evt.set()

        ctrl = self._make_controller(
            probe_fn=_probe,
            deliver_fn=_deliver,
            on_pasted_after=lambda *a: done_evt.set(),
            log_fn=_log,
        )
        try:
            self.assertTrue(
                ctrl.enqueue(origin_win=win, text="cross-app tab ok", seq_id=7, fallback_id=12, shim_instance_id=1, timeout_sec=60)
            )
            # Return from Safari to wrong tab (tab-B) -> wrong_target preserves slot & parks on away_title="tab-B" (no spam!)
            phase["cur"] = "tabB"
            self.assertTrue(tabB_rearmed_evt.wait(timeout=3.0))
            self.assertTrue(tabB_no_spam_evt.wait(timeout=3.0))
            self.assertTrue(ctrl.is_armed())
            self.assertEqual(delivered, [])
            self.assertEqual(attempts, ["tabB"])
            # Switch to correct tab (tab-A) -> delivers once!
            phase["cur"] = "tabA"
            self.assertTrue(done_evt.wait(timeout=3.0))
            self.assertEqual(delivered, ["cross-app tab ok"])
        finally:
            ctrl.close()

    def test_cross_app_dynamic_title_update_and_same_title_wrong_tab_no_spam(self) -> None:
        # Case A: background agent updates Tab 1 title while user is in Safari -> returning to Tab 1 still auto-pastes!
        win = _ghostty_win(title="claude-old", raw_ax_title="claude-old")
        state_a = {"in_origin": False}
        delivered_a: list[str] = []
        done_a = threading.Event()

        def _probe_a(*a, **kw):
            if not state_a["in_origin"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, title="", clipboard_seq=14, key_down_count=4)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="claude-updated-live", clipboard_seq=14, key_down_count=4)

        ctrl_a = self._make_controller(
            probe_fn=_probe_a,
            deliver_fn=lambda txt, *a, **kw: (delivered_a.append(txt), "pasted")[1],
            on_pasted_after=lambda *a: done_a.set(),
        )
        try:
            self.assertTrue(ctrl_a.enqueue(origin_win=win, text="dynamic title ok", seq_id=11, fallback_id=14, shim_instance_id=1, timeout_sec=60))
            state_a["in_origin"] = True
            self.assertTrue(done_a.wait(timeout=3.0))
            self.assertEqual(delivered_a, ["dynamic title ok"])
        finally:
            ctrl_a.close()

        # Case B: wrong tab shares exact same title as origin ("zsh") -> wrong_target parks without 400ms AppleScript spam,
        #         and leaving window then returning to right tab succeeds.
        win_b = _ghostty_win(title="zsh", raw_ax_title="zsh")
        phase_b = {"cur": "safari"}
        counts_b = {"tabB_after_park": 0, "safari_after_park": 0}
        attempts_b: list[str] = []
        delivered_b: list[str] = []
        tabB_parked_evt = threading.Event()
        tabB_no_spam_evt = threading.Event()
        safari_seen_evt = threading.Event()
        done_b = threading.Event()

        def _probe_b(*a, **kw):
            cur = phase_b["cur"]
            if cur == "safari":
                if tabB_parked_evt.is_set():
                    counts_b["safari_after_park"] += 1
                    if counts_b["safari_after_park"] >= 2:
                        safari_seen_evt.set()
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, title="", clipboard_seq=15, key_down_count=6)
            if cur == "tabB" and tabB_parked_evt.is_set():
                counts_b["tabB_after_park"] += 1
                if counts_b["tabB_after_park"] >= 3:
                    tabB_no_spam_evt.set()
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="zsh", clipboard_seq=15, key_down_count=6)

        def _deliver_b(txt, *a, **kw):
            attempts_b.append(phase_b["cur"])
            if phase_b["cur"] != "tabA":
                return "wrong_target"
            delivered_b.append(txt)
            return "pasted"

        def _log_b(msg: str) -> None:
            if "reason=title_indistinguishable" in msg:
                tabB_parked_evt.set()

        ctrl_b = self._make_controller(
            probe_fn=_probe_b,
            deliver_fn=_deliver_b,
            on_pasted_after=lambda *a: done_b.set(),
            log_fn=_log_b,
        )
        try:
            self.assertTrue(ctrl_b.enqueue(origin_win=win_b, text="same title ok", seq_id=12, fallback_id=15, shim_instance_id=1, timeout_sec=60))
            phase_b["cur"] = "tabB"
            self.assertTrue(tabB_parked_evt.wait(timeout=3.0))
            self.assertTrue(tabB_no_spam_evt.wait(timeout=3.0))
            self.assertTrue(ctrl_b.is_armed())
            self.assertEqual(attempts_b, ["tabB"])  # called ONCE, zero polling spam!
            # Leave to Safari then return to right tab A
            phase_b["cur"] = "safari"
            self.assertTrue(safari_seen_evt.wait(timeout=3.0))
            phase_b["cur"] = "tabA"
            self.assertTrue(done_b.wait(timeout=3.0))
            self.assertEqual(delivered_b, ["same title ok"])
        finally:
            ctrl_b.close()

    def test_same_window_identical_or_empty_raw_ax_title_refuses_arm(self) -> None:
        win = _ghostty_win(title="same-title", raw_ax_title="same-title")
        ctrl = self._make_controller(
            probe_fn=lambda *a, **kw: _probe_res(
                bundle_id="com.mitchellh.ghostty", hwnd=101, title="same-title", clipboard_seq=11
            )
        )
        self.assertFalse(
            ctrl.enqueue(
                origin_win=win, text="hi", seq_id=1,
                fallback_id=11, shim_instance_id=1, timeout_sec=60,
            )
        )
        # Empty probe title also refuses
        ctrl2 = self._make_controller(
            probe_fn=lambda *a, **kw: _probe_res(
                bundle_id="com.mitchellh.ghostty", hwnd=101, title="", clipboard_seq=11
            )
        )
        self.assertFalse(
            ctrl2.enqueue(
                origin_win=win, text="hi", seq_id=1,
                fallback_id=11, shim_instance_id=1, timeout_sec=60,
            )
        )
        # Terminal with polluted title ("Terminal — tmux-pane") but matching raw_ax_title ("Terminal") refuses false arm!
        term_win = _terminal_tmux_win(title="Terminal tmux-pane", raw_ax_title="Terminal")
        ctrl3 = self._make_controller(
            probe_fn=lambda *a, **kw: _probe_res(
                bundle_id="com.apple.Terminal", hwnd=202, title="Terminal", clipboard_seq=11
            )
        )
        self.assertFalse(
            ctrl3.enqueue(
                origin_win=term_win, text="hi", seq_id=1,
                fallback_id=11, shim_instance_id=1, timeout_sec=60,
            )
        )
        # Missing raw_ax_title on same window refuses arm even if title differs from probe.title
        no_raw_win = _terminal_tmux_win(title="Terminal tmux-pane", raw_ax_title="")
        self.assertFalse(
            ctrl3.enqueue(
                origin_win=no_raw_win, text="hi", seq_id=1,
                fallback_id=11, shim_instance_id=1, timeout_sec=60,
            )
        )
        ctrl.close()
        ctrl2.close()
        ctrl3.close()

    def test_mouse_drag_release_succeeds_and_held_timeout_aborts(self) -> None:
        win = _ghostty_win()
        # Case A: mouse released within 800ms budget -> delivers
        step = {"n": 0}
        done_evt = threading.Event()
        delivered: list[str] = []

        def _probe_release(*a, **kw):
            step["n"] += 1
            if step["n"] == 1:
                return _probe_res(bundle_id="com.apple.Finder", hwnd=0, clipboard_seq=5, key_down_count=10)
            if step["n"] <= 3:
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=5, mouse_buttons_down=True, key_down_count=10)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=5, mouse_buttons_down=False, key_down_count=10)

        ctrl = self._make_controller(
            probe_fn=_probe_release,
            deliver_fn=lambda txt, *a, **kw: (delivered.append(txt), True)[1],
            on_pasted_after=lambda *a: done_evt.set(),
            input_release_step_sec=0.01,
            input_release_max_sec=0.25,
        )
        try:
            self.assertTrue(ctrl.enqueue(origin_win=win, text="after drag", seq_id=1, fallback_id=5, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(done_evt.wait(timeout=3.0))
            self.assertEqual(delivered, ["after drag"])
        finally:
            ctrl.close()

        # Case B: modifier stays held beyond max -> v0.27.14 skips without disarming, then delivers once released!
        called_b: list[str] = []
        done_b = threading.Event()
        held_cycles_b = threading.Event()
        state_b = {"n": 0, "held": True}

        def _probe_stuck(*a, **kw):
            state_b["n"] += 1
            if state_b["n"] == 1:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=6, key_down_count=1)
            if state_b["n"] >= 6:
                held_cycles_b.set()
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=6, modifiers_down=state_b["held"], key_down_count=1)

        ctrl_b = self._make_controller(
            probe_fn=_probe_stuck,
            deliver_fn=lambda txt, *a, **kw: (called_b.append(txt), True)[1],
            on_pasted_after=lambda *a: done_b.set(),
            input_release_step_sec=0.01,
            input_release_max_sec=0.03,
        )
        try:
            self.assertTrue(ctrl_b.enqueue(origin_win=win, text="after_release", seq_id=2, fallback_id=6, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(held_cycles_b.wait(timeout=3.0))
            self.assertTrue(ctrl_b.is_armed())
            self.assertEqual(called_b, [])
            state_b["held"] = False
            self.assertTrue(done_b.wait(timeout=3.0))
            self.assertEqual(called_b, ["after_release"])
        finally:
            ctrl_b.close()

    def test_keydown_during_settle_defers_without_interrupting_and_delivers_when_quiet(self) -> None:
        win = _ghostty_win()
        calls = {"n": 0}
        delivered: list[str] = []
        done_evt = threading.Event()
        typing_seen = threading.Event()

        def _probe(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=20, key_down_count=100)
            if calls["n"] == 2:
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=20, key_down_count=100)
            if calls["n"] == 3:
                typing_seen.set()
                # User typed during settle -> skip this cycle without disarming
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=20, key_down_count=101)
            # Subsequent quiet cycle -> delivers cleanly!
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=20, key_down_count=101)

        ctrl = self._make_controller(
            probe_fn=_probe,
            deliver_fn=lambda txt, *a, **kw: (delivered.append(txt), True)[1],
            on_pasted_after=lambda *a: done_evt.set(),
        )
        try:
            self.assertTrue(ctrl.enqueue(origin_win=win, text="after quiet", seq_id=1, fallback_id=20, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(typing_seen.wait(timeout=3.0))
            self.assertTrue(done_evt.wait(timeout=3.0))
            self.assertEqual(delivered, ["after quiet"])
        finally:
            ctrl.close()

    def test_cmd_v_before_first_return_poll_disarms_without_double_paste(self) -> None:
        """User switches back and immediately presses Cmd+V -> consumed_fallback_ids disarms without double paste."""
        win = _ghostty_win()
        calls = {"n": 0}
        delivered: list[str] = []
        disarmed_evt, log_fn = self._make_disarm_logger()

        def _probe(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=25, current_fallback_id=25, key_down_count=10, paste_shortcut_seq=3)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=25, consumed_fallback_ids=(25,), key_down_count=11, paste_shortcut_seq=4)

        ctrl = self._make_controller(
            probe_fn=_probe,
            deliver_fn=lambda txt, *a, **kw: (delivered.append(txt), True)[1],
            log_fn=log_fn,
        )
        try:
            self.assertTrue(ctrl.enqueue(origin_win=win, text="no manual double", seq_id=1, fallback_id=25, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(disarmed_evt.wait(timeout=3.0))
            self.assertFalse(ctrl.is_armed())
            self.assertEqual(delivered, [])
        finally:
            ctrl.close()

    def test_cmd_v_between_clipboard_write_and_arm_refuses_arm(self) -> None:
        """If fallback_id is already in consumed_fallback_ids before enqueue, refuse enqueue cleanly."""
        win = _ghostty_win()
        ctrl = self._make_controller(
            probe_fn=lambda *a, **kw: _probe_res(
                bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=26, consumed_fallback_ids=(26,), key_down_count=10, paste_shortcut_seq=6
            )
        )
        try:
            self.assertFalse(
                ctrl.enqueue(
                    origin_win=win, text="already pasted manually", seq_id=2,
                    fallback_id=26, shim_instance_id=1, timeout_sec=60,
                )
            )
            self.assertFalse(ctrl.is_armed())
            self.assertFalse(ctrl.has_worker_thread())
        finally:
            ctrl.close()

    def test_cancel_matching_during_inflight_delivery_blocks_pre_commit_check(self) -> None:
        """Exact cancel_matching(seq_id) while delivery is in-flight blocks commit."""
        win = _ghostty_win()
        in_deliver = threading.Event()
        release_deliver = threading.Event()
        deliver_done = threading.Event()
        pre_commit_after_cancel: list[bool] = []
        step = {"n": 0}

        def _probe(*a, **kw):
            step["n"] += 1
            if step["n"] == 1:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=27, key_down_count=3)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=27, key_down_count=3)

        def _deliver(txt, *a, pre_commit_check=None, **kw):
            del txt, a, kw
            assert pre_commit_check is not None
            self.assertTrue(pre_commit_check())
            in_deliver.set()
            release_deliver.wait(timeout=3.0)
            ok_now = bool(pre_commit_check())
            pre_commit_after_cancel.append(ok_now)
            deliver_done.set()
            return "pasted" if ok_now else "aborted"

        ctrl = self._make_controller(probe_fn=_probe, deliver_fn=_deliver)
        try:
            self.assertTrue(
                ctrl.enqueue(
                    origin_win=win, text="cancel in flight", seq_id=42,
                    fallback_id=27, shim_instance_id=1, timeout_sec=60,
                )
            )
            self.assertTrue(in_deliver.wait(timeout=3.0))
            # Unrelated seq_id still returns False and does not invalidate pre_commit_check
            self.assertFalse(ctrl.cancel_matching(999))
            # Matching seq_id returns True and immediately invalidates pre_commit_check!
            self.assertTrue(ctrl.cancel_matching(42))
            release_deliver.set()
            self.assertTrue(deliver_done.wait(timeout=3.0))
            self.assertEqual(pre_commit_after_cancel, [False])
            self.assertFalse(ctrl.is_armed())
        finally:
            release_deliver.set()
            ctrl.close()

    def test_cancel_matching_stale_inflight_a_does_not_invalidate_new_generation_b(self) -> None:
        """A in-flight -> invalidate_through(101) -> cancel_matching(101) must NOT block newer seq_id=102 from enqueuing."""
        win = _ghostty_win()
        in_deliver_a = threading.Event()
        release_deliver_a = threading.Event()
        deliver_a_done = threading.Event()
        disarmed_a, log_a = self._make_disarm_logger()
        a_pre_commit_res: list[bool] = []
        phase = {"cur": "away"}

        def _probe(*a, **kw):
            if phase["cur"] == "away":
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=28, key_down_count=4)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=28, key_down_count=4)

        def _deliver(txt, *a, pre_commit_check=None, **kw):
            del txt, a, kw
            assert pre_commit_check is not None
            in_deliver_a.set()
            release_deliver_a.wait(timeout=3.0)
            ok_now = bool(pre_commit_check())
            a_pre_commit_res.append(ok_now)
            deliver_a_done.set()
            return "pasted" if ok_now else "aborted"

        ctrl = self._make_controller(probe_fn=_probe, deliver_fn=_deliver, log_fn=log_a)
        try:
            self.assertTrue(
                ctrl.enqueue(
                    origin_win=win, text="utt A", seq_id=101,
                    fallback_id=28, shim_instance_id=1, timeout_sec=60,
                )
            )
            phase["cur"] = "origin"
            self.assertTrue(in_deliver_a.wait(timeout=3.0))

            # Global invalidation through 101 invalidates A but allows newer seq_id=102
            ctrl.invalidate_through(101, reason="session_inactive")
            self.assertFalse(ctrl.cancel_matching(101))

            release_deliver_a.set()
            self.assertTrue(deliver_a_done.wait(timeout=3.0))
            self.assertTrue(disarmed_a.wait(timeout=3.0))
            self.assertEqual(a_pre_commit_res, [False])

            # B (seq_id=102 > 101) finishes with focus away -> enqueue succeeds!
            phase["cur"] = "away"
            self.assertTrue(
                ctrl.enqueue(
                    origin_win=win, text="utt B", seq_id=102,
                    fallback_id=29, shim_instance_id=1, timeout_sec=60,
                )
            )
            self.assertTrue(ctrl.is_armed())
        finally:
            release_deliver_a.set()
            ctrl.close()

    def test_key_count_unavailable_refuses_arm_and_second_ghostty_disarms(self) -> None:
        win = _ghostty_win()
        # key_count_available=False refuses arming immediately
        ctrl_no_perm = self._make_controller(
            probe_fn=lambda *a, **kw: _probe_res(
                bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=30, key_down_count=0, key_count_available=False
            )
        )
        try:
            self.assertFalse(
                ctrl_no_perm.enqueue(origin_win=win, text="blocked", seq_id=1, fallback_id=30, shim_instance_id=1, timeout_sec=60)
            )
            self.assertFalse(ctrl_no_perm.has_worker_thread())
        finally:
            ctrl_no_perm.close()

        # Second Ghostty instance launched during wait disarms silently
        step = {"n": 0}
        delivered: list[str] = []
        disarmed_m, log_m = self._make_disarm_logger()

        def _probe_multi(*a, **kw):
            step["n"] += 1
            if step["n"] == 1:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=31, app_instances=0)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=31, app_instances=2)

        ctrl_m = self._make_controller(
            probe_fn=_probe_multi,
            deliver_fn=lambda txt, *a, **kw: (delivered.append(txt), True)[1],
            log_fn=log_m,
        )
        try:
            self.assertTrue(ctrl_m.enqueue(origin_win=win, text="no multi", seq_id=2, fallback_id=31, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(disarmed_m.wait(timeout=3.0))
            self.assertFalse(ctrl_m.is_armed())
            self.assertEqual(delivered, [])
        finally:
            ctrl_m.close()

    def test_clipboard_change_preserves_slot_while_shim_disconnect_disarms(self) -> None:
        win = _ghostty_win()
        # 1) External clipboard change (seq 50 -> 99, without 50 in consumed_fallback_ids) preserves slot!
        step_c = {"n": 0}
        done_c = threading.Event()
        delivered_c: list[str] = []

        def _probe_clip_change(*a, **kw):
            step_c["n"] += 1
            if step_c["n"] == 1:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=50, current_fallback_id=50)
            if step_c["n"] == 2:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=99, current_fallback_id=0)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=99, current_fallback_id=0)

        ctrl_c = self._make_controller(
            probe_fn=_probe_clip_change,
            deliver_fn=lambda txt, *a, **kw: (delivered_c.append(txt), True)[1],
            on_pasted_after=lambda *a: done_c.set(),
        )
        try:
            self.assertTrue(ctrl_c.enqueue(origin_win=win, text="survives clip change", seq_id=1, fallback_id=50, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(done_c.wait(timeout=3.0))
            self.assertEqual(delivered_c, ["survives clip change"])
        finally:
            ctrl_c.close()

        # 2) Shim disconnect (probe returns None) disarms cleanly
        step_d = {"n": 0}
        disarmed_evt, log_fn = self._make_disarm_logger()

        def _probe_disc(*a, **kw):
            step_d["n"] += 1
            if step_d["n"] == 1:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=50)
            return None

        ctrl_d = self._make_controller(probe_fn=_probe_disc, log_fn=log_fn)
        try:
            self.assertTrue(ctrl_d.enqueue(origin_win=win, text="x", seq_id=1, fallback_id=50, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(disarmed_evt.wait(timeout=3.0))
            self.assertFalse(ctrl_d.is_armed())
        finally:
            ctrl_d.close()

    def test_wall_clock_expiry_disarms_across_sleep(self) -> None:
        win = _ghostty_win()
        wall_now = {"t": 1000.0}
        mono_now = {"t": 10.0}
        delivered: list[str] = []
        disarmed_evt, log_fn = self._make_disarm_logger()

        def _probe(*a, **kw):
            # Even if window is back, wall clock jumped past deadline (laptop slept 20min)
            return _probe_res(
                bundle_id="com.apple.Safari" if wall_now["t"] < 1500.0 else "com.mitchellh.ghostty",
                hwnd=0 if wall_now["t"] < 1500.0 else 101,
                clipboard_seq=7,
            )

        ctrl = self._make_controller(
            probe_fn=_probe,
            deliver_fn=lambda txt, *a, **kw: (delivered.append(txt), True)[1],
            log_fn=log_fn,
            clock_fn=lambda: mono_now["t"],
            wall_clock_fn=lambda: wall_now["t"],
        )
        try:
            self.assertTrue(ctrl.enqueue(origin_win=win, text="sleep test", seq_id=1, fallback_id=7, shim_instance_id=1, timeout_sec=60))
            wall_now["t"] = 2000.0  # monotonic barely moved, wall clock jumped +1000s
            self.assertTrue(disarmed_evt.wait(timeout=3.0))
            self.assertFalse(ctrl.is_armed())
            self.assertEqual(delivered, [])
        finally:
            ctrl.close()

    def test_deliver_lock_busy_retries_without_disarming_and_delivers_on_release(self) -> None:
        win = _ghostty_win()
        dlock = threading.Lock()
        dlock.acquire()
        step = {"n": 0}
        busy_seen = threading.Event()
        done_evt = threading.Event()
        delivered: list[str] = []

        def _probe(*a, **kw):
            step["n"] += 1
            if step["n"] == 1:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=3, key_down_count=1)
            if step["n"] >= 4:
                busy_seen.set()
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=3, key_down_count=1)

        ctrl = self._make_controller(
            probe_fn=_probe,
            deliver_fn=lambda txt, *a, **kw: (delivered.append(txt), True)[1],
            on_pasted_after=lambda *a: done_evt.set(),
            deliver_lock=dlock,
        )
        try:
            self.assertTrue(ctrl.enqueue(origin_win=win, text="busy_then_ok", seq_id=1, fallback_id=3, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(busy_seen.wait(timeout=3.0))
            self.assertTrue(ctrl.is_armed())
            self.assertEqual(delivered, [])
            dlock.release()
            self.assertTrue(done_evt.wait(timeout=3.0))
            self.assertEqual(delivered, ["busy_then_ok"])
        finally:
            if dlock.locked():
                dlock.release()
            ctrl.close()

    def test_invalidate_through_prevents_stale_utterance_a_arming_after_global_clear(self) -> None:
        win = _ghostty_win()
        ctrl = self._make_controller(
            probe_fn=lambda *a, **kw: _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=8)
        )
        try:
            ctrl.invalidate_through(10, reason="session_inactive")
            # Stale utterance seq_id <= 10 cannot enqueue; newer seq_id=11 can
            self.assertFalse(
                ctrl.enqueue(
                    origin_win=win, text="late A", seq_id=10,
                    fallback_id=8, shim_instance_id=1, timeout_sec=60,
                )
            )
            self.assertFalse(ctrl.is_armed())
            self.assertFalse(ctrl.has_worker_thread())
            self.assertTrue(
                ctrl.enqueue(
                    origin_win=win, text="fresh B", seq_id=11,
                    fallback_id=9, shim_instance_id=1, timeout_sec=60,
                )
            )
            self.assertTrue(ctrl.is_armed())
        finally:
            ctrl.close()

    def test_close_exits_promptly_during_long_poll(self) -> None:
        win = _ghostty_win()
        ctrl = self._make_controller(
            probe_fn=lambda *a, **kw: _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=1),
            poll_interval_sec=5.0,
        )
        self.assertTrue(ctrl.enqueue(origin_win=win, text="x", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60))
        t0 = time.monotonic()
        ctrl.close(timeout_sec=2.0)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertFalse(ctrl.is_armed())

    def test_same_window_spinner_animation_does_not_consume_wrong_target_retries_and_returns_cleanly(self) -> None:
        spinners = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏", "✳", "✢", "✶", "✻", "✽")

        # Case A: armed directly in same_window_away on another Ghostty tab running an animated spinner.
        win_a = _ghostty_win(title="✳ origin-agent", raw_ax_title="✳ origin-agent")
        st_a = {"phase": "other", "polls": 0}
        attempts_a: list[str] = []; delivered_a: list[str] = []; logs_a: list[str] = []
        done_a, enough_a = threading.Event(), threading.Event()

        def _probe_a(*a, **kw):
            sp = spinners[st_a["polls"] % len(spinners)]
            st_a["polls"] += 1
            if st_a["phase"] == "other":
                if st_a["polls"] >= 14:
                    enough_a.set()
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title=f"{sp} other-agent", clipboard_seq=71, key_down_count=4)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title=f"{sp} origin-agent", clipboard_seq=71, key_down_count=4)

        def _deliver_a(txt, *a, **kw):
            attempts_a.append(st_a["phase"])
            if st_a["phase"] != "origin":
                return "wrong_target"
            delivered_a.append(txt)
            return "pasted"

        ctrl_a = self._make_controller(
            probe_fn=_probe_a, deliver_fn=_deliver_a, on_pasted_after=lambda *a: done_a.set(),
            log_fn=logs_a.append, poll_interval_sec=0.008, settle_sec=0.015,
        )
        try:
            self.assertTrue(ctrl_a.enqueue(origin_win=win_a, text="spinner case A", seq_id=21, fallback_id=71, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(enough_a.wait(timeout=3.0))
            self.assertTrue(ctrl_a.is_armed())
            self.assertEqual(attempts_a, [])
            self.assertEqual([ln for ln in logs_a if "wrong_target" in ln], [])
            st_a["phase"] = "origin"
            self.assertTrue(done_a.wait(timeout=3.0))
            self.assertEqual(attempts_a, ["origin"])
            self.assertEqual(delivered_a, ["spinner case A"])
        finally:
            ctrl_a.close()

        # Case B: away (Safari) -> wrong tab running animated spinner -> single wrong_target re-arms same_window_away;
        # 12+ spinner ticks must NOT call deliver_fn again or log again; switching back to origin delivers once.
        win_b = _ghostty_win(title="✳ claude-tab-1", raw_ax_title="✳ claude-tab-1")
        st_b = {"phase": "safari", "polls": 0}
        attempts_b: list[str] = []; delivered_b: list[str] = []; logs_b: list[str] = []
        done_b, enough_b = threading.Event(), threading.Event()

        def _probe_b(*a, **kw):
            if st_b["phase"] == "safari":
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, title="", clipboard_seq=72, key_down_count=9)
            if st_b["phase"] == "tab2":
                sp = spinners[st_b["polls"] % len(spinners)]
                st_b["polls"] += 1
                if st_b["polls"] >= 16:
                    enough_b.set()
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title=f"{sp} codex-tab-2", clipboard_seq=72, key_down_count=9)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="✳ claude-tab-1", clipboard_seq=72, key_down_count=9)

        def _deliver_b(txt, *a, **kw):
            attempts_b.append(st_b["phase"])
            if st_b["phase"] != "tab1":
                return "wrong_target"
            delivered_b.append(txt)
            return "pasted"

        ctrl_b = self._make_controller(
            probe_fn=_probe_b, deliver_fn=_deliver_b, on_pasted_after=lambda *a: done_b.set(),
            log_fn=logs_b.append, poll_interval_sec=0.008, settle_sec=0.015,
        )
        try:
            self.assertTrue(ctrl_b.enqueue(origin_win=win_b, text="spinner case B", seq_id=22, fallback_id=72, shim_instance_id=1, timeout_sec=60))
            st_b["phase"] = "tab2"
            self.assertTrue(enough_b.wait(timeout=3.0))
            self.assertTrue(ctrl_b.is_armed())
            self.assertEqual(attempts_b, ["tab2"])
            wt_logs_b = [ln for ln in logs_b if "wrong_target" in ln]
            self.assertEqual(len(wt_logs_b), 1)
            self.assertIn("retries=1/8, mode=same_window_away, parked=false", wt_logs_b[0])
            st_b["phase"] = "tab1"
            self.assertTrue(done_b.wait(timeout=3.0))
            self.assertEqual(delivered_b, ["spinner case B"])
            self.assertEqual(attempts_b, ["tab2", "tab1"])
        finally:
            ctrl_b.close()

        # Case C: identical normalized title differing only by spinner or spinner-only title refuses try_arm;
        # AND returning from Safari to a wrong tab whose normalized title matches origin immediately parks
        # (parked=true, reason=title_indistinguishable) with zero further deliver_fn calls across spinner ticks!
        win_same = _ghostty_win(title="⠋ shared-agent", raw_ax_title="⠋ shared-agent")
        for idx, probe_title in enumerate(("⠸ shared-agent", "⠋"), start=23):
            c_refuse = self._make_controller(
                probe_fn=lambda *a, _t=probe_title, _i=idx, **kw: _probe_res(
                    bundle_id="com.mitchellh.ghostty", hwnd=101, title=_t, clipboard_seq=50 + _i
                )
            )
            try:
                self.assertFalse(c_refuse.enqueue(origin_win=win_same, text="refuse", seq_id=idx, fallback_id=50 + idx, shim_instance_id=1, timeout_sec=60))
            finally:
                c_refuse.close()

        st_c = {"phase": "safari", "polls": 0}
        attempts_c: list[str] = []; logs_c: list[str] = []
        parked_c, polls_after_park_c = threading.Event(), threading.Event()

        def _probe_c(*a, **kw):
            if st_c["phase"] == "safari":
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, title="", clipboard_seq=75, key_down_count=5)
            sp = spinners[(st_c["polls"] + 3) % len(spinners)]
            st_c["polls"] += 1
            if parked_c.is_set() and st_c["polls"] >= 12:
                polls_after_park_c.set()
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title=f"{sp} shared-agent", clipboard_seq=75, key_down_count=5)

        def _log_c(msg: str) -> None:
            logs_c.append(msg)
            if "reason=title_indistinguishable" in msg:
                parked_c.set()

        ctrl_c = self._make_controller(
            probe_fn=_probe_c,
            deliver_fn=lambda *a, **kw: (attempts_c.append("wrong"), "wrong_target")[1],
            log_fn=_log_c, poll_interval_sec=0.008, settle_sec=0.0,
        )
        try:
            self.assertTrue(ctrl_c.enqueue(origin_win=win_same, text="park immediately", seq_id=25, fallback_id=75, shim_instance_id=1, timeout_sec=60))
            st_c["phase"] = "wrong_same_title"
            self.assertTrue(parked_c.wait(timeout=3.0), msg=f"logs_c={logs_c!r}")
            self.assertTrue(polls_after_park_c.wait(timeout=3.0))
            self.assertTrue(ctrl_c.is_armed())
            self.assertEqual(attempts_c, ["wrong"])
            wt_c = [ln for ln in logs_c if "wrong_target" in ln]
            self.assertEqual(len(wt_c), 1)
            self.assertIn("retries=1/8, mode=same_window_away, parked=true, reason=title_indistinguishable", wt_c[0])
        finally:
            ctrl_c.close()

    def test_settle_title_switch_back_to_spinner_variant_of_away_tab_aborts_delivery(self) -> None:
        win = _ghostty_win(title="✳ tab-A", raw_ax_title="✳ tab-A")
        step = {"n": 0}
        delivered: list[str] = []
        away_again_seen = threading.Event()
        away_reprobed = threading.Event()
        away_polls = {"n": 0}
        done_evt = threading.Event()
        allow_return = {"ok": False}

        def _probe(*a, **kw):
            step["n"] += 1
            if step["n"] == 1:
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="⠋ tab-B", clipboard_seq=79, key_down_count=4)
            if step["n"] == 2:
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="✳ tab-A", clipboard_seq=79, key_down_count=4)
            if not allow_return["ok"]:
                away_again_seen.set()
                away_polls["n"] += 1
                if away_polls["n"] >= 3:
                    away_reprobed.set()
                # During settle, user switched back to wrong tab-B whose spinner ticked from ⠋ to ⠹!
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="⠹ tab-B", clipboard_seq=79, key_down_count=4)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="✳ tab-A", clipboard_seq=79, key_down_count=4)

        ctrl = self._make_controller(
            probe_fn=_probe,
            deliver_fn=lambda txt, *a, **kw: (delivered.append(txt), "pasted")[1],
            on_pasted_after=lambda *a: done_evt.set(),
            poll_interval_sec=0.008, settle_sec=0.015,
        )
        try:
            self.assertTrue(ctrl.enqueue(origin_win=win, text="only paste on tab A", seq_id=29, fallback_id=79, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(away_again_seen.wait(timeout=3.0))
            self.assertTrue(away_reprobed.wait(timeout=3.0))
            # Never delivered while back on spinner variant of tab-B, and stays armed in mailbox
            self.assertEqual(delivered, [])
            self.assertTrue(ctrl.is_armed())
            # Returning to tab-A delivers cleanly
            allow_return["ok"] = True
            self.assertTrue(done_evt.wait(timeout=3.0))
            self.assertEqual(delivered, ["only paste on tab A"])
        finally:
            ctrl.close()

    def test_inflight_concurrent_invalidation_emits_single_terminal_log(self) -> None:
        win = _ghostty_win()
        cases = (
            ("cancel_before_commit", "cancel", "respect_pre_commit", "disarmed", "reason=manual_cancel"),
            ("pasted_during_cancel", "cancel", "pasted", "delivered", "target=Ghostty"),
            ("pasted_during_invalidate", "invalidate", "pasted", "delivered", "target=Ghostty"),
            ("pasted_during_shutdown", "shutdown", "pasted", "delivered", "target=Ghostty"),
            ("aborted_during_cancel", "cancel", "aborted", "disarmed", "reason=manual_cancel"),
            ("aborted_during_invalidate", "invalidate", "aborted", "disarmed", "reason=session_inactive"),
            ("aborted_during_shutdown", "shutdown", "aborted", "disarmed", "reason=close"),
        )
        for name, trigger, deliver_mode, expected_kind, expected_frag in cases:
            with self.subTest(case=name):
                in_deliver = threading.Event()
                release_deliver = threading.Event()
                terminal_evt = threading.Event()
                logs: list[str] = []
                phase = {"in_origin": False}

                def _probe(*a, _ph=phase, **kw):
                    if not _ph["in_origin"]:
                        return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=88, key_down_count=3)
                    return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=88, key_down_count=3)

                def _deliver(*a, pre_commit_check=None, _dm=deliver_mode, _in=in_deliver, _rel=release_deliver, **kw):
                    _in.set()
                    _rel.wait(timeout=3.0)
                    if _dm == "respect_pre_commit":
                        return "pasted" if (pre_commit_check is not None and pre_commit_check()) else "aborted"
                    return _dm

                def _log(msg: str, _logs=logs, _ev=terminal_evt) -> None:
                    _logs.append(msg)
                    if "deferred_paste delivered" in msg or "deferred_paste disarmed" in msg:
                        _ev.set()

                ctrl = self._make_controller(
                    probe_fn=_probe, deliver_fn=_deliver, log_fn=_log,
                    poll_interval_sec=0.008, settle_sec=0.0,
                )
                try:
                    self.assertTrue(ctrl.enqueue(origin_win=win, text="race test", seq_id=61, fallback_id=88, shim_instance_id=1, timeout_sec=60))
                    phase["in_origin"] = True
                    self.assertTrue(in_deliver.wait(timeout=3.0))
                    if trigger == "cancel":
                        self.assertTrue(ctrl.cancel_matching(61, reason="cancel"))
                    elif trigger == "invalidate":
                        ctrl.invalidate_through(61, reason="session_inactive")
                    else:
                        ctrl.shutdown()
                    # External invalidation MUST NOT emit a premature disarmed log while in-flight!
                    self.assertEqual([ln for ln in logs if "disarmed" in ln or "delivered" in ln], [])
                    release_deliver.set()
                    self.assertTrue(terminal_evt.wait(timeout=3.0), msg=f"case={name} logs={logs!r}")
                    ctrl.close()
                    term_lines = [ln for ln in logs if "deferred_paste delivered" in ln or "deferred_paste disarmed" in ln]
                    self.assertEqual(len(term_lines), 1, msg=f"case={name} logs={logs!r}")
                    self.assertIn(f"deferred_paste {expected_kind} (seq=61", term_lines[0])
                    self.assertIn(expected_frag, term_lines[0])
                finally:
                    release_deliver.set()
                    ctrl.close()

    def test_lifecycle_logs_cover_reasons_anti_spam_and_zero_privacy_leak(self) -> None:
        secret_speech = "SECRET_SPEECH_DO_NOT_LOG_9911"
        secret_raw_title = "PRIVATE_RAW_AX_TITLE_8822"
        secret_title = "PRIVATE_POLLUTED_TITLE_7733"
        secret_socket = "/tmp/private-tmux-sock-6644/default"

        # 1) Exact elapsed_ms sampled immediately when deliver_fn returns "pasted" (before on_pasted_locked),
        #    tmux target label, zero privacy leak, and no disarm log when idle.
        logs_tmux: list[str] = []
        done_tmux = threading.Event()
        mono_tmux = {"t": 100.0}
        phase_tmux = {"in_origin": False}
        tmux_win = _terminal_tmux_win(
            title=secret_title, raw_ax_title=secret_raw_title, tmux_socket=secret_socket, tmux_pane="%9"
        )

        def _probe_tmux(*a, **kw):
            if not phase_tmux["in_origin"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, title="Safari Private", clipboard_seq=81, key_down_count=2)
            return _probe_res(bundle_id="com.apple.Terminal", hwnd=202, title=secret_raw_title, clipboard_seq=81, key_down_count=2)

        def _deliver_tmux(*a, **kw):
            mono_tmux["t"] = 100.5  # exact 500ms after arming at 100.0
            return "pasted"

        ctrl_tmux = self._make_controller(
            probe_fn=_probe_tmux,
            deliver_fn=_deliver_tmux,
            on_pasted_locked=lambda _clip=False: mono_tmux.__setitem__("t", 105.0),  # post-delivery drift must NOT skew elapsed_ms!
            on_pasted_after=lambda *a: done_tmux.set(),
            log_fn=logs_tmux.append,
            clock_fn=lambda: mono_tmux["t"],
            poll_interval_sec=0.01,
            settle_sec=0.0,
        )
        try:
            self.assertEqual(logs_tmux, [])
            self.assertTrue(ctrl_tmux.enqueue(origin_win=tmux_win, text=secret_speech, seq_id=31, fallback_id=81, shim_instance_id=1, timeout_sec=45))
            phase_tmux["in_origin"] = True
            self.assertTrue(done_tmux.wait(timeout=3.0))
            self.assertEqual(
                logs_tmux,
                [
                    "deferred_paste armed (seq=31, target=tmux, timeout_sec=45, mode=away)",
                    "deferred_paste delivered (seq=31, target=tmux, elapsed_ms=500)",
                ],
            )
            joined_tmux = "\n".join(logs_tmux)
            for forbidden in (secret_speech, secret_raw_title, secret_title, secret_socket, "%9", "Safari Private"):
                self.assertNotIn(forbidden, joined_tmux)
        finally:
            ctrl_tmux.close()

        # 2) Disarm reasons matrix (paste_shortcut, probe_failed, expired, aborted, manual_cancel,
        #    session_inactive, close) — each emits strictly ONE disarmed log!
        win_g = _ghostty_win(title=secret_title, raw_ax_title=secret_raw_title)
        for scenario in (
            "paste_shortcut", "probe_failed", "expired",
            "aborted", "manual_cancel", "session_inactive", "close",
        ):
            with self.subTest(disarm_reason=scenario):
                logs: list[str] = []
                disarmed_evt, log_fn = self._make_disarm_logger(logs)
                step = {"n": 0}
                wall_t = {"t": 1000.0}
                mono_t = {"t": 50.0}

                def _probe(*a, _sc=scenario, _st=step, **kw):
                    _st["n"] += 1
                    if _st["n"] == 1:
                        return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=90, current_fallback_id=90, key_down_count=5, paste_shortcut_seq=2)
                    if _sc == "paste_shortcut":
                        return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=90, consumed_fallback_ids=(90,), key_down_count=5, paste_shortcut_seq=3)
                    if _sc == "probe_failed":
                        return None
                    if _sc == "aborted":
                        return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=90, current_fallback_id=90, key_down_count=5, paste_shortcut_seq=2)
                    return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=90, current_fallback_id=90, key_down_count=5, paste_shortcut_seq=2)

                ctrl = self._make_controller(
                    probe_fn=_probe, deliver_fn=lambda *a, **kw: "aborted", log_fn=log_fn,
                    clock_fn=(lambda: mono_t["t"]) if scenario == "expired" else time.monotonic,
                    wall_clock_fn=(lambda: wall_t["t"]) if scenario == "expired" else time.time,
                    poll_interval_sec=0.01, settle_sec=0.0,
                )
                try:
                    self.assertTrue(ctrl.enqueue(origin_win=win_g, text=secret_speech, seq_id=41, fallback_id=90, shim_instance_id=1, timeout_sec=60))
                    if scenario == "expired":
                        wall_t["t"] = 2000.0
                    elif scenario == "manual_cancel":
                        self.assertTrue(ctrl.cancel_matching(41, reason="cancel"))
                    elif scenario == "session_inactive":
                        ctrl.invalidate_through(41, reason="session_inactive")
                    elif scenario == "close":
                        ctrl.close()
                    self.assertTrue(disarmed_evt.wait(timeout=3.0), msg=f"scenario={scenario} logs={logs!r}")
                    self.assertFalse(ctrl.is_armed())
                    disarm_lines = [ln for ln in logs if "deferred_paste disarmed" in ln]
                    self.assertEqual(disarm_lines, [f"deferred_paste disarmed (seq=41, reason={scenario})"])
                    joined = "\n".join(logs)
                    for forbidden in (secret_speech, secret_raw_title, secret_title):
                        self.assertNotIn(forbidden, joined)
                finally:
                    ctrl.close()

        # 3) wrong_target anti-spam & parked stop: cycling through distinct wrong tabs hits retry_limit=8,
        #    emits ONLY 2 wrong_target logs, and stops calling deliver_fn once parked!
        logs_wt: list[str] = []
        wt_state = {"i": 0, "pending_reprobe": False, "advance_next": False, "deliver_calls": 0, "polls_after_park": 0}
        parked_evt = threading.Event()
        polls_after_park_evt = threading.Event()

        def _probe_wt(*a, **kw):
            if wt_state["i"] == 0:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, title="", clipboard_seq=95, key_down_count=3)
            if wt_state["pending_reprobe"]:
                wt_state["pending_reprobe"] = False
                wt_state["advance_next"] = True
            elif wt_state["advance_next"]:
                wt_state["advance_next"] = False
                wt_state["i"] += 1
            if parked_evt.is_set():
                wt_state["polls_after_park"] += 1
                if wt_state["polls_after_park"] >= 4:
                    polls_after_park_evt.set()
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title=f"PRIVATE_WRONG_TAB_{wt_state['i']}", clipboard_seq=95, key_down_count=3)

        def _deliver_wt(*a, **kw):
            wt_state["deliver_calls"] += 1
            wt_state["pending_reprobe"] = True
            return "wrong_target"

        def _log_wt(msg: str) -> None:
            logs_wt.append(msg)
            if "reason=retry_limit" in msg:
                parked_evt.set()

        ctrl_wt = self._make_controller(
            probe_fn=_probe_wt, deliver_fn=_deliver_wt, log_fn=_log_wt,
            poll_interval_sec=0.006, settle_sec=0.0,
        )
        try:
            self.assertTrue(ctrl_wt.enqueue(origin_win=win_g, text=secret_speech, seq_id=55, fallback_id=95, shim_instance_id=1, timeout_sec=60))
            wt_state["i"] = 1
            self.assertTrue(parked_evt.wait(timeout=3.0), msg=f"logs_wt={logs_wt!r}")
            calls_at_park = wt_state["deliver_calls"]
            self.assertEqual(calls_at_park, PendingDeliveryMailbox.MAX_WRONG_TARGET_TITLE_RETRIES + 1)
            self.assertTrue(polls_after_park_evt.wait(timeout=3.0))
            self.assertEqual(wt_state["deliver_calls"], calls_at_park)
            wt_lines = [ln for ln in logs_wt if "deferred_paste wrong_target" in ln]
            self.assertEqual(
                wt_lines,
                [
                    "deferred_paste wrong_target (seq=55, target=Ghostty, retries=1/8, mode=same_window_away, parked=false)",
                    "deferred_paste wrong_target (seq=55, target=Ghostty, retries=8/8, mode=same_window_away, parked=true, reason=retry_limit)",
                ],
            )
            self.assertNotIn("PRIVATE_WRONG_TAB_", "\n".join(logs_wt))
            self.assertNotIn(secret_raw_title, "\n".join(logs_wt))
        finally:
            ctrl_wt.close()


class TestMacOSPlatformDeferredPaste(unittest.TestCase):
    def _make_macos_plat(self) -> MacOSPlatform:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        cfg = Config(delivery=DeliveryConfig(deferred_paste_timeout_sec=60))
        plat = MacOSPlatform(cfg, env={"HOME": td.name, "PATH": "/usr/bin:/bin"})
        return plat

    def _attach_fake_shim(self, plat: MacOSPlatform, *, instance_id: int = 3, caps=("paste_clip", "deferred_paste")):
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdin = io.StringIO()
        fake_proc._shim_instance_id = instance_id
        fake_writer = mock.MagicMock()
        fake_writer.proc = fake_proc
        fake_writer.is_open = True
        plat._shim = fake_proc
        plat._shim_writer = fake_writer
        plat._spawned_shim = fake_proc
        plat._spawned_ready = True
        plat._shim_caps = frozenset(caps)
        plat._ready.set()
        return fake_proc, fake_writer

    def test_fallback_clipboard_propagates_atomic_seq_and_instance_id(self) -> None:
        plat = self._make_macos_plat()
        _, fake_writer = self._attach_fake_shim(plat, instance_id=5)
        win = _ghostty_win()

        def _fake_clip_rpc(
            payload,
            timeout_sec: float = 5.0,
            *,
            allow_retry: bool = False,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ):
            del payload, timeout_sec, allow_retry, deadline, raise_not_sent
            plat._rpc_tls.last_sent_shim_id = fake_writer.proc._shim_instance_id
            return {
                "ok": True,
                "clipboard": True,
                "reason": "clipboard_only",
                "clipboard_seq": 77,
                "paste_shortcut_seq": 5,
            }

        with mock.patch.object(
            plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "focus_changed\n", "")
        ), mock.patch.object(
            plat,
            "_shim_rpc",
            side_effect=_fake_clip_rpc,
        ):
            out = plat.deliver_text("hello", seq_id=1, origin_window=win, suppress_beep=True)
        self.assertFalse(out.pasted)
        self.assertTrue(out.clipboard)
        self.assertEqual(out.reason, "focus_changed")
        self.assertEqual(out.clipboard_seq, 77)
        self.assertEqual(out.shim_instance_id, 5)
        self.assertEqual(out.paste_shortcut_seq, 5)

    def test_deferred_paste_probe_pins_instance_and_never_retries(self) -> None:
        plat = self._make_macos_plat()
        _, fake_writer = self._attach_fake_shim(plat, instance_id=4)

        # Wrong instance_id -> returns None without calling _shim_rpc (no respawn!)
        with mock.patch.object(plat, "_shim_rpc") as m_rpc:
            self.assertIsNone(plat.deferred_paste_probe(3, want_bundle_id="com.mitchellh.ghostty"))
            m_rpc.assert_not_called()

        # Matching instance_id -> passes target_writer & allow_retry=False
        with mock.patch.object(
            plat,
            "_shim_rpc",
            return_value={
                "ok": True,
                "bundle_id": "com.mitchellh.ghostty",
                "app_pid": 999,
                "app_instances": 1,
                "hwnd": 101,
                "title": "tab-1",
                "clipboard_seq": 42,
                "mouse_buttons_down": False,
                "modifiers_down": False,
                "key_down_count": 12,
                "key_count_available": True,
                "paste_shortcut_seq": 7,
            },
        ) as m_rpc:
            res = plat.deferred_paste_probe(4, want_bundle_id="com.mitchellh.ghostty", want_title_for_hwnd=101)
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res.hwnd, 101)
            self.assertEqual(res.title, "tab-1")
            self.assertEqual(res.clipboard_seq, 42)
            self.assertEqual(res.key_down_count, 12)
            self.assertTrue(res.key_count_available)
            self.assertEqual(res.paste_shortcut_seq, 7)
            self.assertEqual(res.app_instances, 1)
            _, kw = m_rpc.call_args
            self.assertIs(kw["target_writer"], fake_writer)
            self.assertFalse(kw["allow_retry"])

    def test_raw_ax_title_unpolluted_by_terminal_tmux_title_concat(self) -> None:
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)
        with mock.patch.object(
            plat,
            "_shim_rpc",
            return_value={
                "ok": True,
                "hwnd": 202,
                "process": "Terminal",
                "bundle_id": "com.apple.Terminal",
                "pid": 888,
                "app_instances": 0,
                "title": "bash — 80×24",
                "ax_title": "bash — 80×24",
                "document": "",
                "page_url": "",
                "ax_trusted": True,
            },
        ), mock.patch.object(
            plat,
            "_query_apple_terminal_ex",
            return_value=("ok_frontmost", (202, "bash — 80×24", "/dev/ttys002", "bash — 80×24")),
        ), mock.patch.object(
            plat, "_append_tmux_pane_title", return_value="bash — 80×24 tmux-pane-title"
        ), mock.patch.object(
            plat, "_enrich_window_tmux_target", side_effect=lambda w, **kw: w
        ):
            fg = plat.get_foreground_window()
        self.assertEqual(fg.title, "bash — 80×24 tmux-pane-title")
        self.assertEqual(fg.raw_ax_title, "bash — 80×24")

        # Generic terminal branch (Kitty / WezTerm) also propagates raw_ax_title unpolluted
        with mock.patch.object(
            plat,
            "_shim_rpc",
            return_value={
                "ok": True,
                "hwnd": 303,
                "process": "kitty",
                "bundle_id": "net.kovidgoyal.kitty",
                "pid": 999,
                "app_instances": 0,
                "title": "kitty-tab-1",
                "ax_title": "kitty-tab-1",
                "document": "",
                "page_url": "",
                "ax_trusted": True,
            },
        ), mock.patch.object(
            plat, "_append_tmux_pane_title", return_value="kitty-tab-1 tmux-pane-title"
        ), mock.patch.object(
            plat, "_enrich_window_tmux_target", side_effect=lambda w, **kw: w
        ):
            fg_kitty = plat.get_foreground_window()
        self.assertEqual(fg_kitty.title, "kitty-tab-1 tmux-pane-title")
        self.assertEqual(fg_kitty.raw_ax_title, "kitty-tab-1")

    def test_deferred_paste_direct_ghostty_and_tmux_channels(self) -> None:
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)
        g_win = _ghostty_win()
        ok_probe = _probe_res(
            bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=10, paste_shortcut_seq=2, app_instances=1
        )

        # 1) Ghostty single-instance direct input text succeeds via JXA stdin & honors remaining_sec cap
        with mock.patch.object(plat, "deferred_paste_probe", return_value=ok_probe), mock.patch.object(
            plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "ok\n", "")
        ) as m_osa:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "direct ghostty", g_win, seq_id=1, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                    remaining_sec=0.6,
                ),
                "pasted",
            )
            m_osa.assert_called_once()
            self.assertLessEqual(m_osa.call_args.kwargs["timeout"], 0.6)
            self.assertEqual(m_osa.call_args.kwargs["language"], "JavaScript")
            self.assertEqual(m_osa.call_args.kwargs["input_text"], "direct ghostty")
            self.assertNotIn("direct ghostty", m_osa.call_args.args[0])
            self.assertEqual(m_osa.call_args.args[0][-2:], ["--", g_win.surface_id])

        # 1a) Subprocess-level check: deferred Ghostty direct paste sends speech ONLY via UTF-8 stdin (never argv/env)
        deferred_tricky = '延迟直投 "quoted" \\ \'path\'\n第二行'
        deferred_seen: list[tuple[list[str], object, object, dict[str, str]]] = []

        def _fake_deferred_subproc(cmd, *, stdin=None, input=None, env=None, **kw):
            del kw
            deferred_seen.append((list(cmd), stdin, input, dict(env or {})))
            return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

        fake_osascript = str(Path("/usr/bin/osascript"))
        with mock.patch.object(plat, "deferred_paste_probe", return_value=ok_probe), mock.patch(
            "agent_voice_input.platform_macos.shutil.which", return_value=fake_osascript
        ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_deferred_subproc):
            self.assertEqual(
                plat.deferred_paste_direct(
                    deferred_tricky, g_win, seq_id=1, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                ),
                "pasted",
            )
        self.assertEqual(len(deferred_seen), 1)
        d_cmd, d_stdin, d_input, d_env = deferred_seen[0]
        self.assertEqual(d_cmd[:3], [fake_osascript, "-l", "JavaScript"])
        self.assertEqual(d_cmd[-2:], ["--", g_win.surface_id])
        self.assertIsNone(d_stdin)
        self.assertEqual(d_input, deferred_tricky)
        self.assertTrue(all(deferred_tricky not in tok and "延迟直投" not in tok for tok in d_cmd))
        self.assertNotIn("延迟直投", str(d_env))

        # 1b) Ghostty wrong surface returns "wrong_target"; not_frontmost & -1743 return "aborted"
        with mock.patch.object(plat, "deferred_paste_probe", return_value=ok_probe), mock.patch.object(
            plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "focus_changed\n", "")
        ):
            self.assertEqual(
                plat.deferred_paste_direct(
                    "wrong ghostty tab", g_win, seq_id=1, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                ),
                "wrong_target",
            )
        for bad_res in (
            subprocess.CompletedProcess(["osascript"], 0, "not_frontmost\n", ""),
            subprocess.CompletedProcess(["osascript"], 1, "", "execution error: Not authorized (-1743)"),
        ):
            with mock.patch.object(plat, "deferred_paste_probe", return_value=ok_probe), mock.patch.object(
                plat, "_run_osascript", return_value=bad_res
            ):
                self.assertEqual(
                    plat.deferred_paste_direct(
                        "aborted ghostty", g_win, seq_id=1, expected_fallback_id=42,
                        shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                    ),
                    "aborted",
                )

        # 2) Ghostty fails closed on consumed_fallback_ids hit, key_count_available=False,
        #    multi-instance origin or runtime app_instances=2, or Ghostty+tmux_pane without socket; NEVER writes clipboard!
        #    Note: external clipboard_seq change (43) without 42 in consumed_fallback_ids IS allowed for zero-clipboard direct paste.
        bad_probes = [
            _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, consumed_fallback_ids=(42,), key_down_count=10, paste_shortcut_seq=2),
            _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=10, key_count_available=False, paste_shortcut_seq=2),
            _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=10, paste_shortcut_seq=2, app_instances=2),
        ]
        for bp in bad_probes:
            with mock.patch.object(plat, "deferred_paste_probe", return_value=bp), mock.patch.object(
                plat, "_run_osascript"
            ) as m_osa, mock.patch.object(plat, "_copy_to_clipboard") as m_pbcopy, mock.patch.object(
                plat, "_copy_via_shim_clip"
            ) as m_shim_clip:
                self.assertEqual(
                    plat.deferred_paste_direct(
                        "direct ghostty", g_win, seq_id=1, expected_fallback_id=42,
                        shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                    ),
                    "aborted",
                )
                m_osa.assert_not_called()
                m_pbcopy.assert_not_called()
                m_shim_clip.assert_not_called()

        for bad_win in (
            _ghostty_win(app_instances=2),
            _ghostty_win(tmux_pane="%9", tmux_socket=""),
        ):
            with mock.patch.object(plat, "deferred_paste_probe", return_value=ok_probe), mock.patch.object(
                plat, "_run_osascript"
            ) as m_osa, mock.patch.object(plat, "_copy_to_clipboard") as m_pbcopy, mock.patch.object(
                plat, "_copy_via_shim_clip"
            ) as m_shim_clip:
                self.assertEqual(
                    plat.deferred_paste_direct(
                        "direct ghostty", bad_win, seq_id=1, expected_fallback_id=42,
                        shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                    ),
                    "aborted",
                )
                m_osa.assert_not_called()
                m_pbcopy.assert_not_called()
                m_shim_clip.assert_not_called()

        # 3) macOS tmux direct paste-buffer succeeds when pane & socket & probe all match
        t_win = _terminal_tmux_win()
        t_probe = _probe_res(bundle_id="com.apple.Terminal", hwnd=202, clipboard_seq=55, key_down_count=8, paste_shortcut_seq=1)
        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", return_value=t_win
        ), mock.patch.object(
            plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
        ), mock.patch.object(
            plat, "deferred_paste_probe", return_value=t_probe
        ), mock.patch.object(
            plat, "_invoke_tmux_buffer_delivery", return_value=TmuxBufferDeliveryResult("ok")
        ) as m_tmux:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "direct tmux", t_win, seq_id=2, expected_fallback_id=55,
                    shim_instance_id=4, expected_key_down_count=8, expected_paste_shortcut_seq=1,
                ),
                "pasted",
            )
            m_tmux.assert_called_once()
            self.assertTrue(callable(m_tmux.call_args.kwargs.get("pre_paste_check")))

        # 3b) macOS tmux wrong tab/pane in same window returns "wrong_target" before invoking tmux load-buffer
        wrong_tab_win = ForegroundWindow(
            hwnd=202, process="Terminal", title="tab-2", bundle_id="com.apple.Terminal", tty="/dev/ttys009"
        )
        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", return_value=wrong_tab_win
        ), mock.patch.object(plat, "_invoke_tmux_buffer_delivery") as m_tmux_wrong:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "wrong tmux tab", t_win, seq_id=2, expected_fallback_id=55,
                    shim_instance_id=4, expected_key_down_count=8, expected_paste_shortcut_seq=1,
                ),
                "wrong_target",
            )
            m_tmux_wrong.assert_not_called()

        # 4) Non-allowlist Terminal without tmux never pastes (never falls back to Cmd+V)
        plain_term = ForegroundWindow(hwnd=202, process="Terminal", bundle_id="com.apple.Terminal", tty="/dev/ttys002")
        self.assertEqual(
            plat.deferred_paste_direct(
                "nope", plain_term, seq_id=3, expected_fallback_id=55, shim_instance_id=4
            ),
            "aborted",
        )

    def test_deferred_paste_direct_tmux_aborts_between_load_and_paste_and_cleans_buffer(self) -> None:
        """Astra P0-2 & R2 P0: pre_paste_check re-queries live foreground window between load-buffer and paste-buffer."""
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)
        t_win = _terminal_tmux_win()
        t_probe = _probe_res(bundle_id="com.apple.Terminal", hwnd=202, clipboard_seq=55, key_down_count=8, paste_shortcut_seq=1)

        # Case A: cancellation fires during load-buffer -> paste-buffer skipped, delete-buffer cleans named buffer
        aborted_flag = {"v": False}
        cmds_a: list[list[str]] = []

        def _fake_run_a(cmd, **kw):
            cmds_a.append(list(cmd))
            if "load-buffer" in cmd:
                aborted_flag["v"] = True
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", return_value=t_win
        ), mock.patch.object(
            plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
        ), mock.patch.object(
            plat, "deferred_paste_probe", return_value=t_probe
        ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_run_a), mock.patch.object(
            plat, "_copy_to_clipboard"
        ) as m_pbcopy:
            res_a = plat.deferred_paste_direct(
                "abort between load and paste", t_win, seq_id=2, expected_fallback_id=55,
                shim_instance_id=4, expected_key_down_count=8, expected_paste_shortcut_seq=1,
                is_aborted=lambda: aborted_flag["v"],
            )
        self.assertEqual(res_a, "aborted")
        self.assertTrue(any("load-buffer" in c for c in cmds_a))
        self.assertFalse(any("paste-buffer" in c for c in cmds_a))
        self.assertTrue(any("delete-buffer" in c for c in cmds_a))
        m_pbcopy.assert_not_called()

        # Case B: active tmux pane changes during load-buffer -> paste-buffer skipped & buffer deleted
        pane_state = {"cur": "%3"}
        cmds_b: list[list[str]] = []

        def _fake_run_b(cmd, **kw):
            cmds_b.append(list(cmd))
            if "load-buffer" in cmd:
                pane_state["cur"] = "%9"
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", return_value=t_win
        ), mock.patch.object(
            plat, "_resolve_window_tmux_target", side_effect=lambda *a, **kw: ("/tmp/tmux-501/default", pane_state["cur"])
        ), mock.patch.object(
            plat, "deferred_paste_probe", return_value=t_probe
        ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_run_b):
            res_b = plat.deferred_paste_direct(
                "pane switched during load", t_win, seq_id=3, expected_fallback_id=55,
                shim_instance_id=4, expected_key_down_count=8, expected_paste_shortcut_seq=1,
            )
        self.assertEqual(res_b, "aborted")
        self.assertTrue(any("load-buffer" in c for c in cmds_b))
        self.assertFalse(any("paste-buffer" in c for c in cmds_b))
        self.assertTrue(any("delete-buffer" in c for c in cmds_b))

        # Case C (Astra R2 P0): user clicks another tab in SAME OS window during load-buffer (old Tab A client still
        # attached to %3, new Tab B has different TTY/surface -> %9; window hwnd & key_down_count unchanged!)
        tab_a_fg = _terminal_tmux_win(title="tab-A")
        tab_b_fg = ForegroundWindow(
            hwnd=202, process="Terminal", title="tab-B", bundle_id="com.apple.Terminal",
            tty="/dev/ttys009", tmux_socket="/tmp/tmux-501/default", tmux_pane="%9",
        )
        cur_fg_state = {"win": tab_a_fg}
        cmds_c: list[list[str]] = []

        def _fake_run_c(cmd, **kw):
            cmds_c.append(list(cmd))
            if "load-buffer" in cmd:
                cur_fg_state["win"] = tab_b_fg
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def _resolve_by_tty(win_arg, **kw):
            # Old client /dev/ttys002 STILL maps to %3! Only fresh_fg (/dev/ttys009) maps to %9!
            if win_arg.tty == "/dev/ttys002":
                return ("/tmp/tmux-501/default", "%3")
            return ("/tmp/tmux-501/default", "%9")

        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", side_effect=lambda **kw: cur_fg_state["win"]
        ) as m_fg, mock.patch.object(
            plat, "_resolve_window_tmux_target", side_effect=_resolve_by_tty
        ), mock.patch.object(
            plat, "deferred_paste_probe", return_value=t_probe
        ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_run_c):
            res_c = plat.deferred_paste_direct(
                "mouse tab switch during load", tab_a_fg, seq_id=4, expected_fallback_id=55,
                shim_instance_id=4, expected_key_down_count=8, expected_paste_shortcut_seq=1,
            )
        self.assertEqual(res_c, "aborted")
        self.assertGreaterEqual(m_fg.call_count, 2)
        self.assertTrue(any("load-buffer" in c for c in cmds_c))
        self.assertFalse(any("paste-buffer" in c for c in cmds_c))
        self.assertTrue(any("delete-buffer" in c for c in cmds_c))

    def test_deferred_paste_direct_rejects_session_token_change_on_same_tmux_pane_and_ghostty_surface(self) -> None:
        """Astra R3 P0: same TTY/socket/pane or same Ghostty surface_id with switched session token must abort."""
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)

        # 1) Same tmux TTY / socket / pane, switched session token [#aaaa1111] -> [#bbbb2222]
        orig_tmux = _terminal_tmux_win(title="claude [#aaaa1111]", raw_ax_title="claude [#aaaa1111]")
        live_tmux_b = _terminal_tmux_win(title="claude [#bbbb2222]", raw_ax_title="claude [#bbbb2222]")
        live_tmux_dyn = _terminal_tmux_win(title="claude [#aaaa1111] working", raw_ax_title="claude [#aaaa1111] working")
        t_probe = _probe_res(bundle_id="com.apple.Terminal", hwnd=202, clipboard_seq=55, key_down_count=8, paste_shortcut_seq=1)

        # 1a) Changed before load-buffer -> aborted, zero tmux commands
        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", return_value=live_tmux_b
        ), mock.patch.object(
            plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
        ), mock.patch.object(
            plat, "deferred_paste_probe", return_value=t_probe
        ), mock.patch.object(plat, "_invoke_tmux_buffer_delivery") as m_tmux:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "do not cross session", orig_tmux, seq_id=10, expected_fallback_id=55,
                    shim_instance_id=4, expected_key_down_count=8, expected_paste_shortcut_seq=1,
                ),
                "aborted",
            )
            m_tmux.assert_not_called()

        # 1b) Changed between load-buffer and paste-buffer -> paste-buffer skipped, buffer deleted
        cur_tmux_fg = {"win": orig_tmux}
        cmds_tmux: list[list[str]] = []

        def _fake_tmux_run(cmd, **kw):
            cmds_tmux.append(list(cmd))
            if "load-buffer" in cmd:
                cur_tmux_fg["win"] = live_tmux_b
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", side_effect=lambda **kw: cur_tmux_fg["win"]
        ), mock.patch.object(
            plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
        ), mock.patch.object(
            plat, "deferred_paste_probe", return_value=t_probe
        ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_tmux_run):
            self.assertEqual(
                plat.deferred_paste_direct(
                    "mid-load session change", orig_tmux, seq_id=11, expected_fallback_id=55,
                    shim_instance_id=4, expected_key_down_count=8, expected_paste_shortcut_seq=1,
                ),
                "aborted",
            )
        self.assertTrue(any("load-buffer" in c for c in cmds_tmux))
        self.assertFalse(any("paste-buffer" in c for c in cmds_tmux))
        self.assertTrue(any("delete-buffer" in c for c in cmds_tmux))

        # 1c) Same session token with dynamic title suffix still pastes normally
        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/opt/homebrew/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", return_value=live_tmux_dyn
        ), mock.patch.object(
            plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
        ), mock.patch.object(
            plat, "deferred_paste_probe", return_value=t_probe
        ), mock.patch.object(
            plat, "_invoke_tmux_buffer_delivery", return_value=TmuxBufferDeliveryResult("ok")
        ) as m_tmux_ok:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "same session dynamic title", orig_tmux, seq_id=12, expected_fallback_id=55,
                    shim_instance_id=4, expected_key_down_count=8, expected_paste_shortcut_seq=1,
                ),
                "pasted",
            )
            m_tmux_ok.assert_called_once()

        # 2) Same Ghostty surface_id (single-instance non-tmux), switched session token [#aaaa1111] -> [#bbbb2222]
        orig_ghostty = _ghostty_win(title="codex [#aaaa1111]", raw_ax_title="codex [#aaaa1111]")
        g_probe = _probe_res(
            bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42,
            key_down_count=10, paste_shortcut_seq=2, app_instances=1,
        )

        # 2a) Same surface_id with different session token -> aborted, zero input text osascript
        with mock.patch.object(
            plat, "_query_ghostty_terminal_ex",
            return_value=("ok_front", ("surf-uuid-1", "codex [#bbbb2222]", "/dev/ttys001", "/tmp", 123)),
        ), mock.patch.object(plat, "deferred_paste_probe", return_value=g_probe), mock.patch.object(
            plat, "_run_osascript"
        ) as m_osa:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "wrong ghostty session", orig_ghostty, seq_id=13, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                ),
                "aborted",
            )
            m_osa.assert_not_called()

        # 2b) Different Ghostty surface_id (split/tab) carrying another session token -> wrong_target (keeps slot!)
        with mock.patch.object(
            plat, "_query_ghostty_terminal_ex",
            return_value=("ok_front", ("surf-uuid-2", "codex [#bbbb2222]", "/dev/ttys002", "/tmp", 124)),
        ), mock.patch.object(plat, "deferred_paste_probe", return_value=g_probe), mock.patch.object(
            plat, "_run_osascript"
        ) as m_osa_other:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "other ghostty split", orig_ghostty, seq_id=14, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                ),
                "wrong_target",
            )
            m_osa_other.assert_not_called()

        # 2c) Same Ghostty surface_id with same session token (or ordinary dynamic title) -> pastes normally with zero extra AX title read
        with mock.patch.object(
            plat, "_query_ghostty_terminal_ex",
            return_value=("ok_front", ("surf-uuid-1", "codex [#aaaa1111] ✻", "/dev/ttys001", "/tmp", 123)),
        ), mock.patch.object(plat, "deferred_paste_probe", return_value=g_probe) as m_probe_ok, mock.patch.object(
            plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "ok\n", "")
        ) as m_osa_ok:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "same ghostty session", orig_ghostty, seq_id=15, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                ),
                "pasted",
            )
            m_osa_ok.assert_called_once()
            self.assertEqual(
                m_osa_ok.call_args.args[0],
                ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-uuid-1", "aaaa1111"],
            )
            self.assertEqual(m_osa_ok.call_args.kwargs["language"], "JavaScript")
            self.assertEqual(m_osa_ok.call_args.kwargs["input_text"], "same ghostty session")
            self.assertNotIn("same ghostty session", m_osa_ok.call_args.args[0])
            self.assertEqual(m_probe_ok.call_args.kwargs["want_title_for_hwnd"], 0)

        # 2d) M3 regression: pre-query still saw session A, then same surface switched to session B before JXA ->
        #     deferred_paste_direct passes expected token to JXA; "session_conflict" -> "aborted",
        #     while surface mismatch ("focus_changed") -> "wrong_target" (preserves retry slot).
        with mock.patch.object(
            plat, "_query_ghostty_terminal_ex",
            return_value=("ok_front", ("surf-uuid-1", "codex [#aaaa1111]", "/dev/ttys001", "/tmp", 123)),
        ), mock.patch.object(plat, "deferred_paste_probe", return_value=g_probe), mock.patch.object(
            plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "session_conflict\n", "")
        ) as m_osa_conflict:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "late switch on same surface", orig_ghostty, seq_id=151, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                ),
                "aborted",
            )
            self.assertEqual(
                m_osa_conflict.call_args.args[0],
                ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-uuid-1", "aaaa1111"],
            )

        with mock.patch.object(
            plat, "_query_ghostty_terminal_ex",
            return_value=("ok_front", ("surf-uuid-1", "codex [#aaaa1111]", "/dev/ttys001", "/tmp", 123)),
        ), mock.patch.object(plat, "deferred_paste_probe", return_value=g_probe), mock.patch.object(
            plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "focus_changed\n", "")
        ) as m_osa_surface:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "late switch to other surface", orig_ghostty, seq_id=152, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                ),
                "wrong_target",
            )
            self.assertEqual(
                m_osa_surface.call_args.args[0],
                ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-uuid-1", "aaaa1111"],
            )

        # Untagged Ghostty origin omits argv[1]
        orig_untagged = _ghostty_win(title="zsh", raw_ax_title="zsh")
        with mock.patch.object(plat, "deferred_paste_probe", return_value=g_probe), mock.patch.object(
            plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "ok\n", "")
        ) as m_osa_untagged:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "untagged surface", orig_untagged, seq_id=153, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                ),
                "pasted",
            )
            self.assertEqual(
                m_osa_untagged.call_args.args[0],
                ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-uuid-1"],
            )

        # Offline contract verification for M3 (strictly isolated from host /usr/bin/osascript):
        # 1) _GHOSTTY_INPUT_SCRIPT extracts expectedToken & curToken and returns "session_conflict"
        #    strictly before app.inputText(...) so a late session switch on the same surface never injects.
        # 2) deferred_paste_direct passes language="JavaScript", the exact argv [surface_id, token],
        #    and stdin text to _run_osascript, returning "aborted" on "session_conflict".
        tok_check_pos = _GHOSTTY_INPUT_SCRIPT.index('if (curToken && !sessionTokensMatch(curToken, expectedToken)) return "session_conflict";')
        input_call_pos = _GHOSTTY_INPUT_SCRIPT.index("app.inputText(pasteText,")
        self.assertLess(tok_check_pos, input_call_pos)
        self.assertIn("extractTitleSessionToken(curName)", _GHOSTTY_INPUT_SCRIPT)

        with mock.patch.object(
            plat, "_query_ghostty_terminal_ex",
            return_value=("ok_front", ("surf-uuid-1", "codex [#aaaa1111]", "/dev/ttys001", "/tmp", 123)),
        ), mock.patch.object(plat, "deferred_paste_probe", return_value=g_probe), mock.patch.object(
            plat, "_run_osascript",
            return_value=subprocess.CompletedProcess(["osascript"], 0, "session_conflict\n", ""),
        ) as m_osa_contract:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "for session A only", orig_ghostty, seq_id=154, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                ),
                "aborted",
            )
            m_osa_contract.assert_called_once()
            self.assertEqual(
                m_osa_contract.call_args.args[0],
                ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-uuid-1", "aaaa1111"],
            )
            self.assertEqual(m_osa_contract.call_args.kwargs.get("language"), "JavaScript")
            self.assertEqual(m_osa_contract.call_args.kwargs.get("input_text"), "for session A only")

    def test_deferred_paste_direct_ghostty_ax_title_session_token_fallback_aborts(self) -> None:
        """Astra R4 P0: Ghostty terminal name stays 'shell'; AXTitle session token drift [#aaaa1111] -> [#bbbb2222] must abort."""
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)
        orig_ghostty = _ghostty_win(title="shell", raw_ax_title="codex [#aaaa1111]")
        live_probe_drifted = _probe_res(
            bundle_id="com.mitchellh.ghostty", hwnd=101, title="codex [#bbbb2222]",
            clipboard_seq=42, key_down_count=10, paste_shortcut_seq=2, app_instances=1,
        )
        with mock.patch.object(
            plat, "_query_ghostty_terminal_ex",
            return_value=("ok_front", ("surf-uuid-1", "shell", "/dev/ttys001", "/tmp", 123)),
        ), mock.patch.object(plat, "deferred_paste_probe", return_value=live_probe_drifted) as m_probe, mock.patch.object(
            plat, "_run_osascript"
        ) as m_osa:
            self.assertEqual(
                plat.deferred_paste_direct(
                    "ghostty ax title drift", orig_ghostty, seq_id=16, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                ),
                "aborted",
            )
            m_probe.assert_called_once()
            self.assertEqual(m_probe.call_args.kwargs["want_title_for_hwnd"], 101)
            m_osa.assert_not_called()

    def test_ghostty_deliver_text_token_conflict_arms_deferred_paste_with_full_final_guard(self) -> None:
        """A1 gap 3: deliver_text Ghostty same-surface token conflict falls back via shim paste_clip
        preserving clipboard_seq/shim_instance_id, and deferred_paste_direct still enforces final token check."""
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=7)
        plat._shim_caps = {"paste_clip", "deferred_paste"}
        orig_ghostty = _ghostty_win(title="claude [#aaaa1111]", raw_ax_title="claude [#aaaa1111]")

        with (
            mock.patch.object(
                plat, "_query_ghostty_terminal_ex",
                side_effect=AssertionError("deliver_text must NOT pre-query Ghostty separately"),
            ),
            mock.patch.object(
                plat, "_copy_via_shim_clip",
                return_value=(True, "clipboard_only", 88, 7, 3, ()),
            ),
            mock.patch.object(
                plat, "_run_osascript",
                return_value=subprocess.CompletedProcess(["osascript"], 0, "focus_changed\n", ""),
            ) as m_osa_deliver,
            mock.patch.object(plat, "beep"),
        ):
            out = plat.deliver_text("for session A", seq_id=20, origin_window=orig_ghostty)

        m_osa_deliver.assert_called_once()
        self.assertEqual(
            m_osa_deliver.call_args.args[0],
            ["-e", _GHOSTTY_INPUT_SCRIPT, "--", "surf-uuid-1", "aaaa1111"],
        )

        self.assertFalse(out.pasted)
        self.assertTrue(out.clipboard)
        self.assertEqual(out.reason, "focus_changed")
        self.assertEqual(out.clipboard_seq, 88)
        self.assertEqual(out.shim_instance_id, 7)
        self.assertEqual(out.paste_shortcut_seq, 3)

        # Deferred paste final check still aborts while Ghostty stays on session B
        g_probe = _probe_res(
            bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=88,
            key_down_count=10, paste_shortcut_seq=3, app_instances=1,
        )
        with (
            mock.patch.object(
                plat, "_query_ghostty_terminal_ex",
                return_value=("ok_front", ("surf-uuid-1", "claude [#bbbb2222]", "/dev/ttys001", "/tmp", 123)),
            ),
            mock.patch.object(plat, "deferred_paste_probe", return_value=g_probe),
            mock.patch.object(plat, "_run_osascript") as m_osa_b,
        ):
            self.assertEqual(
                plat.deferred_paste_direct(
                    "for session A", orig_ghostty, seq_id=20, expected_fallback_id=88,
                    shim_instance_id=7, expected_key_down_count=10, expected_paste_shortcut_seq=3,
                ),
                "aborted",
            )
            m_osa_b.assert_not_called()


class _FakeMacPlatformForDaemon:
    _deferred_platform_kind = "macos"

    def __init__(self, *, deliver_outcome: PasteOutcome) -> None:
        self.deliver_outcome = deliver_outcome
        self.hud_calls: list[tuple[str, str, int, dict]] = []
        self.deferred_hud_done = threading.Event()
        self.beeps: list[str] = []
        self.probe_state = _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=10, key_down_count=1)
        self.direct_deliveries: list[tuple[str, int]] = []
        self.direct_done = threading.Event()
        self.direct_should_succeed = True
        self.recording = False

    def is_shim_ok(self) -> bool:
        return True

    def start_recording(self, runtime_dir: Path, **kw) -> None:
        del runtime_dir, kw
        self.recording = True

    def stop_recording(self, **kw) -> bytes:
        del kw
        self.recording = False
        return b""

    def cancel_recording(self) -> None:
        self.recording = False

    def beep(self, kind: str) -> None:
        self.beeps.append(kind)

    def hud(self, state: str, text: str = "", duration_ms: int = 0, **kw) -> None:
        self.hud_calls.append((state, text, duration_ms, dict(kw)))
        if text in ("✓ 已自动填入", "✓ Auto-pasted"):
            self.deferred_hud_done.set()

    def deliver_text(self, text: str, seq_id: int, **kw) -> PasteOutcome:
        del text, seq_id, kw
        return self.deliver_outcome

    def deferred_paste_probe(self, shim_instance_id: int, **kw) -> DeferredProbeResult | None:
        del shim_instance_id, kw
        return self.probe_state

    def deferred_paste_deliver(self, text: str, origin_win: ForegroundWindow, *, seq_id: int, **kw) -> tuple[str, bool]:
        del origin_win, kw
        if not self.direct_should_succeed:
            return "aborted", False
        self.direct_deliveries.append((text, seq_id))
        self.direct_done.set()
        return "pasted", False

    def close(self, deadline=None) -> None:
        del deadline


class TestDaemonDeferredPasteIntegration(unittest.TestCase):
    def _make_daemon(self, tmpdir: str, *, timeout_sec: int, outcome: PasteOutcome):
        cfg = Config(delivery=DeliveryConfig(deferred_paste_timeout_sec=timeout_sec))
        cfg.ui.language = "zh"
        cfg.refiner.provider = "off"
        plat = _FakeMacPlatformForDaemon(deliver_outcome=outcome)
        d = VoiceInputDaemon(
            cfg,
            env={"HOME": tmpdir},
            runtime_dir=Path(tmpdir) / "rt",
            platform=plat,
            asr_provider=_DummyAsr(),
            refiner=NoopRefiner(),
        )
        # Speed up polling/settle for deterministic fast unit tests
        d._deferred_paste._poll_interval_sec = 0.015
        d._deferred_paste._settle_sec = 0.02
        return d, plat

    def test_daemon_arm_toast_return_delivery_and_clear_clips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            win = _ghostty_win()
            out = PasteOutcome(False, True, "focus_changed", "Safari", clipboard_seq=10, shim_instance_id=2)
            d, plat = self._make_daemon(td, timeout_sec=60, outcome=out)
            try:
                task = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="mic", origin_win=win)
                res_out = d._deliver_for_utterance(task, "ship it", win)
                self.assertEqual(res_out.reason, "focus_changed")
                self.assertTrue(task.deferred_armed)
                self.assertTrue(d._deferred_paste.is_armed())
                # Verify armed HUD copy via real _publish_utterance_outcome AND verify diag.jsonl omits deferred_paste_armed
                st = _Stage1State(t_total0=time.monotonic(), queue_wait_ms=0, win=win)
                summary = {
                    "seq_id": 1,
                    "pasted": False,
                    "clipboard": True,
                    "paste_reason": "focus_changed",
                }
                plat.hud_calls.clear()
                d._publish_utterance_outcome(task, st, (summary, "copied", 5000, ""))
                self.assertNotIn("deferred_paste_armed", summary)
                diag_path = Path(td) / "rt" / "diag.jsonl"
                self.assertTrue(diag_path.exists())
                diag_rows = [json.loads(line) for line in diag_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(diag_rows), 1)
                self.assertNotIn("deferred_paste_armed", diag_rows[0])
                self.assertTrue(any(txt == "✓ 已复制 · 切回自动填入" for _, txt, _, _ in plat.hud_calls))
                # Return to Ghostty -> triggers deferred direct paste
                plat.probe_state = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=10, key_down_count=1)
                self.assertTrue(plat.direct_done.wait(timeout=3.0))
                self.assertEqual(plat.direct_deliveries, [("ship it", 1)])
                # Wait for on_pasted_after HUD call
                self.assertTrue(plat.deferred_hud_done.wait(timeout=3.0))
                self.assertTrue(any(st == "done" and txt == "✓ 已自动填入" for st, txt, _, _ in plat.hud_calls))
            finally:
                d.close()

    def test_daemon_same_slot_fifo_and_events_disarm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            win = _ghostty_win()
            out = PasteOutcome(False, True, "focus_changed", "Safari", clipboard_seq=10, shim_instance_id=2)
            d, plat = self._make_daemon(td, timeout_sec=60, outcome=out)
            try:
                # Two focus_changed utterances for the same slot queue FIFO (no "\n\n" concat!)
                t1 = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="mic", origin_win=win)
                t2 = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="mic", origin_win=win)
                d._deliver_for_utterance(t1, "first sentence", win)
                d._deliver_for_utterance(t2, "second sentence", win)
                self.assertTrue(t1.deferred_armed)
                self.assertTrue(t2.deferred_armed)
                self.assertEqual(d._deferred_paste.pending_count(), 2)
                d._deferred_paste.invalidate_through(2, reason="reset")
                self.assertFalse(d._deferred_paste.is_armed())

                # Arm a fresh single utterance, then test unrelated cancel(seq_id=999) + exact cancel + events disarming
                next_seq = 10
                for ev_kind in ("session_inactive", "power_resume", "shim_disconnected", "idle_cancel", "exact_seq_cancel"):
                    next_seq += 1
                    d.seq_id = next_seq
                    t = _QueuedUtterance(seq_id=next_seq, raw_wav=b"", audio_source="mic", origin_win=win)
                    d._deliver_for_utterance(t, "single", win)
                    self.assertTrue(d._deferred_paste.is_armed(), msg=f"failed to arm before {ev_kind}")
                    # Unrelated cancel(seq_id=999) must return not_found AND NOT disarm slot!
                    bad_resp = d._exec_cancel_on_lane(seq_id=999)
                    self.assertFalse(bad_resp.get("ok"))
                    self.assertEqual(bad_resp.get("ignored"), "not_found")
                    self.assertTrue(d._deferred_paste.is_armed())
                    if ev_kind == "session_inactive":
                        d._on_platform_event({"event": "session_inactive"}, wait=True)
                    elif ev_kind == "power_resume":
                        d._on_platform_event({"event": "power_resume"}, wait=True)
                    elif ev_kind == "shim_disconnected":
                        d._exec_shim_disconnected_on_lane(shim_id=2)
                    elif ev_kind == "idle_cancel":
                        plat.hud_calls.clear()
                        resp = d._exec_cancel_on_lane()
                        self.assertTrue(resp.get("ok"))
                        self.assertTrue(resp.get("cancelled_deferred"))
                        # Silent disarm contract: no extra cancelled HUD
                        self.assertFalse(any(st == "cancelled" for st, _, _, _ in plat.hud_calls))
                    else:
                        plat.hud_calls.clear()
                        resp = d._exec_cancel_on_lane(seq_id=next_seq)
                        self.assertTrue(resp.get("ok"))
                        self.assertTrue(resp.get("cancelled_deferred"))
                        self.assertFalse(any(st == "cancelled" for st, _, _, _ in plat.hud_calls))
                    self.assertFalse(d._deferred_paste.is_armed(), msg=f"still armed after {ev_kind}")
            finally:
                d.close()

    def test_daemon_a_inflight_b_starts_recording_a_still_enqueues_and_global_clear_blocks_stale(self) -> None:
        """v0.27.14: B starting recording pauses delivery rather than killing A; global session_inactive blocks stale A."""
        with tempfile.TemporaryDirectory() as td:
            win = _ghostty_win()
            out = PasteOutcome(False, True, "focus_changed", "Safari", clipboard_seq=10, shim_instance_id=2)
            d, plat = self._make_daemon(td, timeout_sec=60, outcome=out)
            try:
                # 1) Utterance A starts recording via real trigger lane
                t0 = time.monotonic()
                res_a_start = d._exec_trigger_on_lane("ptt_start", win, from_hotkey=False, arrival_ts=t0)
                self.assertTrue(res_a_start.get("ok"))
                seq_a = d._recording_seq_id
                with d._lock:
                    d._clear_recording_state_locked()
                    d._recompute_state_locked()
                task_a = _QueuedUtterance(seq_id=seq_a, raw_wav=b"", audio_source="mic", origin_win=win)

                # 2) Utterance B starts recording -> A finishes late while B is recording -> A STILL enqueues!
                res_b_start = d._exec_trigger_on_lane("ptt_start", win, from_hotkey=False, arrival_ts=t0 + 1.0)
                self.assertTrue(res_b_start.get("ok"))
                d._deliver_for_utterance(task_a, "utterance A while B records", win)
                self.assertTrue(task_a.deferred_armed)
                self.assertTrue(d._deferred_paste.is_armed())

                # 3) Global session_inactive clears mailbox and pushes invalid_through_seq so stale seq_a cannot re-enqueue
                d._on_platform_event({"event": "session_inactive"}, wait=True)
                self.assertFalse(d._deferred_paste.is_armed())
                task_a_stale = _QueuedUtterance(seq_id=seq_a, raw_wav=b"", audio_source="mic", origin_win=win)
                d._deliver_for_utterance(task_a_stale, "stale after lock", win)
                self.assertFalse(task_a_stale.deferred_armed)
                self.assertFalse(d._deferred_paste.is_armed())
            finally:
                d.close()

    def test_daemon_paste_shortcut_seq_mismatch_between_write_and_arm_refuses_arm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            win = _ghostty_win()
            out = PasteOutcome(
                False, True, "focus_changed", "Safari",
                clipboard_seq=10, shim_instance_id=2, paste_shortcut_seq=5,
            )
            d, plat = self._make_daemon(td, timeout_sec=60, outcome=out)
            try:
                plat.probe_state = _probe_res(
                    bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=10,
                    consumed_fallback_ids=(10,), key_down_count=1, paste_shortcut_seq=6,
                )
                task = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="mic", origin_win=win)
                d._deliver_for_utterance(task, "already manually pasted", win)
                self.assertFalse(task.deferred_armed)
                self.assertFalse(d._deferred_paste.is_armed())
            finally:
                d.close()

    def test_daemon_log_timestamps_and_deferred_paste_privacy_and_diag_schema(self) -> None:
        ts_re = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \[agent-voice-input\] INFO: ")
        secret_speech = "CONFIDENTIAL_USER_UTTERANCE_12345"
        secret_title = "SECRET_WINDOW_TITLE_67890"
        with tempfile.TemporaryDirectory() as td:
            win = _ghostty_win(title=secret_title, raw_ax_title=secret_title)
            out = PasteOutcome(False, True, "focus_changed", "Safari", clipboard_seq=10, shim_instance_id=2)
            d, plat = self._make_daemon(td, timeout_sec=60, outcome=out)
            delivered_log_evt = threading.Event()

            class _SignalingStringIO(io.StringIO):
                def __init__(self) -> None:
                    super().__init__()
                    self._lock = threading.Lock()

                def write(self, s: str) -> int:
                    with self._lock:
                        n = super().write(s)
                        if "deferred_paste delivered" in super().getvalue():
                            delivered_log_evt.set()
                        return n

                def getvalue(self) -> str:
                    with self._lock:
                        return super().getvalue()

            stderr_buf = _SignalingStringIO()
            try:
                with mock.patch("sys.stderr", stderr_buf):
                    # 1) Arm & deliver -> timestamped armed + delivered logs (zero speech/title)
                    d.seq_id = 1
                    t1 = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="mic", origin_win=win)
                    d._deliver_for_utterance(t1, secret_speech, win)
                    self.assertTrue(t1.deferred_armed)
                    st = _Stage1State(t_total0=time.monotonic(), queue_wait_ms=0, win=win)
                    d._publish_utterance_outcome(
                        t1, st, ({"seq_id": 1, "pasted": False, "clipboard": True, "paste_reason": "focus_changed"}, "copied", 5000, "")
                    )
                    plat.probe_state = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=10, key_down_count=1)
                    self.assertTrue(plat.direct_done.wait(timeout=3.0))
                    self.assertTrue(delivered_log_evt.wait(timeout=3.0))

                    # 2) Arm & disarm via session_inactive -> timestamped disarmed log
                    plat.probe_state = _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=10, key_down_count=1)
                    d.seq_id = 2
                    t2 = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="mic", origin_win=win)
                    d._deliver_for_utterance(t2, secret_speech, win)
                    self.assertTrue(t2.deferred_armed)
                    d._on_platform_event({"event": "session_inactive"}, wait=True)
                    self.assertFalse(d._deferred_paste.is_armed())
            finally:
                d.close()

            raw_logs = stderr_buf.getvalue()
            lines = [ln for ln in raw_logs.splitlines() if ln.strip()]
            self.assertGreaterEqual(len(lines), 4, msg=f"unexpected stderr logs: {raw_logs!r}")
            for ln in lines:
                self.assertRegex(ln, ts_re)
            self.assertTrue(any("deferred_paste armed (seq=1, target=Ghostty, timeout_sec=60, mode=away)" in ln for ln in lines))
            self.assertTrue(any("deferred_paste delivered (seq=1, target=Ghostty, elapsed_ms=" in ln for ln in lines))
            self.assertTrue(any("deferred_paste disarmed (seq=2, reason=session_inactive)" in ln for ln in lines))
            self.assertNotIn(secret_speech, raw_logs)
            self.assertNotIn(secret_title, raw_logs)
            # diag.jsonl keeps strict one-row-per-utterance schema (zero deferred_paste event rows injected)
            diag_rows = [
                json.loads(ln)
                for ln in (Path(td) / "rt" / "diag.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            self.assertEqual(len(diag_rows), 1)
            self.assertEqual(diag_rows[0]["seq_id"], 1)

    def test_daemon_disarm_logs_never_emit_while_holding_state_lock(self) -> None:
        """D1 regression: all PendingDeliveryMailbox disarm logs fire strictly outside daemon._lock/_commit_cv."""
        with tempfile.TemporaryDirectory() as td:
            win = _ghostty_win()
            out = PasteOutcome(False, True, "focus_changed", "Safari", clipboard_seq=10, shim_instance_id=2)
            d, plat = self._make_daemon(td, timeout_sec=60, outcome=out)
            disarm_logs: list[tuple[str, bool]] = []
            orig_log_info = d._log_info

            def _checked_log(msg: str) -> None:
                if "deferred_paste disarmed" in msg:
                    acquired = d._lock.acquire(blocking=False)
                    if acquired:
                        d._lock.release()
                    disarm_logs.append((msg, acquired))
                orig_log_info(msg)

            d._log_info = _checked_log  # type: ignore[method-assign]
            d._deferred_paste._log_fn = _checked_log
            try:
                seq = 0

                def _arm_one(*, shim_id: int = 2) -> int:
                    nonlocal seq
                    seq += 1
                    d.seq_id = seq
                    plat.deliver_outcome = PasteOutcome(
                        False, True, "focus_changed", "Safari", clipboard_seq=10 + seq, shim_instance_id=shim_id
                    )
                    task = _QueuedUtterance(seq_id=seq, raw_wav=b"", audio_source="mic", origin_win=win)
                    d._deliver_for_utterance(task, f"utterance-{seq}", win)
                    self.assertTrue(task.deferred_armed)
                    return seq

                # 1) power_resume
                _arm_one()
                d._handle_power_resume()
                # 2) session_inactive
                _arm_one()
                d._on_platform_event({"event": "session_inactive"}, wait=True)
                # 3) shim_disconnected (active -> invalidate_through)
                _arm_one(shim_id=2)
                d._exec_shim_disconnected_on_lane(shim_id=2)
                # 4) shim_disconnected (stale -> disarm_shim_through)
                _arm_one(shim_id=2)
                with mock.patch.object(d, "_current_platform_shim_instance_id", return_value=3):
                    d._exec_shim_disconnected_on_lane(shim_id=2)
                # 5) idle cancel(None)
                _arm_one()
                d._exec_cancel_on_lane()
                # 6) idle cancel(seq_id)
                s_exact = _arm_one()
                d._exec_cancel_on_lane(seq_id=s_exact)
                # 7) in-pipeline cancel(seq_id)
                s_pipe = _arm_one()
                live_task = _QueuedUtterance(seq_id=s_pipe, raw_wav=b"", audio_source="mic", origin_win=win)
                with d._commit_cv:
                    d._pipeline_tasks.append(live_task)
                d._exec_cancel_on_lane(seq_id=s_pipe)
                # 8) shutdown / close()
                _arm_one()
                d.close()

                self.assertEqual(len(disarm_logs), 8, msg=f"expected 8 disarm logs, got {disarm_logs}")
                for msg, lock_was_free in disarm_logs:
                    self.assertTrue(lock_was_free, msg=f"disarm log emitted while holding daemon._lock: {msg}")
            finally:
                d.close()

    def test_exec_cancel_on_lane_ignores_when_stopping(self) -> None:
        """MF-01: cancel already dequeued before shutdown must return ignored='stopping' without mutating state."""
        with tempfile.TemporaryDirectory() as td:
            win = _ghostty_win()
            out = PasteOutcome(False, True, "focus_changed", "Safari", clipboard_seq=55, shim_instance_id=2)
            d, plat = self._make_daemon(td, timeout_sec=60, outcome=out)
            plat.cancel_recording = mock.MagicMock(side_effect=plat.cancel_recording)  # type: ignore[method-assign]
            plat.beep = mock.MagicMock(side_effect=plat.beep)  # type: ignore[method-assign]
            try:
                # 1) Recording active + armed deferred paste -> stop_evt set before lock acquisition
                d.seq_id = 5
                armed_task = _QueuedUtterance(seq_id=5, raw_wav=b"", audio_source="mic", origin_win=win)
                d._deliver_for_utterance(armed_task, "keep-me", win)
                self.assertTrue(armed_task.deferred_armed)

                with d._commit_cv:
                    d._recording_active = True
                    d._recording_seq_id = 5
                    d.state = "recording"
                d._stop_evt.set()

                resp_rec = d._exec_cancel_on_lane()
                self.assertEqual(
                    resp_rec,
                    {"ok": False, "ignored": "stopping", "state": "recording", "seq_id": 5},
                )
                self.assertTrue(d._recording_active)
                self.assertEqual(d._recording_seq_id, 5)
                self.assertEqual(d.state, "recording")
                plat.cancel_recording.assert_not_called()
                plat.beep.assert_not_called()
                self.assertEqual(d._deferred_paste.pending_count(), 1)

                # 2) Non-recording queued pipeline task -> also returns ignored='stopping' without cancelling task
                live_task = _QueuedUtterance(seq_id=6, raw_wav=b"", audio_source="mic", origin_win=win)
                with d._commit_cv:
                    d._recording_active = False
                    d.state = "transcribing"
                    d.seq_id = 6
                    d._pipeline_tasks.append(live_task)

                resp_pipe = d._exec_cancel_on_lane(seq_id=6)
                self.assertEqual(
                    resp_pipe,
                    {"ok": False, "ignored": "stopping", "state": "transcribing", "seq_id": 6},
                )
                self.assertFalse(live_task.cancel_token.is_cancelled())
                self.assertIn(live_task, d._pipeline_tasks)
                plat.cancel_recording.assert_not_called()
                plat.beep.assert_not_called()
            finally:
                d.close()

    def test_multi_instance_eligibility_and_cross_app_isolation(self) -> None:
        # 1) Pure predicate + eligibility reject multi-instance Ghostty/Terminal/iTerm2 even with valid tmux_pane
        for win in (
            _ghostty_win(tmux_pane="%1", tmux_socket="/tmp/tmux-501/default", app_instances=2),
            _terminal_tmux_win(app_instances=2),
            ForegroundWindow(
                hwnd=303, process="iTerm2", title="claude", bundle_id="com.googlecode.iterm2",
                tty="/dev/ttys003", tmux_socket="/tmp/tmux-501/default", tmux_pane="%3", app_instances=2,
            ),
        ):
            self.assertTrue(is_deferred_target_multi_instance(win))
            self.assertFalse(is_deferred_paste_eligible(win, platform_kind="macos"))

        # 2) Single-instance Ghostty armed -> switching to multi-instance Terminal/iTerm2 MUST NOT disarm
        orig_g = _ghostty_win(app_instances=1)
        self.assertFalse(
            is_deferred_target_multi_instance(orig_g, current_bundle_id="com.apple.Terminal", current_app_instances=2)
        )
        self.assertFalse(
            is_deferred_target_multi_instance(orig_g, current_bundle_id="com.googlecode.iterm2", current_app_instances=3)
        )
        self.assertTrue(
            is_deferred_target_multi_instance(orig_g, current_bundle_id="COM.MITCHELLH.GHOSTTY", current_app_instances=2)
        )

    def test_multi_instance_controller_arm_and_probe_isolation(self) -> None:
        orig_g = _ghostty_win(app_instances=1)
        probe_box = [_probe_res(bundle_id="com.apple.Terminal", hwnd=202, clipboard_seq=11, app_instances=2)]
        ctrl = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=lambda *_a, **_kw: probe_box[0],
            deliver_fn=lambda *_a, **_kw: "pasted",
            root_cancel_token=CancelToken(),
            poll_interval_sec=60.0,
        )
        try:
            self.assertTrue(
                ctrl.enqueue(
                    origin_win=orig_g, text="hello", seq_id=1,
                    fallback_id=11, shim_instance_id=7, timeout_sec=60,
                )
            )
            slot = next(iter(ctrl._slots.values()))
            head = slot.items[0]
            # Keep waiting on other-app multi-instance; disarm on own-app multi-instance
            self.assertEqual(
                ctrl._probe_matches_slot(
                    _probe_res(bundle_id="com.apple.Terminal", hwnd=202, clipboard_seq=11, app_instances=2),
                    slot.key, head, slot.mode, slot.away_title,
                ),
                (False, ""),
            )
            self.assertEqual(
                ctrl._probe_matches_slot(
                    _probe_res(bundle_id="com.googlecode.iterm2", hwnd=303, clipboard_seq=11, app_instances=2),
                    slot.key, head, slot.mode, slot.away_title,
                ),
                (False, ""),
            )
            self.assertEqual(
                ctrl._probe_matches_slot(
                    _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=11, app_instances=2),
                    slot.key, head, slot.mode, slot.away_title,
                ),
                (False, "multi_instance"),
            )
            # Same-app multi-instance at arm time with DIFFERENT positive hwnd (999 != 101) is rejected
            probe_box[0] = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=999, clipboard_seq=12, app_instances=2)
            self.assertFalse(
                ctrl.enqueue(
                    origin_win=orig_g, text="hello", seq_id=2,
                    fallback_id=12, shim_instance_id=7, timeout_sec=60,
                )
            )
            # Control: identical probe with app_instances=1 arms cleanly in away mode
            probe_box[0] = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=999, clipboard_seq=13, app_instances=1)
            self.assertTrue(
                ctrl.enqueue(
                    origin_win=orig_g, text="hello", seq_id=3,
                    fallback_id=13, shim_instance_id=7, timeout_sec=60,
                )
            )
        finally:
            ctrl.close()

    def test_multi_instance_deferred_paste_direct_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td))
            try:
                # 1) Multi-instance origin aborts immediately at eligibility gate without resolving tmux or foreground
                term_multi = _terminal_tmux_win(app_instances=2)
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux") as m_tmux,
                    mock.patch.object(plat, "_query_paste_foreground_window") as m_fg,
                ):
                    self.assertEqual(
                        plat.deferred_paste_direct(
                            "hi", term_multi, seq_id=1, expected_fallback_id=5, shim_instance_id=2
                        ),
                        "aborted",
                    )
                    m_tmux.assert_not_called()
                    m_fg.assert_not_called()

                # 2) Live foreground tmux recheck sees app_instances >= 2 -> abort before delivery
                term_single = _terminal_tmux_win(app_instances=1)
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=_terminal_tmux_win(app_instances=2)),
                    mock.patch.object(plat, "_invoke_tmux_buffer_delivery") as m_deliver,
                ):
                    self.assertEqual(
                        plat.deferred_paste_direct(
                            "hi", term_single, seq_id=2, expected_fallback_id=5, shim_instance_id=2
                        ),
                        "aborted",
                    )
                    m_deliver.assert_not_called()

                # 3) Final probe sees own-app app_instances >= 2 -> abort before delivery
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch.object(plat, "_query_paste_foreground_window", return_value=term_single),
                    mock.patch.object(plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")),
                    mock.patch.object(
                        plat,
                        "deferred_paste_probe",
                        return_value=_probe_res(bundle_id="com.apple.Terminal", hwnd=202, clipboard_seq=5, app_instances=2),
                    ),
                    mock.patch.object(plat, "_invoke_tmux_buffer_delivery") as m_deliver2,
                ):
                    self.assertEqual(
                        plat.deferred_paste_direct(
                            "hi", term_single, seq_id=3, expected_fallback_id=5, shim_instance_id=2
                        ),
                        "aborted",
                    )
                    m_deliver2.assert_not_called()
            finally:
                plat.close()

    def test_stale_probe_failure_does_not_delete_post_invalidation_item(self) -> None:
        """M4: Stale probe returning None / key_count_unavailable / multi_instance never wipes items enqueued after probe started."""
        for mode in ("probe_failed", "key_count_unavailable", "multi_instance"):
            with self.subTest(mode=mode):
                win = _ghostty_win()
                first_worker_probe_entered = threading.Event()
                release_stale_probe = threading.Event()
                delivered_evt = threading.Event()
                delivered: list[tuple[int, str]] = []
                state = {"calls": 0, "allow_return": False}

                def _probe(*a, _st=state, _mode=mode, _ent=first_worker_probe_entered, _rel=release_stale_probe, **kw):
                    _st["calls"] += 1
                    # Call 1 is enqueue() initial away check for seq=1
                    if _st["calls"] == 1:
                        return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=10, key_down_count=1)
                    # Call 2 is worker loop probe for seq=1 -> block here until seq=1 invalidated and seq=2 enqueued
                    if _st["calls"] == 2:
                        _ent.set()
                        _rel.wait(timeout=3.0)
                        if _mode == "probe_failed":
                            return None
                        if _mode == "key_count_unavailable":
                            return _probe_res(
                                bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=10,
                                key_down_count=None, key_count_available=False,
                            )
                        return _probe_res(
                            bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=10,
                            key_down_count=1, app_instances=2,
                        )
                    # Call 3 is enqueue() initial away check for seq=2; subsequent calls return healthy Ghostty!
                    if not _st["allow_return"]:
                        return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=20, key_down_count=2)
                    return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=20, key_down_count=2)

                ctrl = PendingDeliveryMailbox(
                    platform_kind="macos",
                    deliver_lock=threading.Lock(),
                    probe_fn=_probe,
                    deliver_fn=lambda txt, _w, seq_id=0, _d=delivered, **kw: (_d.append((seq_id, txt)), "pasted")[1],
                    root_cancel_token=CancelToken(),
                    on_pasted_after=lambda *a, _ev=delivered_evt: _ev.set(),
                    poll_interval_sec=0.008, settle_sec=0.0,
                )
                try:
                    self.assertTrue(ctrl.enqueue(origin_win=win, text="old seq1", seq_id=1, fallback_id=10, shim_instance_id=1, timeout_sec=60))
                    self.assertTrue(first_worker_probe_entered.wait(timeout=3.0))
                    # Invalidate seq=1 and enqueue fresh seq=2 on the same shim while old probe is still blocked!
                    ctrl.invalidate_through(1, reason="session_inactive")
                    self.assertTrue(ctrl.enqueue(origin_win=win, text="fresh seq2", seq_id=2, fallback_id=20, shim_instance_id=1, timeout_sec=60))
                    self.assertEqual(ctrl.pending_count(), 1)
                    # Release stale probe -> MUST NOT delete seq=2!
                    state["allow_return"] = True
                    release_stale_probe.set()
                    self.assertTrue(delivered_evt.wait(timeout=3.0))
                    self.assertEqual(delivered, [(2, "fresh seq2")])
                finally:
                    release_stale_probe.set()
                    ctrl.close()

    def test_pause_race_during_second_probe_and_pre_commit_preserves_head_item(self) -> None:
        """M6: Recording pause activating during post-settle probe or inside pre_commit_check skips paste and preserves head item."""
        for phase in ("during_post_probe", "during_pre_commit"):
            with self.subTest(phase=phase):
                win = _ghostty_win()
                paused = {"flag": False}
                pause_triggered = threading.Event()
                paused_checks_seen = threading.Event()
                resumed_deliver = threading.Event()
                delivered: list[str] = []
                probe_calls = {"n": 0, "after_pause": 0}
                pause_checks = {"after_pause": 0}
                deliver_attempts = {"n": 0}

                def _is_paused(_p=paused, _pt=pause_triggered, _pc=pause_checks, _pcs=paused_checks_seen) -> bool:
                    if _pt.is_set() and _p["flag"]:
                        _pc["after_pause"] += 1
                        if _pc["after_pause"] >= 2:
                            _pcs.set()
                    return _p["flag"]

                def _probe(*a, _pc=probe_calls, _p=paused, _pt=pause_triggered, _ph=phase, **kw):
                    _pc["n"] += 1
                    if _pc["n"] == 1:
                        return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=30, key_down_count=5)
                    # Call 3 is the post-settle probe inside _attempt_deliver_slot
                    if _ph == "during_post_probe" and _pc["n"] == 3 and not _pt.is_set():
                        _p["flag"] = True
                        _pt.set()
                    elif _pt.is_set() and _p["flag"]:
                        _pc["after_pause"] += 1
                    return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=30, key_down_count=5)

                def _deliver(txt, _w, pre_commit_check=None, _da=deliver_attempts, _p=paused, _pt=pause_triggered, _ph=phase, _d=delivered, **kw):
                    _da["n"] += 1
                    if _ph == "during_pre_commit" and not _pt.is_set():
                        _p["flag"] = True
                        _pt.set()
                    if pre_commit_check is not None and not pre_commit_check():
                        return "aborted"
                    # Must never paste while paused!
                    self.assertFalse(_p["flag"])
                    _d.append(txt)
                    return "pasted"

                ctrl = PendingDeliveryMailbox(
                    platform_kind="macos",
                    deliver_lock=threading.Lock(),
                    probe_fn=_probe,
                    deliver_fn=_deliver,
                    root_cancel_token=CancelToken(),
                    is_paused_fn=_is_paused,
                    on_pasted_after=lambda *a, _ev=resumed_deliver: _ev.set(),
                    poll_interval_sec=0.008, settle_sec=0.005,
                )
                try:
                    self.assertTrue(ctrl.enqueue(origin_win=win, text="survives pause race", seq_id=31, fallback_id=30, shim_instance_id=1, timeout_sec=60))
                    self.assertTrue(pause_triggered.wait(timeout=3.0))
                    self.assertTrue(paused_checks_seen.wait(timeout=3.0))
                    self.assertEqual(probe_calls["after_pause"], 0, "worker loop must skip probes while paused (B2)")
                    self.assertEqual(delivered, [])
                    self.assertEqual(ctrl.pending_count(), 1)
                    if phase == "during_post_probe":
                        self.assertEqual(deliver_attempts["n"], 0)
                    # Unpause -> item delivers cleanly!
                    paused["flag"] = False
                    ctrl.wake()
                    self.assertTrue(resumed_deliver.wait(timeout=3.0))
                    self.assertEqual(delivered, ["survives pause race"])
                finally:
                    ctrl.close()

    def test_enqueue_thread_start_failure_rolls_back_thread_slot(self) -> None:
        """T2-3 / P1-2: Thread.start() failure rolls back self._thread AND queued item so failed text never ghost-pastes."""
        win = _ghostty_win()
        delivered_evt = threading.Event()
        delivered: list[str] = []
        probe_state = {"returned": False}

        def _probe(*_a, **_kw):
            if not probe_state["returned"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=10, key_down_count=1)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=11, key_down_count=1)

        ctrl = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_probe,
            deliver_fn=lambda txt, _w, **_kw: (delivered.append(txt), "pasted")[1],
            root_cancel_token=CancelToken(),
            on_pasted_after=lambda *_a: delivered_evt.set(),
            poll_interval_sec=0.01,
            settle_sec=0.0,
        )
        try:
            # 1. RuntimeError during Thread.start(): returns False (preserves clipboard fallback),
            #    clears _thread AND removes the failed item + empty slot cleanly.
            with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                ok_first = ctrl.enqueue(
                    origin_win=win,
                    text="first",
                    seq_id=1,
                    fallback_id=10,
                    shim_instance_id=1,
                    timeout_sec=60,
                )
            self.assertFalse(ok_first)
            self.assertIsNone(ctrl._thread)
            self.assertEqual(ctrl.pending_count(), 0)
            self.assertFalse(ctrl.is_armed())

            # 2. Non-Exception BaseException (e.g. KeyboardInterrupt) also rolls back state and re-raises.
            with mock.patch.object(threading.Thread, "start", side_effect=KeyboardInterrupt("interrupted")):
                with self.assertRaises(KeyboardInterrupt):
                    ctrl.enqueue(
                        origin_win=win,
                        text="interrupted-item",
                        seq_id=2,
                        fallback_id=10,
                        shim_instance_id=1,
                        timeout_sec=60,
                    )
            self.assertIsNone(ctrl._thread)
            self.assertEqual(ctrl.pending_count(), 0)

            # 3. Subsequent enqueue starts a fresh worker and delivers ONLY "second" (never "first").
            self.assertTrue(
                ctrl.enqueue(
                    origin_win=win,
                    text="second",
                    seq_id=3,
                    fallback_id=11,
                    shim_instance_id=1,
                    timeout_sec=60,
                )
            )
            self.assertIsNotNone(ctrl._thread)
            self.assertEqual(ctrl.pending_count(), 1)
            probe_state["returned"] = True
            ctrl.wake()
            self.assertTrue(delivered_evt.wait(timeout=3.0))
            self.assertEqual(delivered, ["second"])
        finally:
            ctrl.close()


if __name__ == "__main__":
    unittest.main()
