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
    UiConfig,
    load_config,
)
from agent_voice_input.config_toml import _parse_simple_toml
from agent_voice_input.daemon import VoiceInputDaemon, _QueuedUtterance, _Stage1State
from agent_voice_input.deferred_paste import (
    ALLOWED_DEFERRED_PASTE_DETAILS,
    PendingDeliveryMailbox,
    _PendingItem,
    _windows_exact_head_match,
    is_deferred_paste_eligible,
    is_deferred_target_multi_instance,
    macos_deferred_target_key,
    windows_deferred_target_key,
    windows_probe_matches_target_key,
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
        self.assertEqual(format_copied_hud_text("session_conflict", "zh"), "✓ 已复制(会话已切换)")
        self.assertEqual(format_copied_hud_text("session_conflict", "en"), "✓ Copied (session switched)")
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
        # Non-terminal apps rejected (Safari, WeChat, unbound Grok Bot, Antigravity, Claude/Codex Desktop, VS Code)
        for proc, bid in (
            ("Safari", "com.apple.Safari"),
            ("WeChat", "com.tencent.xinWeChat"),
            ("Grok Bot", "com.anysphere.sand"),
            ("Antigravity", "com.google.antigravity"),
            ("Claude", "com.anthropic.claudefordesktop"),
            ("ChatGPT", "com.openai.codex"),
            ("Code", "com.microsoft.VSCode"),
        ):
            self.assertFalse(
                is_deferred_paste_eligible(
                    ForegroundWindow(hwnd=303, process=proc, bundle_id=bid, pid=47344, app_instances=1, surface_id="x", tmux_pane="%1", tmux_socket="/tmp/s"),
                    platform_kind="macos",
                )
            )
        # Bound single-instance Grok Bot (com.anysphere.sand) IS eligible with exact flat 6-tuple TargetKey
        grok_anchor = ("grokbot", "a1b2c3d4e5f6", "11111111-1111-4111-8111-111111111111")
        grok_win = ForegroundWindow(
            hwnd=200874, process="Grok Bot", title="Grok Bot", bundle_id="com.anysphere.sand", pid=47344, app_instances=1
        )
        self.assertEqual(
            macos_deferred_target_key(grok_win, desktop_session_anchor=grok_anchor),
            ("macos_desktop_clip", "com.anysphere.sand", 200874, 47344, "a1b2c3d4e5f6", "11111111-1111-4111-8111-111111111111"),
        )
        # Grok Bot rejected when app_instances != 1, pid <= 0, origin_drifted, missing bundle_id, or other desktop apps pass anchor
        for bad_grok in (
            ForegroundWindow(hwnd=200874, process="Grok Bot", title="Grok Bot", bundle_id="com.anysphere.sand", pid=47344, app_instances=0),
            ForegroundWindow(hwnd=200874, process="Grok Bot", title="Grok Bot", bundle_id="com.anysphere.sand", pid=47344, app_instances=2),
            ForegroundWindow(hwnd=200874, process="Grok Bot", title="Grok Bot", bundle_id="com.anysphere.sand", pid=0, app_instances=1),
            ForegroundWindow(hwnd=200874, process="Grok Bot", title="Grok Bot", bundle_id="com.anysphere.sand", pid=47344, app_instances=1, origin_drifted=True),
            ForegroundWindow(hwnd=200874, process="Grok Bot", title="Grok Bot", bundle_id="", pid=47344, app_instances=1),
            ForegroundWindow(hwnd=200874, process="Antigravity", title="repo", bundle_id="com.google.antigravity", pid=47344, app_instances=1),
            ForegroundWindow(hwnd=200874, process="Claude", title="Claude", bundle_id="com.anthropic.claudefordesktop", pid=47344, app_instances=1),
            ForegroundWindow(hwnd=200874, process="ChatGPT", title="Task", bundle_id="com.openai.codex", pid=47344, app_instances=1),
        ):
            self.assertFalse(
                is_deferred_paste_eligible(bad_grok, platform_kind="macos", desktop_session_anchor=grok_anchor),
                msg=f"should reject {bad_grok}",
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

        # 1b) Ghostty wrong surface returns "wrong_target"; not_frontmost returns "retry_later"; -1743 & errors return "aborted"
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
        nf_details: list[str] = []
        with mock.patch.object(plat, "deferred_paste_probe", return_value=ok_probe), mock.patch.object(
            plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "not_frontmost\n", "")
        ):
            self.assertEqual(
                plat.deferred_paste_direct(
                    "transient unfocused ghostty", g_win, seq_id=1, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                    on_detail=nf_details.append,
                ),
                "retry_later",
            )
        self.assertEqual(nf_details, ["not_frontmost"])
        for bad_res, exp_detail in (
            (subprocess.CompletedProcess(["osascript"], 1, "", "execution error: Not authorized (-1743)"), "permission_denied"),
            (subprocess.CompletedProcess(["osascript"], 1, "", "execution error: some failure (-1700)"), "osascript_failed"),
            (subprocess.CompletedProcess(["osascript"], 0, "weird_token\n", ""), "osascript_unexpected"),
        ):
            bad_details: list[str] = []
            with mock.patch.object(plat, "deferred_paste_probe", return_value=ok_probe), mock.patch.object(
                plat, "_run_osascript", return_value=bad_res
            ):
                self.assertEqual(
                    plat.deferred_paste_direct(
                        "aborted ghostty", g_win, seq_id=1, expected_fallback_id=42,
                        shim_instance_id=4, expected_key_down_count=10, expected_paste_shortcut_seq=2,
                        on_detail=bad_details.append,
                    ),
                    "aborted",
                )
            self.assertEqual(bad_details, [exp_detail])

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
        tok_check_pos = _GHOSTTY_INPUT_SCRIPT.index('if (curToken && !sessionTokensEquivalentForGuard(curToken, expectedToken)) return "session_conflict";')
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

    def test_deferred_paste_direct_transient_disturbances_retry_later_and_recover_in_mailbox(self) -> None:
        """macOS Ghostty & tmux transient focus/input/key disturbances return retry_later and preserve mailbox slots."""
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)
        g_win = _ghostty_win(title="codex [#aaaa1111]", raw_ax_title="codex [#aaaa1111]")
        g_ok_info = ("surf-uuid-1", "codex [#aaaa1111]", "/dev/ttys001", "/tmp", 123)

        # 1) Ghostty _final_probe_ok transient cases -> retry_later + sanitized detail
        transient_probes = [
            (
                "key_activity",
                _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=11, app_instances=1),
            ),
            (
                "input_held",
                _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=10, mouse_buttons_down=True, app_instances=1),
            ),
            (
                "input_held",
                _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=10, modifiers_down=True, app_instances=1),
            ),
            (
                "not_frontmost",
                _probe_res(bundle_id="com.apple.Safari", hwnd=999, clipboard_seq=42, key_down_count=10, app_instances=1),
            ),
            (
                "not_frontmost",
                _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=999, clipboard_seq=42, key_down_count=10, app_instances=1),
            ),
            (
                "transient_busy",
                DeferredProbeResult(transient_busy=True),
            ),
        ]
        for exp_detail, probe_val in transient_probes:
            with self.subTest(ghostty_probe_transient=exp_detail, probe=probe_val):
                details: list[str] = []
                with mock.patch.object(
                    plat, "_query_ghostty_terminal_ex", return_value=("ok_front", g_ok_info)
                ), mock.patch.object(
                    plat, "deferred_paste_probe", return_value=probe_val
                ), mock.patch.object(plat, "_run_osascript") as m_osa:
                    res = plat.deferred_paste_direct(
                        "keep slot", g_win, seq_id=31, expected_fallback_id=42,
                        shim_instance_id=4, expected_key_down_count=10, on_detail=details.append,
                    )
                    self.assertEqual(res, "retry_later")
                    self.assertEqual(details, [exp_detail])
                    m_osa.assert_not_called()

        # 2) Ghostty AppleScript pre-query returning not_frontmost -> retry_later (never invokes JXA)
        details_gq: list[str] = []
        with mock.patch.object(
            plat, "_query_ghostty_terminal_ex", return_value=("not_frontmost", None)
        ), mock.patch.object(plat, "_run_osascript") as m_osa_gq:
            res_gq = plat.deferred_paste_direct(
                "keep slot on query not_frontmost", g_win, seq_id=32, expected_fallback_id=42,
                shim_instance_id=4, expected_key_down_count=10, on_detail=details_gq.append,
            )
            self.assertEqual(res_gq, "retry_later")
            self.assertEqual(details_gq, ["not_frontmost"])
            m_osa_gq.assert_not_called()

        # 3) If cancelled/aborted while transient disturbance hits -> returns aborted (pre_commit_aborted)
        abort_on_probe = {"v": False}

        def _probe_then_abort(*_a, **_kw):
            abort_on_probe["v"] = True
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=11, app_instances=1)

        details_ab: list[str] = []
        with mock.patch.object(
            plat, "_query_ghostty_terminal_ex", return_value=("ok_front", g_ok_info)
        ), mock.patch.object(plat, "deferred_paste_probe", side_effect=_probe_then_abort):
            res_ab = plat.deferred_paste_direct(
                "aborted during transient", g_win, seq_id=33, expected_fallback_id=42,
                shim_instance_id=4, expected_key_down_count=10,
                is_aborted=lambda: abort_on_probe["v"], on_detail=details_ab.append,
            )
            self.assertEqual(res_ab, "aborted")
            self.assertEqual(details_ab, ["pre_commit_aborted"])

        # 4) macOS tmux transient disturbances: initial fg mismatch, final_probe disturbance, and mid-load-buffer transient
        t_win = _terminal_tmux_win()
        t_probe_ok = _probe_res(bundle_id="com.apple.Terminal", hwnd=202, clipboard_seq=55, key_down_count=8, app_instances=1)
        safari_fg = ForegroundWindow(hwnd=909, process="Safari", title="Web", bundle_id="com.apple.Safari")
        other_term_fg = ForegroundWindow(hwnd=299, process="Terminal", title="other", bundle_id="com.apple.Terminal", tty="/dev/ttys009")

        for fg_away in (safari_fg, other_term_fg):
            details_tfg: list[str] = []
            with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
                plat, "_query_paste_foreground_window", return_value=fg_away
            ), mock.patch.object(plat, "_invoke_tmux_buffer_delivery") as m_tmux_skip:
                res_tfg = plat.deferred_paste_direct(
                    "tmux transient away", t_win, seq_id=34, expected_fallback_id=55,
                    shim_instance_id=4, expected_key_down_count=8, on_detail=details_tfg.append,
                )
                self.assertEqual(res_tfg, "retry_later")
                self.assertEqual(details_tfg, ["not_frontmost"])
                m_tmux_skip.assert_not_called()

        # tmux mid-load-buffer transient switch to Safari -> cleans buffer & returns retry_later!
        fg_state = {"win": t_win}
        cmds_tmux_nf: list[list[str]] = []

        def _fake_tmux_nf(cmd, **kw):
            cmds_tmux_nf.append(list(cmd))
            if "load-buffer" in cmd:
                fg_state["win"] = safari_fg
            return subprocess.CompletedProcess(cmd, 0, "", "")

        details_mid_nf: list[str] = []
        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", side_effect=lambda **kw: fg_state["win"]
        ), mock.patch.object(
            plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
        ), mock.patch.object(
            plat, "deferred_paste_probe", return_value=t_probe_ok
        ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_tmux_nf):
            res_mid_nf = plat.deferred_paste_direct(
                "tmux mid-load focus away", t_win, seq_id=35, expected_fallback_id=55,
                shim_instance_id=4, expected_key_down_count=8, on_detail=details_mid_nf.append,
            )
        self.assertEqual(res_mid_nf, "retry_later")
        self.assertEqual(details_mid_nf, ["not_frontmost"])
        self.assertTrue(any("load-buffer" in c for c in cmds_tmux_nf))
        self.assertFalse(any("paste-buffer" in c for c in cmds_tmux_nf))
        self.assertTrue(any("delete-buffer" in c for c in cmds_tmux_nf))

        # tmux mid-load-buffer transient key_activity -> cleans buffer & returns retry_later!
        probe_state = {"kdc": 8}
        cmds_tmux_ka: list[list[str]] = []

        def _fake_tmux_ka(cmd, **kw):
            cmds_tmux_ka.append(list(cmd))
            if "load-buffer" in cmd:
                probe_state["kdc"] = 9
            return subprocess.CompletedProcess(cmd, 0, "", "")

        details_mid_ka: list[str] = []
        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", return_value=t_win
        ), mock.patch.object(
            plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
        ), mock.patch.object(
            plat, "deferred_paste_probe",
            side_effect=lambda *a, **kw: _probe_res(
                bundle_id="com.apple.Terminal", hwnd=202, clipboard_seq=55, key_down_count=probe_state["kdc"], app_instances=1
            ),
        ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_tmux_ka):
            res_mid_ka = plat.deferred_paste_direct(
                "tmux mid-load key press", t_win, seq_id=36, expected_fallback_id=55,
                shim_instance_id=4, expected_key_down_count=8, on_detail=details_mid_ka.append,
            )
        self.assertEqual(res_mid_ka, "retry_later")
        self.assertEqual(details_mid_ka, ["key_activity"])
        self.assertFalse(any("paste-buffer" in c for c in cmds_tmux_ka))
        self.assertTrue(any("delete-buffer" in c for c in cmds_tmux_ka))

        # 5) End-to-end PendingDeliveryMailbox + real MacOSPlatform.deferred_paste_deliver:
        #    Ghostty hits 2 consecutive key_activity retries (deduped to 1 deferred_retry log), then delivers on quiet round!
        secret_title = "PRIVATE_GHOSTTY_TITLE_RETRY_991"
        secret_text = "PRIVATE_SPEECH_RETRY_991"
        g_e2e_win = _ghostty_win(title=f"{secret_title} [#aaaa1111]", raw_ax_title=f"{secret_title} [#aaaa1111]")
        mb_logs: list[str] = []
        done_evt = threading.Event()
        st_e2e = {"in_origin": False, "direct_probes": 0, "kdc": 10}
        osa_calls: list[str] = []

        def _mb_probe(shim_id: int, **kw):
            del shim_id, kw
            if not st_e2e["in_origin"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=42, key_down_count=10, app_instances=1)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=st_e2e["kdc"], app_instances=1)

        def _direct_probe(shim_id: int, **kw):
            del shim_id, kw
            st_e2e["direct_probes"] += 1
            if st_e2e["direct_probes"] <= 2:
                # User tapped a key while AppleScript ran -> key_down_count bumped!
                st_e2e["kdc"] += 1
                return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=st_e2e["kdc"], app_instances=1)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=st_e2e["kdc"], app_instances=1)

        def _fake_osa(args, *, input_text=None, **kw):
            del args, kw
            osa_calls.append(str(input_text or ""))
            return subprocess.CompletedProcess(["osascript"], 0, "ok\n", "")

        mb = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_mb_probe,
            deliver_fn=plat.deferred_paste_deliver,
            root_cancel_token=CancelToken(),
            on_pasted_after=lambda *a: done_evt.set(),
            log_fn=mb_logs.append,
            poll_interval_sec=0.008,
            settle_sec=0.005,
        )
        try:
            with mock.patch.object(
                plat, "_query_ghostty_terminal_ex", return_value=("ok_front", g_ok_info)
            ), mock.patch.object(
                plat, "deferred_paste_probe", side_effect=_direct_probe
            ), mock.patch.object(
                plat, "_run_osascript", side_effect=_fake_osa
            ), mock.patch.object(plat, "clear_clip_if_fallback_id", return_value=True):
                self.assertTrue(
                    mb.enqueue(
                        origin_win=g_e2e_win, text=secret_text, seq_id=70,
                        fallback_id=42, shim_instance_id=4, timeout_sec=60,
                    )
                )
                st_e2e["in_origin"] = True
                self.assertTrue(done_evt.wait(timeout=3.0), msg=f"logs={mb_logs!r}")
            self.assertEqual(osa_calls, [secret_text])
            self.assertEqual(st_e2e["direct_probes"], 3)
            retry_lines = [ln for ln in mb_logs if "deferred_paste deferred_retry" in ln]
            self.assertEqual(retry_lines, ["deferred_paste deferred_retry (seq=70, target=Ghostty, detail=key_activity)"])
            self.assertTrue(any("deferred_paste delivered (seq=70, target=Ghostty" in ln for ln in mb_logs))
            self.assertEqual([ln for ln in mb_logs if "deferred_paste disarmed" in ln], [])
            joined = "\n".join(mb_logs)
            self.assertNotIn(secret_title, joined)
            self.assertNotIn(secret_text, joined)
        finally:
            mb.close()

    def test_deferred_paste_direct_on_consumed_fallback_ids_revokes_without_deadlock(self) -> None:
        """macOS deferred_paste_direct forwards consumed_fallback_ids, revoking sibling & current slots as paste_shortcut."""
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)
        g_win = _ghostty_win()
        t_win = _terminal_tmux_win()

        # 1) Direct unit check: unrelated consumed ID (999) is forwarded AND current item (42) still pastes cleanly
        seen_ids: list[tuple[int, ...]] = []
        with mock.patch.object(
            plat, "deferred_paste_probe",
            return_value=_probe_res(
                bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42,
                consumed_fallback_ids=(999,), key_down_count=10, app_instances=1,
            ),
        ), mock.patch.object(
            plat, "_run_osascript", return_value=subprocess.CompletedProcess(["osascript"], 0, "ok\n", "")
        ), mock.patch.object(plat, "clear_clip_if_fallback_id", return_value=True):
            self.assertEqual(
                plat.deferred_paste_direct(
                    "still paste A", g_win, seq_id=80, expected_fallback_id=42,
                    shim_instance_id=4, expected_key_down_count=10,
                    on_consumed_fallback_ids=seen_ids.append,
                ),
                "pasted",
            )
        self.assertEqual(seen_ids, [(999,)])

        # 2) End-to-end PendingDeliveryMailbox + real MacOSPlatform.deferred_paste_deliver:
        #    Slot A (seq=81, fb=101) and sibling Slot B (seq=82, fb=202) both armed;
        #    returning to A sees consumed_fallback_ids=(101, 202) on _final_probe_ok ->
        #    no lock-reentry deadlock, BOTH slots revoked with reason=paste_shortcut (not aborted)!
        logs: list[str] = []
        both_disarmed = threading.Event()
        st = {"in_origin_a": False}

        def _log(msg: str) -> None:
            logs.append(msg)
            if sum(1 for ln in logs if "deferred_paste disarmed" in ln) >= 2:
                both_disarmed.set()

        def _mb_probe(shim_id: int, **kw):
            del shim_id, kw
            if not st["in_origin_a"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=101, key_down_count=5, app_instances=1)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=101, key_down_count=5, app_instances=1)

        direct_probe_consumed = _probe_res(
            bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=101,
            consumed_fallback_ids=(101, 202), key_down_count=5, app_instances=1,
        )
        mb = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_mb_probe,
            deliver_fn=plat.deferred_paste_deliver,
            root_cancel_token=CancelToken(),
            log_fn=_log,
            poll_interval_sec=0.008,
            settle_sec=0.005,
        )
        try:
            with mock.patch.object(plat, "deferred_paste_probe", return_value=direct_probe_consumed), mock.patch.object(
                plat, "_run_osascript"
            ) as m_osa:
                self.assertTrue(mb.enqueue(origin_win=g_win, text="item A", seq_id=81, fallback_id=101, shim_instance_id=4, timeout_sec=60))
                self.assertTrue(mb.enqueue(origin_win=t_win, text="item B", seq_id=82, fallback_id=202, shim_instance_id=4, timeout_sec=60))
                st["in_origin_a"] = True
                self.assertTrue(both_disarmed.wait(timeout=3.0), msg=f"deadlock or missing disarm: logs={logs!r}")
                m_osa.assert_not_called()
            self.assertEqual(mb.pending_count(), 0)
            disarm_lines = sorted(ln for ln in logs if "deferred_paste disarmed" in ln)
            self.assertEqual(
                disarm_lines,
                [
                    "deferred_paste disarmed (seq=81, reason=paste_shortcut)",
                    "deferred_paste disarmed (seq=82, reason=paste_shortcut)",
                ],
            )
        finally:
            mb.close()

    def test_deferred_paste_direct_permanent_aborts_emit_sanitized_detail_without_leaks(self) -> None:
        """Permanent abort paths return aborted and log allowlisted detail codes with zero sensitive text."""
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)
        secret_title = "TOP_SECRET_TITLE_XYZ"
        secret_speech = "TOP_SECRET_SPEECH_XYZ"
        g_win = _ghostty_win(title=f"{secret_title} [#aaaa1111]", raw_ax_title=f"{secret_title} [#aaaa1111]")
        g_ok_info = ("surf-uuid-1", f"{secret_title} [#aaaa1111]", "/dev/ttys001", "/tmp", 123)
        g_probe_ok = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=10, app_instances=1)

        # 1) Direct detail codes for permanent aborts
        cases = [
            ("session_conflict", "ghostty_query_conflict"),
            ("multi_instance", "probe_multi"),
            ("permission_denied", "jxa_1743"),
            ("pre_commit_aborted", "pre_commit_false"),
            ("key_count_unavailable", "probe_no_kdc"),
            ("probe_failed", "probe_none"),
        ]
        for exp_detail, kind in cases:
            with self.subTest(permanent_case=kind):
                details: list[str] = []
                if kind == "ghostty_query_conflict":
                    with mock.patch.object(
                        plat, "_query_ghostty_terminal_ex",
                        return_value=("ok_front", ("surf-uuid-1", f"{secret_title} [#bbbb2222]", "/dev/ttys001", "/tmp", 123)),
                    ):
                        res = plat.deferred_paste_direct(secret_speech, g_win, seq_id=90, shim_instance_id=4, on_detail=details.append)
                elif kind == "probe_multi":
                    with mock.patch.object(
                        plat, "_query_ghostty_terminal_ex", return_value=("ok_front", g_ok_info)
                    ), mock.patch.object(
                        plat, "deferred_paste_probe",
                        return_value=_probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=10, app_instances=2),
                    ):
                        res = plat.deferred_paste_direct(secret_speech, g_win, seq_id=90, shim_instance_id=4, expected_key_down_count=10, on_detail=details.append)
                elif kind == "jxa_1743":
                    with mock.patch.object(
                        plat, "_query_ghostty_terminal_ex", return_value=("ok_front", g_ok_info)
                    ), mock.patch.object(
                        plat, "deferred_paste_probe", return_value=g_probe_ok
                    ), mock.patch.object(
                        plat, "_run_osascript",
                        return_value=subprocess.CompletedProcess(["osascript"], 1, "", f"Not authorized (-1743) echo {secret_speech}"),
                    ):
                        res = plat.deferred_paste_direct(secret_speech, g_win, seq_id=90, shim_instance_id=4, expected_key_down_count=10, on_detail=details.append)
                elif kind == "pre_commit_false":
                    res = plat.deferred_paste_direct(
                        secret_speech, g_win, seq_id=90, shim_instance_id=4,
                        pre_commit_check=lambda: False, on_detail=details.append,
                    )
                elif kind == "probe_no_kdc":
                    with mock.patch.object(
                        plat, "_query_ghostty_terminal_ex", return_value=("ok_front", g_ok_info)
                    ), mock.patch.object(
                        plat, "deferred_paste_probe",
                        return_value=_probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, key_down_count=None, key_count_available=False),
                    ):
                        res = plat.deferred_paste_direct(secret_speech, g_win, seq_id=90, shim_instance_id=4, on_detail=details.append)
                else:
                    with mock.patch.object(
                        plat, "_query_ghostty_terminal_ex", return_value=("ok_front", g_ok_info)
                    ), mock.patch.object(plat, "deferred_paste_probe", return_value=None):
                        res = plat.deferred_paste_direct(secret_speech, g_win, seq_id=90, shim_instance_id=4, on_detail=details.append)
                self.assertEqual(res, "aborted")
                self.assertEqual(details, [exp_detail])

        # 2) End-to-end PendingDeliveryMailbox log includes detail=session_conflict / detail=permission_denied without leaks
        for exp_detail, osa_ret in (
            ("session_conflict", subprocess.CompletedProcess(["osascript"], 0, "session_conflict\n", "")),
            ("permission_denied", subprocess.CompletedProcess(["osascript"], 1, "", f"Not authorized (-1743) {secret_speech}")),
        ):
            with self.subTest(e2e_detail=exp_detail):
                logs: list[str] = []
                disarm_evt = threading.Event()
                st = {"in_origin": False}

                def _log_e2e(msg: str, _logs=logs, _ev=disarm_evt) -> None:
                    _logs.append(msg)
                    if "deferred_paste disarmed" in msg:
                        _ev.set()

                def _probe_e2e(*_a, _st=st, **_kw):
                    if not _st["in_origin"]:
                        return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=42, key_down_count=10, app_instances=1)
                    return g_probe_ok

                mb = PendingDeliveryMailbox(
                    platform_kind="macos",
                    deliver_lock=threading.Lock(),
                    probe_fn=_probe_e2e,
                    deliver_fn=plat.deferred_paste_deliver,
                    root_cancel_token=CancelToken(),
                    log_fn=_log_e2e,
                    poll_interval_sec=0.008,
                    settle_sec=0.005,
                )
                try:
                    with mock.patch.object(
                        plat, "_query_ghostty_terminal_ex", return_value=("ok_front", g_ok_info)
                    ), mock.patch.object(
                        plat, "deferred_paste_probe", return_value=g_probe_ok
                    ), mock.patch.object(plat, "_run_osascript", return_value=osa_ret):
                        self.assertTrue(
                            mb.enqueue(origin_win=g_win, text=secret_speech, seq_id=95, fallback_id=42, shim_instance_id=4, timeout_sec=60)
                        )
                        st["in_origin"] = True
                        self.assertTrue(disarm_evt.wait(timeout=3.0), msg=f"logs={logs!r}")
                    disarm_lines = [ln for ln in logs if "deferred_paste disarmed" in ln]
                    self.assertEqual(disarm_lines, [f"deferred_paste disarmed (seq=95, reason=aborted, detail={exp_detail})"])
                    joined = "\n".join(logs)
                    self.assertNotIn(secret_title, joined)
                    self.assertNotIn(secret_speech, joined)
                finally:
                    mb.close()

        # 3) Non-allowlisted detail strings (including valid [a-z0-9_] tokens <= 40 chars) are stripped on BOTH aborted & retry_later paths
        non_allowlisted = (
            "unsafe detail with spaces & secrets!",
            "TOP_SECRET_TITLE_XYZ",
            "top_secret_title_xyz",
            "123456",
            "aaaa1111",
        )
        for idx, bad_detail in enumerate(non_allowlisted, start=1):
            with self.subTest(rejected_aborted_detail=bad_detail):
                unsafe_logs: list[str] = []
                unsafe_evt = threading.Event()
                st_u = {"in_origin": False}

                def _deliver_unsafe(*_a, on_detail=None, _bd=bad_detail, **_kw):
                    if on_detail is not None:
                        on_detail(_bd)
                    return "aborted", False

                mb_u = PendingDeliveryMailbox(
                    platform_kind="macos",
                    deliver_lock=threading.Lock(),
                    probe_fn=lambda *_a, _st=st_u, **_kw: g_probe_ok if _st["in_origin"] else _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=42, key_down_count=10),
                    deliver_fn=_deliver_unsafe,
                    root_cancel_token=CancelToken(),
                    log_fn=lambda m, _l=unsafe_logs, _e=unsafe_evt: (_l.append(m), _e.set() if "deferred_paste disarmed" in m else None),
                    poll_interval_sec=0.008,
                    settle_sec=0.005,
                )
                try:
                    seq_u = 960 + idx
                    self.assertTrue(mb_u.enqueue(origin_win=g_win, text="x", seq_id=seq_u, fallback_id=42, shim_instance_id=4, timeout_sec=60))
                    st_u["in_origin"] = True
                    self.assertTrue(unsafe_evt.wait(timeout=3.0))
                    disarm_u = [ln for ln in unsafe_logs if "deferred_paste disarmed" in ln]
                    self.assertEqual(disarm_u, [f"deferred_paste disarmed (seq={seq_u}, reason=aborted)"])
                    joined_u = "\n".join(unsafe_logs).lower()
                    self.assertNotIn(bad_detail.strip().lower(), joined_u)
                finally:
                    mb_u.close()

        # retry_later path also strips non-allowlisted [a-z0-9_] tokens and emits no deferred_retry log
        retry_bad_logs: list[str] = []
        retry_done_evt = threading.Event()
        st_rb = {"in_origin": False, "calls": 0}

        def _deliver_retry_bad(*_a, on_detail=None, **_kw):
            st_rb["calls"] += 1
            if st_rb["calls"] <= len(non_allowlisted):
                if on_detail is not None:
                    on_detail(non_allowlisted[st_rb["calls"] - 1])
                return "retry_later", False
            return "pasted", False

        mb_rb = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=lambda *_a, **_kw: g_probe_ok if st_rb["in_origin"] else _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=42, key_down_count=10),
            deliver_fn=_deliver_retry_bad,
            root_cancel_token=CancelToken(),
            on_pasted_after=lambda *_a: retry_done_evt.set(),
            log_fn=retry_bad_logs.append,
            poll_interval_sec=0.008,
            settle_sec=0.005,
        )
        try:
            self.assertTrue(mb_rb.enqueue(origin_win=g_win, text="x", seq_id=970, fallback_id=42, shim_instance_id=4, timeout_sec=60))
            st_rb["in_origin"] = True
            self.assertTrue(retry_done_evt.wait(timeout=3.0), msg=f"logs={retry_bad_logs!r}")
            self.assertEqual([ln for ln in retry_bad_logs if "deferred_retry" in ln], [])
            joined_rb = "\n".join(retry_bad_logs).lower()
            for bad_detail in non_allowlisted:
                self.assertNotIn(bad_detail.strip().lower(), joined_rb)
        finally:
            mb_rb.close()

        # 4) Windows WinShimPlatformBase.deferred_paste_deliver on_detail codes all belong to ALLOWED_DEFERRED_PASTE_DETAILS
        from agent_voice_input.platform_win_shim import WinShimPlatformBase, _ShimWriteTimeout

        class _MiniWinPlat(WinShimPlatformBase):
            _deferred_platform_kind = "windows"
            def _make_shim_cmd(self): raise NotImplementedError
            def _standalone_fg_window(self, *, deadline=None): raise NotImplementedError
            def _standalone_copy(self, text: str, *, deadline=None) -> bool: raise NotImplementedError
            def _standalone_beep(self, kind: str) -> None: pass
            def _format_shim_audio_path(self, path: str) -> str: return path

        wplat = _MiniWinPlat(Config(), env={})
        try:
            wt_win = ForegroundWindow(
                hwnd=501, process="WindowsTerminal.exe", title="codex [#aaaa1111]", pid=4001,
            )
            wplat._get_live_writer_for_instance = lambda sid: object() if sid == 7 else None
            win_cases = [
                ("", 7, None, "aborted", "empty_text"),
                ("hi", 999, None, "aborted", "shim_unavailable"),
                ("hi", 7, {"ok": True, "pasted": False, "reason": "focus_changed"}, "retry_later", "focus_changed"),
                ("hi", 7, {"ok": True, "pasted": False, "reason": "paste_shortcut_activity"}, "retry_later", "paste_shortcut_activity"),
                ("hi", 7, {"ok": True, "pasted": False, "reason": "send_input_partial"}, "aborted", "send_input_partial"),
                ("hi", 7, {"ok": True, "pasted": False, "reason": "unknown_win_reason"}, "aborted", "shim_rejected"),
                ("hi", 7, _ShimWriteTimeout("not_sent", write_status="not_sent"), "retry_later", "rpc_not_sent"),
                ("hi", 7, _ShimWriteTimeout("partial", write_status="partial"), "aborted", "rpc_partial_timeout"),
            ]
            for txt, sid, rpc_ret, exp_st, exp_code in win_cases:
                w_details: list[str] = []
                if isinstance(rpc_ret, Exception):
                    cm = mock.patch.object(wplat, "_shim_rpc", side_effect=rpc_ret)
                else:
                    cm = mock.patch.object(wplat, "_shim_rpc", return_value=rpc_ret)
                with cm:
                    st_w, _ = wplat.deferred_paste_deliver(
                        txt, wt_win, seq_id=980, shim_instance_id=sid, on_detail=w_details.append,
                    )
                self.assertEqual(st_w, exp_st)
                self.assertEqual(w_details, [exp_code])
                self.assertIn(exp_code, ALLOWED_DEFERRED_PASTE_DETAILS)
        finally:
            wplat.close()

    def test_deferred_paste_direct_ghostty_ax_title_conflict_beats_concurrent_input_activity(self) -> None:
        """P0: Ghostty AXTitle session_conflict MUST abort immediately ahead of concurrent key/modifier/mouse activity."""
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)
        orig_ghostty = _ghostty_win(title="shell", raw_ax_title="codex [#aaaa1111]")
        g_shell_info = ("surf-uuid-1", "shell", "/dev/ttys001", "/tmp", 123)

        # 1) Direct unit checks across key_activity, modifiers_down, and mouse_buttons_down
        conflict_probes = [
            (
                "key_activity",
                _probe_res(
                    bundle_id="com.mitchellh.ghostty", hwnd=101, title="codex [#bbbb2222]",
                    clipboard_seq=42, key_down_count=11, paste_shortcut_seq=2, app_instances=1,
                ),
            ),
            (
                "modifiers_down",
                _probe_res(
                    bundle_id="com.mitchellh.ghostty", hwnd=101, title="codex [#bbbb2222]",
                    clipboard_seq=42, key_down_count=10, modifiers_down=True, paste_shortcut_seq=2, app_instances=1,
                ),
            ),
            (
                "mouse_buttons_down",
                _probe_res(
                    bundle_id="com.mitchellh.ghostty", hwnd=101, title="codex [#bbbb2222]",
                    clipboard_seq=42, key_down_count=10, mouse_buttons_down=True, paste_shortcut_seq=2, app_instances=1,
                ),
            ),
        ]
        for label, probe_val in conflict_probes:
            with self.subTest(concurrent_input=label):
                details: list[str] = []
                with mock.patch.object(
                    plat, "_query_ghostty_terminal_ex", return_value=("ok_front", g_shell_info)
                ), mock.patch.object(
                    plat, "deferred_paste_probe", return_value=probe_val
                ), mock.patch.object(plat, "_run_osascript") as m_osa:
                    res = plat.deferred_paste_direct(
                        "session A text", orig_ghostty, seq_id=160, expected_fallback_id=42,
                        shim_instance_id=4, expected_key_down_count=10, on_detail=details.append,
                    )
                self.assertEqual(res, "aborted")
                self.assertEqual(details, ["session_conflict"])
                m_osa.assert_not_called()

        # 2) End-to-end PendingDeliveryMailbox regression:
        #    Round 1 returns session B AXTitle + bumped key_down_count; even if Round 2 would time out AXTitle (""),
        #    Round 1 MUST permanently disarm as session_conflict with zero JXA injection.
        logs: list[str] = []
        disarm_evt = threading.Event()
        st = {"in_origin": False, "direct_calls": 0}

        def _mb_probe(*_a, **_kw):
            if not st["in_origin"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=42, key_down_count=10, app_instances=1)
            return _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=10, app_instances=1)

        def _direct_probe(*_a, **_kw):
            st["direct_calls"] += 1
            if st["direct_calls"] == 1:
                return _probe_res(
                    bundle_id="com.mitchellh.ghostty", hwnd=101, title="codex [#bbbb2222]",
                    clipboard_seq=42, key_down_count=11, app_instances=1,
                )
            return _probe_res(
                bundle_id="com.mitchellh.ghostty", hwnd=101, title="",
                clipboard_seq=42, key_down_count=10, app_instances=1,
            )

        mb = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_mb_probe,
            deliver_fn=plat.deferred_paste_deliver,
            root_cancel_token=CancelToken(),
            log_fn=lambda m: (logs.append(m), disarm_evt.set() if "deferred_paste disarmed" in m else None),
            poll_interval_sec=0.008,
            settle_sec=0.005,
        )
        try:
            with mock.patch.object(
                plat, "_query_ghostty_terminal_ex", return_value=("ok_front", g_shell_info)
            ), mock.patch.object(
                plat, "deferred_paste_probe", side_effect=_direct_probe
            ), mock.patch.object(plat, "_run_osascript") as m_osa_e2e:
                self.assertTrue(
                    mb.enqueue(
                        origin_win=orig_ghostty, text="for session A only", seq_id=161,
                        fallback_id=42, shim_instance_id=4, timeout_sec=60,
                    )
                )
                st["in_origin"] = True
                self.assertTrue(disarm_evt.wait(timeout=3.0), msg=f"logs={logs!r}")
                m_osa_e2e.assert_not_called()
            self.assertEqual(st["direct_calls"], 1)
            self.assertEqual(mb.pending_count(), 0)
            self.assertEqual(
                [ln for ln in logs if "deferred_paste disarmed" in ln],
                ["deferred_paste disarmed (seq=161, reason=aborted, detail=session_conflict)"],
            )
            self.assertEqual([ln for ln in logs if "deferred_retry" in ln], [])
        finally:
            mb.close()

    def test_deferred_paste_direct_tmux_cross_app_and_hwnd_zero_retry_later_before_ambiguity(self) -> None:
        """P1: _verify_live_tmux_fg retries later when leaving origin app/window (even with other-app multi-instance or hwnd=0),
        while still aborting on own-window ambiguity, origin_drifted, or own-app multi-instance."""
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)
        t_win = _terminal_tmux_win(hwnd=202, app_instances=1)
        t_probe_ok = _probe_res(bundle_id="com.apple.Terminal", hwnd=202, clipboard_seq=55, key_down_count=8, app_instances=1)

        multi_iterm_fg = ForegroundWindow(
            hwnd=303, process="iTerm2", title="other", bundle_id="com.googlecode.iterm2",
            tty_ambiguous=True, app_instances=2,
        )
        transient_hwnd0_fg = ForegroundWindow(
            hwnd=0, process="Terminal", title="", bundle_id="com.apple.Terminal",
            tty_ambiguous=True, app_instances=1,
        )
        ghostty_p2_fg = ForegroundWindow(
            hwnd=404, process="Ghostty", title="p2", bundle_id="com.mitchellh.ghostty",
            ghostty_window_fallback=True, app_instances=2,
        )

        # 1) Initial _verify_live_tmux_fg returns retry_later (not_frontmost) for cross-app & hwnd=0 transient switches
        for label, fg_val in (
            ("multi_instance_iterm2", multi_iterm_fg),
            ("transient_hwnd_zero", transient_hwnd0_fg),
            ("ghostty_p2_fallback", ghostty_p2_fg),
        ):
            with self.subTest(initial_transient=label):
                details: list[str] = []
                with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
                    plat, "_query_paste_foreground_window", return_value=fg_val
                ), mock.patch.object(plat, "_invoke_tmux_buffer_delivery") as m_deliv:
                    res = plat.deferred_paste_direct(
                        "tmux keep slot", t_win, seq_id=170, expected_fallback_id=55,
                        shim_instance_id=4, expected_key_down_count=8, on_detail=details.append,
                    )
                self.assertEqual(res, "retry_later")
                self.assertEqual(details, ["not_frontmost"])
                m_deliv.assert_not_called()

        # 2) Post-load-buffer _pre_tmux_paste returns retry_later (not_frontmost) and cleans buffer on multi-instance iTerm2 / hwnd=0
        for label, mid_fg in (("mid_multi_iterm2", multi_iterm_fg), ("mid_hwnd_zero", transient_hwnd0_fg)):
            with self.subTest(pre_paste_transient=label):
                fg_box = {"win": t_win}
                cmds: list[list[str]] = []

                def _fake_tmux(cmd, _box=fg_box, _mid=mid_fg, _cmds=cmds, **kw):
                    _cmds.append(list(cmd))
                    if "load-buffer" in cmd:
                        _box["win"] = _mid
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                details_mid: list[str] = []
                with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
                    plat, "_query_paste_foreground_window", side_effect=lambda _b=fg_box, **kw: _b["win"]
                ), mock.patch.object(
                    plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
                ), mock.patch.object(
                    plat, "deferred_paste_probe", return_value=t_probe_ok
                ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_tmux):
                    res_mid = plat.deferred_paste_direct(
                        "tmux mid transient", t_win, seq_id=171, expected_fallback_id=55,
                        shim_instance_id=4, expected_key_down_count=8, on_detail=details_mid.append,
                    )
                self.assertEqual(res_mid, "retry_later")
                self.assertEqual(details_mid, ["not_frontmost"])
                self.assertTrue(any("load-buffer" in c for c in cmds))
                self.assertFalse(any("paste-buffer" in c for c in cmds))
                self.assertTrue(any("delete-buffer" in c for c in cmds))

        # 3) Permanent aborts remain enforced for own-window ambiguity, origin_drifted, and own-app multi-instance
        perm_cases = [
            (
                "own_window_tty_ambiguous",
                ForegroundWindow(
                    hwnd=202, process="Terminal", title="tmux-1", bundle_id="com.apple.Terminal",
                    tty_ambiguous=True, app_instances=1,
                ),
                "target_ambiguous",
            ),
            (
                "own_window_ghostty_fallback",
                ForegroundWindow(
                    hwnd=202, process="Terminal", title="tmux-1", bundle_id="com.apple.Terminal",
                    ghostty_window_fallback=True, app_instances=1,
                ),
                "target_ambiguous",
            ),
            (
                "origin_drifted_empty",
                ForegroundWindow(origin_drifted=True),
                "origin_drifted",
            ),
            (
                "origin_drifted_same_app",
                ForegroundWindow(
                    hwnd=202, process="Terminal", title="tmux-1", bundle_id="com.apple.Terminal",
                    origin_drifted=True, app_instances=1,
                ),
                "origin_drifted",
            ),
            (
                "own_app_multi_instance_other_hwnd",
                ForegroundWindow(
                    hwnd=299, process="Terminal", title="other", bundle_id="com.apple.Terminal",
                    tty_ambiguous=True, app_instances=2,
                ),
                "multi_instance",
            ),
        ]
        for label, bad_fg, exp_code in perm_cases:
            with self.subTest(permanent_abort=label):
                details_p: list[str] = []
                with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
                    plat, "_query_paste_foreground_window", return_value=bad_fg
                ), mock.patch.object(plat, "_invoke_tmux_buffer_delivery") as m_deliv_p:
                    res_p = plat.deferred_paste_direct(
                        "tmux permanent abort", t_win, seq_id=172, expected_fallback_id=55,
                        shim_instance_id=4, expected_key_down_count=8, on_detail=details_p.append,
                    )
                self.assertEqual(res_p, "aborted")
                self.assertEqual(details_p, [exp_code])
                m_deliv_p.assert_not_called()

        # 4) End-to-end PendingDeliveryMailbox recovery:
        #    Round 1 sees multi-instance iTerm2 -> retry_later; Round 2 sees transient hwnd=0 -> retry_later;
        #    Round 3 returns to Terminal.app -> delivers via tmux paste-buffer!
        mb_logs: list[str] = []
        done_evt = threading.Event()
        st_e2e = {"in_origin": False, "fg_calls": 0}
        pasted_cmds: list[list[str]] = []

        def _mb_probe_t(*_a, **_kw):
            if not st_e2e["in_origin"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=55, key_down_count=8, app_instances=1)
            return t_probe_ok

        def _fg_seq(**_kw):
            st_e2e["fg_calls"] += 1
            if st_e2e["fg_calls"] == 1:
                return multi_iterm_fg
            if st_e2e["fg_calls"] == 2:
                return transient_hwnd0_fg
            return t_win

        def _fake_tmux_ok(cmd, **kw):
            pasted_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        mb = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_mb_probe_t,
            deliver_fn=plat.deferred_paste_deliver,
            root_cancel_token=CancelToken(),
            on_pasted_after=lambda *_a: done_evt.set(),
            log_fn=mb_logs.append,
            poll_interval_sec=0.008,
            settle_sec=0.005,
        )
        try:
            with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
                plat, "_query_paste_foreground_window", side_effect=_fg_seq
            ), mock.patch.object(
                plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
            ), mock.patch.object(
                plat, "deferred_paste_probe", return_value=t_probe_ok
            ), mock.patch(
                "agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_tmux_ok
            ), mock.patch.object(plat, "clear_clip_if_fallback_id", return_value=True):
                self.assertTrue(
                    mb.enqueue(
                        origin_win=t_win, text="survives iterm2 and hwnd0", seq_id=173,
                        fallback_id=55, shim_instance_id=4, timeout_sec=60,
                    )
                )
                st_e2e["in_origin"] = True
                self.assertTrue(done_evt.wait(timeout=3.0), msg=f"logs={mb_logs!r}")
            self.assertTrue(any("paste-buffer" in c for c in pasted_cmds))
            self.assertEqual(
                [ln for ln in mb_logs if "deferred_retry" in ln],
                ["deferred_paste deferred_retry (seq=173, target=tmux, detail=not_frontmost)"],
            )
            self.assertEqual([ln for ln in mb_logs if "deferred_paste disarmed" in ln], [])
        finally:
            mb.close()

    def test_deferred_paste_direct_tmux_same_app_other_window_origin_drifted_retry_later(self) -> None:
        """R2 P1: Same-app different positive hwnd with origin_drifted=True retries later (before & after load-buffer)
        and recovers on return to origin window A; same hwnd or hwnd==0 with origin_drifted=True still aborts permanently."""
        plat = self._make_macos_plat()
        self._attach_fake_shim(plat, instance_id=4)
        t_win_a = _terminal_tmux_win(hwnd=202, title="tmux-A", app_instances=1)
        t_probe_a = _probe_res(bundle_id="com.apple.Terminal", hwnd=202, clipboard_seq=56, key_down_count=9, app_instances=1)
        other_win_b_drifted = ForegroundWindow(
            hwnd=203, process="Terminal", title="tmux-B", bundle_id="com.apple.Terminal",
            origin_drifted=True, app_instances=1,
        )

        # 1) Initial _verify_live_tmux_fg on window B (different positive hwnd, origin_drifted=True) -> retry_later / not_frontmost
        details_init: list[str] = []
        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", return_value=other_win_b_drifted
        ), mock.patch.object(plat, "_invoke_tmux_buffer_delivery") as m_deliv_init:
            res_init = plat.deferred_paste_direct(
                "keep slot on other terminal window", t_win_a, seq_id=174, expected_fallback_id=56,
                shim_instance_id=4, expected_key_down_count=9, on_detail=details_init.append,
            )
        self.assertEqual(res_init, "retry_later")
        self.assertEqual(details_init, ["not_frontmost"])
        m_deliv_init.assert_not_called()

        # 2) Post-load-buffer _pre_tmux_paste switching to window B (origin_drifted=True) -> retry_later / not_frontmost + cleans buffer
        fg_box = {"win": t_win_a}
        cmds_mid: list[list[str]] = []

        def _fake_tmux_mid(cmd, **kw):
            cmds_mid.append(list(cmd))
            if "load-buffer" in cmd:
                fg_box["win"] = other_win_b_drifted
            return subprocess.CompletedProcess(cmd, 0, "", "")

        details_mid: list[str] = []
        with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
            plat, "_query_paste_foreground_window", side_effect=lambda **kw: fg_box["win"]
        ), mock.patch.object(
            plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
        ), mock.patch.object(
            plat, "deferred_paste_probe", return_value=t_probe_a
        ), mock.patch("agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_tmux_mid):
            res_mid = plat.deferred_paste_direct(
                "keep slot mid-load on window B", t_win_a, seq_id=175, expected_fallback_id=56,
                shim_instance_id=4, expected_key_down_count=9, on_detail=details_mid.append,
            )
        self.assertEqual(res_mid, "retry_later")
        self.assertEqual(details_mid, ["not_frontmost"])
        self.assertTrue(any("load-buffer" in c for c in cmds_mid))
        self.assertFalse(any("paste-buffer" in c for c in cmds_mid))
        self.assertTrue(any("delete-buffer" in c for c in cmds_mid))

        # 3) End-to-end PendingDeliveryMailbox: window B (origin_drifted=True) preserves slot, returning to window A delivers
        mb_logs: list[str] = []
        done_evt = threading.Event()
        st_e2e = {"in_origin": False, "fg_calls": 0}
        pasted_cmds: list[list[str]] = []

        def _mb_probe(*_a, **_kw):
            if not st_e2e["in_origin"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=56, key_down_count=9, app_instances=1)
            return t_probe_a

        def _fg_seq(**_kw):
            st_e2e["fg_calls"] += 1
            if st_e2e["fg_calls"] == 1:
                return other_win_b_drifted
            return t_win_a

        def _fake_tmux_ok(cmd, **kw):
            pasted_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        mb = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_mb_probe,
            deliver_fn=plat.deferred_paste_deliver,
            root_cancel_token=CancelToken(),
            on_pasted_after=lambda *_a: done_evt.set(),
            log_fn=mb_logs.append,
            poll_interval_sec=0.008,
            settle_sec=0.005,
        )
        try:
            with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
                plat, "_query_paste_foreground_window", side_effect=_fg_seq
            ), mock.patch.object(
                plat, "_resolve_window_tmux_target", return_value=("/tmp/tmux-501/default", "%3")
            ), mock.patch.object(
                plat, "deferred_paste_probe", return_value=t_probe_a
            ), mock.patch(
                "agent_voice_input.platform_macos.subprocess.run", side_effect=_fake_tmux_ok
            ), mock.patch.object(plat, "clear_clip_if_fallback_id", return_value=True):
                self.assertTrue(
                    mb.enqueue(
                        origin_win=t_win_a, text="recovered after window B drift", seq_id=176,
                        fallback_id=56, shim_instance_id=4, timeout_sec=60,
                    )
                )
                st_e2e["in_origin"] = True
                self.assertTrue(done_evt.wait(timeout=3.0), msg=f"logs={mb_logs!r}")
            self.assertTrue(any("paste-buffer" in c for c in pasted_cmds))
            self.assertEqual(
                [ln for ln in mb_logs if "deferred_retry" in ln],
                ["deferred_paste deferred_retry (seq=176, target=tmux, detail=not_frontmost)"],
            )
            self.assertEqual([ln for ln in mb_logs if "deferred_paste disarmed" in ln], [])
        finally:
            mb.close()

        # 4) Same-app same hwnd or hwnd==0 with origin_drifted=True MUST still permanently abort as origin_drifted
        perm_drifted = [
            (
                "same_app_same_hwnd_origin_drifted",
                ForegroundWindow(
                    hwnd=202, process="Terminal", title="tmux-A", bundle_id="com.apple.Terminal",
                    origin_drifted=True, app_instances=1,
                ),
            ),
            (
                "same_app_hwnd_zero_origin_drifted",
                ForegroundWindow(
                    hwnd=0, process="Terminal", title="tmux-A", bundle_id="com.apple.Terminal",
                    origin_drifted=True, app_instances=1,
                ),
            ),
        ]
        for label, drifted_fg in perm_drifted:
            with self.subTest(permanent_drifted=label):
                details_p: list[str] = []
                with mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"), mock.patch.object(
                    plat, "_query_paste_foreground_window", return_value=drifted_fg
                ), mock.patch.object(plat, "_invoke_tmux_buffer_delivery") as m_deliv_p:
                    res_p = plat.deferred_paste_direct(
                        "must abort on origin drift", t_win_a, seq_id=177, expected_fallback_id=56,
                        shim_instance_id=4, expected_key_down_count=9, on_detail=details_p.append,
                    )
                self.assertEqual(res_p, "aborted")
                self.assertEqual(details_p, ["origin_drifted"])
                m_deliv_p.assert_not_called()

    def test_deferred_retry_dedup_scoped_per_seq_id_across_head_change(self) -> None:
        """P2: Retry log deduplication keys on (seq_id, detail) so removing head item does not suppress next item's first retry log."""
        g_win = _ghostty_win()
        g_probe_ok = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, clipboard_seq=42, key_down_count=10, app_instances=1)
        logs: list[str] = []
        a1_retried_twice = threading.Event()
        a2_done = threading.Event()
        st = {"in_origin": False, "a1_calls": 0, "a2_calls": 0}

        def _deliver(_txt, _win, *, seq_id: int, on_detail=None, **_kw):
            if seq_id == 201:
                st["a1_calls"] += 1
                if on_detail is not None:
                    on_detail("key_activity")
                if st["a1_calls"] >= 2:
                    a1_retried_twice.set()
                return "retry_later", False
            st["a2_calls"] += 1
            if st["a2_calls"] <= 2:
                if on_detail is not None:
                    on_detail("key_activity")
                return "retry_later", False
            return "pasted", False

        mb = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=lambda *_a, **_kw: g_probe_ok if st["in_origin"] else _probe_res(bundle_id="com.apple.Safari", hwnd=0, clipboard_seq=42, key_down_count=10),
            deliver_fn=_deliver,
            root_cancel_token=CancelToken(),
            on_pasted_after=lambda seq_id, _w: a2_done.set() if seq_id == 202 else None,
            log_fn=logs.append,
            poll_interval_sec=0.008,
            settle_sec=0.005,
        )
        try:
            self.assertTrue(mb.enqueue(origin_win=g_win, text="item 1", seq_id=201, fallback_id=41, shim_instance_id=4, timeout_sec=60))
            self.assertTrue(mb.enqueue(origin_win=g_win, text="item 2", seq_id=202, fallback_id=42, shim_instance_id=4, timeout_sec=60))
            st["in_origin"] = True
            self.assertTrue(a1_retried_twice.wait(timeout=3.0), msg=f"logs={logs!r}")
            self.assertTrue(mb.cancel_matching(201, reason="manual_cancel"))
            self.assertTrue(a2_done.wait(timeout=3.0), msg=f"logs={logs!r}")
            retry_lines = [ln for ln in logs if "deferred_retry" in ln]
            self.assertEqual(
                retry_lines,
                [
                    "deferred_paste deferred_retry (seq=201, target=Ghostty, detail=key_activity)",
                    "deferred_paste deferred_retry (seq=202, target=Ghostty, detail=key_activity)",
                ],
            )
            self.assertEqual(st["a2_calls"], 3)
        finally:
            mb.close()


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

    def test_3c_light_compatible_slot_fifo_probe_and_ambiguity_fail_closed(self) -> None:
        """3c-light: A1([#id8]) -> resume UUIDv4 -> A2 shares slot with strict [A1, A2] FIFO; ambiguity fails closed."""
        uuid_v4 = "f1beb941-1111-4222-8333-444444444444"
        uuid_v4_alt = "f1beb941-9999-4aaa-9bbb-cccccccccccc"
        uuid_v7 = "f1beb941-1111-7222-8333-444444444444"

        def _make_mb(
            *,
            platform_kind: str = "macos",
            probe_fn=None,
            deliver_fn=None,
            is_paused_fn=None,
            poll_interval_sec: float = 0.01,
            settle_sec: float = 0.0,
        ) -> PendingDeliveryMailbox:
            return PendingDeliveryMailbox(
                platform_kind=platform_kind,
                deliver_lock=threading.Lock(),
                probe_fn=probe_fn or (lambda *a, **kw: None),
                deliver_fn=deliver_fn or (lambda *a, **kw: ("retry_later", False)),
                root_cancel_token=CancelToken(),
                is_paused_fn=is_paused_fn,
                poll_interval_sec=poll_interval_sec,
                settle_sec=settle_sec,
            )

        # 1. macOS Ghostty & Windows Terminal FIFO: A1([#id8]) queued while away -> resume UUIDv4 -> A2 shares slot -> [A1, A2]
        for kind in ("macos", "windows"):
            with self.subTest(kind=kind):
                if kind == "macos":
                    win_a1 = _ghostty_win(title="agy [#f1beb941] · repo", raw_ax_title="agy [#f1beb941] · repo")
                    win_a2 = _ghostty_win(title=f"agy --conversation={uuid_v4}", raw_ax_title=f"agy --conversation={uuid_v4}")
                    away_probe = _probe_res(bundle_id="com.apple.Safari", hwnd=999, key_down_count=1, key_count_available=True)
                    back_probe = _probe_res(
                        bundle_id="com.mitchellh.ghostty", hwnd=101,
                        title=f"agy --conversation={uuid_v4}", key_down_count=1, key_count_available=True,
                    )
                else:
                    win_a1 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="agy [#f1beb941] · repo")
                    win_a2 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4}")
                    away_probe = _probe_res(app_pid=99, hwnd=999, process="notepad.exe", title="Notes", key_down_count=1, key_count_available=True)
                    back_probe = _probe_res(
                        app_pid=42, hwnd=100, process="WindowsTerminal.exe",
                        title=f"agy --conversation={uuid_v4}", key_down_count=1, key_count_available=True,
                    )
                state = {"back": False}
                delivered: list[str] = []
                both_done = threading.Event()

                def _deliver(txt, _win, **_kw):
                    delivered.append(txt)
                    if len(delivered) >= 2:
                        both_done.set()
                    return ("pasted", kind == "windows")

                mb = _make_mb(
                    platform_kind=kind,
                    probe_fn=lambda *a, **kw: back_probe if state["back"] else away_probe,
                    deliver_fn=_deliver,
                    poll_interval_sec=0.008,
                    settle_sec=0.0,
                )
                try:
                    self.assertTrue(mb.enqueue(origin_win=win_a1, text="A1", seq_id=1, fallback_id=10, shim_instance_id=1, timeout_sec=60))
                    # A2 arrives after CLI resumed with full UUIDv4 -> has_live_items=True & enqueues into same slot!
                    key_a2 = mb.resolve_target_key(win_a2)
                    self.assertTrue(mb.has_live_items(key_a2, origin_win=win_a2))
                    self.assertTrue(
                        mb.enqueue(
                            origin_win=win_a2, text="A2", seq_id=2, fallback_id=11,
                            shim_instance_id=1, timeout_sec=60, force_same_slot=True,
                        )
                    )
                    with mb._dp_lock:
                        self.assertEqual(len(mb._slots), 1)
                        self.assertEqual([it.text for it in next(iter(mb._slots.values())).items], ["A1", "A2"])
                    state["back"] = True
                    mb.wake()
                    self.assertTrue(both_done.wait(timeout=3.0))
                    self.assertEqual(delivered, ["A1", "A2"])
                finally:
                    mb.close()

        # 2. Reverse direction (A1 UUIDv4 -> A2 [#id8]) + cross-CLI & UUIDv7 stay isolated
        mb_rev = _make_mb(
            platform_kind="macos",
            probe_fn=lambda *a, **kw: _probe_res(bundle_id="com.apple.Safari", hwnd=999, key_down_count=1, key_count_available=True),
            deliver_fn=lambda *a, **kw: "retry_later",
            is_paused_fn=lambda: True,
        )
        try:
            w_v4 = _ghostty_win(title=f"agy --conversation={uuid_v4}", raw_ax_title=f"agy --conversation={uuid_v4}")
            w_short_agy = _ghostty_win(title="agy [#f1beb941] · repo", raw_ax_title="agy [#f1beb941] · repo")
            w_short_claude = _ghostty_win(title="claude [#f1beb941] · repo", raw_ax_title="claude [#f1beb941] · repo")
            w_v7 = _ghostty_win(title=f"codex {uuid_v7}", raw_ax_title=f"codex {uuid_v7}")
            self.assertTrue(mb_rev.enqueue(origin_win=w_v4, text="R1", seq_id=10, fallback_id=20, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb_rev.has_live_items(mb_rev.resolve_target_key(w_short_agy), origin_win=w_short_agy))
            self.assertFalse(mb_rev.has_live_items(mb_rev.resolve_target_key(w_short_claude), origin_win=w_short_claude))
            self.assertFalse(mb_rev.has_live_items(mb_rev.resolve_target_key(w_v7), origin_win=w_v7))
        finally:
            mb_rev.close()

        # 3. _classify_macos_window_state initial check: equivalent UUIDv4 returns same_window (no zombie same_window_away!)
        mb_cls = _make_mb(
            platform_kind="macos",
            probe_fn=lambda *a, **kw: _probe_res(
                bundle_id="com.mitchellh.ghostty", hwnd=101,
                title=f"agy --conversation={uuid_v4}", key_down_count=1, key_count_available=True,
            ),
            deliver_fn=lambda *a, **kw: "retry_later",
        )
        try:
            w_orig = _ghostty_win(title="agy [#f1beb941] · repo", raw_ax_title="agy [#f1beb941] · repo")
            self.assertEqual(mb_cls._classify_macos_window_state(w_orig, 1), ("", "", "", "same_window"))
            w_cross = _ghostty_win(title="claude [#f1beb941] · repo", raw_ax_title="claude [#f1beb941] · repo")
            self.assertEqual(mb_cls._classify_macos_window_state(w_cross, 1)[0], "same_window_away")
        finally:
            mb_cls.close()

        # 4. _select_macos_slot_for_probe matches alias slot & handles multi-slot selection
        mb_sel = _make_mb(
            platform_kind="macos",
            probe_fn=lambda *a, **kw: _probe_res(bundle_id="com.apple.Safari", hwnd=999, key_down_count=1, key_count_available=True),
            deliver_fn=lambda *a, **kw: "retry_later",
            is_paused_fn=lambda: True,
        )
        try:
            w_s1 = _ghostty_win(surface_id="surf-1", title="agy [#f1beb941] · repo", raw_ax_title="agy [#f1beb941] · repo")
            w_s2 = _ghostty_win(surface_id="surf-2", title="agy [#deadbeef] · other", raw_ax_title="agy [#deadbeef] · other")
            k1, k2 = mb_sel.resolve_target_key(w_s1), mb_sel.resolve_target_key(w_s2)
            assert k1 is not None and k2 is not None
            it1 = _PendingItem(1, w_s1, "a", 1, 1, 100.0, 100.0, 0.0)
            it2 = _PendingItem(2, w_s2, "b", 2, 1, 100.0, 100.0, 0.0)
            probe_v4 = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title=f"agy --conversation={uuid_v4}")
            chosen = mb_sel._select_macos_slot_for_probe(probe_v4, [(k2, it2, "away", ""), (k1, it1, "away", "")])
            self.assertEqual(chosen, k1)
        finally:
            mb_sel.close()

        # 5. windows_probe_matches_target_key matrix (including reverse explicit-CLI codex <uuidv4> vs agy [#id8] rejection)
        win_agy_short = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="agy [#f1beb941] · repo")
        k_win_agy = windows_deferred_target_key(win_agy_short)
        assert k_win_agy is not None
        self.assertTrue(windows_probe_matches_target_key(_probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4}"), k_win_agy, origin_win=win_agy_short))
        self.assertTrue(windows_probe_matches_target_key(_probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"proj | {uuid_v4}"), k_win_agy, origin_win=win_agy_short))
        self.assertFalse(windows_probe_matches_target_key(_probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"codex {uuid_v4}"), k_win_agy, origin_win=win_agy_short))
        self.assertFalse(windows_probe_matches_target_key(_probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"claude --resume {uuid_v4}"), k_win_agy, origin_win=win_agy_short))
        self.assertFalse(windows_probe_matches_target_key(_probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"codex {uuid_v7}"), k_win_agy, origin_win=win_agy_short))
        self.assertFalse(windows_probe_matches_target_key(_probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4} [@other]"), k_win_agy, origin_win=win_agy_short))
        win_codex_u4 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"codex {uuid_v4}")
        k_win_codex = windows_deferred_target_key(win_codex_u4)
        assert k_win_codex is not None
        self.assertFalse(windows_probe_matches_target_key(_probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title="agy [#f1beb941] · repo"), k_win_codex, origin_win=win_codex_u4))
        self.assertTrue(windows_probe_matches_target_key(_probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title="codex [#f1beb941] · repo"), k_win_codex, origin_win=win_codex_u4))
        win_bare_u4 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj | {uuid_v4}")
        k_win_bare = windows_deferred_target_key(win_bare_u4)
        assert k_win_bare is not None
        self.assertTrue(windows_probe_matches_target_key(_probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title="agy [#f1beb941] · repo"), k_win_bare, origin_win=win_bare_u4))

        # 6. Multi-slot ambiguity fail-closed (2 distinct UUIDv4 slots sharing same 8-hex prefix):
        #    - has_live_items / enqueue do NOT merge into either ambiguous slot
        #    - worker loop with only 2 ambiguous UUIDv4 slots does NOT auto-deliver on [#id8]
        #    - adding exact [#id8] slot lets exact match win cleanly over the 2 aliases
        amb_polls = [0]
        amb_enough = threading.Event()
        exact_delivered: list[str] = []
        exact_done = threading.Event()
        amb_paused = [True]

        def _amb_probe(*_a, **_kw):
            amb_polls[0] += 1
            if amb_polls[0] >= 4:
                amb_enough.set()
            return _probe_res(
                app_pid=42, hwnd=100, process="WindowsTerminal.exe",
                title="agy [#f1beb941]", key_down_count=1, key_count_available=True,
            )

        def _amb_deliver(txt, _win, **_kw):
            exact_delivered.append(txt)
            exact_done.set()
            return ("pasted", True)

        mb_amb = _make_mb(
            platform_kind="windows",
            probe_fn=_amb_probe,
            deliver_fn=_amb_deliver,
            is_paused_fn=lambda: amb_paused[0],
            poll_interval_sec=0.008,
            settle_sec=0.0,
        )
        try:
            w_u1 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4}")
            w_u2 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4_alt}")
            w_short = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="agy [#f1beb941]")
            self.assertTrue(mb_amb.enqueue(origin_win=w_u1, text="U1", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb_amb.enqueue(origin_win=w_u2, text="U2", seq_id=2, fallback_id=2, shim_instance_id=1, timeout_sec=60))
            self.assertFalse(mb_amb.has_live_items(mb_amb.resolve_target_key(w_short), origin_win=w_short))
            # Unpause with only the 2 ambiguous UUIDv4 slots -> worker probes [#f1beb941] and MUST NOT deliver either!
            amb_paused[0] = False
            mb_amb.wake()
            self.assertTrue(amb_enough.wait(timeout=3.0))
            self.assertEqual(exact_delivered, [])
            # Now enqueue the exact [#f1beb941] slot -> exact match wins over the 2 aliases and delivers "S"!
            self.assertTrue(mb_amb.enqueue(origin_win=w_short, text="S", seq_id=3, fallback_id=3, shim_instance_id=1, timeout_sec=60))
            mb_amb.wake()
            self.assertTrue(exact_done.wait(timeout=3.0))
            self.assertEqual(exact_delivered, ["S"])
        finally:
            mb_amb.close()

    def test_daemon_session_conflict_does_not_enqueue_and_shows_session_switched_hud(self) -> None:
        """session_conflict skips PendingDeliveryMailbox (zero zombie slot) and formats bilingual session-switched HUD."""
        with tempfile.TemporaryDirectory() as td:
            win_orig = _ghostty_win(title="agy [#f1beb941] · repo", raw_ax_title="agy [#f1beb941] · repo")
            out_sc_cfg = PasteOutcome(
                False, True, "session_conflict", "Ghostty", clipboard_seq=77, shim_instance_id=3
            )
            daemon, plat = self._make_daemon(td, timeout_sec=600, outcome=out_sc_cfg)
            try:
                # 1. session_conflict -> NOT enqueued!
                t_sc = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="mic", origin_win=win_orig)
                out_sc = daemon._deliver_for_utterance(t_sc, "for A", win_orig)
                self.assertEqual(out_sc.reason, "session_conflict")
                self.assertFalse(t_sc.deferred_armed)
                self.assertFalse(daemon._deferred_paste.is_armed())
                self.assertEqual(daemon._deferred_paste.pending_count(), 0)
                st = _Stage1State(t_total0=time.monotonic(), queue_wait_ms=0, win=win_orig)
                self.assertEqual(
                    daemon._format_commit_hud_text(st, {"paste_reason": "session_conflict"}, "copied", deferred_armed=False),
                    "✓ 已复制(会话已切换)",
                )
                daemon.cfg = Config(delivery=DeliveryConfig(deferred_paste_timeout_sec=600), ui=UiConfig(language="en"))
                self.assertEqual(
                    daemon._format_commit_hud_text(st, {"paste_reason": "session_conflict"}, "copied", deferred_armed=False),
                    "✓ Copied (session switched)",
                )

                # 2. focus_changed -> still enqueues normally!
                plat.deliver_outcome = PasteOutcome(
                    False, True, "focus_changed", "Safari", clipboard_seq=78, shim_instance_id=3
                )
                plat.probe_state = _probe_res(
                    bundle_id="com.apple.Safari", hwnd=999, clipboard_seq=78, key_down_count=1, key_count_available=True
                )
                t_fc = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="mic", origin_win=win_orig)
                out_fc = daemon._deliver_for_utterance(t_fc, "for A away", win_orig)
                self.assertEqual(out_fc.reason, "focus_changed")
                self.assertTrue(t_fc.deferred_armed)
                self.assertTrue(daemon._deferred_paste.is_armed())
            finally:
                daemon.close()

    def test_cross_cli_isolation_stale_8hex_key_and_alias_ambiguity_fail_closed(self) -> None:
        """Review fixes 1-3: cross-CLI slot/probe isolation, stale 8-hex key safety, and post-settle/macOS alias ambiguity fail-closed."""
        uuid_v4_1 = "f1beb941-1111-4222-8333-444444444444"
        uuid_v4_2 = "f1beb941-9999-4aaa-9bbb-cccccccccccc"
        uuid_v4_1_trunc = "f1beb941-1111-4222-8333-44444"

        def _make_mb(
            *,
            platform_kind: str = "windows",
            probe_fn=None,
            deliver_fn=None,
            is_paused_fn=None,
            poll_interval_sec: float = 0.008,
            settle_sec: float = 0.0,
        ) -> PendingDeliveryMailbox:
            return PendingDeliveryMailbox(
                platform_kind=platform_kind,
                deliver_lock=threading.Lock(),
                probe_fn=probe_fn or (lambda *a, **kw: None),
                deliver_fn=deliver_fn or (lambda *a, **kw: ("retry_later", False)),
                root_cancel_token=CancelToken(),
                is_paused_fn=is_paused_fn,
                poll_interval_sec=poll_interval_sec,
                settle_sec=settle_sec,
            )

        # 1. Cross-CLI isolation on identical short tags & explicit-CLI UUIDs (Windows & macOS)
        win_codex_short = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="codex [#a1b2c3d4]")
        win_agy_short = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="agy [#a1b2c3d4]")
        k_codex_short = windows_deferred_target_key(win_codex_short)
        k_agy_short = windows_deferred_target_key(win_agy_short)
        assert k_codex_short is not None and k_agy_short is not None
        self.assertNotEqual(k_codex_short, k_agy_short)
        p_agy_short = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title="agy [#a1b2c3d4]")
        p_codex_short = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title="codex [#a1b2c3d4]")
        self.assertFalse(windows_probe_matches_target_key(p_agy_short, k_codex_short))
        self.assertFalse(windows_probe_matches_target_key(p_agy_short, k_codex_short, origin_win=win_codex_short))
        self.assertFalse(windows_probe_matches_target_key(p_codex_short, k_agy_short, origin_win=win_agy_short))

        win_claude_u = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj [claude:#{uuid_v4_1}]")
        win_codex_u = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj [codex:#{uuid_v4_1}]")
        k_claude_u = windows_deferred_target_key(win_claude_u)
        k_codex_u = windows_deferred_target_key(win_codex_u)
        assert k_claude_u is not None and k_codex_u is not None
        self.assertNotEqual(k_claude_u, k_codex_u)
        p_codex_u = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"proj [codex:#{uuid_v4_1}]")
        self.assertFalse(windows_probe_matches_target_key(p_codex_u, k_claude_u))
        self.assertFalse(windows_probe_matches_target_key(p_codex_u, k_claude_u, origin_win=win_claude_u))

        # 20-char truncated UUID contract still matches cleanly on exact anchor path
        win_bare_full = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj | {uuid_v4_1}")
        k_bare_full = windows_deferred_target_key(win_bare_full)
        assert k_bare_full is not None
        p_bare_trunc = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"proj | {uuid_v4_1_trunc}...")
        self.assertTrue(windows_probe_matches_target_key(p_bare_trunc, k_bare_full, origin_win=win_bare_full))

        mb_iso = _make_mb(platform_kind="windows", is_paused_fn=lambda: True)
        try:
            self.assertTrue(mb_iso.enqueue(origin_win=win_codex_short, text="C1", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60))
            self.assertFalse(mb_iso.has_live_items(k_agy_short, origin_win=win_agy_short))
            self.assertTrue(mb_iso.enqueue(origin_win=win_agy_short, text="A1", seq_id=2, fallback_id=2, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb_iso.enqueue(origin_win=win_claude_u, text="CL1", seq_id=3, fallback_id=3, shim_instance_id=1, timeout_sec=60))
            self.assertFalse(mb_iso.has_live_items(k_codex_u, origin_win=win_codex_u))
            self.assertTrue(mb_iso.enqueue(origin_win=win_codex_u, text="CX1", seq_id=4, fallback_id=4, shim_instance_id=1, timeout_sec=60))
            with mb_iso._dp_lock:
                self.assertEqual(len(mb_iso._slots), 4)
        finally:
            mb_iso.close()

        # macOS initial classification: same-window claude [#id8] -> agy [#id8] must NOT return same_window
        mb_mac_cls = _make_mb(
            platform_kind="macos",
            probe_fn=lambda *a, **kw: _probe_res(
                bundle_id="com.mitchellh.ghostty", hwnd=101,
                title="agy [#a1b2c3d4] · repo", key_down_count=1, key_count_available=True,
            ),
        )
        try:
            w_claude_mac = _ghostty_win(title="claude [#a1b2c3d4] · repo", raw_ax_title="claude [#a1b2c3d4] · repo")
            mode, away_title, _, fatal = mb_mac_cls._classify_macos_window_state(w_claude_mac, 1)
            self.assertEqual(mode, "same_window_away")
            self.assertEqual(away_title, "agy [#a1b2c3d4] · repo")
            self.assertEqual(fatal, "")
            # Same-CLI title snippet change still returns same_window
            w_agy_mac = _ghostty_win(title="agy [#a1b2c3d4] · old", raw_ax_title="agy [#a1b2c3d4] · old")
            self.assertEqual(mb_mac_cls._classify_macos_window_state(w_agy_mac, 1), ("", "", "", "same_window"))
        finally:
            mb_mac_cls.close()

        # 2. Stale 8-hex key safety: A1(8-hex) -> A2(UUIDv4_1) merged -> A1 consumed -> A3(UUIDv4_2) rejected & probe(UUIDv4_2) rejected
        w_a1 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="agy [#f1beb941] · repo")
        w_a2 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4_1}")
        w_a3 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4_2}")
        k_a1 = windows_deferred_target_key(w_a1)
        k_a3 = windows_deferred_target_key(w_a3)
        assert k_a1 is not None and k_a3 is not None

        stale_probe_state = {"title": f"agy --conversation={uuid_v4_2}", "polls": 0}
        stale_u2_polled = threading.Event()
        stale_delivered: list[str] = []
        stale_done = threading.Event()
        stale_paused = [True]

        def _stale_probe(*_a, **_kw):
            stale_probe_state["polls"] += 1
            if stale_probe_state["title"] == f"agy --conversation={uuid_v4_2}" and stale_probe_state["polls"] >= 4:
                stale_u2_polled.set()
            return _probe_res(
                app_pid=42, hwnd=100, process="WindowsTerminal.exe",
                title=stale_probe_state["title"], key_down_count=1, key_count_available=True,
            )

        def _stale_deliver(txt, _win, **_kw):
            stale_delivered.append(txt)
            stale_done.set()
            return ("pasted", True)

        mb_stale = _make_mb(
            platform_kind="windows",
            probe_fn=_stale_probe,
            deliver_fn=_stale_deliver,
            is_paused_fn=lambda: stale_paused[0],
            poll_interval_sec=0.008,
            settle_sec=0.0,
        )
        try:
            self.assertTrue(mb_stale.enqueue(origin_win=w_a1, text="A1", seq_id=1, fallback_id=10, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb_stale.enqueue(origin_win=w_a2, text="A2", seq_id=2, fallback_id=11, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
            # Even before A1 is consumed, A3(UUIDv4_2) must NOT match slot containing A2(UUIDv4_1)
            self.assertFalse(mb_stale.has_live_items(k_a3, origin_win=w_a3))
            # Consume A1 -> slot re-keys in place to new head A2(UUIDv4_1)
            k_a2 = mb_stale.resolve_target_key(w_a2)
            assert k_a2 is not None
            self.assertEqual(mb_stale.note_consumed_fallback_ids([10], shim_instance_id=1), 1)
            with mb_stale._dp_lock:
                self.assertEqual(list(mb_stale._slots.keys()), [k_a2])
                self.assertEqual(mb_stale._slots[k_a2].key, k_a2)
                self.assertEqual([it.text for it in mb_stale._slots[k_a2].items], ["A2"])
            # Same UUIDv4_1 still matches A2's slot; different UUIDv4_2 must NOT merge
            self.assertTrue(mb_stale.has_live_items(k_a2, origin_win=w_a2))
            self.assertFalse(mb_stale.has_live_items(k_a3, origin_win=w_a3))
            # Direct probe helper rejects UUIDv4_2 against stale 8-hex key with head A2(UUIDv4_1)
            p_u2 = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4_2}")
            p_u1 = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4_1}")
            self.assertFalse(windows_probe_matches_target_key(p_u2, k_a1, origin_win=w_a2))
            self.assertTrue(windows_probe_matches_target_key(p_u1, k_a1, origin_win=w_a2))
            # Reverse stale-key guard: bare UUIDv4 slot holding head agy [#id8] must reject codex UUIDv4 probe
            w_bare_u1 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj | {uuid_v4_1}")
            k_bare_u1 = windows_deferred_target_key(w_bare_u1)
            assert k_bare_u1 is not None
            p_codex_u1 = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"codex {uuid_v4_1}")
            self.assertFalse(windows_probe_matches_target_key(p_codex_u1, k_bare_u1, origin_win=w_a1))
            # Worker polling UUIDv4_2 must NOT deliver A2
            stale_paused[0] = False
            mb_stale.wake()
            self.assertTrue(stale_u2_polled.wait(timeout=3.0))
            self.assertEqual(stale_delivered, [])
            # Enqueuing A3(UUIDv4_2) creates a separate slot (2 slots), NOT merged into k_a2
            stale_paused[0] = True
            self.assertTrue(mb_stale.enqueue(origin_win=w_a3, text="A3", seq_id=3, fallback_id=12, shim_instance_id=1, timeout_sec=60))
            with mb_stale._dp_lock:
                self.assertEqual(len(mb_stale._slots), 2)
                self.assertEqual([it.text for it in mb_stale._slots[k_a2].items], ["A2"])
                self.assertEqual([it.text for it in mb_stale._slots[k_a3].items], ["A3"])
            # Switching probe to UUIDv4_1 delivers A2 cleanly
            stale_probe_state["title"] = f"agy --conversation={uuid_v4_1}"
            stale_paused[0] = False
            mb_stale.wake()
            self.assertTrue(stale_done.wait(timeout=3.0))
            self.assertEqual(stale_delivered, ["A2"])
        finally:
            mb_stale.close()

        # 3a. Windows post-settle multi-slot alias ambiguity fail-closed:
        #     initial probe matches U1(UUIDv4_1), during settle title flips to common agy [#f1beb941] -> MUST NOT deliver!
        settle_phase = {"mode": "flip_to_short", "calls": 0}
        post_amb_hit = threading.Event()
        settle_delivered: list[str] = []
        settle_u1_done = threading.Event()
        settle_paused = [True]

        def _settle_probe(*_a, **_kw):
            settle_phase["calls"] += 1
            if settle_phase["mode"] == "flip_to_short":
                if settle_phase["calls"] == 1:
                    return _probe_res(
                        app_pid=42, hwnd=100, process="WindowsTerminal.exe",
                        title=f"agy --conversation={uuid_v4_1}", key_down_count=1, key_count_available=True,
                    )
                if settle_phase["calls"] >= 4:
                    post_amb_hit.set()
                return _probe_res(
                    app_pid=42, hwnd=100, process="WindowsTerminal.exe",
                    title="agy [#f1beb941]", key_down_count=1, key_count_available=True,
                )
            return _probe_res(
                app_pid=42, hwnd=100, process="WindowsTerminal.exe",
                title=f"agy --conversation={uuid_v4_1}", key_down_count=1, key_count_available=True,
            )

        def _settle_deliver(txt, _win, **_kw):
            settle_delivered.append(txt)
            settle_u1_done.set()
            return ("pasted", True)

        mb_settle = _make_mb(
            platform_kind="windows",
            probe_fn=_settle_probe,
            deliver_fn=_settle_deliver,
            is_paused_fn=lambda: settle_paused[0],
            poll_interval_sec=0.008,
            settle_sec=0.015,
        )
        try:
            self.assertTrue(mb_settle.enqueue(origin_win=w_a2, text="U1", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb_settle.enqueue(origin_win=w_a3, text="U2", seq_id=2, fallback_id=2, shim_instance_id=1, timeout_sec=60))
            settle_paused[0] = False
            mb_settle.wake()
            self.assertTrue(post_amb_hit.wait(timeout=3.0))
            self.assertEqual(settle_delivered, [])
            self.assertEqual(mb_settle.pending_count(), 2)
            # Returning cleanly to UUIDv4_1 delivers U1
            settle_phase["mode"] = "u1_clean"
            mb_settle.wake()
            self.assertTrue(settle_u1_done.wait(timeout=3.0))
            self.assertEqual(settle_delivered, ["U1"])
        finally:
            mb_settle.close()

        # 3b. macOS _select_macos_slot_for_probe fail-closed on multi-slot alias ambiguity (never falls through to ready[0][0])
        mb_mac_amb = _make_mb(platform_kind="macos", is_paused_fn=lambda: True)
        try:
            g_u1 = _ghostty_win(surface_id="surf-1", title=f"agy --conversation={uuid_v4_1}", raw_ax_title=f"agy --conversation={uuid_v4_1}")
            g_u2 = _ghostty_win(surface_id="surf-1", title=f"agy --conversation={uuid_v4_2}", raw_ax_title=f"agy --conversation={uuid_v4_2}")
            g_short = _ghostty_win(surface_id="surf-1", title="agy [#f1beb941]", raw_ax_title="agy [#f1beb941]")
            g_claude_s = _ghostty_win(surface_id="surf-2", title="claude [#a1b2c3d4]", raw_ax_title="claude [#a1b2c3d4]")
            g_agy_s = _ghostty_win(surface_id="surf-3", title="agy [#a1b2c3d4]", raw_ax_title="agy [#a1b2c3d4]")
            ku1, ku2, ks = mb_mac_amb.resolve_target_key(g_u1), mb_mac_amb.resolve_target_key(g_u2), mb_mac_amb.resolve_target_key(g_short)
            kcs, kas = mb_mac_amb.resolve_target_key(g_claude_s), mb_mac_amb.resolve_target_key(g_agy_s)
            assert ku1 and ku2 and ks and kcs and kas
            iu1 = _PendingItem(1, g_u1, "u1", 1, 1, 100.0, 100.0, 0.0)
            iu2 = _PendingItem(2, g_u2, "u2", 2, 1, 100.0, 100.0, 0.0)
            ish = _PendingItem(3, g_short, "s", 3, 1, 100.0, 100.0, 0.0)
            ics = _PendingItem(4, g_claude_s, "cs", 4, 1, 100.0, 100.0, 0.0)
            ias = _PendingItem(5, g_agy_s, "as", 5, 1, 100.0, 100.0, 0.0)
            p_short_mac = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="agy [#f1beb941]")
            # Two UUIDv4 slots sharing 8-hex prefix -> MUST return None (not ready[0][0])!
            self.assertIsNone(mb_mac_amb._select_macos_slot_for_probe(p_short_mac, [(ku1, iu1, "away", ""), (ku2, iu2, "away", "")]))
            # With exact 8-hex slot present, exact slot wins cleanly
            self.assertEqual(
                mb_mac_amb._select_macos_slot_for_probe(p_short_mac, [(ku1, iu1, "away", ""), (ku2, iu2, "away", ""), (ks, ish, "away", "")]),
                ks,
            )
            # Cross-CLI identical 8-hex slots: probe for agy picks agy slot, skipping claude slot
            p_agy_mac = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="agy [#a1b2c3d4]")
            self.assertEqual(
                mb_mac_amb._select_macos_slot_for_probe(p_agy_mac, [(kcs, ics, "away", ""), (kas, ias, "away", "")]),
                kas,
            )
        finally:
            mb_mac_amb.close()

    def test_r2_slot_rekey_live_item_truth_and_macos_cross_surface_alias(self) -> None:
        """R2 fixes: head re-keying, live-item identity truth (Astra #1-#3), and macOS cross-surface alias (Astra #5)."""
        uuid_v4_1 = "f1beb941-1111-4222-8333-444444444444"
        uuid_v4_2 = "f1beb941-9999-4aaa-9bbb-cccccccccccc"
        uuid_v4_1_sib = "f1beb941-1111-4222-8333-555555555555"

        def _make_mb(
            *,
            platform_kind: str = "windows",
            probe_fn=None,
            deliver_fn=None,
            is_paused_fn=None,
            on_pasted_after=None,
            log_fn=None,
            clock_fn=time.monotonic,
            wall_clock_fn=time.time,
            poll_interval_sec: float = 0.008,
            settle_sec: float = 0.0,
        ) -> PendingDeliveryMailbox:
            return PendingDeliveryMailbox(
                platform_kind=platform_kind,
                deliver_lock=threading.Lock(),
                probe_fn=probe_fn or (lambda *a, **kw: None),
                deliver_fn=deliver_fn or (lambda *a, **kw: ("retry_later", False)),
                root_cancel_token=CancelToken(),
                is_paused_fn=is_paused_fn,
                on_pasted_after=on_pasted_after,
                log_fn=log_fn,
                clock_fn=clock_fn,
                wall_clock_fn=wall_clock_fn,
                poll_interval_sec=poll_interval_sec,
                settle_sec=settle_sec,
            )

        # 1. Astra #1: A1([#id8]) -> A2(agy --conversation=<UUIDv4>) -> A1 consumed or expired -> A3(agy [#id8])
        #    MUST merge into A2's slot, preserve strict [A2, A3] FIFO (no line-jump), and match Windows probe!
        for kind in ("windows", "macos"):
            for drop_mode in ("consumed", "expired"):
                with self.subTest(astra1_kind=kind, drop_mode=drop_mode):
                    if kind == "windows":
                        w_a1 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="[#f1beb941] · repo")
                        w_a2 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4_1}")
                        w_a3 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="agy [#f1beb941] · repo")
                        away_probe = _probe_res(app_pid=99, hwnd=999, process="notepad.exe", title="Notes", key_down_count=1, key_count_available=True)
                        back_probe = _probe_res(
                            app_pid=42, hwnd=100, process="WindowsTerminal.exe",
                            title="agy [#f1beb941] · repo", key_down_count=1, key_count_available=True,
                        )
                    else:
                        w_a1 = _ghostty_win(title="[#f1beb941] · repo", raw_ax_title="[#f1beb941] · repo")
                        w_a2 = _ghostty_win(title=f"agy --conversation={uuid_v4_1}", raw_ax_title=f"agy --conversation={uuid_v4_1}")
                        w_a3 = _ghostty_win(title="agy [#f1beb941] · repo", raw_ax_title="agy [#f1beb941] · repo")
                        away_probe = _probe_res(bundle_id="com.apple.Safari", hwnd=999, key_down_count=1, key_count_available=True)
                        back_probe = _probe_res(
                            bundle_id="com.mitchellh.ghostty", hwnd=101,
                            title="agy [#f1beb941] · repo", key_down_count=1, key_count_available=True,
                        )

                    mono_now = {"t": 100.0}
                    wall_now = {"t": 1000.0}
                    state = {"back": False}
                    paused = {"v": True}
                    delivered: list[str] = []
                    done_evt = threading.Event()

                    def _deliver_a1(txt, _win, _deliv=delivered, _done=done_evt, _k=kind, **_kw):
                        _deliv.append(txt)
                        if len(_deliv) >= 2:
                            _done.set()
                        return ("pasted", _k == "windows")

                    mb = _make_mb(
                        platform_kind=kind,
                        probe_fn=lambda *a, _st=state, _bp=back_probe, _ap=away_probe, **kw: _bp if _st["back"] else _ap,
                        deliver_fn=_deliver_a1,
                        is_paused_fn=lambda _p=paused: _p["v"],
                        clock_fn=lambda _m=mono_now: _m["t"],
                        wall_clock_fn=lambda _w=wall_now: _w["t"],
                    )
                    try:
                        self.assertTrue(mb.enqueue(origin_win=w_a1, text="A1", seq_id=1, fallback_id=10, shim_instance_id=1, timeout_sec=60))
                        mono_now["t"] = 150.0
                        wall_now["t"] = 1050.0
                        self.assertTrue(mb.has_live_items(mb.resolve_target_key(w_a2), origin_win=w_a2))
                        self.assertTrue(
                            mb.enqueue(origin_win=w_a2, text="A2", seq_id=2, fallback_id=11, shim_instance_id=1, timeout_sec=60, force_same_slot=True)
                        )
                        if drop_mode == "consumed":
                            self.assertEqual(mb.note_consumed_fallback_ids([10], shim_instance_id=1), 1)
                        else:
                            mono_now["t"] = 162.0
                            wall_now["t"] = 1062.0
                        k_a2 = mb.resolve_target_key(w_a2)
                        k_a3 = mb.resolve_target_key(w_a3)
                        assert k_a2 is not None and k_a3 is not None
                        # A3 MUST see live A2 (no FIFO line-jump!) and slot re-keyed to A2
                        self.assertTrue(mb.has_live_items(k_a3, origin_win=w_a3))
                        with mb._dp_lock:
                            self.assertEqual(list(mb._slots.keys()), [k_a2])
                            self.assertEqual([it.text for it in mb._slots[k_a2].items], ["A2"])
                        self.assertTrue(
                            mb.enqueue(origin_win=w_a3, text="A3", seq_id=3, fallback_id=12, shim_instance_id=1, timeout_sec=60, force_same_slot=True)
                        )
                        with mb._dp_lock:
                            self.assertEqual(len(mb._slots), 1)
                            self.assertEqual([it.text for it in mb._slots[k_a2].items], ["A2", "A3"])
                        if kind == "windows":
                            # Even against a hypothetical stale short key, probe matching uses live item A2
                            k_a1 = mb.resolve_target_key(w_a1)
                            assert k_a1 is not None
                            self.assertTrue(windows_probe_matches_target_key(back_probe, k_a1, origin_win=w_a2))
                            self.assertTrue(windows_probe_matches_target_key(back_probe, k_a2, origin_wins=(w_a2, w_a3)))
                        state["back"] = True
                        paused["v"] = False
                        mb.wake()
                        self.assertTrue(done_evt.wait(timeout=3.0))
                        self.assertEqual(delivered, ["A2", "A3"])
                    finally:
                        mb.close()

        # 2a. Astra #2 (after A1 consumed): A1(bare UUIDv4) + A2(agy [#id8]) -> A1 consumed -> A3(codex <same UUIDv4>)
        #     MUST NOT merge into A2's slot; codex probe delivers A3 cleanly while A2 stays isolated!
        w_bare = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj | {uuid_v4_1}")
        w_agy_s = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="agy [#f1beb941] · repo")
        w_codex_u = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"codex {uuid_v4_1}")
        k_bare = windows_deferred_target_key(w_bare)
        k_agy_s = windows_deferred_target_key(w_agy_s)
        k_codex_u = windows_deferred_target_key(w_codex_u)
        assert k_bare is not None and k_agy_s is not None and k_codex_u is not None
        self.assertEqual(k_bare, k_codex_u)  # bare UUIDv4 & non-explicit codex UUIDv4 share exact_key

        iso_probe_title = {"t": f"codex {uuid_v4_1}"}
        iso_paused = {"v": True}
        iso_delivered: list[str] = []
        iso_a3_done = threading.Event()
        iso_a2_done = threading.Event()

        def _iso_deliver(txt, _win, **_kw):
            iso_delivered.append(txt)
            return ("pasted", True)

        def _iso_pasted_after(seq_id, _win):
            if seq_id == 3:
                iso_a3_done.set()
            elif seq_id == 2:
                iso_a2_done.set()

        mb_iso2 = _make_mb(
            platform_kind="windows",
            probe_fn=lambda *a, **kw: _probe_res(
                app_pid=42, hwnd=100, process="WindowsTerminal.exe",
                title=iso_probe_title["t"], key_down_count=1, key_count_available=True,
            ),
            deliver_fn=_iso_deliver,
            is_paused_fn=lambda: iso_paused["v"],
            on_pasted_after=_iso_pasted_after,
        )
        try:
            self.assertTrue(mb_iso2.enqueue(origin_win=w_bare, text="A1", seq_id=1, fallback_id=10, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb_iso2.enqueue(origin_win=w_agy_s, text="A2", seq_id=2, fallback_id=11, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
            self.assertEqual(mb_iso2.note_consumed_fallback_ids([10], shim_instance_id=1), 1)
            with mb_iso2._dp_lock:
                self.assertEqual(list(mb_iso2._slots.keys()), [k_agy_s])
            self.assertFalse(mb_iso2.has_live_items(k_codex_u, origin_win=w_codex_u))
            self.assertTrue(mb_iso2.enqueue(origin_win=w_codex_u, text="A3", seq_id=3, fallback_id=12, shim_instance_id=1, timeout_sec=60))
            with mb_iso2._dp_lock:
                self.assertEqual(len(mb_iso2._slots), 2)
                self.assertEqual([it.text for it in mb_iso2._slots[k_agy_s].items], ["A2"])
                self.assertEqual([it.text for it in mb_iso2._slots[k_bare].items], ["A3"])
            # Codex foreground delivers only A3; A2 remains untouched until agy returns
            iso_paused["v"] = False
            mb_iso2.wake()
            self.assertTrue(iso_a3_done.wait(timeout=3.0))
            self.assertEqual(iso_delivered, ["A3"])
            self.assertEqual(mb_iso2.pending_count(), 1)
            iso_probe_title["t"] = "agy [#f1beb941] · repo"
            mb_iso2.wake()
            self.assertTrue(iso_a2_done.wait(timeout=3.0))
            self.assertEqual(iso_delivered, ["A3", "A2"])
        finally:
            mb_iso2.close()

        # 2b. Astra #2 & #3 (no fabricated disambiguated keys): [A1(bare UUIDv4), A2(agy [#id8])] live ->
        #     A3(codex <same UUIDv4>) collides on standard exact_key k_bare -> MUST fail-closed with
        #     reason=slot_key_conflict, flush evicted/expired logs, return False, and keep [A1, A2] intact!
        self.assertFalse(hasattr(PendingDeliveryMailbox, "_disambiguated_slot_key"))
        conflict_logs: list[str] = []
        conflict_mono = {"t": 100.0}
        conflict_wall = {"t": 1000.0}
        mb_both = _make_mb(
            platform_kind="windows",
            is_paused_fn=lambda: True,
            log_fn=conflict_logs.append,
            clock_fn=lambda: conflict_mono["t"],
            wall_clock_fn=lambda: conflict_wall["t"],
        )
        try:
            w_other_exp = ForegroundWindow(hwnd=101, pid=42, process="WindowsTerminal.exe", title="other [#99999999]")
            self.assertTrue(mb_both.enqueue(origin_win=w_other_exp, text="EXP", seq_id=9, fallback_id=9, shim_instance_id=1, timeout_sec=5))
            self.assertTrue(mb_both.enqueue(origin_win=w_bare, text="A1", seq_id=1, fallback_id=10, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb_both.enqueue(origin_win=w_agy_s, text="A2", seq_id=2, fallback_id=11, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
            conflict_mono["t"] = 110.0
            conflict_wall["t"] = 1010.0
            # Exact-key lookup must still validate all live items -> False for codex!
            self.assertFalse(mb_both.has_live_items(k_codex_u, origin_win=w_codex_u))
            # Re-add short-lived unrelated item to verify slot_key_conflict flushes evicted_logs
            self.assertTrue(mb_both.enqueue(origin_win=w_other_exp, text="EXP2", seq_id=10, fallback_id=19, shim_instance_id=1, timeout_sec=5))
            conflict_mono["t"] = 120.0
            conflict_wall["t"] = 1020.0
            # Enqueue fails closed on standard exact_key collision (no fabricated variant key in _slots!)
            self.assertFalse(mb_both.enqueue(origin_win=w_codex_u, text="A3", seq_id=3, fallback_id=12, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(any("seq=3, reason=slot_key_conflict" in ln for ln in conflict_logs))
            self.assertTrue(any("seq=10, reason=expired" in ln for ln in conflict_logs))
            with mb_both._dp_lock:
                self.assertEqual(list(mb_both._slots.keys()), [k_bare])
                self.assertEqual([it.text for it in mb_both._slots[k_bare].items], ["A1", "A2"])
            # Diverging full UUID sharing 20-char prefix also fails closed on standard exact_key
            w_bare_sib = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"proj | {uuid_v4_1_sib}")
            self.assertFalse(mb_both.has_live_items(mb_both.resolve_target_key(w_bare_sib), origin_win=w_bare_sib))
            self.assertFalse(mb_both.enqueue(origin_win=w_bare_sib, text="SIB", seq_id=5, fallback_id=14, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(any("seq=5, reason=slot_key_conflict" in ln for ln in conflict_logs))
            with mb_both._dp_lock:
                self.assertEqual(list(mb_both._slots.keys()), [k_bare])
                self.assertEqual([it.text for it in mb_both._slots[k_bare].items], ["A1", "A2"])
        finally:
            mb_both.close()

        # 2c. Eviction of head item (MAX_ITEMS_PER_TARGET) also re-keys slot to the new head
        mb_evict = _make_mb(platform_kind="windows", is_paused_fn=lambda: True)
        try:
            w_s0 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="[#f1beb941]")
            w_u0 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4_1}")
            self.assertTrue(mb_evict.enqueue(origin_win=w_s0, text="E1", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60))
            for idx in range(2, 6):
                self.assertTrue(mb_evict.enqueue(origin_win=w_u0, text=f"E{idx}", seq_id=idx, fallback_id=idx, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
            k_u0 = mb_evict.resolve_target_key(w_u0)
            assert k_u0 is not None
            with mb_evict._dp_lock:
                self.assertEqual(list(mb_evict._slots.keys()), [k_u0])
                self.assertEqual([it.text for it in mb_evict._slots[k_u0].items], ["E2", "E3", "E4", "E5"])
        finally:
            mb_evict.close()

        # 3. Astra #3: [A1(8-hex), A2(UUIDv4_1)] both live -> foreground switches to same-prefix UUIDv4_2
        #    Windows probe (worker loop + settle recheck) AND macOS probe MUST reject UUIDv4_2!
        w_short_agy = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title="agy [#f1beb941]")
        w_u1_agy = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4_1}")
        k_short_agy = windows_deferred_target_key(w_short_agy)
        assert k_short_agy is not None
        p_u2 = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4_2}", key_down_count=1, key_count_available=True)
        p_u1 = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=f"agy --conversation={uuid_v4_1}", key_down_count=1, key_count_available=True)
        self.assertFalse(windows_probe_matches_target_key(p_u2, k_short_agy, origin_wins=(w_short_agy, w_u1_agy)))
        self.assertTrue(windows_probe_matches_target_key(p_u1, k_short_agy, origin_wins=(w_short_agy, w_u1_agy)))

        a3_state = {"mode": "u2", "calls": 0}
        a3_u2_seen = threading.Event()
        a3_delivered: list[str] = []
        a3_done = threading.Event()
        a3_paused = {"v": True}

        def _a3_probe(*_a, **_kw):
            a3_state["calls"] += 1
            if a3_state["mode"] == "u2":
                if a3_state["calls"] >= 4:
                    a3_u2_seen.set()
                return p_u2
            if a3_state["mode"] == "settle_flip_u2":
                if a3_state["calls"] == 1:
                    return p_u1
                if a3_state["calls"] >= 4:
                    a3_u2_seen.set()
                return p_u2
            return p_u1

        def _a3_deliver(txt, _win, **_kw):
            a3_delivered.append(txt)
            if len(a3_delivered) >= 2:
                a3_done.set()
            return ("pasted", True)

        mb_a3 = _make_mb(
            platform_kind="windows",
            probe_fn=_a3_probe,
            deliver_fn=_a3_deliver,
            is_paused_fn=lambda: a3_paused["v"],
            settle_sec=0.015,
        )
        try:
            self.assertTrue(mb_a3.enqueue(origin_win=w_short_agy, text="A1", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb_a3.enqueue(origin_win=w_u1_agy, text="A2", seq_id=2, fallback_id=2, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
            # Direct UUIDv4_2 polling rejected
            a3_paused["v"] = False
            mb_a3.wake()
            self.assertTrue(a3_u2_seen.wait(timeout=3.0))
            self.assertEqual(a3_delivered, [])
            # Settle flip UUIDv4_1 -> UUIDv4_2 also rejected by _probe_matches_slot live-item check
            a3_paused["v"] = True
            a3_state["mode"] = "settle_flip_u2"
            a3_state["calls"] = 0
            a3_u2_seen.clear()
            a3_paused["v"] = False
            mb_a3.wake()
            self.assertTrue(a3_u2_seen.wait(timeout=3.0))
            self.assertEqual(a3_delivered, [])
            # Clean UUIDv4_1 delivers [A1, A2] in FIFO order
            a3_state["mode"] = "u1"
            mb_a3.wake()
            self.assertTrue(a3_done.wait(timeout=3.0))
            self.assertEqual(a3_delivered, ["A1", "A2"])
        finally:
            mb_a3.close()

        # 4. Astra #5: macOS two distinct surface_ids in same Ghostty window holding the SAME UUIDv4
        #    MUST NOT be blocked on short-tag title; same surface_id or distinct long UUIDv4s stay fail-closed!
        mb_mac5 = _make_mb(platform_kind="macos", is_paused_fn=lambda: True)
        try:
            g_s1_u1 = _ghostty_win(surface_id="surf-1", title=f"agy --conversation={uuid_v4_1}", raw_ax_title=f"agy --conversation={uuid_v4_1}")
            g_s2_u1 = _ghostty_win(surface_id="surf-2", title=f"agy --conversation={uuid_v4_1}", raw_ax_title=f"agy --conversation={uuid_v4_1}")
            g_s1_u2 = _ghostty_win(surface_id="surf-1", title=f"agy --conversation={uuid_v4_2}", raw_ax_title=f"agy --conversation={uuid_v4_2}")
            g_s2_u2 = _ghostty_win(surface_id="surf-2", title=f"agy --conversation={uuid_v4_2}", raw_ax_title=f"agy --conversation={uuid_v4_2}")
            g_s1_sh = _ghostty_win(surface_id="surf-1", title="agy [#f1beb941]", raw_ax_title="agy [#f1beb941]")
            ks1_u1 = mb_mac5.resolve_target_key(g_s1_u1)
            ks2_u1 = mb_mac5.resolve_target_key(g_s2_u1)
            ks1_u2 = mb_mac5.resolve_target_key(g_s1_u2)
            ks2_u2 = mb_mac5.resolve_target_key(g_s2_u2)
            ks1_sh = mb_mac5.resolve_target_key(g_s1_sh)
            assert ks1_u1 and ks2_u1 and ks1_u2 and ks2_u2 and ks1_sh
            is1_u1 = _PendingItem(1, g_s1_u1, "s1u1", 1, 1, 100.0, 100.0, 0.0)
            is2_u1 = _PendingItem(2, g_s2_u1, "s2u1", 2, 1, 100.0, 100.0, 0.0)
            is1_u2 = _PendingItem(3, g_s1_u2, "s1u2", 3, 1, 100.0, 100.0, 0.0)
            is2_u2 = _PendingItem(4, g_s2_u2, "s2u2", 4, 1, 100.0, 100.0, 0.0)
            is1_sh = _PendingItem(5, g_s1_sh, "s1sh", 5, 1, 100.0, 100.0, 0.0)
            p_short_mac = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="agy [#f1beb941]")
            p_u2_mac = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title=f"agy --conversation={uuid_v4_2}")

            # Two distinct surfaces holding the SAME UUIDv4 -> allowed through to JXA surface_id verification
            self.assertEqual(
                mb_mac5._select_macos_slot_for_probe(p_short_mac, [(ks1_u1, is1_u1, "away", ""), (ks2_u1, is2_u1, "away", "")]),
                ks1_u1,
            )
            # Same surface holding two distinct UUIDv4s -> fail-closed (None)
            self.assertIsNone(
                mb_mac5._select_macos_slot_for_probe(p_short_mac, [(ks1_u1, is1_u1, "away", ""), (ks1_u2, is1_u2, "away", "")])
            )
            # Distinct surfaces holding two DIFFERENT long UUIDv4s -> fail-closed (None)
            self.assertIsNone(
                mb_mac5._select_macos_slot_for_probe(p_short_mac, [(ks1_u1, is1_u1, "away", ""), (ks2_u2, is2_u2, "away", "")])
            )
            # macOS slot with live [8-hex, UUIDv4_1] rejects UUIDv4_2 probe
            self.assertIsNone(
                mb_mac5._select_macos_slot_for_probe(
                    p_u2_mac, [(ks1_sh, is1_sh, "away", "")], slot_wins={ks1_sh: (g_s1_sh, g_s1_u1)}
                )
            )
        finally:
            mb_mac5.close()

        # End-to-end macOS worker: surf-1 & surf-2 both hold UUIDv4_1; user focuses surf-2 with short title ->
        # surf-1 gets wrong_target and backs off, surf-2 delivers promptly (zero starvation)!
        mac_phase = {"in_origin": False}
        mac_delivered: list[tuple[str, str]] = []
        mac_s2_done = threading.Event()

        def _mac_e2e_probe(*_a, **_kw):
            if not mac_phase["in_origin"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=999, key_down_count=1, key_count_available=True)
            return _probe_res(
                bundle_id="com.mitchellh.ghostty", hwnd=101, title="agy [#f1beb941]",
                key_down_count=1, key_count_available=True,
            )

        def _mac_e2e_deliver(txt, win, **_kw):
            if win.surface_id != "surf-2":
                return ("wrong_target", False)
            mac_delivered.append((win.surface_id, txt))
            return ("pasted", False)

        mb_mac_e2e = _make_mb(
            platform_kind="macos",
            probe_fn=_mac_e2e_probe,
            deliver_fn=_mac_e2e_deliver,
            on_pasted_after=lambda seq_id, _w: mac_s2_done.set() if seq_id == 2 else None,
        )
        try:
            g1 = _ghostty_win(surface_id="surf-1", title=f"agy --conversation={uuid_v4_1}", raw_ax_title=f"agy --conversation={uuid_v4_1}")
            g2 = _ghostty_win(surface_id="surf-2", title=f"agy --conversation={uuid_v4_1}", raw_ax_title=f"agy --conversation={uuid_v4_1}")
            self.assertTrue(mb_mac_e2e.enqueue(origin_win=g1, text="for-s1", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb_mac_e2e.enqueue(origin_win=g2, text="for-s2", seq_id=2, fallback_id=2, shim_instance_id=1, timeout_sec=60))
            mac_phase["in_origin"] = True
            mb_mac_e2e.wake()
            self.assertTrue(mac_s2_done.wait(timeout=3.0))
            self.assertEqual(mac_delivered, [("surf-2", "for-s2")])
            self.assertEqual(mb_mac_e2e.pending_count(), 1)
        finally:
            mb_mac_e2e.close()

    def test_r3_split_token_cli_contract_and_macos_tmux_ax_exemption(self) -> None:
        """R3 regressions: Path A (bare UUID free-text CLI words), Path B (same-token slot_cli strictness), and macos_tmux AXTitle exemption."""
        uuid_v7 = "0196abcd-1111-7222-8333-444444444444"
        uuid_v7_trunc = "0196abcd-1111-7222-8333-44444"
        uuid_v4_1 = "f1beb941-1111-4222-8333-444444444444"
        uuid_v4_2 = "f1beb941-9999-4aaa-9bbb-cccccccccccc"

        def _make_mb(
            *,
            platform_kind: str,
            probe_fn=None,
            deliver_fn=None,
            is_paused_fn=None,
            on_pasted_after=None,
            settle_sec: float = 0.0,
        ) -> PendingDeliveryMailbox:
            return PendingDeliveryMailbox(
                platform_kind=platform_kind,
                deliver_lock=threading.Lock(),
                probe_fn=probe_fn or (lambda *a, **kw: None),
                deliver_fn=deliver_fn or (lambda *a, **kw: ("retry_later", False)),
                root_cancel_token=CancelToken(),
                is_paused_fn=is_paused_fn,
                on_pasted_after=on_pasted_after,
                poll_interval_sec=0.008,
                settle_sec=settle_sec,
            )

        # 1. Path A (Windows & macOS): same bare UUIDv7 with changing free-text CLI words
        #    ("proj | fix claude hook | <UUIDv7>" -> "proj | fix codex hook | <UUIDv7>") MUST stay in one slot & match probes!
        title_claude_v7 = f"proj | fix claude hook | {uuid_v7}"
        title_codex_v7 = f"proj | fix codex hook | {uuid_v7}"
        title_codex_v7_trunc = f"proj | fix codex hook | {uuid_v7_trunc}..."

        for kind in ("windows", "macos"):
            with self.subTest(path_a_kind=kind):
                if kind == "windows":
                    w1 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=title_claude_v7)
                    w2 = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=title_codex_v7)
                    away_p = _probe_res(app_pid=99, hwnd=999, process="notepad.exe", title="Notes", key_down_count=1, key_count_available=True)
                    back_p = _probe_res(
                        app_pid=42, hwnd=100, process="WindowsTerminal.exe",
                        title=title_codex_v7_trunc, key_down_count=1, key_count_available=True,
                    )
                    k1 = windows_deferred_target_key(w1)
                    k2 = windows_deferred_target_key(w2)
                    assert k1 is not None and k2 is not None
                    self.assertEqual(k1, k2)
                    self.assertTrue(windows_probe_matches_target_key(back_p, k1))
                    self.assertTrue(windows_probe_matches_target_key(back_p, k1, origin_win=w1))
                    self.assertTrue(windows_probe_matches_target_key(back_p, k1, origin_wins=(w1, w2)))
                    self.assertTrue(_windows_exact_head_match(title_codex_v7, k1, w1))
                else:
                    w1 = _ghostty_win(title=title_claude_v7, raw_ax_title=title_claude_v7)
                    w2 = _ghostty_win(title=title_codex_v7, raw_ax_title=title_codex_v7)
                    away_p = _probe_res(bundle_id="com.apple.Safari", hwnd=999, key_down_count=1, key_count_available=True)
                    back_p = _probe_res(
                        bundle_id="com.mitchellh.ghostty", hwnd=101,
                        title=title_codex_v7_trunc, key_down_count=1, key_count_available=True,
                    )
                    k1 = macos_deferred_target_key(w1)
                    k2 = macos_deferred_target_key(w2)
                    assert k1 is not None and k2 is not None
                    self.assertEqual(k1, k2)

                st = {"back": False}
                paused = {"v": True}
                delivered: list[str] = []
                done = threading.Event()

                def _deliver_a(txt, _win, _deliv=delivered, _done=done, _k=kind, **_kw):
                    _deliv.append(txt)
                    if len(_deliv) >= 2:
                        _done.set()
                    return ("pasted", _k == "windows")

                mb = _make_mb(
                    platform_kind=kind,
                    probe_fn=lambda *a, _st=st, _bp=back_p, _ap=away_p, **kw: _bp if _st["back"] else _ap,
                    deliver_fn=_deliver_a,
                    is_paused_fn=lambda _p=paused: _p["v"],
                )
                try:
                    if kind == "macos":
                        # Initial same-window classification treats bare UUIDv7 free-text CLI change as same_window
                        st["back"] = True
                        self.assertEqual(mb._classify_macos_window_state(w1, 1), ("", "", "", "same_window"))
                        st["back"] = False
                    self.assertTrue(mb.enqueue(origin_win=w1, text="V1", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60))
                    # Same session -> has_live_items True (zero FIFO line-jump!) and merges into the single slot
                    self.assertTrue(mb.has_live_items(k2, origin_win=w2))
                    self.assertTrue(mb.enqueue(origin_win=w2, text="V2", seq_id=2, fallback_id=2, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
                    with mb._dp_lock:
                        self.assertEqual(list(mb._slots.keys()), [k1])
                        self.assertEqual([it.text for it in mb._slots[k1].items], ["V1", "V2"])
                        head_it = mb._slots[k1].items[0]
                    if kind == "macos":
                        self.assertEqual(mb._select_macos_slot_for_probe(back_p, [(k1, head_it, "away", "")], slot_wins={k1: (w1, w2)}), k1)
                        self.assertEqual(mb._probe_matches_slot(back_p, k1, head_it, "away", ""), (True, ""))
                    st["back"] = True
                    paused["v"] = False
                    mb.wake()
                    self.assertTrue(done.wait(timeout=3.0))
                    self.assertEqual(delivered, ["V1", "V2"])
                finally:
                    mb.close()

        # 2. Path B (Windows & macOS): same token with different slot_cli MUST stay isolated & never merge/mismatch:
        #    (a) "repo [#a1b2c3d4]" vs "agy [#a1b2c3d4]" (100% aligned with win_shim.ps1:377)
        #    (b) "proj [claude:#<uuid>]" vs "proj | <uuid>" (and "proj | fix claude hook | <uuid>")
        path_b_pairs = (
            ("short_untagged_vs_agy", "repo [#a1b2c3d4]", "agy [#a1b2c3d4]"),
            ("explicit_claude_vs_bare_uuid", f"proj [claude:#{uuid_v7}]", f"proj | {uuid_v7}"),
            ("explicit_claude_vs_bare_claude_word", f"proj [claude:#{uuid_v7}]", f"proj | fix claude hook | {uuid_v7}"),
        )
        for label, title_a, title_b in path_b_pairs:
            with self.subTest(path_b_win=label):
                wa = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=title_a)
                wb = ForegroundWindow(hwnd=100, pid=42, process="WindowsTerminal.exe", title=title_b)
                ka = windows_deferred_target_key(wa)
                kb = windows_deferred_target_key(wb)
                assert ka is not None and kb is not None
                self.assertNotEqual(ka, kb)
                pa = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=title_a, key_down_count=1, key_count_available=True)
                pb = _probe_res(app_pid=42, hwnd=100, process="WindowsTerminal.exe", title=title_b, key_down_count=1, key_count_available=True)
                # Strict bidirectional probe rejection (with origin_win, origin_wins, and anchor-only)
                self.assertFalse(windows_probe_matches_target_key(pb, ka))
                self.assertFalse(windows_probe_matches_target_key(pb, ka, origin_win=wa))
                self.assertFalse(windows_probe_matches_target_key(pb, ka, origin_wins=(wa,)))
                self.assertFalse(windows_probe_matches_target_key(pa, kb))
                self.assertFalse(windows_probe_matches_target_key(pa, kb, origin_win=wb))
                self.assertFalse(windows_probe_matches_target_key(pa, kb, origin_wins=(wb,)))

                win_deliv: list[str] = []
                win_b_done = threading.Event()
                win_paused = {"v": True}

                def _deliv_b(txt, _win, _d=win_deliv, **_kw):
                    _d.append(txt)
                    return ("pasted", True)

                mb_w = _make_mb(
                    platform_kind="windows",
                    probe_fn=lambda *a, _pb=pb, **kw: _pb,
                    deliver_fn=_deliv_b,
                    is_paused_fn=lambda _p=win_paused: _p["v"],
                    on_pasted_after=lambda seq_id, _w, _ev=win_b_done: _ev.set() if seq_id == 2 else None,
                )
                try:
                    self.assertTrue(mb_w.enqueue(origin_win=wa, text="A", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60))
                    self.assertFalse(mb_w.has_live_items(kb, origin_win=wb))
                    self.assertTrue(mb_w.enqueue(origin_win=wb, text="B", seq_id=2, fallback_id=2, shim_instance_id=1, timeout_sec=60))
                    with mb_w._dp_lock:
                        self.assertEqual(set(mb_w._slots.keys()), {ka, kb})
                    # Focusing title_b delivers ONLY B without being head-of-line blocked by A!
                    win_paused["v"] = False
                    mb_w.wake()
                    self.assertTrue(win_b_done.wait(timeout=3.0))
                    self.assertEqual(win_deliv, ["B"])
                    self.assertEqual(mb_w.pending_count(), 1)
                finally:
                    mb_w.close()

            with self.subTest(path_b_macos=label):
                ga = _ghostty_win(title=title_a, raw_ax_title=title_a)
                gb = _ghostty_win(title=title_b, raw_ax_title=title_b)
                ka_m = macos_deferred_target_key(ga)
                kb_m = macos_deferred_target_key(gb)
                assert ka_m is not None and kb_m is not None
                self.assertNotEqual(ka_m, kb_m)
                pb_m = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title=title_b, key_down_count=1, key_count_available=True)
                mb_m = _make_mb(
                    platform_kind="macos",
                    probe_fn=lambda *a, _pb=pb_m, **kw: _pb,
                    is_paused_fn=lambda: True,
                )
                try:
                    mode_m, away_m, _, fatal_m = mb_m._classify_macos_window_state(ga, 1)
                    self.assertEqual((mode_m, away_m, fatal_m), ("same_window_away", title_b, ""))
                    self.assertTrue(mb_m.enqueue(origin_win=ga, text="A", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
                    self.assertFalse(mb_m.has_live_items(kb_m, origin_win=gb))
                    self.assertTrue(mb_m.enqueue(origin_win=gb, text="B", seq_id=2, fallback_id=2, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
                    with mb_m._dp_lock:
                        self.assertEqual(set(mb_m._slots.keys()), {ka_m, kb_m})
                        ia_m = mb_m._slots[ka_m].items[0]
                        ib_m = mb_m._slots[kb_m].items[0]
                    # Mismatched slot alone is rejected; when both exist, only the matching slot is picked
                    self.assertIsNone(mb_m._select_macos_slot_for_probe(pb_m, [(ka_m, ia_m, "away", "")], slot_wins={ka_m: (ga,)}))
                    self.assertEqual(mb_m._probe_matches_slot(pb_m, ka_m, ia_m, "away", ""), (False, ""))
                    self.assertEqual(
                        mb_m._select_macos_slot_for_probe(pb_m, [(ka_m, ia_m, "away", ""), (kb_m, ib_m, "away", "")], slot_wins={ka_m: (ga,), kb_m: (gb,)}),
                        kb_m,
                    )
                    self.assertEqual(mb_m._probe_matches_slot(pb_m, kb_m, ib_m, "away", ""), (True, ""))
                finally:
                    mb_m.close()

        # 3. Opus #1: macos_tmux slots are exempt from outer AXTitle hard rejection
        #    (stale/adjacent-pane outer AXTitle must never block delivery; real tmux pane identity verifies).
        t_p3 = _terminal_tmux_win(tmux_pane="%3", title="agy [#a1b2c3d4]", raw_ax_title="stale-outer")
        t_p4 = _terminal_tmux_win(tmux_pane="%4", title="codex [#deadbeef]", raw_ax_title="stale-outer")
        t_u1 = _terminal_tmux_win(tmux_pane="%5", title=f"agy --conversation={uuid_v4_1}", raw_ax_title="stale-outer")
        t_u2 = _terminal_tmux_win(tmux_pane="%6", title=f"agy --conversation={uuid_v4_2}", raw_ax_title="stale-outer")
        kt3 = macos_deferred_target_key(t_p3)
        kt4 = macos_deferred_target_key(t_p4)
        ktu1 = macos_deferred_target_key(t_u1)
        ktu2 = macos_deferred_target_key(t_u2)
        assert kt3 and kt4 and ktu1 and ktu2

        p_foreign_tmux = _probe_res(bundle_id="com.apple.Terminal", hwnd=202, title="claude [#99999999]", key_down_count=1, key_count_available=True)
        p_match_p4_tmux = _probe_res(bundle_id="com.apple.Terminal", hwnd=202, title="codex [#deadbeef]", key_down_count=1, key_count_available=True)
        p_amb_short_tmux = _probe_res(bundle_id="com.apple.Terminal", hwnd=202, title="agy [#f1beb941]", key_down_count=1, key_count_available=True)

        tmux_phase = {"back": False}
        tmux_delivered: list[tuple[str, str]] = []
        tmux_done = threading.Event()

        def _tmux_probe(*_a, **_kw):
            if not tmux_phase["back"]:
                return _probe_res(bundle_id="com.apple.Safari", hwnd=999, key_down_count=1, key_count_available=True)
            return p_foreign_tmux

        def _tmux_deliver(txt, win, **_kw):
            tmux_delivered.append((win.tmux_pane, txt))
            tmux_done.set()
            return ("pasted", False)

        mb_tmux = _make_mb(platform_kind="macos", probe_fn=_tmux_probe, deliver_fn=_tmux_deliver)
        try:
            self.assertTrue(mb_tmux.enqueue(origin_win=t_p3, text="TMUX-P3", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60))
            with mb_tmux._dp_lock:
                it3 = mb_tmux._slots[kt3].items[0]
            it4 = _PendingItem(2, t_p4, "TMUX-P4", 2, 1, 100.0, 100.0, 0.0)
            itu1 = _PendingItem(3, t_u1, "TMUX-U1", 3, 1, 100.0, 100.0, 0.0)
            itu2 = _PendingItem(4, t_u2, "TMUX-U2", 4, 1, 100.0, 100.0, 0.0)
            # Single macos_tmux slot with foreign outer AXTitle token is NOT rejected by either selector or probe check
            self.assertEqual(mb_tmux._select_macos_slot_for_probe(p_foreign_tmux, [(kt3, it3, "away", "")], slot_wins={kt3: (t_p3,)}), kt3)
            self.assertEqual(mb_tmux._probe_matches_slot(p_foreign_tmux, kt3, it3, "away", ""), (True, ""))
            # Two macos_tmux slots: matching outer AXTitle still acts as a non-blocking priority hint,
            # while a stale third token or ambiguous 8-hex outer AXTitle never hard-rejects to None
            self.assertEqual(
                mb_tmux._select_macos_slot_for_probe(p_match_p4_tmux, [(kt3, it3, "away", ""), (kt4, it4, "away", "")], slot_wins={kt3: (t_p3,), kt4: (t_p4,)}),
                kt4,
            )
            self.assertEqual(
                mb_tmux._select_macos_slot_for_probe(p_foreign_tmux, [(kt3, it3, "away", ""), (kt4, it4, "away", "")], slot_wins={kt3: (t_p3,), kt4: (t_p4,)}),
                kt3,
            )
            self.assertEqual(
                mb_tmux._select_macos_slot_for_probe(p_amb_short_tmux, [(ktu1, itu1, "away", ""), (ktu2, itu2, "away", "")], slot_wins={ktu1: (t_u1,), ktu2: (t_u2,)}),
                ktu1,
            )
            # End-to-end delivery succeeds even when outer AXTitle carries a stale/foreign pane token
            tmux_phase["back"] = True
            mb_tmux.wake()
            self.assertTrue(tmux_done.wait(timeout=3.0))
            self.assertEqual(tmux_delivered, [("%3", "TMUX-P3")])
        finally:
            mb_tmux.close()

        # Contrast: non-tmux macos_ghostty slot with foreign outer AXTitle token IS still rejected
        g_agy = _ghostty_win(title="agy [#a1b2c3d4]", raw_ax_title="agy [#a1b2c3d4]")
        kg_agy = macos_deferred_target_key(g_agy)
        assert kg_agy is not None
        p_foreign_ghostty = _probe_res(bundle_id="com.mitchellh.ghostty", hwnd=101, title="claude [#99999999]", key_down_count=1, key_count_available=True)
        mb_gh = _make_mb(platform_kind="macos", is_paused_fn=lambda: True)
        try:
            self.assertTrue(mb_gh.enqueue(origin_win=g_agy, text="GH", seq_id=1, fallback_id=1, shim_instance_id=1, timeout_sec=60, force_same_slot=True))
            with mb_gh._dp_lock:
                igh = mb_gh._slots[kg_agy].items[0]
            self.assertIsNone(mb_gh._select_macos_slot_for_probe(p_foreign_ghostty, [(kg_agy, igh, "away", "")], slot_wins={kg_agy: (g_agy,)}))
            self.assertEqual(mb_gh._probe_matches_slot(p_foreign_ghostty, kg_agy, igh, "away", ""), (False, ""))
        finally:
            mb_gh.close()


class TestMacOSGrokBotDeferredClipboardMailbox(unittest.TestCase):
    """Comprehensive cross-platform offline tests for Grok Bot macos_clipboard deferred paste."""

    _UUID_A = "11111111-1111-4111-8111-111111111111"
    _UUID_B = "22222222-2222-4222-8222-222222222222"

    def _grok_win(self, *, hwnd: int = 200874, pid: int = 47344, app_instances: int = 1) -> ForegroundWindow:
        return ForegroundWindow(
            hwnd=hwnd,
            process="Grok Bot",
            title="Grok Bot",
            bundle_id="com.anysphere.sand",
            pid=pid,
            app_instances=app_instances,
        )

    def test_anchor_extraction_tokenized_whitelist_and_probe_mouse_count(self) -> None:
        from agent_voice_input.daemon_pipeline import _Stage1State, _make_desktop_same_window_verifier
        from agent_voice_input.deferred_paste import _is_tokenized_target_key, extract_desktop_session_anchor
        from agent_voice_input.platform_common import parse_deferred_probe_reply
        from agent_voice_input.session_ctx import SessionTracker
        from agent_voice_input.workspace_grokbot import _account_scope_digest

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            env = {"HOME": str(home)}
            tracker = SessionTracker(home_dir=home, env=env)
            orig = self._grok_win()

            # Bound Grok Bot verifier carries opaque digest anchor
            st_bound = _Stage1State(
                t_total0=time.monotonic(),
                win=orig,
                grokbot_bound_sid=self._UUID_A.upper(),
                grokbot_bound_account="acct%40example.com",
            )
            ver_bound = _make_desktop_same_window_verifier(st_bound, tracker=tracker, env=env)
            self.assertEqual(
                extract_desktop_session_anchor(ver_bound),
                ("grokbot", _account_scope_digest("acct%40example.com"), self._UUID_A),
            )
            # Cross-account same UUID isolates TargetKey
            st_acct2 = _Stage1State(
                t_total0=time.monotonic(),
                win=orig,
                grokbot_bound_sid=self._UUID_A,
                grokbot_bound_account="other%40example.com",
            )
            ver_acct2 = _make_desktop_same_window_verifier(st_acct2, tracker=tracker, env=env)
            a1 = extract_desktop_session_anchor(ver_bound)
            a2 = extract_desktop_session_anchor(ver_acct2)
            assert a1 is not None and a2 is not None
            self.assertNotEqual(
                macos_deferred_target_key(orig, desktop_session_anchor=a1),
                macos_deferred_target_key(orig, desktop_session_anchor=a2),
            )

            # grokbot_guard_unselected & other desktop clients NEVER carry a deferred session anchor
            for st_bad in (
                _Stage1State(t_total0=time.monotonic(), win=orig, grokbot_guard_unselected=True),
                _Stage1State(t_total0=time.monotonic(), win=ForegroundWindow(1, "ChatGPT", "T", bundle_id="com.openai.codex"), codex_promoted_sid="c1"),
                _Stage1State(t_total0=time.monotonic(), win=ForegroundWindow(2, "Claude", "T", bundle_id="com.anthropic.claudefordesktop"), claude_promoted_sid="cl1"),
                _Stage1State(t_total0=time.monotonic(), win=ForegroundWindow(3, "Antigravity", "T", bundle_id="com.google.antigravity"), agy_bound_sid="ag1"),
            ):
                ver = _make_desktop_same_window_verifier(st_bad, tracker=tracker, env=env)
                self.assertIsNone(extract_desktop_session_anchor(ver))

        # Validation rejects malformed anchors
        for bad_anchor in (None, ("codex", "abc", "1"), ("grokbot", "", "1"), ("grokbot", "abc", ""), ("grokbot", 123, "1")):
            fn = lambda _w: True
            setattr(fn, "_deferred_session_anchor", bad_anchor)
            self.assertIsNone(extract_desktop_session_anchor(fn))

        # _is_tokenized_target_key strict whitelist excludes macos_desktop_clip
        self.assertTrue(_is_tokenized_target_key(("macos_ghostty", "com.mitchellh.ghostty", 1, "s", ("tok", "", ""))))
        self.assertTrue(_is_tokenized_target_key(("macos_tmux", "com.apple.Terminal", 1, "/tmp/s", "%1", ("tok", "", ""))))
        self.assertTrue(_is_tokenized_target_key(("win_term", 1, 2, "wt", "tok", ("tok", "", ""))))
        self.assertFalse(_is_tokenized_target_key(("win_term", 1, 2, "wt", "title", ("a", "b", "c"))))
        self.assertFalse(_is_tokenized_target_key(("macos_desktop_clip", "com.anysphere.sand", 1, 2, "acct", self._UUID_A)))
        self.assertFalse(_is_tokenized_target_key(("macos_desktop_clip", "com.anysphere.sand", 1, 2, "acct", ("a", "b", "c"))))

        # DeferredProbeResult mouse_down_count parsing & allowlist check
        p_ok = parse_deferred_probe_reply({"bundle_id": "com.anysphere.sand", "mouse_down_count": 42, "key_down_count": 10, "key_count_available": True})
        self.assertEqual(p_ok.mouse_down_count, 42)
        p_bool = parse_deferred_probe_reply({"mouse_down_count": True})
        self.assertIsNone(p_bool.mouse_down_count)
        for detail in ("mouse_activity", "restore_pending", "accessibility_denied", "cgevent_failed", "clipboard_failed", "key_held"):
            self.assertIn(detail, ALLOWED_DEFERRED_PASTE_DETAILS)

    def test_enqueue_ineligible_log_hygiene_same_window_reject_and_force_same_slot_vanished(self) -> None:
        logs: list[str] = []
        probe_calls: list[dict[str, Any]] = []
        probe_state = {"bundle_id": "com.mitchellh.ghostty", "hwnd": 101, "app_pid": 999, "app_instances": 1}

        def _probe(sid: int, **kw: Any) -> DeferredProbeResult:
            del sid
            probe_calls.append(dict(kw))
            return DeferredProbeResult(
                bundle_id=str(probe_state["bundle_id"]),
                hwnd=int(probe_state["hwnd"]),
                app_pid=int(probe_state["app_pid"]),
                app_instances=int(probe_state["app_instances"]),
                key_down_count=10,
                mouse_down_count=5,
                key_count_available=True,
            )

        mb = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_probe,
            deliver_fn=lambda *a, **kw: ("pasted", True),
            root_cancel_token=CancelToken(),
            is_paused_fn=lambda: True,
            log_fn=logs.append,
            poll_interval_sec=0.01,
            settle_sec=0.0,
        )
        try:
            orig = self._grok_win()
            anchor = ("grokbot", "a1b2c3d4e5f6", self._UUID_A)
            ver = lambda _w, **_kw: True

            # 1) Unbound / missing verifier / missing fallback_id -> rejected with redacted single-line log
            self.assertFalse(mb.enqueue(origin_win=orig, text="secret speech", seq_id=10, fallback_id=100, shim_instance_id=1, timeout_sec=60))
            self.assertFalse(mb.enqueue(origin_win=orig, text="secret speech", seq_id=11, fallback_id=100, shim_instance_id=1, timeout_sec=60, desktop_session_anchor=anchor, same_window_verifier=None))
            self.assertFalse(mb.enqueue(origin_win=orig, text="secret speech", seq_id=12, fallback_id=0, shim_instance_id=1, timeout_sec=60, desktop_session_anchor=anchor, same_window_verifier=ver))
            self.assertEqual(
                logs,
                [
                    "deferred_paste skipped (seq=10, reason=ineligible_target)",
                    "deferred_paste skipped (seq=11, reason=ineligible_target)",
                    "deferred_paste skipped (seq=12, reason=ineligible_target)",
                ],
            )
            joined = "\n".join(logs)
            self.assertNotIn("secret speech", joined)
            self.assertNotIn(self._UUID_A, joined)
            self.assertNotIn("a1b2c3d4e5f6", joined)
            self.assertEqual(probe_calls, [])

            # 1b) P2-1: macos_clipboard strictly requires origin_sid == sid > 0 (rejects 0 and wrong generation)
            logs.clear()
            self.assertFalse(
                mb.enqueue(
                    origin_win=orig, text="t", seq_id=120, fallback_id=100, shim_instance_id=1,
                    origin_shim_instance_id=0, timeout_sec=60,
                    desktop_session_anchor=anchor, same_window_verifier=ver,
                )
            )
            self.assertFalse(
                mb.enqueue(
                    origin_win=orig, text="t", seq_id=121, fallback_id=100, shim_instance_id=1,
                    origin_shim_instance_id=2, timeout_sec=60,
                    desktop_session_anchor=anchor, same_window_verifier=ver,
                )
            )
            self.assertEqual(
                logs,
                [
                    "deferred_paste skipped (seq=120, reason=origin_shim_changed, origin_shim=0, outcome_shim=1)",
                    "deferred_paste skipped (seq=121, reason=origin_shim_changed, origin_shim=2, outcome_shim=1)",
                ],
            )
            self.assertEqual(probe_calls, [])

            # 2) Already back in Grok Bot -> rejected with reason=same_window & zero AXTitle probe
            logs.clear()
            probe_state.update({"bundle_id": "com.anysphere.sand", "hwnd": 200874, "app_pid": 47344, "app_instances": 1})
            self.assertFalse(
                mb.enqueue(
                    origin_win=orig, text="t", seq_id=13, fallback_id=100, shim_instance_id=1,
                    origin_shim_instance_id=1, timeout_sec=60,
                    desktop_session_anchor=anchor, same_window_verifier=ver,
                )
            )
            self.assertEqual(logs, ["deferred_paste skipped (seq=13, reason=same_window)"])
            self.assertEqual(probe_calls[-1]["want_title_for_hwnds"], ())

            # 2b) P1-3: Unknown foreground or same-app/same-PID with hwnd=0 MUST NOT count as away!
            logs.clear()
            probe_state.update({"bundle_id": "", "hwnd": 0, "app_pid": 0, "app_instances": 0})
            self.assertFalse(
                mb.enqueue(
                    origin_win=orig, text="t", seq_id=130, fallback_id=100, shim_instance_id=1,
                    origin_shim_instance_id=1, timeout_sec=60,
                    desktop_session_anchor=anchor, same_window_verifier=ver,
                )
            )
            probe_state.update({"bundle_id": "com.anysphere.sand", "hwnd": 0, "app_pid": 47344, "app_instances": 1})
            self.assertFalse(
                mb.enqueue(
                    origin_win=orig, text="t", seq_id=131, fallback_id=100, shim_instance_id=1,
                    origin_shim_instance_id=1, timeout_sec=60,
                    desktop_session_anchor=anchor, same_window_verifier=ver,
                )
            )
            self.assertEqual(
                logs,
                [
                    "deferred_paste skipped (seq=130, reason=fg_probe_failed)",
                    "deferred_paste skipped (seq=131, reason=fg_probe_failed)",
                ],
            )

            # 3) force_same_slot=True when exact slot already vanished & user is back in Grok Bot -> rejected (no zombie same-window slot!)
            logs.clear()
            probe_state.update({"bundle_id": "com.anysphere.sand", "hwnd": 200874, "app_pid": 47344, "app_instances": 1})
            self.assertFalse(
                mb.enqueue(
                    origin_win=orig, text="t", seq_id=14, fallback_id=101, shim_instance_id=1,
                    origin_shim_instance_id=1, timeout_sec=60,
                    force_same_slot=True, desktop_session_anchor=anchor, same_window_verifier=ver,
                )
            )
            self.assertEqual(logs, ["deferred_paste skipped (seq=14, reason=same_window)"])

            # 4) Away in another app with hwnd=0 (by design on cross-app probes) -> arms cleanly with target=GrokBot, mode=away, zero title_hwnds
            logs.clear()
            probe_calls.clear()
            probe_state.update({"bundle_id": "com.mitchellh.ghostty", "hwnd": 0, "app_pid": 999, "app_instances": 1})
            self.assertTrue(
                mb.enqueue(
                    origin_win=orig, text="msg1", seq_id=15, fallback_id=102, shim_instance_id=1,
                    origin_shim_instance_id=1, timeout_sec=60,
                    desktop_session_anchor=anchor, same_window_verifier=ver,
                )
            )
            self.assertEqual(logs, ["deferred_paste armed (seq=15, target=GrokBot, timeout_sec=60, mode=away)"])
            self.assertEqual(probe_calls[0]["want_title_for_hwnds"], ())

            # 4b) Away via different positive PID (bundleless process) or same-app different positive hwnd -> arms cleanly
            orig_w2 = self._grok_win(hwnd=200875)
            probe_state.update({"bundle_id": "", "hwnd": 0, "app_pid": 55555, "app_instances": 0})
            self.assertTrue(
                mb.enqueue(
                    origin_win=orig_w2, text="msg_diff_pid", seq_id=151, fallback_id=151, shim_instance_id=1,
                    origin_shim_instance_id=1, timeout_sec=60,
                    desktop_session_anchor=anchor, same_window_verifier=ver,
                )
            )
            orig_w3 = self._grok_win(hwnd=200876)
            probe_state.update({"bundle_id": "com.anysphere.sand", "hwnd": 200999, "app_pid": 47344, "app_instances": 1})
            self.assertTrue(
                mb.enqueue(
                    origin_win=orig_w3, text="msg_diff_hwnd", seq_id=152, fallback_id=152, shim_instance_id=1,
                    origin_shim_instance_id=1, timeout_sec=60,
                    desktop_session_anchor=anchor, same_window_verifier=ver,
                )
            )

            # 5) force_same_slot=True with live exact slot appends without extra probe; different session B stays isolated
            key_a = mb.resolve_target_key(orig, desktop_session_anchor=anchor)
            key_b = mb.resolve_target_key(orig, desktop_session_anchor=("grokbot", "a1b2c3d4e5f6", self._UUID_B))
            self.assertTrue(mb.has_live_items(key_a))
            self.assertFalse(mb.has_live_items(key_b))
            before_n = len(probe_calls)
            self.assertTrue(
                mb.enqueue(
                    origin_win=orig, text="msg2", seq_id=16, fallback_id=103, shim_instance_id=1,
                    origin_shim_instance_id=1, timeout_sec=60,
                    force_same_slot=True, desktop_session_anchor=anchor, same_window_verifier=ver,
                )
            )
            self.assertEqual(len(probe_calls), before_n)
            self.assertEqual(mb.pending_count(), 4)
        finally:
            mb.close()

    def test_mouse_activity_retry_2_5s_pacing_session_conflict_whole_slot_and_backoff(self) -> None:
        def _install_busy_wait_probe(
            mb: PendingDeliveryMailbox,
            *,
            target_seq: int,
            check_t: float,
            on_busy_wait_entered: threading.Event,
            on_rechecked_at_t: threading.Event,
            min_busy_dur: float = 2.0,
        ) -> None:
            orig_wait_item = mb._wait_interruptible_item
            orig_cv_wait = mb._dp_cv.wait
            wait_state: dict[str, Any] = {"seq": None, "dur": 0.0}

            def _wrapped_wait_item(key: Any, item: Any, duration_sec: float) -> bool:
                wait_state["seq"] = item.seq_id
                wait_state["dur"] = float(duration_sec)
                try:
                    return orig_wait_item(key, item, duration_sec)
                finally:
                    wait_state["seq"] = None
                    wait_state["dur"] = 0.0

            def _wrapped_cv_wait(timeout: float | None = None) -> bool:
                if wait_state["seq"] == target_seq and wait_state["dur"] >= min_busy_dur:
                    if not on_busy_wait_entered.is_set():
                        on_busy_wait_entered.set()
                    if mb._clock_fn() == check_t:
                        on_rechecked_at_t.set()
                return orig_cv_wait(timeout=timeout)

            mb._wait_interruptible_item = _wrapped_wait_item  # type: ignore[method-assign]
            mb._dp_cv.wait = _wrapped_cv_wait  # type: ignore[method-assign]

        # Part 1: mouse_down_count quiet check + exact 2.5s clipboard busy pacing (blocked at 2.49s, delivers at 2.50s+)
        mono = {"t": 100.0}
        busy_until = {"t": 0.0}
        probe_state = {"in_grok": False, "mouse": 40, "bump_mouse_once": True}
        deliver_calls: list[dict[str, Any]] = []
        done_two = threading.Event()
        first_pasted = threading.Event()
        busy_wait_entered = threading.Event()
        seen_at_249 = threading.Event()
        logs_1: list[str] = []

        def _probe_1(_sid: int, **_kw: Any) -> DeferredProbeResult:
            if not probe_state["in_grok"]:
                return DeferredProbeResult(bundle_id="com.mitchellh.ghostty", hwnd=101, app_pid=99, app_instances=1, key_down_count=10, mouse_down_count=40, key_count_available=True)
            m = probe_state["mouse"]
            if probe_state["bump_mouse_once"] and m == 40:
                # First post-settle probe advances mouse_down_count to simulate click-and-release during 0.35s quiet period
                probe_state["mouse"] = 41
                probe_state["bump_mouse_once"] = False
            return DeferredProbeResult(bundle_id="com.anysphere.sand", hwnd=200874, app_pid=47344, app_instances=1, key_down_count=10, mouse_down_count=m, key_count_available=True)

        def _deliver_1(txt: str, win: ForegroundWindow, **kw: Any) -> tuple[str, bool]:
            del win
            deliver_calls.append({"text": txt, **kw})
            if len(deliver_calls) >= 2:
                # Unblock early if a regression delivers item 2 prematurely before 2.50s
                seen_at_249.set()
            return "pasted", True

        def _on_pasted_locked_1(used_clip: bool) -> None:
            if used_clip:
                busy_until["t"] = mono["t"] + 2.5

        def _on_pasted_after_1(seq_id: int, _win: ForegroundWindow) -> None:
            if seq_id == 1:
                first_pasted.set()
            elif seq_id == 2:
                done_two.set()

        mb1 = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_probe_1,
            deliver_fn=_deliver_1,
            root_cancel_token=CancelToken(),
            clipboard_busy_until_fn=lambda: busy_until["t"],
            on_pasted_locked=_on_pasted_locked_1,
            on_pasted_after=_on_pasted_after_1,
            log_fn=logs_1.append,
            clock_fn=lambda: mono["t"],
            poll_interval_sec=0.01,
            settle_sec=0.0,
        )
        _install_busy_wait_probe(
            mb1,
            target_seq=2,
            check_t=102.49,
            on_busy_wait_entered=busy_wait_entered,
            on_rechecked_at_t=seen_at_249,
        )
        try:
            orig = self._grok_win()
            anchor = ("grokbot", "a1b2c3d4e5f6", self._UUID_A)
            ver = lambda _w, **_kw: True
            self.assertTrue(mb1.enqueue(origin_win=orig, text="first", seq_id=1, fallback_id=201, shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60, desktop_session_anchor=anchor, same_window_verifier=ver))
            self.assertTrue(mb1.enqueue(origin_win=orig, text="second", seq_id=2, fallback_id=202, shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60, force_same_slot=True, desktop_session_anchor=anchor, same_window_verifier=ver))
            probe_state["in_grok"] = True
            mb1.wake()
            self.assertTrue(first_pasted.wait(timeout=3.0))
            self.assertEqual(len(deliver_calls), 1)
            self.assertEqual(deliver_calls[0]["expected_mouse_down_count"], 41)
            self.assertEqual(deliver_calls[0]["desktop_session_anchor"], anchor)
            self.assertIs(deliver_calls[0]["same_window_verifier"], ver)
            # Wait until worker actually enters the 2.5s busy wait (end_ts=102.50 already latched) before advancing clock
            self.assertTrue(busy_wait_entered.wait(timeout=3.0))
            # At 2.49s (10ms before 2.50s busy boundary), item 2 MUST still NOT deliver
            with mb1._dp_lock:
                mono["t"] = 102.49
                mb1._dp_cv.notify_all()
            self.assertTrue(seen_at_249.wait(timeout=3.0))
            with mb1._dp_lock:
                self.assertFalse(done_two.is_set())
                self.assertEqual(len(deliver_calls), 1)
                # At 2.50s exact boundary, item 2 delivers
                mono["t"] = 102.50
                mb1._dp_cv.notify_all()
            self.assertTrue(done_two.wait(timeout=3.0))
            self.assertEqual([c["text"] for c in deliver_calls], ["first", "second"])
            self.assertEqual(mb1.pending_count(), 0)
        finally:
            mb1.close()

        # Part 1b (P1-4): Busy window updated in the gap right before acquiring _deliver_lock MUST defer without calling deliver_fn
        mono_race = {"t": 300.0}
        busy_race = {"t": 0.0}
        race_in_grok = {"v": False}
        race_injected = threading.Event()
        race_busy_wait_entered = threading.Event()
        race_seen_249 = threading.Event()
        race_delivered = threading.Event()
        race_deliver_calls: list[str] = []

        class _RaceInjectLock:
            def __init__(self) -> None:
                self._raw = threading.Lock()
                self._injected = False

            def acquire(self, blocking: bool = True) -> bool:
                ok = self._raw.acquire(blocking=blocking)
                if ok and not self._injected:
                    self._injected = True
                    # Simulate another clipboard delivery completing just before we acquired _deliver_lock
                    busy_race["t"] = mono_race["t"] + 2.5
                    race_injected.set()
                return ok

            def release(self) -> None:
                self._raw.release()

        race_lock = _RaceInjectLock()

        def _probe_race(_sid: int, **_kw: Any) -> DeferredProbeResult:
            if not race_in_grok["v"]:
                return DeferredProbeResult(bundle_id="com.apple.Safari", hwnd=0, app_pid=55, app_instances=0, key_down_count=1, mouse_down_count=1, key_count_available=True)
            return DeferredProbeResult(bundle_id="com.anysphere.sand", hwnd=200874, app_pid=47344, app_instances=1, key_down_count=1, mouse_down_count=1, key_count_available=True)

        def _deliver_race(txt: str, _win: ForegroundWindow, **_kw: Any) -> tuple[str, bool]:
            race_deliver_calls.append(txt)
            # Unblock wait probes early if a regression skips the post-lock busy recheck
            race_busy_wait_entered.set()
            race_seen_249.set()
            return "pasted", True

        mb_race = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=race_lock,  # type: ignore[arg-type]
            probe_fn=_probe_race,
            deliver_fn=_deliver_race,
            root_cancel_token=CancelToken(),
            clipboard_busy_until_fn=lambda: busy_race["t"],
            on_pasted_after=lambda _seq, _w: race_delivered.set(),
            clock_fn=lambda: mono_race["t"],
            poll_interval_sec=0.01,
            settle_sec=0.0,
        )
        _install_busy_wait_probe(
            mb_race,
            target_seq=101,
            check_t=302.49,
            on_busy_wait_entered=race_busy_wait_entered,
            on_rechecked_at_t=race_seen_249,
        )
        try:
            orig = self._grok_win()
            anchor = ("grokbot", "a1b2c3d4e5f6", self._UUID_A)
            self.assertTrue(
                mb_race.enqueue(
                    origin_win=orig, text="after_busy_race", seq_id=101, fallback_id=501,
                    shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60,
                    desktop_session_anchor=anchor, same_window_verifier=lambda _w: True,
                )
            )
            race_in_grok["v"] = True
            mb_race.wake()
            self.assertTrue(race_injected.wait(timeout=3.0))
            # Wait until post-lock check releases _deliver_lock and establishes the 2.5s busy wait
            self.assertTrue(race_busy_wait_entered.wait(timeout=3.0))
            self.assertEqual(race_deliver_calls, [])
            # Verify _deliver_lock was released before waiting
            self.assertTrue(race_lock._raw.acquire(blocking=False))
            race_lock._raw.release()
            # Post-lock check MUST NOT invoke deliver_fn at 2.49s
            with mb_race._dp_lock:
                mono_race["t"] = 302.49
                mb_race._dp_cv.notify_all()
            self.assertTrue(race_seen_249.wait(timeout=3.0))
            with mb_race._dp_lock:
                self.assertEqual(race_deliver_calls, [])
                # At 2.50s, delivery proceeds cleanly
                mono_race["t"] = 302.50
                mb_race._dp_cv.notify_all()
            self.assertTrue(race_delivered.wait(timeout=3.0))
            self.assertEqual(race_deliver_calls, ["after_busy_race"])
            self.assertEqual(mb_race.pending_count(), 0)
        finally:
            mb_race.close()

        # Part 2: session_conflict permanently revokes ENTIRE Grok Bot slot (only_key) without touching unrelated Ghostty slot
        logs_2: list[str] = []
        disarmed_all = threading.Event()
        phase2 = {"in_grok": False}

        def _probe_2(_sid: int, **_kw: Any) -> DeferredProbeResult:
            if not phase2["in_grok"]:
                return DeferredProbeResult(bundle_id="com.apple.Safari", hwnd=999, app_pid=55, app_instances=0, key_down_count=1, mouse_down_count=1, key_count_available=True)
            return DeferredProbeResult(bundle_id="com.anysphere.sand", hwnd=200874, app_pid=47344, app_instances=1, key_down_count=1, mouse_down_count=1, key_count_available=True)

        def _deliver_2(_txt: str, _win: ForegroundWindow, *, on_detail=None, **_kw: Any) -> tuple[str, bool]:
            if on_detail:
                on_detail("session_conflict")
            return "aborted", False

        def _log_2(msg: str) -> None:
            logs_2.append(msg)
            if "seq=22, reason=session_conflict" in msg:
                disarmed_all.set()

        mb2 = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_probe_2,
            deliver_fn=_deliver_2,
            root_cancel_token=CancelToken(),
            log_fn=_log_2,
            poll_interval_sec=0.01,
            settle_sec=0.0,
        )
        try:
            orig = self._grok_win()
            anchor = ("grokbot", "a1b2c3d4e5f6", self._UUID_A)
            ver = lambda _w, **_kw: False
            gh = _ghostty_win()
            self.assertTrue(mb2.enqueue(origin_win=gh, text="keep_gh", seq_id=20, fallback_id=300, shim_instance_id=1, timeout_sec=60))
            self.assertTrue(mb2.enqueue(origin_win=orig, text="gb1", seq_id=21, fallback_id=301, shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60, desktop_session_anchor=anchor, same_window_verifier=ver))
            self.assertTrue(mb2.enqueue(origin_win=orig, text="gb2", seq_id=22, fallback_id=302, shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60, force_same_slot=True, desktop_session_anchor=anchor, same_window_verifier=ver))
            phase2["in_grok"] = True
            mb2.wake()
            self.assertTrue(disarmed_all.wait(timeout=3.0))
            # Both Grok Bot items revoked immediately; Ghostty slot untouched!
            self.assertEqual(mb2.pending_count(), 1)
            self.assertTrue(mb2.has_live_items(macos_deferred_target_key(gh)))
            self.assertIn("deferred_paste disarmed (seq=21, reason=aborted, detail=session_conflict)", logs_2)
            self.assertIn("deferred_paste disarmed (seq=22, reason=session_conflict)", logs_2)
        finally:
            mb2.close()

        # Part 3: unrestorable_snapshot -> 5s retry_backoff on mac_slots_snap:
        # (a) staying in Grok Bot during 5s cooldown does NOT re-call deliver_fn, and full 5s auto-retries;
        # (b) leaving Grok Bot clears backoff immediately without waiting 5s.
        mono3 = {"t": 200.0}
        phase3 = {"where": "away", "deliver_n": 0, "fail_remaining": 2, "probes_at_20499": 0, "away_after_backoff": 0}
        first_backoff = threading.Event()
        second_backoff = threading.Event()
        seen_cooldown_stay = threading.Event()
        second_pasted = threading.Event()
        third_pasted = threading.Event()
        left_processed = threading.Event()
        logs_3: list[str] = []

        def _probe_3(_sid: int, **_kw: Any) -> DeferredProbeResult:
            if phase3["where"] == "away":
                if second_backoff.is_set():
                    phase3["away_after_backoff"] += 1
                    if phase3["away_after_backoff"] >= 2:
                        left_processed.set()
                return DeferredProbeResult(bundle_id="com.apple.Safari", hwnd=999, app_pid=55, app_instances=0, key_down_count=1, mouse_down_count=1, key_count_available=True)
            if first_backoff.is_set() and mono3["t"] == 204.99:
                phase3["probes_at_20499"] += 1
                if phase3["probes_at_20499"] >= 3:
                    seen_cooldown_stay.set()
            return DeferredProbeResult(bundle_id="com.anysphere.sand", hwnd=200874, app_pid=47344, app_instances=1, key_down_count=1, mouse_down_count=1, key_count_available=True)

        def _deliver_3(txt: str, _win: ForegroundWindow, *, on_detail=None, **_kw: Any) -> tuple[str, bool]:
            phase3["deliver_n"] += 1
            if txt == "stay_cooldown" and phase3["deliver_n"] == 1:
                if on_detail:
                    on_detail("unrestorable_snapshot")
                return "retry_backoff", False
            if txt == "leave_clears" and phase3["deliver_n"] == 3:
                if on_detail:
                    on_detail("unrestorable_snapshot")
                return "retry_backoff", False
            return "pasted", True

        def _log_3(msg: str) -> None:
            logs_3.append(msg)
            if "seq=30" in msg and "detail=unrestorable_snapshot" in msg:
                first_backoff.set()
            if "seq=30" in msg and "deferred_paste delivered" in msg:
                second_pasted.set()
            if "seq=31" in msg and "detail=unrestorable_snapshot" in msg:
                second_backoff.set()
            if "seq=31" in msg and "deferred_paste delivered" in msg:
                third_pasted.set()

        mb3 = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=threading.Lock(),
            probe_fn=_probe_3,
            deliver_fn=_deliver_3,
            root_cancel_token=CancelToken(),
            log_fn=_log_3,
            clock_fn=lambda: mono3["t"],
            poll_interval_sec=0.01,
            settle_sec=0.0,
            send_input_backoff_sec=5.0,
        )
        try:
            orig = self._grok_win()
            anchor = ("grokbot", "a1b2c3d4e5f6", self._UUID_A)
            key = macos_deferred_target_key(orig, desktop_session_anchor=anchor)
            assert key is not None
            self.assertTrue(mb3.enqueue(origin_win=orig, text="stay_cooldown", seq_id=30, fallback_id=401, shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60, desktop_session_anchor=anchor, same_window_verifier=lambda _w: True))
            phase3["where"] = "grok"
            mb3.wake()
            self.assertTrue(first_backoff.wait(timeout=3.0))
            with mb3._dp_lock:
                self.assertAlmostEqual(mb3._slots[key].backoff_until, 205.0, places=3)
            # (a) Staying in Grok Bot at t=204.99 MUST NOT re-invoke deliver_fn
            mono3["t"] = 204.99
            mb3.wake()
            self.assertTrue(seen_cooldown_stay.wait(timeout=3.0))
            self.assertEqual(phase3["deliver_n"], 1)
            # Reaching t=205.00 while STILL in Grok Bot automatically retries & delivers
            mono3["t"] = 205.00
            mb3.wake()
            self.assertTrue(second_pasted.wait(timeout=3.0))
            self.assertEqual(phase3["deliver_n"], 2)

            # (b) Second item hits backoff -> leaving Grok Bot clears backoff immediately without waiting 5s!
            phase3["where"] = "away"
            self.assertTrue(mb3.enqueue(origin_win=orig, text="leave_clears", seq_id=31, fallback_id=402, shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60, desktop_session_anchor=anchor, same_window_verifier=lambda _w: True))
            phase3["where"] = "grok"
            mb3.wake()
            self.assertTrue(second_backoff.wait(timeout=3.0))
            with mb3._dp_lock:
                self.assertAlmostEqual(mb3._slots[key].backoff_until, 210.0, places=3)
            phase3["where"] = "away"
            mb3.wake()
            self.assertTrue(left_processed.wait(timeout=3.0))
            with mb3._dp_lock:
                self.assertEqual(mb3._slots[key].backoff_until, 0.0)
            phase3["where"] = "grok"
            mb3.wake()
            self.assertTrue(third_pasted.wait(timeout=3.0))
            self.assertEqual(phase3["deliver_n"], 4)
        finally:
            mb3.close()

    def test_p0_1_terminal_channels_keep_single_item_session_conflict_semantics(self) -> None:
        # Regression (Astra P0-1/P1-R2-2 + Neon P1-1): Ghostty & tmux slots MUST NOT whole-slot revoke on
        # session_conflict; cover BOTH exact same-key pairs (no rekey — fails on 4bb8675!) and 8-hex -> UUIDv4
        # compatible rekey pairs. After head item aborts with transient session_conflict, 2nd item MUST remain
        # queued and deliver once the session recovers.
        uuid_full = "11223344-5566-4777-8888-999900001111"
        for label, expect_same_key, make_wins, target_bundle, target_hwnd in (
            (
                "ghostty_same_key",
                True,
                lambda: (
                    _ghostty_win(hwnd=101, title=f"claude [#{uuid_full}]", surface_id="surf-1"),
                    _ghostty_win(hwnd=101, title=f"claude [#{uuid_full}]", surface_id="surf-1"),
                ),
                "com.mitchellh.ghostty",
                101,
            ),
            (
                "tmux_same_key",
                True,
                lambda: (
                    _terminal_tmux_win(hwnd=202, title=f"claude [#{uuid_full}]", tmux_socket="/tmp/tmux-1000/default", tmux_pane="%1"),
                    _terminal_tmux_win(hwnd=202, title=f"claude [#{uuid_full}]", tmux_socket="/tmp/tmux-1000/default", tmux_pane="%1"),
                ),
                "com.apple.Terminal",
                202,
            ),
            (
                "ghostty_rekey",
                False,
                lambda: (
                    _ghostty_win(hwnd=101, title="claude [#11223344]", surface_id="surf-1"),
                    _ghostty_win(hwnd=101, title=f"claude [#{uuid_full}]", surface_id="surf-1"),
                ),
                "com.mitchellh.ghostty",
                101,
            ),
            (
                "tmux_rekey",
                False,
                lambda: (
                    _terminal_tmux_win(hwnd=202, title="claude [#11223344]", tmux_socket="/tmp/tmux-1000/default", tmux_pane="%1"),
                    _terminal_tmux_win(hwnd=202, title=f"claude [#{uuid_full}]", tmux_socket="/tmp/tmux-1000/default", tmux_pane="%1"),
                ),
                "com.apple.Terminal",
                202,
            ),
        ):
            with self.subTest(channel=label):
                win1, win2 = make_wins()
                phase = {"returned": False, "first_conflict_done": False}
                first_disarmed = threading.Event()
                second_pasted = threading.Event()
                delivered: list[str] = []
                logs: list[str] = []

                def _probe(_sid: int, _b=target_bundle, _h=target_hwnd, _ph=phase, **_kw: Any) -> DeferredProbeResult:
                    if not _ph["returned"]:
                        return DeferredProbeResult(bundle_id="com.apple.Safari", hwnd=999, app_pid=55, app_instances=0, key_down_count=1, key_count_available=True)
                    return DeferredProbeResult(bundle_id=_b, hwnd=_h, app_pid=88, app_instances=1, title=f"claude [#{uuid_full}]", key_down_count=1, key_count_available=True)

                def _deliver(txt: str, _win: ForegroundWindow, *, on_detail=None, _ph=phase, _d=delivered, **_kw: Any) -> tuple[str, bool]:
                    if not _ph["first_conflict_done"]:
                        _ph["first_conflict_done"] = True
                        # Park away after head conflict so test deterministically verifies tail survival before recovery
                        _ph["returned"] = False
                        if on_detail:
                            on_detail("session_conflict")
                        return "aborted", False
                    _d.append(txt)
                    return "pasted", False

                def _log(msg: str, _logs=logs, _fd=first_disarmed) -> None:
                    _logs.append(msg)
                    if "seq=1, reason=aborted, detail=session_conflict" in msg:
                        _fd.set()

                mb = PendingDeliveryMailbox(
                    platform_kind="macos",
                    deliver_lock=threading.Lock(),
                    probe_fn=_probe,
                    deliver_fn=_deliver,
                    root_cancel_token=CancelToken(),
                    on_pasted_after=lambda seq_id, _w, _sp=second_pasted: _sp.set() if seq_id == 2 else None,
                    log_fn=_log,
                    poll_interval_sec=0.01,
                    settle_sec=0.0,
                )
                try:
                    k1 = mb.resolve_target_key(win1)
                    k2 = mb.resolve_target_key(win2)
                    self.assertIsNotNone(k1)
                    self.assertIsNotNone(k2)
                    if expect_same_key:
                        self.assertEqual(k1, k2)
                    else:
                        self.assertNotEqual(k1, k2)
                    self.assertTrue(mb.enqueue(origin_win=win1, text="term_first", seq_id=1, fallback_id=101, shim_instance_id=1, timeout_sec=60))
                    self.assertTrue(mb.enqueue(origin_win=win2, text="term_second", seq_id=2, fallback_id=102, shim_instance_id=1, force_same_slot=True, timeout_sec=60))
                    self.assertEqual(mb.pending_count(), 2)
                    phase["returned"] = True
                    mb.wake()
                    self.assertTrue(first_disarmed.wait(timeout=3.0))
                    # After head session_conflict completes, tail item MUST remain alive in slot (fails on 4bb8675!)
                    self.assertEqual(mb.pending_count(), 1)
                    assert k2 is not None
                    self.assertTrue(mb.has_live_items(k2))
                    # Recover session -> 2nd item delivers automatically and mailbox drains cleanly
                    phase["returned"] = True
                    mb.wake()
                    self.assertTrue(second_pasted.wait(timeout=3.0))
                    self.assertEqual(delivered, ["term_second"])
                    self.assertEqual(mb.pending_count(), 0)
                    self.assertNotIn("deferred_paste disarmed (seq=2, reason=session_conflict)", logs)
                finally:
                    mb.close()

    def test_p1_2_macos_clipboard_whole_slot_revoke_concurrent_enqueue_and_head_cancel(self) -> None:
        orig = self._grok_win()
        anchor = ("grokbot", "a1b2c3d4e5f6", self._UUID_A)
        ver = lambda _w, **_kw: True

        # Scenario A: Concurrent utterance waiting on _deliver_lock (like daemon._deliver_for_utterance)
        # MUST observe seq=1 & seq=2 ALREADY revoked BEFORE _deliver_lock is released, so new seq=3 survives intact!
        deliver_lock = threading.Lock()
        phase_a = {"in_grok": False}
        in_deliver = threading.Event()
        release_deliver = threading.Event()
        old_tail_disarmed = threading.Event()
        logs_a: list[str] = []

        def _probe_a(_sid: int, **_kw: Any) -> DeferredProbeResult:
            if not phase_a["in_grok"]:
                return DeferredProbeResult(bundle_id="com.apple.Safari", hwnd=0, app_pid=55, app_instances=0, key_down_count=1, mouse_down_count=1, key_count_available=True)
            return DeferredProbeResult(bundle_id="com.anysphere.sand", hwnd=200874, app_pid=47344, app_instances=1, key_down_count=1, mouse_down_count=1, key_count_available=True)

        def _deliver_a(txt: str, _win: ForegroundWindow, *, on_detail=None, **_kw: Any) -> tuple[str, bool]:
            if txt == "old1":
                in_deliver.set()
                release_deliver.wait(timeout=3.0)
                if on_detail:
                    on_detail("session_conflict")
                return "aborted", False
            return "pasted", True

        def _log_a(msg: str) -> None:
            logs_a.append(msg)
            if "seq=2, reason=session_conflict" in msg:
                old_tail_disarmed.set()

        mb_a = PendingDeliveryMailbox(
            platform_kind="macos",
            deliver_lock=deliver_lock,
            probe_fn=_probe_a,
            deliver_fn=_deliver_a,
            root_cancel_token=CancelToken(),
            log_fn=_log_a,
            poll_interval_sec=0.01,
            settle_sec=0.0,
        )
        try:
            self.assertTrue(mb_a.enqueue(origin_win=orig, text="old1", seq_id=1, fallback_id=101, shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60, desktop_session_anchor=anchor, same_window_verifier=ver))
            self.assertTrue(mb_a.enqueue(origin_win=orig, text="old2", seq_id=2, fallback_id=102, shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60, force_same_slot=True, desktop_session_anchor=anchor, same_window_verifier=ver))
            phase_a["in_grok"] = True
            mb_a.wake()
            self.assertTrue(in_deliver.wait(timeout=3.0))

            # Spawn concurrent utterance thread blocked on deliver_lock (mirroring daemon._deliver_for_utterance)
            key = macos_deferred_target_key(orig, desktop_session_anchor=anchor)
            assert key is not None
            concurrent_obs: dict[str, Any] = {}
            t_entered = threading.Event()

            def _concurrent_new_utterance() -> None:
                t_entered.set()
                with deliver_lock:
                    # Must ALREADY see old slot cleared before lock release!
                    concurrent_obs["had_live_before"] = mb_a.has_live_items(key)
                    phase_a["in_grok"] = False
                    concurrent_obs["enqueued"] = mb_a.enqueue(
                        origin_win=orig, text="fresh3", seq_id=3, fallback_id=103,
                        shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60,
                        desktop_session_anchor=anchor, same_window_verifier=ver,
                    )

            th = threading.Thread(target=_concurrent_new_utterance, daemon=True)
            th.start()
            self.assertTrue(t_entered.wait(timeout=2.0))
            release_deliver.set()
            th.join(timeout=3.0)
            self.assertFalse(th.is_alive())
            # Wait for worker's unlocked post-finally log emission before asserting on logs_a
            self.assertTrue(old_tail_disarmed.wait(timeout=3.0))
            self.assertFalse(concurrent_obs["had_live_before"])
            self.assertTrue(concurrent_obs["enqueued"])
            # New seq=3 MUST remain armed and untouched by old1's conflict!
            self.assertEqual(mb_a.pending_count(), 1)
            self.assertTrue(mb_a.has_live_items(key))
            self.assertNotIn("deferred_paste disarmed (seq=3, reason=session_conflict)", logs_a)
            self.assertIn("deferred_paste disarmed (seq=2, reason=session_conflict)", logs_a)
        finally:
            release_deliver.set()
            mb_a.close()

        # Scenario B: Head-only cancel (cancel_matching / consumed fallback) during verification that
        # returns confirmed session_conflict or multi_instance MUST STILL revoke stale tail item seq=2!
        for detail_code, cancel_kind in (("session_conflict", "manual"), ("multi_instance", "consumed")):
            with self.subTest(detail=detail_code, cancel=cancel_kind):
                phase_b = {"in_grok": False}
                in_del_b = threading.Event()
                rel_del_b = threading.Event()
                tail_disarmed = threading.Event()
                logs_b: list[str] = []

                def _probe_b(_sid: int, _pb=phase_b, **_kw: Any) -> DeferredProbeResult:
                    if not _pb["in_grok"]:
                        return DeferredProbeResult(bundle_id="com.apple.Safari", hwnd=0, app_pid=55, app_instances=0, key_down_count=1, mouse_down_count=1, key_count_available=True)
                    return DeferredProbeResult(bundle_id="com.anysphere.sand", hwnd=200874, app_pid=47344, app_instances=1, key_down_count=1, mouse_down_count=1, key_count_available=True)

                def _deliver_b(_txt: str, _win: ForegroundWindow, *, on_detail=None, _id=in_del_b, _rd=rel_del_b, _dc=detail_code, **_kw: Any) -> tuple[str, bool]:
                    _id.set()
                    _rd.wait(timeout=3.0)
                    if on_detail:
                        on_detail(_dc)
                    return "aborted", False

                def _log_b(msg: str, _lb=logs_b, _td=tail_disarmed, _dc=detail_code) -> None:
                    _lb.append(msg)
                    if f"seq=2, reason={_dc}" in msg:
                        _td.set()

                mb_b = PendingDeliveryMailbox(
                    platform_kind="macos",
                    deliver_lock=threading.Lock(),
                    probe_fn=_probe_b,
                    deliver_fn=_deliver_b,
                    root_cancel_token=CancelToken(),
                    log_fn=_log_b,
                    poll_interval_sec=0.01,
                    settle_sec=0.0,
                )
                try:
                    self.assertTrue(mb_b.enqueue(origin_win=orig, text="head1", seq_id=1, fallback_id=201, shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60, desktop_session_anchor=anchor, same_window_verifier=ver))
                    self.assertTrue(mb_b.enqueue(origin_win=orig, text="tail2", seq_id=2, fallback_id=202, shim_instance_id=1, origin_shim_instance_id=1, timeout_sec=60, force_same_slot=True, desktop_session_anchor=anchor, same_window_verifier=ver))
                    phase_b["in_grok"] = True
                    mb_b.wake()
                    self.assertTrue(in_del_b.wait(timeout=3.0))
                    # Cancel ONLY head item seq=1 while verification is in flight
                    if cancel_kind == "manual":
                        self.assertTrue(mb_b.cancel_matching(seq_id=1))
                    else:
                        mb_b.note_consumed_fallback_ids((201,), shim_instance_id=1)
                    rel_del_b.set()
                    self.assertTrue(tail_disarmed.wait(timeout=3.0))
                    self.assertEqual(mb_b.pending_count(), 0)
                    self.assertIn(f"deferred_paste disarmed (seq=2, reason={detail_code})", logs_b)
                finally:
                    rel_del_b.set()
                    mb_b.close()

    def test_daemon_unarmed_hud_copy_and_sparse_diag_deferred_armed(self) -> None:
        from agent_voice_input.control_ipc import read_diag_history

        self.assertEqual(format_copied_hud_text("deferred_unarmed", "zh"), "✓ 已复制(请手动粘贴)")
        self.assertEqual(format_copied_hud_text("deferred_unarmed", "en"), "✓ Copied (paste manually)")

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            cfg = Config(delivery=DeliveryConfig(deferred_paste_timeout_sec=60))
            cfg.ui.language = "zh"
            cfg.refiner.provider = "off"
            plat = _FakeMacPlatformForDaemon(
                deliver_outcome=PasteOutcome(
                    False, True, "focus_changed", "Safari", clipboard_seq=555, shim_instance_id=4,
                )
            )
            plat.probe_state = DeferredProbeResult(
                bundle_id="com.apple.Safari", hwnd=999, app_pid=99, app_instances=1,
                key_down_count=5, mouse_down_count=2, key_count_available=True,
            )
            d = VoiceInputDaemon(
                cfg,
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_DummyAsr(),
                refiner=NoopRefiner(),
            )
            try:
                orig = self._grok_win()
                st = _Stage1State(t_total0=time.monotonic(), queue_wait_ms=0, win=orig)
                # timeout > 0 + focus_changed + unarmed -> manual paste prompt
                self.assertEqual(
                    d._format_commit_hud_text(st, {"paste_reason": "focus_changed"}, "copied", deferred_armed=False),
                    "✓ 已复制(请手动粘贴)",
                )
                d.cfg.ui.language = "en"
                self.assertEqual(
                    d._format_commit_hud_text(st, {"paste_reason": "focus_changed"}, "copied", deferred_armed=False),
                    "✓ Copied (paste manually)",
                )
                # timeout == 0 preserves legacy default ("")
                d.cfg.delivery.deferred_paste_timeout_sec = 0
                self.assertEqual(
                    d._format_commit_hud_text(st, {"paste_reason": "focus_changed"}, "copied", deferred_armed=False),
                    "",
                )
                d.cfg.delivery.deferred_paste_timeout_sec = 60
                d.cfg.ui.language = "zh"

                # Armed Grok Bot writes sparse "deferred_armed": True to diag.jsonl; unselected omits it
                ver_bound = lambda _w, **_kw: True
                setattr(ver_bound, "_deferred_session_anchor", ("grokbot", "a1b2c3d4e5f6", self._UUID_A))
                t_armed = _QueuedUtterance(seq_id=1, raw_wav=b"", audio_source="mic", origin_win=orig, origin_shim_instance_id=4)
                out1 = d._deliver_for_utterance(t_armed, "hello grok", orig, same_window_verifier=ver_bound)
                self.assertEqual(out1.reason, "focus_changed")
                self.assertTrue(t_armed.deferred_armed)
                d._publish_utterance_outcome(
                    t_armed,
                    st,
                    ({"seq_id": 1, "ok": True, "pasted": False, "clipboard": True, "paste_reason": "focus_changed"}, "copied", 5000, ""),
                )

                t_unarmed = _QueuedUtterance(seq_id=2, raw_wav=b"", audio_source="mic", origin_win=orig, origin_shim_instance_id=4)
                out2 = d._deliver_for_utterance(t_unarmed, "unselected grok", orig, same_window_verifier=lambda _w: True)
                self.assertEqual(out2.reason, "focus_changed")
                self.assertFalse(t_unarmed.deferred_armed)
                d._publish_utterance_outcome(
                    t_unarmed,
                    st,
                    ({"seq_id": 2, "ok": True, "pasted": False, "clipboard": True, "paste_reason": "focus_changed"}, "copied", 5000, ""),
                )

                recs = read_diag_history(rt, limit=10)
                by_seq = {r["seq_id"]: r for r in recs}
                self.assertIs(by_seq[1].get("deferred_armed"), True)
                self.assertNotIn("deferred_armed", by_seq[2])
            finally:
                d.close()


if __name__ == "__main__":
    unittest.main()
