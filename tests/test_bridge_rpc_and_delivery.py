"""Deterministic tests for Phase 1B-1: _shim_rpc core, WSL/macOS focus & delivery safety."""
from __future__ import annotations

import inspect
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from agent_voice_input import platform_macos as mac_mod
from agent_voice_input import platform_wsl as wsl_mod
from agent_voice_input._tmux import TmuxBufferDeliveryResult, TmuxClientInfo, TmuxPaneInfo, TmuxServerSnapshot
from agent_voice_input.cancel import CancelToken, OperationCancelled, deadline_after
from agent_voice_input.config import AudioConfig, Config, HotkeyConfig
from agent_voice_input.platform_common import ForegroundWindow, JsonlShimMixin
from agent_voice_input.platform_macos import MAC_SHIM_DIR, MacOSPlatform
from agent_voice_input.platform_wsl import WslPlatform


class _TestShimBridge(JsonlShimMixin):
    _shim_graceful = False
    _shim_ready_timeout = 5.0
    _shim_label = "test_shim"

    def __init__(self, cmd_factory, *, graceful: bool = False) -> None:
        self.cfg = Config()
        self.env = {}
        self._shim_graceful = graceful
        self._cmd_factory = cmd_factory
        self._init_shim_bridge()

    def _build_shim_cmd(self, *, stop_evt: object = None) -> list[str] | None:
        return self._cmd_factory()


class TestShimRpcAndEnsureShim(unittest.TestCase):
    def test_shim_rpc_default_allow_retry_false_and_eof_does_not_retry(self) -> None:
        sig = inspect.signature(JsonlShimMixin._shim_rpc)
        self.assertIs(sig.parameters["allow_retry"].default, False)

        spawns = [0]
        eof_script = (
            "import json, sys\n"
            "sys.stdout.write(json.dumps({'event': 'ready'}) + '\\n'); sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    if raw.strip():\n"
            "        sys.exit(0)\n"
        )

        def _factory() -> list[str]:
            spawns[0] += 1
            return [sys.executable, "-u", "-c", eof_script]

        bridge = _TestShimBridge(_factory, graceful=False)
        try:
            with self.assertRaises(RuntimeError) as cm:
                bridge._shim_rpc({"cmd": "ping"}, timeout_sec=1.5)
            self.assertIn("shim_eof", str(cm.exception))
            self.assertEqual(spawns[0], 1, "default allow_retry=False must not retry on shim_eof")
        finally:
            bridge.close()

    def test_shim_rpc_explicit_allow_retry_retries_eof_only_within_budget_never_queue_empty(self) -> None:
        spawns = [0]
        eof_then_ok_script = (
            "import json, sys, time\n"
            "gen = int(sys.argv[1])\n"
            "sys.stdout.write(json.dumps({'event': 'ready'}) + '\\n'); sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    raw = raw.strip()\n"
            "    if not raw: continue\n"
            "    msg = json.loads(raw)\n"
            "    if gen == 1 and msg.get('cmd') == 'eof_once':\n"
            "        sys.exit(0)\n"
            "    if msg.get('cmd') == 'slow_hang':\n"
            "        time.sleep(2.0)\n"
            "    sys.stdout.write(json.dumps({'type': 'reply', 'reply': msg.get('cmd'), 'seq_id': msg.get('seq_id'), 'ok': True, 'gen': gen}) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )

        def _factory() -> list[str]:
            spawns[0] += 1
            return [sys.executable, "-u", "-c", eof_then_ok_script, str(spawns[0])]

        bridge = _TestShimBridge(_factory, graceful=False)
        try:
            # Explicit allow_retry=True recovers from shim_eof within remaining budget.
            res = bridge._shim_rpc({"cmd": "eof_once"}, timeout_sec=3.0, allow_retry=True)
            self.assertIsNotNone(res)
            self.assertEqual(res.get("gen"), 2)
            self.assertEqual(spawns[0], 2)

            # Explicit allow_retry=True on reply timeout (queue.Empty) MUST NOT resend or double budget.
            t0 = time.monotonic()
            with self.assertRaises(queue.Empty):
                bridge._shim_rpc({"cmd": "slow_hang"}, timeout_sec=0.15, allow_retry=True)
            dt = time.monotonic() - t0
            self.assertLess(dt, 1.2, f"queue.Empty must not retry or double timeout ({dt:.3f}s)")
            self.assertEqual(spawns[0], 2)
        finally:
            bridge.close()

    def test_ensure_shim_hot_path_with_deadline_fast_fails_without_blocking_cold_start(self) -> None:
        release_build = threading.Event()
        entered_build = threading.Event()
        ok_script = (
            "import json, sys\n"
            "sys.stdout.write(json.dumps({'event': 'ready'}) + '\\n'); sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    raw = raw.strip()\n"
            "    if not raw: continue\n"
            "    msg = json.loads(raw)\n"
            "    if msg.get('cmd') == 'quit': break\n"
            "    sys.stdout.write(json.dumps({'type': 'reply', 'reply': msg.get('cmd'), 'seq_id': msg.get('seq_id'), 'ok': True}) + '\\n')\n"
            "    sys.stdout.flush()\n"
        )

        def _slow_factory() -> list[str]:
            entered_build.set()
            release_build.wait(timeout=15.0)
            return [sys.executable, "-u", "-c", ok_script]

        bridge = _TestShimBridge(_slow_factory, graceful=True)
        bridge._shim_ready_timeout = 15.0
        try:
            t0 = time.monotonic()
            res_cold = bridge._shim_rpc({"cmd": "ping"}, timeout_sec=0.12)
            dt = time.monotonic() - t0
            self.assertIsNone(res_cold)
            self.assertLess(dt, 1.5, f"hot-path _ensure_shim must fast-fail at deadline ({dt:.3f}s)")
            self.assertTrue(entered_build.wait(timeout=10.0), "background ensure must have started")

            # Once cold build finishes in background, subsequent hot-path RPC hits the ready shim.
            release_build.set()
            res_warm = bridge._shim_rpc({"cmd": "ping"}, timeout_sec=15.0)
            self.assertIsNotNone(res_warm)
            self.assertTrue(res_warm.get("ok"))
        finally:
            release_build.set()
            bridge.close()

    def test_shim_rpc_cancel_token_wakes_pending_reply_and_ensure_wait_immediately(self) -> None:
        hang_script = (
            "import json, sys, time\n"
            "sys.stdout.write(json.dumps({'event': 'ready'}) + '\\n'); sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    raw = raw.strip()\n"
            "    if not raw: continue\n"
            "    msg = json.loads(raw)\n"
            "    if msg.get('cmd') == 'quit': break\n"
            "    if msg.get('cmd') == 'hang':\n"
            "        time.sleep(10.0)\n"
        )
        bridge = _TestShimBridge(lambda: [sys.executable, "-u", "-c", hang_script], graceful=True)
        try:
            self.assertTrue(bridge._ensure_shim())
            tok = CancelToken()
            obs_stop = threading.Event()
            obs_fired = threading.Event()

            def _cancel_when_pending() -> None:
                dl = time.monotonic() + 5.0
                while not obs_stop.is_set() and time.monotonic() < dl:
                    with bridge._shim_lock:
                        has_pending = bool(bridge._pending)
                    if has_pending:
                        obs_fired.set()
                        tok.cancel("user_stop")
                        return
                    time.sleep(0.005)

            obs_th = threading.Thread(target=_cancel_when_pending, daemon=True)
            obs_th.start()
            t0 = time.monotonic()
            try:
                with self.assertRaises(OperationCancelled) as cm:
                    bridge._shim_rpc({"cmd": "hang"}, timeout_sec=5.0, cancel_token=tok)
                dt = time.monotonic() - t0
                self.assertTrue(obs_fired.is_set(), "cancel thread did not observe pending RPC")
                self.assertEqual(cm.exception.reason, "user_stop")
                self.assertLess(dt, 1.5, f"cancel_token must wake pending RPC promptly ({dt:.3f}s)")
                with bridge._shim_lock:
                    self.assertEqual(bridge._pending, {})
            finally:
                obs_stop.set()
                obs_th.join(timeout=2.0)
        finally:
            bridge.close()

        # Also wake _ensure_shim waiting on a slow cold start.
        entered_build = threading.Event()
        release_build = threading.Event()

        def _blocked_cold_cmd() -> list[str]:
            entered_build.set()
            release_build.wait(timeout=5.0)
            return [sys.executable, "-u", "-c", hang_script]

        bridge2 = _TestShimBridge(_blocked_cold_cmd, graceful=True)
        try:
            tok2 = CancelToken()

            def _cancel_cold() -> None:
                if entered_build.wait(timeout=5.0):
                    tok2.cancel("abort_cold")

            obs_th2 = threading.Thread(target=_cancel_cold, daemon=True)
            obs_th2.start()
            t0 = time.monotonic()
            try:
                with self.assertRaises(OperationCancelled) as cm2:
                    bridge2._shim_rpc({"cmd": "ping"}, timeout_sec=5.0, cancel_token=tok2)
                dt2 = time.monotonic() - t0
                self.assertEqual(cm2.exception.reason, "abort_cold")
                self.assertLess(dt2, 1.5, f"cancel_token must wake _ensure_shim wait promptly ({dt2:.3f}s)")
            finally:
                entered_build.set()
                obs_th2.join(timeout=2.0)
        finally:
            release_build.set()
            bridge2.close()


class TestWslFocusPttBeepAndDrain(unittest.TestCase):
    def test_wsl_fg_window_never_calls_probe_wsl_host_and_marks_origin_drifted(self) -> None:
        plat = WslPlatform(Config(), env={})
        with mock.patch.object(
            wsl_mod,
            "probe_wsl_host",
            side_effect=AssertionError("hot path get_foreground_window must NEVER call 180s probe_wsl_host"),
        ):
            # 1) No managed shim -> origin_drifted=True
            fg_unmanaged = plat.get_foreground_window()
            self.assertTrue(fg_unmanaged.origin_drifted)

            # 2) Managed shim RPC timeout / error / empty reply -> origin_drifted=True & allow_retry=False
            plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
            seen_retries: list[bool] = []

            def _rpc_timeout(
                payload: dict[str, object],
                timeout_sec: float = 3.0,
                *,
                allow_retry: bool = True,
                deadline: float | None = None,
                cancel_token: object = None,
            ):
                del payload, timeout_sec, deadline, cancel_token
                seen_retries.append(allow_retry)
                raise queue.Empty()

            plat._shim_rpc = _rpc_timeout  # type: ignore[method-assign]
            fg_to = plat.get_foreground_window()
            self.assertTrue(fg_to.origin_drifted)
            self.assertEqual(seen_retries, [False])

            plat._shim_rpc = lambda payload, timeout_sec=3.0, *, allow_retry=True, deadline=None, cancel_token=None: {  # type: ignore[method-assign]
                "ok": True,
                "hwnd": 0,
                "process": "",
                "title": "",
            }
            fg_empty = plat.get_foreground_window()
            self.assertTrue(fg_empty.origin_drifted)

            # 3) Passing failed origin_window into deliver_text MUST force clipboard-only (never blind paste)
            paste_reqs: list[dict[str, object]] = []

            def _fake_paste_rpc(
                payload: dict[str, object],
                timeout_sec: float = 5.0,
                *,
                allow_retry: bool = False,
                deadline: float | None = None,
                raise_not_sent: bool = False,
            ):
                del timeout_sec, allow_retry, deadline, raise_not_sent
                paste_reqs.append(dict(payload))
                return {"ok": True, "pasted": False, "clipboard": True, "reason": "focus_changed", "fg_process": "WindowsTerminal"}

            plat._shim_rpc = _fake_paste_rpc  # type: ignore[method-assign]
            out_drifted = plat.deliver_text("防误贴", seq_id=1, origin_window=fg_to)
            self.assertFalse(out_drifted.pasted)
            self.assertTrue(out_drifted.clipboard)
            self.assertEqual(out_drifted.reason, "focus_changed")
            self.assertEqual(len(paste_reqs), 1)
            self.assertIs(paste_reqs[0].get("force_clipboard_only"), True)

            # 4) same_window_verifier when fg probe fails -> origin_drifted=True -> forced clipboard-only
            paste_reqs.clear()
            plat._shim_rpc = lambda payload, timeout_sec=3.0, *, allow_retry=False, deadline=None, cancel_token=None, raise_not_sent=False: (  # type: ignore[method-assign]
                (_ for _ in ()).throw(queue.Empty())
                if payload.get("cmd") == "fg_window"
                else (
                    paste_reqs.append(dict(payload)),
                    {"ok": True, "pasted": False, "clipboard": True, "reason": "focus_changed", "fg_process": "Code"},
                )[1]
            )
            out_ver_fail = plat.deliver_text(
                "复核失败仅复制",
                seq_id=2,
                origin_window=ForegroundWindow(101, "WindowsTerminal", "codex"),
                same_window_verifier=lambda _w: True,  # Even a permissive verifier must be blocked by origin_drifted
            )
            self.assertFalse(out_ver_fail.pasted)
            self.assertTrue(out_ver_fail.clipboard)
            self.assertEqual(len(paste_reqs), 1)
            self.assertIs(paste_reqs[0].get("force_clipboard_only"), True)

    def test_wsl_ptt_dual_mode_idle_short_window_and_active_long_hold(self) -> None:
        cfg_ptt = Config(
            hotkey=HotkeyConfig(trigger_mode="ptt"),
            audio=AudioConfig(max_duration_sec=600.0),
        )
        plat = WslPlatform(cfg_ptt, env={})

        class _AliveShim:
            def poll(self) -> None:
                return None

        plat._shim = _AliveShim()  # type: ignore[assignment]
        plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
        origin = ForegroundWindow(202, "WindowsTerminal", "codex")

        fake_now = [100.0]

        def _fake_sleep(sec: float, **_kw: object) -> None:
            fake_now[0] += max(0.0, float(sec))

        seen_ks_timeouts: list[float] = []
        paste_reqs: list[dict[str, object]] = []

        def _rpc_idle_stuck(
            payload: dict[str, object],
            timeout_sec: float = 5.0,
            *,
            allow_retry: bool = False,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ):
            del allow_retry, deadline, raise_not_sent
            if payload.get("cmd") == "key_state":
                seen_ks_timeouts.append(float(timeout_sec))
                return {"ok": True, "hotkey_held": True}
            paste_reqs.append(dict(payload))
            return {"ok": True, "pasted": False, "clipboard": True, "reason": "hotkey_held", "fg_process": "WindowsTerminal"}

        from agent_voice_input import platform_win_shim as win_shim_mod

        plat._shim_rpc = _rpc_idle_stuck  # type: ignore[method-assign]
        with (
            mock.patch.object(win_shim_mod.time, "monotonic", side_effect=lambda: fake_now[0]),
            mock.patch.object(win_shim_mod, "sleep_cooperative", side_effect=_fake_sleep),
        ):
            # Idle PTT (is_recording=False): must exit in ~5.0s, NEVER lock 602s!
            self.assertFalse(plat.is_recording)
            out_idle = plat.deliver_text("空闲不锁602s", seq_id=10, origin_window=origin)
            self.assertFalse(out_idle.pasted)
            self.assertTrue(out_idle.clipboard)
            self.assertEqual(out_idle.reason, "hotkey_held")
            elapsed_idle = fake_now[0] - 100.0
            self.assertGreaterEqual(elapsed_idle, 5.0)
            self.assertLess(elapsed_idle, 5.3)
            self.assertTrue(all(t <= 0.8 + 1e-6 for t in seen_ks_timeouts))
            self.assertTrue(any(t < 0.8 for t in seen_ks_timeouts), "key_state RPC must be trimmed to remaining window")

            # Active PTT recording (>8s) followed by release pastes cleanly!
            from agent_voice_input.platform_win_shim import _RecordingSession

            fake_now[0] = 300.0
            paste_reqs.clear()
            plat._winmm_gen = 1
            plat._rec_session = _RecordingSession(gen=1, mode="winmm")
            self.assertTrue(plat.is_recording)

            def _rpc_long_ptt(
                payload: dict[str, object],
                timeout_sec: float = 5.0,
                *,
                allow_retry: bool = False,
                deadline: float | None = None,
                raise_not_sent: bool = False,
            ):
                del timeout_sec, allow_retry, deadline, raise_not_sent
                if payload.get("cmd") == "key_state":
                    if fake_now[0] - 300.0 < 8.5:
                        plat._rec_session = _RecordingSession(gen=1, mode="winmm")
                        return {"ok": True, "hotkey_held": True}
                    plat._rec_session = None
                    return {"ok": True, "hotkey_held": (fake_now[0] - 300.0) < 9.0}
                paste_reqs.append(dict(payload))
                return {"ok": True, "pasted": True, "clipboard": True, "reason": "ok", "fg_process": "WindowsTerminal"}

            plat._shim_rpc = _rpc_long_ptt  # type: ignore[method-assign]
            out_long = plat.deliver_text("真PTT长按8.5秒后正常粘贴", seq_id=11, origin_window=origin)
            self.assertTrue(out_long.pasted)
            self.assertAlmostEqual(fake_now[0] - 300.0, 9.0, delta=0.15)
            self.assertEqual(len(paste_reqs), 1)
            self.assertFalse(bool(paste_reqs[0].get("force_clipboard_only")))

    def test_wsl_beep_is_async_non_blocking_and_drain_wakes_on_close(self) -> None:
        plat = WslPlatform(Config(audio=AudioConfig(beep=True, tail_drain_sec=3.0)), env={})
        plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
        enqueued: list[dict[str, object]] = []
        plat._shim_rpc = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("beep must not call blocking _shim_rpc"))  # type: ignore[method-assign]
        plat._enqueue_shim_async = lambda payload, **kw: (enqueued.append(dict(payload)), True)[1]  # type: ignore[method-assign]

        t0 = time.monotonic()
        plat.beep("start")
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertEqual(enqueued, [{"cmd": "beep", "kind": "start", "seq_id": 0}])

        # stop_recording drain wakes immediately when close_evt is set (does not sleep full 3.0s).
        from agent_voice_input.platform_win_shim import _RecordingSession

        plat._winmm_gen = 1
        plat._rec_session = _RecordingSession(gen=1, mode="winmm")
        real_close_evt = plat._close_evt
        drain_wait_entered = threading.Event()

        class _SignalingCloseEvent:
            def is_set(self) -> bool:
                return real_close_evt.is_set()

            def set(self) -> None:
                real_close_evt.set()

            def clear(self) -> None:
                real_close_evt.clear()

            def wait(self, timeout: float | None = None) -> bool:
                drain_wait_entered.set()
                return real_close_evt.wait(timeout=timeout)

        plat._close_evt = _SignalingCloseEvent()  # type: ignore[assignment]

        def _wake_on_drain() -> None:
            if drain_wait_entered.wait(timeout=3.0):
                real_close_evt.set()

        wake_th = threading.Thread(target=_wake_on_drain, daemon=True)
        wake_th.start()
        t_drain0 = time.monotonic()
        try:
            wav, src = plat.stop_recording(drain=True)
        finally:
            real_close_evt.set()
            wake_th.join(timeout=3.0)
            plat._close_evt = real_close_evt
        dt_drain = time.monotonic() - t_drain0
        self.assertTrue(drain_wait_entered.is_set())
        self.assertEqual((wav, src), (b"", "winmm"))
        self.assertLess(dt_drain, 1.5, f"drain must wake on _close_evt instead of sleeping 3.0s ({dt_drain:.3f}s)")


class TestMacOSPasteDeadlineTmuxAndNoTls(unittest.TestCase):
    def test_macos_paste_deadline_exceeded_persists_clipboard_without_losing_text(self) -> None:
        # Static guard: BridgeMain.swift pre-write deadline branches return paste_deadline_exceeded, not shim_paste_unconfirmed.
        bridge_src = (MAC_SHIM_DIR / "BridgeMain.swift").read_text(encoding="utf-8")
        self.assertNotIn('"shim_paste_unconfirmed"', bridge_src)
        self.assertGreaterEqual(bridge_src.count('"paste_deadline_exceeded"'), 3)

        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c")
            origin = ForegroundWindow(hwnd=42, process="Notes", title="Memo", bundle_id="com.apple.Notes", pid=700)
            plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat._shim_caps = frozenset({"paste_clip"})
            plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
            plat._query_paste_foreground_window = lambda deadline=None: origin  # type: ignore[method-assign]
            pbcopy_calls: list[str] = []
            beeps: list[str] = []
            plat._copy_to_clipboard = lambda t: (pbcopy_calls.append(t), True)[1]  # type: ignore[method-assign]
            plat.beep = lambda k: beeps.append(k)  # type: ignore[method-assign]

            rpc_log: list[dict[str, object]] = []

            def _rpc_deadline_then_fb(
                payload: dict[str, object],
                timeout_sec: float = 5.0,
                *,
                allow_retry: bool = False,
                deadline: float | None = None,
                raise_not_sent: bool = False,
                on_sent: object = None,
            ):
                del timeout_sec, allow_retry, deadline, raise_not_sent, on_sent
                rpc_log.append(dict(payload))
                op = payload.get("cmd")
                if op == "key_state":
                    return {"ok": True, "hotkey_held": False}
                if op == "paste_cmd_v" and not payload.get("force_clipboard_only"):
                    return {
                        "type": "reply",
                        "reply": "paste_cmd_v",
                        "ok": True,
                        "posted": False,
                        "clipboard": False,
                        "reason": "paste_deadline_exceeded",
                        "fg_process": "Notes",
                    }
                if op == "paste_cmd_v" and payload.get("force_clipboard_only"):
                    return {
                        "type": "reply",
                        "reply": "paste_cmd_v",
                        "ok": True,
                        "posted": False,
                        "clipboard": True,
                        "reason": "clipboard_only",
                        "fg_process": "Notes",
                    }
                return {"ok": True}

            plat._shim_rpc = _rpc_deadline_then_fb  # type: ignore[method-assign]
            out = plat.deliver_text("写前超时不丢字", seq_id=1, origin_window=origin)
            self.assertFalse(out.pasted)
            self.assertTrue(out.clipboard, "pre-write paste_deadline_exceeded must safely persist clipboard")
            self.assertEqual(out.reason, "paste_deadline_exceeded")
            self.assertEqual(beeps, ["focus"])
            self.assertEqual(pbcopy_calls, [], "single pasteboard owner via shim force_clipboard_only, zero pbcopy")
            fb_rpcs = [r for r in rpc_log if r.get("cmd") == "paste_cmd_v" and r.get("force_clipboard_only")]
            self.assertEqual(len(fb_rpcs), 1)
            self.assertEqual(fb_rpcs[0].get("text"), "写前超时不丢字")

    def test_macos_tmux_paste_timeout_unknown_never_falls_through_to_cmd_v(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Case 1: Unscoped TMUX env branch (no explicit TTY, single/unknown instance)
            env_tmux = {"HOME": td, "TMUX": "/tmp/fake-tmux,123,0", "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat1 = MacOSPlatform(Config(), env=env_tmux, cache_dir=Path(td) / "c1")
            fg_term = ForegroundWindow(hwnd=55, process="Terminal", title="zsh", bundle_id="com.apple.Terminal", pid=500, tty="")
            plat1._query_paste_foreground_window = lambda deadline=None: fg_term  # type: ignore[method-assign]
            plat1._resolve_tmux_exe = lambda: "/opt/homebrew/bin/tmux"  # type: ignore[method-assign]
            cmd_v_called = [0]
            pbcopy_called = [0]
            plat1._post_cmd_v = lambda **kw: (cmd_v_called.__setitem__(0, cmd_v_called[0] + 1), (True, "ok", "Terminal"))[1]  # type: ignore[method-assign]
            plat1._copy_to_clipboard = lambda _t: (pbcopy_called.__setitem__(0, pbcopy_called[0] + 1), True)[1]  # type: ignore[method-assign]
            seen_deadlines: list[float | None] = []

            def _fake_tmux_unknown(*args, deadline=None, **kwargs):
                del args, kwargs
                seen_deadlines.append(deadline)
                return TmuxBufferDeliveryResult("paste_timeout_unknown", "avi-buf", "paste_timeout")

            with mock.patch.object(mac_mod, "deliver_via_tmux_buffer", side_effect=_fake_tmux_unknown):
                out_no_orig = plat1.deliver_text("绝不双贴", seq_id=21, origin_window=None)
            self.assertFalse(out_no_orig.pasted)
            self.assertFalse(out_no_orig.clipboard)
            self.assertEqual(out_no_orig.reason, "tmux_paste_unconfirmed")
            self.assertEqual(cmd_v_called[0], 0, "paste_timeout_unknown must NEVER fall through to Cmd+V")
            self.assertEqual(pbcopy_called[0], 0)
            self.assertEqual(len(seen_deadlines), 1)
            self.assertIsNotNone(seen_deadlines[0], "deliver_via_tmux_buffer must receive a monotonic deadline")

            # Case 2: Attached tmux branch without origin_window (no TMUX env var)
            fg_term_attached = ForegroundWindow(
                hwnd=55, process="Terminal", title="zsh", bundle_id="com.apple.Terminal", pid=500, tty="/dev/ttys001"
            )
            snap = TmuxServerSnapshot(
                clients=(
                    TmuxClientInfo(
                        session_id="$1",
                        window_id="@1",
                        pane_id="%7",
                        client_tty="/dev/ttys001",
                        client_pid=601,
                        socket_path="/tmp/fake-sock",
                    ),
                ),
                panes=(
                    TmuxPaneInfo(
                        pane_id="%7",
                        session_id="$1",
                        window_id="@1",
                        window_active=True,
                        pane_active=True,
                        pane_pid=602,
                        pane_tty="/dev/ttys002",
                        socket_path="/tmp/fake-sock",
                        current_path="/tmp",
                        pane_title="zsh",
                    ),
                ),
            )
            plat2 = MacOSPlatform(
                Config(),
                env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"},
                cache_dir=Path(td) / "c2",
                tmux_probe_fn=lambda: snap,
            )
            plat2._query_paste_foreground_window = lambda deadline=None: fg_term_attached  # type: ignore[method-assign]
            plat2._resolve_tmux_exe = lambda: "/opt/homebrew/bin/tmux"  # type: ignore[method-assign]
            plat2._post_cmd_v = lambda **kw: (cmd_v_called.__setitem__(0, cmd_v_called[0] + 1), (True, "ok", "Terminal"))[1]  # type: ignore[method-assign]
            plat2._copy_to_clipboard = lambda _t: (pbcopy_called.__setitem__(0, pbcopy_called[0] + 1), True)[1]  # type: ignore[method-assign]
            with mock.patch.object(mac_mod, "deliver_via_tmux_buffer", side_effect=_fake_tmux_unknown):
                out_att = plat2.deliver_text("attached绝不双贴", seq_id=22, origin_window=None)
            self.assertFalse(out_att.pasted)
            self.assertFalse(out_att.clipboard)
            self.assertEqual(out_att.reason, "tmux_paste_unconfirmed")
            self.assertEqual(cmd_v_called[0], 0)
            self.assertEqual(pbcopy_called[0], 0)

    def test_macos_no_fg_tls_and_fg_window_allow_retry_false(self) -> None:
        src = Path(mac_mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("_fg_tls", src)
        self.assertNotIn("threading.local", src)
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "c")
            self.assertFalse(hasattr(plat, "_fg_tls"))
            plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
            seen_calls: list[tuple[dict[str, object], bool]] = []

            def _spy_rpc(payload: dict[str, object], timeout_sec: float = 1.5, *, allow_retry: bool = True, **_kw: object):
                del timeout_sec
                seen_calls.append((dict(payload), allow_retry))
                return {
                    "ok": True,
                    "hwnd": 77,
                    "process": "Notes",
                    "bundle_id": "com.apple.Notes",
                    "pid": 800,
                    "title": "Scratch",
                    "ax_trusted": True,
                }

            plat._shim_rpc = _spy_rpc  # type: ignore[method-assign]
            fg = plat.get_foreground_window()
            self.assertEqual(fg.hwnd, 77)
            self.assertEqual(fg.process, "Notes")
            self.assertEqual(seen_calls, [({"cmd": "fg_window"}, False)])

    @unittest.skipIf(os.name == "nt", "POSIX-only: macOS cached swiftc binary UID/chmod checks")
    def test_macos_unmanaged_audio_status_respects_short_timeout_and_never_compiles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td}, cache_dir=Path(td) / "empty_cache")
            seen_timeouts: list[float] = []

            with (
                mock.patch("sys.platform", "darwin"),
                mock.patch.object(
                    mac_mod,
                    "compile_mac_shim",
                    side_effect=AssertionError("hot path _probe_unmanaged_audio_status must NEVER compile mac_shim"),
                ),
            ):
                # 1) No cached binary -> returns None without compiling
                self.assertIsNone(plat._probe_unmanaged_audio_status(timeout_sec=0.35))

                # 2) Cached binary present -> respects short timeout_sec=0.35 (never stretches to max(1.5, t))
                fake_bin = Path(td) / "cached_mac_shim"
                with (
                    mock.patch.object(mac_mod, "_find_cached_mac_shim_bin", return_value=fake_bin),
                    mock.patch.object(
                        mac_mod,
                        "run_mac_shim_audio_status",
                        side_effect=lambda bp, env, *, cfg=None, timeout=1.5: (
                            seen_timeouts.append(float(timeout)),
                            (True, {"audio_status": {"has_input": True, "mic_auth": "authorized", "alive_uids": ["u1"]}}, ""),
                        )[1],
                    ),
                ):
                    st = plat._probe_unmanaged_audio_status(timeout_sec=0.35)
                self.assertIsNotNone(st)
                self.assertEqual(seen_timeouts, [0.35])


class TestPhase1ColdReviewRegressions(unittest.TestCase):
    """Regression suite for Phase 1 independent cold-review P0/P1/P2 fixes."""

    @staticmethod
    def _voiced_wav(duration_sec: float = 0.6) -> bytes:
        import math
        import struct
        from agent_voice_input.audio_proc import pack_pcm16_mono_wav

        n = int(16000 * duration_sec)
        pcm = struct.pack(
            f"<{n}h",
            *(int(12000 * math.sin(2.0 * math.pi * 440.0 * i / 16000.0)) for i in range(n)),
        )
        return pack_pcm16_mono_wav(pcm, sample_rate=16000)

    def test_p0_1_wsl_empty_hotkey_window_never_resamples_window_b_and_cli_live_window_preserved(self) -> None:
        from agent_voice_input.asr_base import BaseAsrProvider
        from agent_voice_input.llm_common import AsrResult
        from agent_voice_input.daemon import VoiceInputDaemon
        from agent_voice_input.daemon_pipeline import _OriginWindowProbe
        from agent_voice_input.refiner_core import NoopRefiner

        class _StaticAsr(BaseAsrProvider):
            provider_name = "stub"
            model = "stub"

            def __init__(self) -> None:
                self.model = "stub"

            def transcribe(self, wav_bytes: bytes, context: object = None, **kw: object) -> AsrResult:
                del wav_bytes, context, kw
                return AsrResult(text="绝不误贴B", provider="stub", model="stub", latency_ms=5)

        wav = self._voiced_wav()
        win_b = ForegroundWindow(hwnd=999, process="Code.exe", title="Window B")

        with tempfile.TemporaryDirectory() as td:
            rt = Path(td) / "rt"
            rt.mkdir()
            plat = WslPlatform(Config(audio=AudioConfig(wsl_source="pulse", tail_drain_sec=0.0)), env={"HOME": td})
            plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat.get_foreground_window = lambda *, deadline=None, cancel_token=None: win_b  # type: ignore[method-assign]
            plat.start_recording = lambda *a, **kw: None  # type: ignore[method-assign]
            plat.stop_recording = lambda *a, **kw: (wav, "pulse")  # type: ignore[method-assign]
            plat.beep = lambda *_a, **_kw: None  # type: ignore[method-assign]
            plat.hud = lambda *_a, **_kw: None  # type: ignore[method-assign]
            paste_reqs: list[dict[str, object]] = []

            def _fake_rpc(
                payload: dict[str, object],
                timeout_sec: float = 5.0,
                *,
                allow_retry: bool = False,
                deadline: float | None = None,
                raise_not_sent: bool = False,
            ):
                del timeout_sec, allow_retry, deadline, raise_not_sent
                paste_reqs.append(dict(payload))
                return {
                    "ok": True,
                    "pasted": False,
                    "clipboard": True,
                    "reason": "focus_changed",
                    "fg_process": "Code",
                }

            plat._shim_rpc = _fake_rpc  # type: ignore[method-assign]

            # 1) CLI live-window path (window=None) MUST still sample live foreground window B.
            cli_probe = _OriginWindowProbe(plat, None, seq_id=1)
            self.assertEqual(cli_probe.resolve(1.0), win_b)

            # 2) Native hotkey event with empty window fields MUST mark origin_drifted=True,
            #    NEVER resample B, and MUST force clipboard-only on delivery.
            daemon = VoiceInputDaemon(
                Config(),
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_StaticAsr(),
                refiner=NoopRefiner(),
            )
            try:
                daemon._asr_key_ready = True
                daemon._on_platform_event(
                    {"event": "ptt_start", "hwnd": 0, "process": "", "title": "", "_shim_instance_id": 1}
                )
                self.assertTrue(daemon._recording_active)
                self.assertTrue(daemon._origin_win.origin_drifted, "empty hotkey window must stay origin_drifted")
                self.assertEqual(daemon._origin_win.hwnd, 0)

                daemon._on_platform_event(
                    {"event": "ptt_stop", "hwnd": 999, "process": "Code.exe", "title": "Window B", "_shim_instance_id": 1}
                )
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and not daemon.last_result:
                    time.sleep(0.02)
                self.assertTrue(daemon.last_result)
                self.assertTrue(daemon.last_result.get("ok"))
                self.assertEqual(len(paste_reqs), 1)
                self.assertIs(paste_reqs[0].get("force_clipboard_only"), True)
            finally:
                daemon.close()

    def test_p1_1_wsl_standalone_once_retry_samples_foreground_and_degrades_safely(self) -> None:
        import json
        import subprocess
        from agent_voice_input import cli as cli_mod
        from agent_voice_input import cli_run as cli_run_mod
        from agent_voice_input import daemon_pipeline as dp_mod
        from agent_voice_input.platform_common import PasteOutcome

        wav = self._voiced_wav()
        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "sample.wav"
            wav_path.write_bytes(wav)
            env_wsl = {
                "HOME": td,
                "AGENT_VOICE_INPUT_RUNTIME_DIR": str(Path(td) / "rt"),
                "WSL_DISTRO_NAME": "Ubuntu",
            }

            # Case 1: Bounded standalone probe succeeds -> keeps valid origin_window (origin_drifted=False)
            seen_origins: list[ForegroundWindow | None] = []
            seen_timeouts: list[float] = []

            def _fake_ps_ok(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                del cmd
                seen_timeouts.append(float(kw["timeout"]))  # type: ignore[arg-type]
                return subprocess.CompletedProcess(
                    ["powershell.exe"],
                    0,
                    json.dumps({"ok": True, "hwnd": 321, "process": "WindowsTerminal", "title": "codex · demo"}) + "\n",
                    "",
                )

            def _capture_pipeline(raw_wav: object, **kw: object) -> dp_mod.PipelineResult:
                del raw_wav
                seen_origins.append(kw.get("origin_window"))  # type: ignore[arg-type]
                return dp_mod.PipelineResult(
                    seq_id=1,
                    audio_source="file",
                    ok=True,
                    final_text="ok",
                    paste=PasteOutcome(True, True, "ok", "WindowsTerminal", used_clipboard_paste=True),
                )

            plat_ok = WslPlatform(Config(), env=env_wsl)
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.object(wsl_mod, "resolve_powershell_exe", return_value="/mnt/c/ps.exe"),
                mock.patch.object(wsl_mod, "to_windows_path", return_value="C:\\win_shim.ps1"),
                mock.patch.object(wsl_mod.subprocess, "run", side_effect=_fake_ps_ok),
                mock.patch("agent_voice_input.daemon.create_platform", return_value=plat_ok),
                mock.patch("agent_voice_input.daemon_pipeline.run_pipeline_once", side_effect=_capture_pipeline),
                mock.patch.object(cli_run_mod.time, "sleep") as mock_sleep_ok,
            ):
                rc_ok = cli_run_mod._run_wav_or_live(
                    wav_file=wav_path,
                    audio_source="retry",
                    duration=0.0,
                    dry_run=False,
                    title=None,
                    cfg=Config(),
                    env=env_wsl,
                )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(mock_sleep_ok.call_count, 1)
            self.assertGreater(mock_sleep_ok.call_args[0][0], 0.0)
            # Windows GetTickCount64 (15.6ms resolution) can yield identical t0 values where
            # IEEE-754 ``(t0 + 1.2) - t0`` rounds up by ~1 ULP (~1e-12s).
            self.assertLessEqual(mock_sleep_ok.call_args[0][0], wsl_mod.WSL_CLIP_RESTORE_DELAY_SEC + 1e-6)
            self.assertEqual(len(seen_timeouts), 1)
            self.assertGreater(seen_timeouts[0], 0.0)
            self.assertLessEqual(seen_timeouts[0], wsl_mod.WSL_STANDALONE_FG_PROBE_TIMEOUT_SEC + 1e-6)
            self.assertEqual(len(seen_origins), 1)
            orig_ok = seen_origins[0]
            self.assertIsNotNone(orig_ok)
            assert orig_ok is not None
            self.assertFalse(orig_ok.origin_drifted)
            self.assertEqual((orig_ok.hwnd, orig_ok.process, orig_ok.title), (321, "WindowsTerminal", "codex · demo"))

            # Case 2: Standalone probe times out -> marks origin_drifted=True (safe clipboard-only)
            seen_origins.clear()
            plat_to = WslPlatform(Config(), env=env_wsl)
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch.object(wsl_mod, "resolve_powershell_exe", return_value="/mnt/c/ps.exe"),
                mock.patch.object(wsl_mod, "to_windows_path", return_value="C:\\win_shim.ps1"),
                mock.patch.object(
                    wsl_mod.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired(["powershell.exe"], 5.0),
                ),
                mock.patch("agent_voice_input.daemon.create_platform", return_value=plat_to),
                mock.patch("agent_voice_input.daemon_pipeline.run_pipeline_once", side_effect=_capture_pipeline),
                mock.patch.object(cli_run_mod.time, "sleep") as mock_sleep_to,
            ):
                rc_to = cli_run_mod._run_wav_or_live(
                    wav_file=wav_path,
                    audio_source="file",
                    duration=0.0,
                    dry_run=False,
                    title=None,
                    cfg=Config(),
                    env=env_wsl,
                )
            self.assertEqual(rc_to, 0)
            self.assertEqual(mock_sleep_to.call_count, 1)
            self.assertEqual(len(seen_origins), 1)
            self.assertIsNotNone(seen_origins[0])
            self.assertTrue(seen_origins[0].origin_drifted)  # type: ignore[union-attr]

            # Case 3: to_windows_path and PowerShell share one 5.0s absolute deadline
            fake_clock = [100.0]
            shared_path_timeouts: list[float] = []
            shared_ps_timeouts: list[float] = []

            def _slow_win_path(p: object, *, timeout: float = 5.0) -> str:
                del p
                shared_path_timeouts.append(timeout)
                fake_clock[0] += 3.2
                return "C:\\win_shim.ps1"

            def _capture_ps_rem(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
                del cmd
                shared_ps_timeouts.append(float(kw["timeout"]))  # type: ignore[arg-type]
                return subprocess.CompletedProcess(
                    ["powershell.exe"],
                    0,
                    json.dumps({"ok": True, "hwnd": 322, "process": "WindowsTerminal", "title": "codex"}) + "\n",
                    "",
                )

            plat_shared = WslPlatform(Config(), env=env_wsl)
            with (
                mock.patch.object(wsl_mod.time, "monotonic", side_effect=lambda: fake_clock[0]),
                mock.patch.object(wsl_mod, "resolve_powershell_exe", return_value="/mnt/c/ps.exe"),
                mock.patch.object(wsl_mod, "to_windows_path", side_effect=_slow_win_path),
                mock.patch.object(wsl_mod.subprocess, "run", side_effect=_capture_ps_rem),
            ):
                fg_shared = plat_shared.probe_standalone_foreground_window(timeout_sec=5.0)
            self.assertFalse(fg_shared.origin_drifted)
            self.assertEqual(len(shared_path_timeouts), 1)
            self.assertAlmostEqual(shared_path_timeouts[0], 5.0, places=3)
            self.assertEqual(len(shared_ps_timeouts), 1)
            self.assertAlmostEqual(shared_ps_timeouts[0], 1.8, places=3)

    def test_p1_2_once_archive_transcode_budget_preserves_wav_fallback_jsonl_and_cleans_temps(self) -> None:
        import json
        from agent_voice_input import audio_proc as audio_mod
        from agent_voice_input import daemon_pipeline as dp_mod
        from agent_voice_input.asr_base import BaseAsrProvider
        from agent_voice_input.llm_common import AsrResult
        from agent_voice_input.config import ArchiveConfig
        from agent_voice_input.refiner_core import NoopRefiner

        class _StaticAsr(BaseAsrProvider):
            provider_name = "stub"
            model = "stub"

            def __init__(self) -> None:
                self.model = "stub"

            def transcribe(self, wav_bytes: bytes, context: object = None, **kw: object) -> AsrResult:
                del wav_bytes, context, kw
                return AsrResult(text="归档回退不截断", provider="stub", model="stub", latency_ms=5)

        wav = self._voiced_wav()
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            rt = Path(td) / "rt"
            home.mkdir()
            rt.mkdir()
            slow_ff = Path(td) / "slow_ffmpeg.sh"
            slow_ff.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(5.0)\n", encoding="utf-8")
            slow_ff.chmod(0o700)

            env_arch = {"HOME": str(home), "AGENT_VOICE_INPUT_HOME": str(home / ".agent-voice-input")}
            cfg = Config(archive=ArchiveConfig(save_audio=True, save_transcripts=True))
            t0 = time.monotonic()
            with (
                mock.patch.object(dp_mod, "ONCE_ARCHIVE_TRANSCODE_BUDGET_SEC", 0.15),
                mock.patch.object(dp_mod, "ONCE_ARCHIVE_WAIT_SAFETY_SEC", 4.0),
                mock.patch.object(audio_mod, "resolve_ffmpeg_bin", return_value=str(slow_ff)),
            ):
                res = dp_mod.run_pipeline_once(
                    wav,
                    cfg=cfg,
                    asr_provider=_StaticAsr(),
                    refiner=NoopRefiner(),
                    dry_run=True,
                    runtime_dir=rt,
                    env=env_arch,
                )
            dt = time.monotonic() - t0
            self.assertTrue(res.ok)
            self.assertLess(dt, 2.5, f"once archive should abort slow transcode and finish cleanly ({dt:.3f}s)")

            audio_dir = home / ".agent-voice-input" / "audio"
            tx_dir = home / ".agent-voice-input" / "transcripts"
            wav_files = sorted(p.name for p in audio_dir.glob("*.wav"))
            rec_temps = sorted(p.name for p in audio_dir.glob(".rec-*"))
            jsonl_files = sorted(tx_dir.glob("*.jsonl"))
            self.assertEqual(len(wav_files), 1, f"expected 1 WAV fallback, got {wav_files}")
            self.assertEqual(rec_temps, [], f"temp files leaked: {rec_temps}")
            self.assertEqual(len(jsonl_files), 1, "transcript JSONL must be appended after WAV fallback")
            rec = json.loads(jsonl_files[0].read_text(encoding="utf-8").strip().splitlines()[-1])
            self.assertEqual(rec["audio_file"], wav_files[0])
            self.assertEqual(rec["final"], "归档回退不截断")

    def test_p1_4_single_hop_reuses_stage1_deadline_and_agy_deep_read_honors_deadline(self) -> None:
        import json
        from agent_voice_input import daemon_pipeline as dp_mod
        from agent_voice_input import session_ctx as sctx_mod
        from agent_voice_input import workspace_agy as wagy_mod
        from agent_voice_input.config import RefinerConfig

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            repo = Path(td) / "slow_repo"
            home.mkdir()
            repo.mkdir()
            sess_dir = home / ".claude" / "projects" / "testproj"
            sess_dir.mkdir(parents=True)
            jpath = sess_dir / "sid123.jsonl"
            jpath.write_text(
                json.dumps({"type": "user", "message": {"role": "user", "content": "check single hop"}}) + "\n",
                encoding="utf-8",
            )
            tracker = sctx_mod.SessionTracker(home_dir=home, env={"HOME": str(home)})
            match = sctx_mod.SessionMatch(
                cli="claude",
                session_id="sid123",
                jsonl_path=str(jpath),
                cwd=str(repo),
                matched_by="title",
            )
            tracker.resolve_session = lambda *a, **kw: match  # type: ignore[method-assign]

            git_calls: list[float | None] = []
            repo_calls: list[float | None] = []

            def _slow_git(cwd: str, *, env=None, deadline=None, cancel_token=None, timed_out_out=None):
                del cwd, env, cancel_token
                git_calls.append(deadline)
                time.sleep(0.12)
                if timed_out_out is not None:
                    timed_out_out.append(True)
                return "", []

            def _spy_repo(cwd: str, *, env=None, deadline=None, cancel_token=None, timed_out_out=None):
                del cwd, env, cancel_token, timed_out_out
                repo_calls.append(deadline)
                return ["a.py"], []

            st = dp_mod._Stage1State(t_total0=time.monotonic(), queue_wait_ms=0, win=ForegroundWindow())
            cfg = Config(refiner=RefinerConfig(include_git_status=True))
            try:
                with (
                    mock.patch.object(sctx_mod, "read_git_status_summary", side_effect=_slow_git),
                    mock.patch.object(sctx_mod, "read_repo_structure", side_effect=_spy_repo),
                ):
                    dp_mod._resolve_stage1_context(
                        st,
                        cfg=cfg,
                        env={"HOME": str(home)},
                        tracker=tracker,
                        platform=None,
                        origin_window=ForegroundWindow(1, "Terminal", "claude"),
                        window_title_override="claude",
                        audio_source="file",
                        explicit_mode="agent",
                        cancel_check=None,
                        optional_soft_cap_sec=0.06,
                        attach_single_hop=True,
                    )
            finally:
                tracker.close()

            self.assertEqual(len(git_calls), 1, "single-hop attach must NOT rescan slow git repo after Stage 1 cap")
            self.assertEqual(len(repo_calls), 0, "repo scan must be skipped once shared Stage 1 optional deadline expired")

            # AGY deep JSONL read forwards deadline & incomplete_out and flags scan_incomplete
            import contextlib
            import sqlite3

            agy_root = home / ".gemini" / "antigravity"
            agy_cid = "11111111-1111-1111-1111-111111111111"
            agy_brain = agy_root / "brain" / agy_cid
            agy_logs = agy_brain / ".system_generated" / "logs"
            agy_logs.mkdir(parents=True)
            tp = agy_logs / "transcript.jsonl"
            tp.write_text(json.dumps({"role": "user", "content": "hello"}) + "\n", encoding="utf-8")
            agy_db = agy_root / "conversation_summaries.db"
            with contextlib.closing(sqlite3.connect(str(agy_db))) as conn:
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT,
                        title TEXT,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        source TEXT,
                        parent_conversation_id TEXT,
                        nesting_depth INTEGER,
                        agent_name TEXT
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        agy_cid,
                        "Deep Read Timeout",
                        json.dumps([repo.as_uri()]),
                        "2026-12-13T10:00:00Z",
                        "CORTEX_TRAJECTORY_SOURCE_CASCADE",
                        "",
                        0,
                        "",
                    ),
                )
                conn.commit()
            status_out: list[str] = []
            seen_clean_kw: list[dict[str, object]] = []

            def _spy_clean(cli: str, path: str, *, home=None, wsl=False, deadline=None, incomplete_out=None):
                del cli, path, home, wsl
                seen_clean_kw.append({"deadline": deadline, "has_inc": incomplete_out is not None})
                if incomplete_out is not None:
                    incomplete_out.append(True)
                return [], "", 0

            with mock.patch.object(wagy_mod, "_clean_jsonl_file", side_effect=_spy_clean):
                cands = wagy_mod.discover_antigravity_ide_prior_sessions(
                    str(repo),
                    home=home,
                    wsl=False,
                    env={"HOME": str(home)},
                    deadline=deadline_after(5.0),
                    status_out=status_out,
                )
            self.assertEqual(cands, [])
            self.assertEqual(status_out, ["scan_incomplete"])
            self.assertEqual(len(seen_clean_kw), 1)
            self.assertIsNotNone(seen_clean_kw[0]["deadline"])
            self.assertTrue(seen_clean_kw[0]["has_inc"])

    def test_p1_5_desktop_verifier_receives_deadline_and_slow_recheck_downgrades_to_clipboard(self) -> None:
        from agent_voice_input import daemon_pipeline as dp_mod
        from agent_voice_input import session_ctx as sctx_mod

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            tracker = sctx_mod.SessionTracker(home_dir=home, env={"HOME": td})
            try:
                # 1) _make_desktop_same_window_verifier forwards deadline and rejects post-return timeout
                orig_claude = ForegroundWindow(
                    hwnd=55,
                    process="Claude",
                    title="Task A - Claude Code",
                    bundle_id="com.anthropic.claudefordesktop",
                )
                st_c = dp_mod._Stage1State(
                    t_total0=time.monotonic(),
                    queue_wait_ms=0,
                    win=orig_claude,
                    claude_promoted_sid="sid-claude-1",
                )
                verifier_c = dp_mod._make_desktop_same_window_verifier(st_c, tracker=tracker, env={"HOME": td})
                self.assertIsNotNone(verifier_c)
                assert verifier_c is not None
                seen_dl: list[float | None] = []
                fake_t = [100.0]

                def _slow_claude_resolve(*a: object, deadline: float | None = None, **kw: object):
                    del a, kw
                    seen_dl.append(deadline)
                    fake_t[0] = 105.0  # exceeds deadline=102.0
                    return sctx_mod.SessionMatch(
                        cli="claude", session_id="sid-claude-1", jsonl_path="/tmp/a.jsonl", cwd=td, matched_by="title"
                    )

                with (
                    mock.patch.object(dp_mod.time, "monotonic", side_effect=lambda: fake_t[0]),
                    mock.patch.object(dp_mod, "resolve_claude_desktop_session_by_title", side_effect=_slow_claude_resolve),
                ):
                    self.assertFalse(verifier_c(orig_claude, deadline=102.0))
                self.assertEqual(seen_dl, [102.0])

                # 2) macOS deliver_text downgrades to clipboard-only when verifier overruns fg_recheck_deadline
                plat_mac = MacOSPlatform(
                    Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "mc"
                )
                plat_mac._has_managed_shim = lambda: True  # type: ignore[method-assign]
                plat_mac._shim_caps = frozenset({"paste_clip"})
                plat_mac._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
                plat_mac._query_paste_foreground_window = lambda deadline=None: orig_claude  # type: ignore[method-assign]
                plat_mac.beep = lambda *_a, **_kw: None  # type: ignore[method-assign]
                mac_rpcs: list[dict[str, object]] = []
                mac_clock = [200.0]

                def _mac_rpc(
                    payload: dict[str, object],
                    timeout_sec: float = 5.0,
                    *,
                    allow_retry: bool = False,
                    deadline: float | None = None,
                    raise_not_sent: bool = False,
                    on_sent: object = None,
                ):
                    del timeout_sec, allow_retry, deadline, raise_not_sent, on_sent
                    mac_rpcs.append(dict(payload))
                    if payload.get("cmd") == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "Claude"}

                plat_mac._shim_rpc = _mac_rpc  # type: ignore[method-assign]
                ver_calls = [0]

                def _slow_verifier(cur_fg: ForegroundWindow, *, deadline: float | None = None) -> bool:
                    del cur_fg, deadline
                    ver_calls[0] += 1
                    if ver_calls[0] == 2:
                        mac_clock[0] += 10.0  # exceed post-hold fg_recheck_deadline
                    return True

                setattr(_slow_verifier, "_accepts_deadline", True)
                with (
                    mock.patch.object(mac_mod.time, "monotonic", side_effect=lambda: mac_clock[0]),
                    mock.patch("agent_voice_input.platform_common.time.monotonic", side_effect=lambda: mac_clock[0]),
                ):
                    out_mac = plat_mac.deliver_text(
                        "慢复核禁粘贴", seq_id=1, origin_window=orig_claude, same_window_verifier=_slow_verifier
                    )
                self.assertFalse(out_mac.pasted)
                self.assertTrue(out_mac.clipboard)
                self.assertEqual(out_mac.reason, "focus_changed")
                paste_cmds = [r for r in mac_rpcs if r.get("cmd") == "paste_cmd_v"]
                self.assertEqual(len(paste_cmds), 1)
                self.assertIs(paste_cmds[0].get("force_clipboard_only"), True)

                # 3) WSL deliver_text downgrades to clipboard-only when verifier overruns fg_dl
                plat_wsl = WslPlatform(Config(), env={"HOME": td})
                plat_wsl._has_managed_shim = lambda: True  # type: ignore[method-assign]
                orig_wsl = ForegroundWindow(hwnd=88, process="Code", title="Codex")
                plat_wsl._query_paste_foreground_window = lambda deadline=None: orig_wsl  # type: ignore[method-assign]
                wsl_rpcs: list[dict[str, object]] = []
                wsl_clock = [300.0]

                def _wsl_rpc(
                    payload: dict[str, object],
                    timeout_sec: float = 5.0,
                    *,
                    allow_retry: bool = False,
                    deadline: float | None = None,
                    raise_not_sent: bool = False,
                ):
                    del timeout_sec, allow_retry, deadline, raise_not_sent
                    wsl_rpcs.append(dict(payload))
                    return {"ok": True, "pasted": False, "clipboard": True, "reason": "focus_changed", "fg_process": "Code"}

                plat_wsl._shim_rpc = _wsl_rpc  # type: ignore[method-assign]

                def _slow_wsl_ver(cur_fg: ForegroundWindow, *, deadline: float | None = None) -> bool:
                    del cur_fg, deadline
                    wsl_clock[0] += 10.0
                    return True

                setattr(_slow_wsl_ver, "_accepts_deadline", True)
                with (
                    mock.patch.object(wsl_mod.time, "monotonic", side_effect=lambda: wsl_clock[0]),
                    mock.patch("agent_voice_input.platform_common.time.monotonic", side_effect=lambda: wsl_clock[0]),
                ):
                    out_wsl = plat_wsl.deliver_text(
                        "WSL慢复核禁粘贴", seq_id=2, origin_window=orig_wsl, same_window_verifier=_slow_wsl_ver
                    )
                self.assertFalse(out_wsl.pasted)
                self.assertTrue(out_wsl.clipboard)
                self.assertEqual(len(wsl_rpcs), 1)
                self.assertIs(wsl_rpcs[0].get("force_clipboard_only"), True)
            finally:
                tracker.close()

    def test_p1_6_daemon_cold_start_proc_ready_wait_aborts_on_stop_and_releases_lock(self) -> None:
        from agent_voice_input.asr_base import BaseAsrProvider
        from agent_voice_input.llm_common import AsrResult
        from agent_voice_input.control_ipc import acquire_daemon_lock, release_daemon_lock
        from agent_voice_input.daemon import VoiceInputDaemon
        from agent_voice_input.refiner_core import NoopRefiner

        class _StaticAsr(BaseAsrProvider):
            provider_name = "stub"
            model = "stub"

            def __init__(self) -> None:
                self.model = "stub"

            def transcribe(self, wav_bytes: bytes, context: object = None, **kw: object) -> AsrResult:
                del wav_bytes, context, kw
                return AsrResult(text="x", provider="stub", model="stub", latency_ms=1)

        class _ColdShimPlatform(_TestShimBridge):
            _shim_ready_timeout = 30.0

            def hud(self, *a: object, **kw: object) -> None:
                pass

            def beep(self, *a: object, **kw: object) -> None:
                pass

            def cancel_recording(self) -> None:
                pass

            def is_healthy(self) -> bool:
                return False

            def status_info(self) -> dict[str, object]:
                return {"platform": "test"}

        with tempfile.TemporaryDirectory(prefix="avi-p16-") as td:
            rt = Path(td)
            started_gate = rt / "shim_started"
            never_ready_script = (
                "import pathlib, time\n"
                f"pathlib.Path({str(started_gate)!r}).write_text('1', encoding='utf-8')\n"
                "time.sleep(30.0)\n"
            )
            plat = _ColdShimPlatform(lambda: [sys.executable, "-u", "-c", never_ready_script], graceful=True)
            daemon = VoiceInputDaemon(
                Config(),
                env={"HOME": td},
                runtime_dir=rt,
                platform=plat,
                asr_provider=_StaticAsr(),
                refiner=NoopRefiner(),
            )
            started_seen = threading.Event()
            stop_ts = [0.0]

            def _stop_after_spawn() -> None:
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    if started_gate.is_file():
                        started_seen.set()
                        break
                    time.sleep(0.01)
                stop_ts[0] = time.monotonic()
                daemon._stop_evt.set()

            stop_th = threading.Thread(target=_stop_after_spawn, daemon=True)
            stop_th.start()
            try:
                daemon.serve_forever()
            finally:
                daemon._stop_evt.set()
                stop_th.join(timeout=3.0)
            self.assertTrue(started_seen.is_set(), "cold-start shim child never reached ready wait")
            dt = time.monotonic() - stop_ts[0]
            self.assertLess(dt, 2.5, f"cold-start proc_ready wait must abort promptly on stop_evt ({dt:.3f}s)")
            self.assertFalse((rt / "control.sock").exists(), "must skip srv.bind when stopped during cold start")
            # Lock must have been cleanly released in finally.
            lk = acquire_daemon_lock(rt, rt / "daemon.lock", rt / "daemon.pid")
            release_daemon_lock(lk)

    @unittest.skipIf(os.name == "nt", "POSIX-only: macOS cached swiftc binary UID/chmod/symlink checks")
    def test_p2_0_find_cached_mac_shim_bin_checks_lstat_uid_symlink_and_permissions(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td) / "cache"
            cache_dir.mkdir(mode=0o700)
            os.chmod(cache_dir, 0o700)
            src_file = Path(td) / "fake.swift"
            src_file.write_text("// swift\n", encoding="utf-8")

            expected_bin, _, _ = mac_mod._compute_mac_shim_bin_path(
                cache_dir=cache_dir, swift_source=src_file, create_dir=False
            )
            assert expected_bin is not None
            expected_bin.write_bytes(b"#!/bin/sh\n")
            os.chmod(expected_bin, 0o700)

            # 1) Clean 0700 dir + 0700 binary owned by current UID (even under macOS /var symlink) -> accepted
            self.assertEqual(
                mac_mod._find_cached_mac_shim_bin(cache_dir=cache_dir, swift_source=src_file),
                expected_bin,
            )

            # 2) Group-writable binary -> rejected
            os.chmod(expected_bin, 0o770)
            self.assertIsNone(mac_mod._find_cached_mac_shim_bin(cache_dir=cache_dir, swift_source=src_file))
            os.chmod(expected_bin, 0o700)

            # 3) Group-writable cache dir -> rejected
            os.chmod(cache_dir, 0o770)
            self.assertIsNone(mac_mod._find_cached_mac_shim_bin(cache_dir=cache_dir, swift_source=src_file))
            os.chmod(cache_dir, 0o700)

            # 4) Symlink binary -> rejected
            real_bin = Path(td) / "real_bin"
            real_bin.write_bytes(b"#!/bin/sh\n")
            os.chmod(real_bin, 0o700)
            expected_bin.unlink()
            expected_bin.symlink_to(real_bin)
            self.assertIsNone(mac_mod._find_cached_mac_shim_bin(cache_dir=cache_dir, swift_source=src_file))
            expected_bin.unlink()
            expected_bin.write_bytes(b"#!/bin/sh\n")
            os.chmod(expected_bin, 0o700)

            # 5) Symlink cache dir -> rejected
            link_dir = Path(td) / "cache_link"
            link_dir.symlink_to(cache_dir)
            self.assertIsNone(mac_mod._find_cached_mac_shim_bin(cache_dir=link_dir, swift_source=src_file))

            # 6) Cross-UID owner -> rejected
            real_lstat = os.lstat

            def _other_uid_lstat(p: object) -> os.stat_result:
                st = real_lstat(p)
                vals = list(st)
                vals[4] = os.getuid() + 12345  # st_uid
                return os.stat_result(vals)

            with mock.patch.object(mac_mod.os, "lstat", side_effect=_other_uid_lstat):
                self.assertIsNone(mac_mod._find_cached_mac_shim_bin(cache_dir=cache_dir, swift_source=src_file))

    def test_p2_1_shim_popen_runs_outside_lock_without_blocking_deadline_or_close(self) -> None:
        import subprocess
        from agent_voice_input import platform_common as pcommon_mod

        entered_popen = threading.Event()
        release_popen = threading.Event()
        spawned_procs: list[subprocess.Popen[str]] = []
        real_popen = subprocess.Popen
        ok_script = (
            "import json, sys\n"
            "sys.stdout.write(json.dumps({'event': 'ready'}) + '\\n'); sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    if raw.strip(): break\n"
        )

        def _slow_popen(*a: object, **kw: object) -> subprocess.Popen[str]:
            entered_popen.set()
            release_popen.wait(timeout=5.0)
            p = real_popen(*a, **kw)
            spawned_procs.append(p)
            return p

        bridge = _TestShimBridge(lambda: [sys.executable, "-u", "-c", ok_script], graceful=True)
        bg_th = threading.Thread(target=bridge._ensure_shim, daemon=True)
        with mock.patch.object(pcommon_mod.subprocess, "Popen", side_effect=_slow_popen):
            bg_th.start()
            self.assertTrue(entered_popen.wait(timeout=2.0), "background _ensure_shim must enter Popen")

            # Short-deadline RPC must NOT block waiting for _shim_lock while Popen is stuck.
            t0 = time.monotonic()
            res = bridge._shim_rpc({"cmd": "ping"}, timeout_sec=0.10)
            self.assertIsNone(res)
            self.assertLess(time.monotonic() - t0, 1.5)

            # close() must NOT block waiting for _shim_lock while Popen is stuck.
            t1 = time.monotonic()
            bridge.close()
            self.assertLess(time.monotonic() - t1, 1.5)

            release_popen.set()
            bg_th.join(timeout=3.0)

        self.assertEqual(len(spawned_procs), 1)
        self.assertIsNotNone(spawned_procs[0].poll(), "process returned after close() must be reaped")
        self.assertIsNone(bridge._shim)

    def test_p2_2_presend_not_sent_and_wsl_key_state_allow_clipboard_fallback_while_partial_stays_unconfirmed(self) -> None:
        from agent_voice_input.platform_common import _ShimWriteTimeout

        # 0) Graceful JsonlShimMixin._shim_rpc with raise_not_sent=True surfaces pre-send not_sent vs None
        graceful_bridge = _TestShimBridge(lambda: None, graceful=True)
        try:
            self.assertIsNone(graceful_bridge._shim_rpc({"cmd": "ping"}, timeout_sec=0.1))
            with self.assertRaises(_ShimWriteTimeout) as cm_ns:
                graceful_bridge._shim_rpc({"cmd": "paste_cmd_v"}, timeout_sec=0.1, raise_not_sent=True)
            self.assertEqual(cm_ns.exception.write_status, "not_sent")
        finally:
            graceful_bridge.close()

        # 1) macOS paste_clip: not_sent tries one bounded clipboard fallback -> reason="paste_not_sent";
        #    partial write timeout stays conservative -> reason="shim_paste_unconfirmed", zero fallback.
        with tempfile.TemporaryDirectory() as td:
            plat_mac = MacOSPlatform(
                Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "mc"
            )
            origin = ForegroundWindow(hwnd=42, process="Notes", title="Memo", bundle_id="com.apple.Notes", pid=700)
            plat_mac._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat_mac._shim_caps = frozenset({"paste_clip"})
            plat_mac._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
            plat_mac._query_paste_foreground_window = lambda deadline=None: origin  # type: ignore[method-assign]
            beeps: list[str] = []
            plat_mac.beep = lambda k: beeps.append(k)  # type: ignore[method-assign]

            mac_calls: list[dict[str, object]] = []

            def _mac_not_sent_then_clip_ok(
                payload: dict[str, object],
                timeout_sec: float = 5.0,
                *,
                allow_retry: bool = False,
                deadline: float | None = None,
                raise_not_sent: bool = False,
                on_sent: object = None,
            ):
                del timeout_sec, allow_retry, deadline, raise_not_sent, on_sent
                mac_calls.append(dict(payload))
                if payload.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                if not payload.get("force_clipboard_only"):
                    raise _ShimWriteTimeout("shim_stdin_write_timeout", write_status="not_sent")
                return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "Notes"}

            plat_mac._shim_rpc = _mac_not_sent_then_clip_ok  # type: ignore[method-assign]
            out_ns = plat_mac.deliver_text("写前未发兜底复制", seq_id=1, origin_window=origin)
            self.assertFalse(out_ns.pasted)
            self.assertTrue(out_ns.clipboard)
            self.assertEqual(out_ns.reason, "paste_not_sent")
            self.assertEqual(beeps, ["focus"])
            self.assertEqual(sum(1 for r in mac_calls if r.get("force_clipboard_only")), 1)

            # partial write timeout -> strictly shim_paste_unconfirmed, zero fallback!
            mac_calls.clear()
            beeps.clear()

            def _mac_partial(
                payload: dict[str, object],
                timeout_sec: float = 5.0,
                *,
                allow_retry: bool = False,
                deadline: float | None = None,
                raise_not_sent: bool = False,
                on_sent: object = None,
            ):
                del timeout_sec, allow_retry, deadline, raise_not_sent, on_sent
                mac_calls.append(dict(payload))
                if payload.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                raise _ShimWriteTimeout("shim_stdin_partial_write_timeout", write_status="partial")

            plat_mac._shim_rpc = _mac_partial  # type: ignore[method-assign]
            out_part = plat_mac.deliver_text("半写保守", seq_id=2, origin_window=origin)
            self.assertFalse(out_part.pasted)
            self.assertFalse(out_part.clipboard)
            self.assertEqual(out_part.reason, "shim_paste_unconfirmed")
            self.assertEqual(sum(1 for r in mac_calls if r.get("force_clipboard_only")), 0)

        # 2) WSL: key_state error & paste not_sent allow bounded clipboard fallback; paste partial stays unconfirmed.
        plat_wsl = WslPlatform(Config(), env={})

        class _AliveShim:
            def poll(self) -> None:
                return None

        plat_wsl._shim = _AliveShim()  # type: ignore[assignment]
        plat_wsl._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
        orig_wsl = ForegroundWindow(hwnd=101, process="WindowsTerminal", title="codex")

        # 2a) key_state timeout -> clipboard-only fallback succeeds
        wsl_ks_calls: list[dict[str, object]] = []

        def _wsl_ks_fail_clip_ok(
            payload: dict[str, object],
            timeout_sec: float = 5.0,
            *,
            allow_retry: bool = False,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ):
            del timeout_sec, allow_retry, deadline, raise_not_sent
            wsl_ks_calls.append(dict(payload))
            if payload.get("cmd") == "key_state":
                raise queue.Empty()
            return {"ok": True, "pasted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "WindowsTerminal"}

        plat_wsl._shim_rpc = _wsl_ks_fail_clip_ok  # type: ignore[method-assign]
        out_ks = plat_wsl.deliver_text("WSL键态超时兜底", seq_id=3, origin_window=orig_wsl)
        self.assertFalse(out_ks.pasted)
        self.assertTrue(out_ks.clipboard)
        self.assertEqual(out_ks.reason, "key_state_unavailable")
        self.assertEqual(len(wsl_ks_calls), 2)
        self.assertIs(wsl_ks_calls[1].get("force_clipboard_only"), True)

        # 2b) paste not_sent -> clipboard-only fallback succeeds
        wsl_ns_calls: list[dict[str, object]] = []

        def _wsl_not_sent_clip_ok(
            payload: dict[str, object],
            timeout_sec: float = 5.0,
            *,
            allow_retry: bool = False,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ):
            del timeout_sec, allow_retry, deadline, raise_not_sent
            wsl_ns_calls.append(dict(payload))
            if payload.get("cmd") == "key_state":
                return {"ok": True, "hotkey_held": False}
            if not payload.get("force_clipboard_only"):
                raise _ShimWriteTimeout("shim_stdin_write_timeout", write_status="not_sent")
            return {"ok": True, "pasted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "WindowsTerminal"}

        plat_wsl._shim_rpc = _wsl_not_sent_clip_ok  # type: ignore[method-assign]
        out_wsl_ns = plat_wsl.deliver_text("WSL未发兜底", seq_id=4, origin_window=orig_wsl)
        self.assertFalse(out_wsl_ns.pasted)
        self.assertTrue(out_wsl_ns.clipboard)
        self.assertEqual(out_wsl_ns.reason, "paste_not_sent")
        self.assertEqual(sum(1 for r in wsl_ns_calls if r.get("force_clipboard_only")), 1)

        # 2c) paste partial -> conservative shim_paste_unconfirmed, zero fallback
        wsl_part_calls: list[dict[str, object]] = []

        def _wsl_partial(
            payload: dict[str, object],
            timeout_sec: float = 5.0,
            *,
            allow_retry: bool = False,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ):
            del timeout_sec, allow_retry, deadline, raise_not_sent
            wsl_part_calls.append(dict(payload))
            if payload.get("cmd") == "key_state":
                return {"ok": True, "hotkey_held": False}
            raise _ShimWriteTimeout("shim_stdin_partial_write_timeout", write_status="partial")

        plat_wsl._shim_rpc = _wsl_partial  # type: ignore[method-assign]
        out_wsl_part = plat_wsl.deliver_text("WSL半写保守", seq_id=5, origin_window=orig_wsl)
        self.assertFalse(out_wsl_part.pasted)
        self.assertFalse(out_wsl_part.clipboard)
        self.assertEqual(out_wsl_part.reason, "shim_paste_unconfirmed")
        self.assertEqual(sum(1 for r in wsl_part_calls if r.get("force_clipboard_only")), 0)

    def test_r2_p1_macos_paste_not_sent_fallback_timeout_and_unknown_reason_and_wsl_unavailable(self) -> None:
        from agent_voice_input.platform_common import _ShimWriteTimeout
        from agent_voice_input.platform_macos import (
            MACOS_PASTE_CLIP_DEADLINE_MS,
            MACOS_PASTE_CLIP_RPC_TIMEOUT_SEC,
            MacOSPlatform,
        )

        # 1) macOS: paste_not_sent clipboard-only fallback uses timeout >= Swift deadline_ms,
        #    and unknown fallback reply (None / timeout) preserves shim_paste_unconfirmed.
        with tempfile.TemporaryDirectory() as td:
            plat_mac = MacOSPlatform(
                Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "mc"
            )
            origin = ForegroundWindow(hwnd=77, process="Notes", title="Memo", bundle_id="com.apple.Notes", pid=700)
            plat_mac._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat_mac._shim_caps = frozenset({"paste_clip"})
            plat_mac._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
            plat_mac._query_paste_foreground_window = lambda deadline=None: origin  # type: ignore[method-assign]
            plat_mac.beep = lambda _k: None  # type: ignore[method-assign]

            seen_fb_timeouts: list[float] = []

            def _mac_not_sent_then_fb_unknown(
                payload: dict[str, object],
                timeout_sec: float = 5.0,
                *,
                allow_retry: bool = False,
                deadline: float | None = None,
                raise_not_sent: bool = False,
                on_sent: object = None,
            ):
                del allow_retry, deadline, raise_not_sent, on_sent
                if payload.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                if not payload.get("force_clipboard_only"):
                    raise _ShimWriteTimeout("shim_stdin_write_timeout", write_status="not_sent")
                seen_fb_timeouts.append(timeout_sec)
                # Simulate reply timeout / unknown outcome on the fallback RPC
                return None

            plat_mac._shim_rpc = _mac_not_sent_then_fb_unknown  # type: ignore[method-assign]
            out_unk = plat_mac.deliver_text("回退超时保留未知原因", seq_id=10, origin_window=origin)
            self.assertEqual(len(seen_fb_timeouts), 1)
            self.assertEqual(seen_fb_timeouts[0], MACOS_PASTE_CLIP_RPC_TIMEOUT_SEC)
            self.assertGreater(seen_fb_timeouts[0], MACOS_PASTE_CLIP_DEADLINE_MS / 1000.0)
            self.assertFalse(out_unk.pasted)
            self.assertFalse(out_unk.clipboard)
            self.assertEqual(out_unk.reason, "shim_paste_unconfirmed")

            # Also verify confirmed not_sent on fallback preserves paste_not_sent
            def _mac_not_sent_then_fb_not_sent(
                payload: dict[str, object],
                timeout_sec: float = 5.0,
                *,
                allow_retry: bool = False,
                deadline: float | None = None,
                raise_not_sent: bool = False,
                on_sent: object = None,
            ):
                del timeout_sec, allow_retry, deadline, raise_not_sent, on_sent
                if payload.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                raise _ShimWriteTimeout("shim_stdin_write_timeout", write_status="not_sent")

            plat_mac._shim_rpc = _mac_not_sent_then_fb_not_sent  # type: ignore[method-assign]
            out_ns2 = plat_mac.deliver_text("回退也未发", seq_id=11, origin_window=origin)
            self.assertFalse(out_ns2.pasted)
            self.assertFalse(out_ns2.clipboard)
            self.assertEqual(out_ns2.reason, "paste_not_sent")

        # 2) WSL: _ensure_shim() unavailable during paste RPC -> raise_not_sent=True classifies as paste_not_sent
        plat_wsl = WslPlatform(Config(), env={})
        plat_wsl._ensure_shim = lambda **kw: False  # type: ignore[method-assign]
        orig_wsl = ForegroundWindow(hwnd=101, process="WindowsTerminal", title="codex")
        out_unavail = plat_wsl.deliver_text("WSL桥接不可用", seq_id=12, origin_window=orig_wsl)
        self.assertFalse(out_unavail.pasted)
        self.assertFalse(out_unavail.clipboard)
        self.assertEqual(out_unavail.reason, "paste_not_sent")

    def test_r2_p1_desktop_in_window_conversation_switch_within_deadline_blocks_paste(self) -> None:
        from agent_voice_input.linux_env import LinuxSession
        from agent_voice_input.platform_linux import LinuxPlatform
        from agent_voice_input.platform_macos import MacOSPlatform

        # 1) macOS: same_window_verifier returns True within deadline, but conversation switches A -> B
        #    (same hwnd/process/bundle_id, changed title/page_url) before commit -> clipboard-only!
        with tempfile.TemporaryDirectory() as td:
            plat_mac = MacOSPlatform(
                Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "mc"
            )
            conv_a = ForegroundWindow(
                hwnd=501,
                process="Claude",
                title="Conv A - Claude",
                bundle_id="com.anthropic.claudefordesktop",
                page_url="https://claude.ai/chat/aaa",
            )
            conv_b = ForegroundWindow(
                hwnd=501,
                process="Claude",
                title="Conv B - Claude",
                bundle_id="com.anthropic.claudefordesktop",
                page_url="https://claude.ai/chat/bbb",
            )
            plat_mac._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat_mac._shim_caps = frozenset({"paste_clip"})
            plat_mac._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
            plat_mac.beep = lambda _k: None  # type: ignore[method-assign]

            current_mac_fg = [conv_a]
            plat_mac._query_paste_foreground_window = lambda deadline=None: current_mac_fg[0]  # type: ignore[method-assign]
            verifier_calls = [0]

            def _mac_verifier_switches_during_query(cur: ForegroundWindow, *, deadline: float | None = None) -> bool:
                del deadline
                verifier_calls[0] += 1
                if verifier_calls[0] == 2:
                    # User switches from Conv A to Conv B in the same window while verifier queries DB
                    current_mac_fg[0] = conv_b
                return cur.page_url == "https://claude.ai/chat/aaa"

            mac_paste_rpcs: list[dict[str, object]] = []
            mac_clip_rpcs: list[dict[str, object]] = []

            def _mac_rpc(
                payload: dict[str, object],
                timeout_sec: float = 5.0,
                *,
                allow_retry: bool = False,
                deadline: float | None = None,
                raise_not_sent: bool = False,
                on_sent: object = None,
            ):
                del timeout_sec, allow_retry, deadline, raise_not_sent, on_sent
                if payload.get("cmd") == "key_state":
                    return {"ok": True, "hotkey_held": False}
                if payload.get("force_clipboard_only"):
                    mac_clip_rpcs.append(dict(payload))
                    return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "Claude"}
                mac_paste_rpcs.append(dict(payload))
                return {"ok": True, "posted": True, "clipboard": True, "reason": "ok", "fg_process": "Claude"}

            plat_mac._shim_rpc = _mac_rpc  # type: ignore[method-assign]
            out_mac = plat_mac.deliver_text(
                "绝不能误贴进B",
                seq_id=20,
                origin_window=conv_a,
                same_window_verifier=_mac_verifier_switches_during_query,
            )
            self.assertFalse(out_mac.pasted)
            self.assertTrue(out_mac.clipboard)
            self.assertEqual(out_mac.reason, "focus_changed")
            self.assertEqual(mac_paste_rpcs, [])
            self.assertEqual(len(mac_clip_rpcs), 1)
            self.assertEqual(verifier_calls[0], 2)

        # 2) WSL: same_window_verifier returns True within deadline, but same hwnd switches title A -> B
        plat_wsl = WslPlatform(Config(), env={})
        wsl_a = ForegroundWindow(hwnd=601, process="Claude", title="Conv A - Claude")
        wsl_b = ForegroundWindow(hwnd=601, process="Claude", title="Conv B - Claude")
        current_wsl_fg = [wsl_a]
        plat_wsl.get_foreground_window = lambda deadline=None: current_wsl_fg[0]  # type: ignore[method-assign]

        def _wsl_verifier_switches(cur: ForegroundWindow, *, deadline: float | None = None) -> bool:
            del deadline
            current_wsl_fg[0] = wsl_b
            return cur.title == "Conv A - Claude"

        wsl_rpcs: list[dict[str, object]] = []

        def _wsl_rpc(
            payload: dict[str, object],
            timeout_sec: float = 5.0,
            *,
            allow_retry: bool = False,
            deadline: float | None = None,
            raise_not_sent: bool = False,
        ):
            del timeout_sec, allow_retry, deadline, raise_not_sent
            wsl_rpcs.append(dict(payload))
            return {"ok": True, "pasted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "Claude"}

        plat_wsl._shim_rpc = _wsl_rpc  # type: ignore[method-assign]
        out_wsl = plat_wsl.deliver_text(
            "WSL防误贴B",
            seq_id=21,
            origin_window=wsl_a,
            same_window_verifier=_wsl_verifier_switches,
        )
        self.assertFalse(out_wsl.pasted)
        self.assertTrue(out_wsl.clipboard)
        self.assertEqual(out_wsl.reason, "focus_changed")
        self.assertEqual(len(wsl_rpcs), 1)
        self.assertIs(wsl_rpcs[0].get("force_clipboard_only"), True)

        # 3) Linux X11: same_window_verifier returns True within deadline, but desktop window title switches A -> B
        #    (same XID) before commit -> degrades to persistent clipboard without sending xdotool key!
        plat_lin = LinuxPlatform(
            Config(),
            env={"DISPLAY": ":0"},
            session=LinuxSession(kind="x11", desktop="other", reason="test", x11_display=":0"),
        )
        lin_a = ForegroundWindow(hwnd=0x1234, process="claude", title="Conv A - Claude", bundle_id="claude")
        cur_lin_title = ["Conv A - Claude"]
        plat_lin._which = lambda name: f"/usr/bin/{name}"  # type: ignore[method-assign]
        plat_lin._query_x11_active_xid = lambda **_kw: 0x1234  # type: ignore[method-assign]
        plat_lin._get_x11_foreground_window = lambda **_kw: lin_a  # type: ignore[method-assign]
        plat_lin._query_x11_window_title = lambda xid, **_kw: cur_lin_title[0]  # type: ignore[method-assign]
        plat_lin._is_x11_modifier_held = lambda: False  # type: ignore[method-assign]
        plat_lin._backup_x11_clipboard = lambda *a, **kw: None  # type: ignore[method-assign]
        persisted_clips: list[str] = []
        plat_lin._write_persistent_clipboard = lambda txt, **_kw: (persisted_clips.append(txt) or True)  # type: ignore[method-assign]
        plat_lin.beep = lambda _k: None  # type: ignore[method-assign]

        def _lin_verifier_switches(cur: ForegroundWindow, *, deadline: float | None = None) -> bool:
            del deadline
            cur_lin_title[0] = "Conv B - Claude"
            return cur.title == "Conv A - Claude"

        with mock.patch("agent_voice_input.platform_linux.subprocess.run") as mock_xdo:
            out_lin = plat_lin.deliver_text(
                "X11防误贴B",
                seq_id=22,
                origin_window=lin_a,
                same_window_verifier=_lin_verifier_switches,
            )
        self.assertFalse(out_lin.pasted)
        self.assertTrue(out_lin.clipboard)
        self.assertEqual(out_lin.reason, "focus_changed")
        self.assertEqual(persisted_clips, ["X11防误贴B"])
        mock_xdo.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX-only: macOS swiftc #!/bin/sh compilation cancellation")
    def test_r2_p1_compile_mac_shim_responds_to_stop_evt_and_cleans_tmp(self) -> None:
        import os
        from agent_voice_input import platform_macos as mac_mod
        from agent_voice_input.platform_macos import MacOSPlatform, compile_mac_shim

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cache_dir = tmp / "cache"
            swift_src = tmp / "Dummy.swift"
            swift_src.write_text("let x = 1\n", encoding="utf-8")
            marker = tmp / "started.flag"
            fake_swiftc = tmp / "slow_swiftc.sh"
            fake_swiftc.write_text(
                "#!/bin/sh\n"
                "out=''\n"
                "while [ $# -gt 0 ]; do\n"
                "  if [ \"$1\" = '-o' ]; then shift; out=\"$1\"; fi\n"
                "  shift\n"
                "done\n"
                "if [ -n \"$out\" ]; then echo partial > \"$out\"; fi\n"
                f"echo started > \"{marker}\"\n"
                "sleep 30\n",
                encoding="utf-8",
            )
            fake_swiftc.chmod(0o700)

            stop_evt = threading.Event()

            def _trigger_stop() -> None:
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl and not marker.exists():
                    time.sleep(0.01)
                stop_evt.set()

            stopper = threading.Thread(target=_trigger_stop, daemon=True)
            stopper.start()
            t0 = time.monotonic()
            bin_path, err = compile_mac_shim(
                env={"HOME": str(tmp), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                cache_dir=cache_dir,
                swift_source=swift_src,
                swiftc_bin=str(fake_swiftc),
                stop_evt=stop_evt,
            )
            elapsed = time.monotonic() - t0
            stopper.join(timeout=2.0)

            self.assertIsNone(bin_path)
            self.assertIn("cancelled", err.lower())
            self.assertLess(elapsed, 2.5)
            self.assertEqual(list(cache_dir.glob("*.tmp")), [])

            # Verify MacOSPlatform._build_shim_cmd forwards stop_evt to compile_mac_shim
            seen_stop: list[object] = []

            def _spy_compile(**kw: object) -> tuple[None, str]:
                seen_stop.append(kw.get("stop_evt"))
                return None, "cancelled"

            plat = MacOSPlatform(Config(), env={"HOME": str(tmp)}, cache_dir=cache_dir)
            with mock.patch.object(mac_mod, "compile_mac_shim", side_effect=_spy_compile):
                self.assertIsNone(plat._build_shim_cmd(stop_evt=stop_evt))
            self.assertEqual(seen_stop, [stop_evt])

    def test_r2_p1_popen_thread_start_failure_rolls_back_and_reaps_subprocess(self) -> None:
        import subprocess
        from agent_voice_input import platform_common as pc_mod

        sleep_cmd = [sys.executable, "-u", "-c", "import time; time.sleep(30)"]

        # Case 1: _ShimWriter thread start fails -> spawned subprocess is killed/reaped, pipes closed, clean state
        spawned_1: list[subprocess.Popen[str]] = []
        orig_popen = subprocess.Popen

        def _track_popen_1(*args: object, **kwargs: object) -> subprocess.Popen[str]:
            p = orig_popen(*args, **kwargs)  # type: ignore[arg-type]
            spawned_1.append(p)
            return p

        orig_thread_start = threading.Thread.start

        def _fail_writer_start(self_th: threading.Thread) -> None:
            if self_th.name == "avi-shim-writer":
                raise RuntimeError("can't start new thread (writer)")
            orig_thread_start(self_th)

        bridge1 = _TestShimBridge(lambda: list(sleep_cmd), graceful=False)
        try:
            with (
                mock.patch.object(pc_mod.subprocess, "Popen", side_effect=_track_popen_1),
                mock.patch.object(threading.Thread, "start", _fail_writer_start),
            ):
                with self.assertRaisesRegex(RuntimeError, "writer"):
                    bridge1._ensure_shim()
            self.assertEqual(len(spawned_1), 1)
            p1 = spawned_1[0]
            self.assertIsNotNone(p1.poll())
            self.assertTrue(p1.stdin is None or p1.stdin.closed)
            self.assertTrue(p1.stdout is None or p1.stdout.closed)
            self.assertIsNone(bridge1._shim)
            self.assertIsNone(bridge1._shim_writer)
            self.assertIsNone(bridge1._spawned_shim)
            self.assertEqual(bridge1._live_writers, {})
            self.assertFalse(bridge1._spawning_shim)
        finally:
            bridge1.close()

        # Case 2: reader_th.start() fails after writer started -> writer stopped, subprocess reaped, published refs rolled back
        spawned_2: list[subprocess.Popen[str]] = []

        def _track_popen_2(*args: object, **kwargs: object) -> subprocess.Popen[str]:
            p = orig_popen(*args, **kwargs)  # type: ignore[arg-type]
            spawned_2.append(p)
            return p

        def _fail_reader_start(self_th: threading.Thread) -> None:
            if getattr(self_th, "_target", None) is not None and getattr(self_th._target, "__name__", "") == "_shim_reader":
                raise RuntimeError("can't start new thread (reader)")
            orig_thread_start(self_th)

        bridge2 = _TestShimBridge(lambda: list(sleep_cmd), graceful=False)
        try:
            with (
                mock.patch.object(pc_mod.subprocess, "Popen", side_effect=_track_popen_2),
                mock.patch.object(threading.Thread, "start", _fail_reader_start),
            ):
                with self.assertRaisesRegex(RuntimeError, "reader"):
                    bridge2._ensure_shim()
            self.assertEqual(len(spawned_2), 1)
            p2 = spawned_2[0]
            self.assertIsNotNone(p2.poll())
            self.assertTrue(p2.stdin is None or p2.stdin.closed)
            self.assertTrue(p2.stdout is None or p2.stdout.closed)
            self.assertIsNone(bridge2._shim)
            self.assertIsNone(bridge2._shim_writer)
            self.assertIsNone(bridge2._spawned_shim)
            self.assertEqual(bridge2._live_writers, {})
            self.assertFalse(bridge2._spawning_shim)
        finally:
            bridge2.close()

    @unittest.skipIf(os.name == "nt", "POSIX-only: macOS swiftc #!/bin/sh process-group kill")
    def test_r3_p1_compile_mac_shim_kills_process_group_descendants_fast(self) -> None:
        import os
        import signal
        from agent_voice_input.platform_macos import compile_mac_shim

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cache_dir = tmp / "cache"
            swift_src = tmp / "Dummy.swift"
            swift_src.write_text("let x = 1\n", encoding="utf-8")
            child_pid_file = tmp / "child.pid"
            child_script = tmp / "fake_frontend.py"
            child_script.write_text(
                "import os, sys, time\n"
                "pid_tmp = sys.argv[1] + '.tmp'\n"
                "with open(pid_tmp, 'w', encoding='utf-8') as f:\n"
                "    f.write(str(os.getpid()))\n"
                "os.replace(pid_tmp, sys.argv[1])\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            fake_swiftc = tmp / "driver_swiftc.sh"
            fake_swiftc.write_text(
                "#!/bin/sh\n"
                f"\"{sys.executable}\" \"{child_script}\" \"{child_pid_file}\" &\n"
                "wait\n",
                encoding="utf-8",
            )
            fake_swiftc.chmod(0o700)

            stop_evt = threading.Event()
            child_pid_box: list[int] = []
            t_stop_box: list[float] = []

            def _trigger_stop() -> None:
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and not child_pid_file.exists():
                    time.sleep(0.01)
                if child_pid_file.exists():
                    child_pid_box.append(int(child_pid_file.read_text(encoding="utf-8").strip()))
                t_stop_box.append(time.monotonic())
                stop_evt.set()

            stopper = threading.Thread(target=_trigger_stop, daemon=True)
            stopper.start()
            try:
                bin_path, err = compile_mac_shim(
                    env={"HOME": str(tmp), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                    cache_dir=cache_dir,
                    swift_source=swift_src,
                    swiftc_bin=str(fake_swiftc),
                    stop_evt=stop_evt,
                )
                t_done = time.monotonic()
                stopper.join(timeout=2.0)

                self.assertIsNone(bin_path)
                self.assertIn("cancelled", err.lower())
                self.assertEqual(len(child_pid_box), 1)
                self.assertEqual(len(t_stop_box), 1)
                self.assertLess(t_done - t_stop_box[0], 2.0)
                self.assertEqual(list(cache_dir.glob("*.tmp")), [])

                child_pid = child_pid_box[0]
                dead = False
                reap_dl = time.monotonic() + 2.0
                while time.monotonic() < reap_dl:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        dead = True
                        break
                    time.sleep(0.01)
                self.assertTrue(dead, f"descendant pid {child_pid} survived compile_mac_shim stop")
            finally:
                if child_pid_box:
                    try:
                        os.kill(child_pid_box[0], signal.SIGKILL)
                    except OSError:
                        pass

    def test_r3_p1_macos_paste_fallback_bounds_timeout_and_deadline_ms_by_post_hold_deadline(self) -> None:
        from agent_voice_input import platform_macos as mac_mod
        from agent_voice_input.platform_common import _ShimWriteTimeout
        from agent_voice_input.platform_macos import (
            MACOS_PASTE_CLIP_DEADLINE_MS,
            MACOS_PASTE_CLIP_RPC_TIMEOUT_SEC,
            MacOSPlatform,
        )

        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(
                Config(), env={"HOME": td, "AGENT_VOICE_INPUT_SWIFTC": "none"}, cache_dir=Path(td) / "mc"
            )
            origin = ForegroundWindow(hwnd=88, process="Notes", title="Memo", bundle_id="com.apple.Notes", pid=800)
            plat._has_managed_shim = lambda: True  # type: ignore[method-assign]
            plat._shim_caps = frozenset({"paste_clip"})
            plat._flush_shim_events = lambda timeout_sec=0.05: True  # type: ignore[method-assign]
            plat._query_paste_foreground_window = lambda deadline=None: origin  # type: ignore[method-assign]
            plat.beep = lambda _k: None  # type: ignore[method-assign]

            now = [1000.0]

            with mock.patch.object(mac_mod.time, "monotonic", side_effect=lambda: now[0]):
                # 1) paste_not_sent: first hop consumes 6.5s of 8.0s budget -> 1.5s left for fallback
                calls_1: list[tuple[dict[str, object], float]] = []

                def _rpc_not_sent_1500ms(
                    payload: dict[str, object],
                    timeout_sec: float = 5.0,
                    *,
                    allow_retry: bool = False,
                    deadline: float | None = None,
                    raise_not_sent: bool = False,
                    on_sent: object = None,
                ):
                    del allow_retry, deadline, raise_not_sent, on_sent
                    if payload.get("cmd") == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    calls_1.append((dict(payload), timeout_sec))
                    if not payload.get("force_clipboard_only"):
                        now[0] += 6.5
                        raise _ShimWriteTimeout("shim_stdin_write_timeout", write_status="not_sent")
                    return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "Notes"}

                plat._shim_rpc = _rpc_not_sent_1500ms  # type: ignore[method-assign]
                out_1 = plat.deliver_text("预算扣减1", seq_id=1, origin_window=origin)
                self.assertFalse(out_1.pasted)
                self.assertTrue(out_1.clipboard)
                self.assertEqual(out_1.reason, "paste_not_sent")
                self.assertEqual(len(calls_1), 2)
                self.assertAlmostEqual(calls_1[0][1], MACOS_PASTE_CLIP_RPC_TIMEOUT_SEC, places=3)
                self.assertEqual(calls_1[0][0]["deadline_ms"], MACOS_PASTE_CLIP_DEADLINE_MS)
                self.assertAlmostEqual(calls_1[1][1], 1.5, places=3)
                self.assertEqual(calls_1[1][0]["deadline_ms"], 1150)
                self.assertLess(int(calls_1[1][0]["deadline_ms"]), calls_1[1][1] * 1000)

                # 2) paste_deadline_exceeded: first hop consumes 7.0s -> 1.0s left for fallback
                calls_2: list[tuple[dict[str, object], float]] = []

                def _rpc_dl_exceeded_1000ms(
                    payload: dict[str, object],
                    timeout_sec: float = 5.0,
                    *,
                    allow_retry: bool = False,
                    deadline: float | None = None,
                    raise_not_sent: bool = False,
                    on_sent: object = None,
                ):
                    del allow_retry, deadline, raise_not_sent, on_sent
                    if payload.get("cmd") == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    calls_2.append((dict(payload), timeout_sec))
                    if not payload.get("force_clipboard_only"):
                        now[0] += 7.0
                        return {
                            "ok": True,
                            "posted": False,
                            "clipboard": False,
                            "reason": "paste_deadline_exceeded",
                            "fg_process": "Notes",
                        }
                    return {"ok": True, "posted": False, "clipboard": True, "reason": "clipboard_only", "fg_process": "Notes"}

                plat._shim_rpc = _rpc_dl_exceeded_1000ms  # type: ignore[method-assign]
                out_2 = plat.deliver_text("预算扣减2", seq_id=2, origin_window=origin)
                self.assertFalse(out_2.pasted)
                self.assertTrue(out_2.clipboard)
                self.assertEqual(out_2.reason, "paste_deadline_exceeded")
                self.assertEqual(len(calls_2), 2)
                self.assertAlmostEqual(calls_2[1][1], 1.0, places=3)
                self.assertEqual(calls_2[1][0]["deadline_ms"], 650)
                self.assertLess(int(calls_2[1][0]["deadline_ms"]), calls_2[1][1] * 1000)

                # 3) paste_not_sent: first hop consumes 7.7s -> 0.3s left (<= 0.4s) -> short-circuit skip fallback
                calls_3: list[dict[str, object]] = []

                def _rpc_not_sent_exhausted(
                    payload: dict[str, object],
                    timeout_sec: float = 5.0,
                    *,
                    allow_retry: bool = False,
                    deadline: float | None = None,
                    raise_not_sent: bool = False,
                    on_sent: object = None,
                ):
                    del timeout_sec, allow_retry, deadline, raise_not_sent, on_sent
                    if payload.get("cmd") == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    calls_3.append(dict(payload))
                    now[0] += 7.7
                    raise _ShimWriteTimeout("shim_stdin_write_timeout", write_status="not_sent")

                plat._shim_rpc = _rpc_not_sent_exhausted  # type: ignore[method-assign]
                out_3 = plat.deliver_text("预算耗尽跳过1", seq_id=3, origin_window=origin)
                self.assertFalse(out_3.pasted)
                self.assertFalse(out_3.clipboard)
                self.assertEqual(out_3.reason, "paste_not_sent")
                self.assertEqual(len(calls_3), 1)

                # 4) paste_deadline_exceeded: first hop consumes 7.8s -> 0.2s left (<= 0.4s) -> short-circuit skip fallback
                calls_4: list[dict[str, object]] = []

                def _rpc_dl_exceeded_exhausted(
                    payload: dict[str, object],
                    timeout_sec: float = 5.0,
                    *,
                    allow_retry: bool = False,
                    deadline: float | None = None,
                    raise_not_sent: bool = False,
                    on_sent: object = None,
                ):
                    del timeout_sec, allow_retry, deadline, raise_not_sent, on_sent
                    if payload.get("cmd") == "key_state":
                        return {"ok": True, "hotkey_held": False}
                    calls_4.append(dict(payload))
                    now[0] += 7.8
                    return {
                        "ok": True,
                        "posted": False,
                        "clipboard": False,
                        "reason": "paste_deadline_exceeded",
                        "fg_process": "Notes",
                    }

                plat._shim_rpc = _rpc_dl_exceeded_exhausted  # type: ignore[method-assign]
                out_4 = plat.deliver_text("预算耗尽跳过2", seq_id=4, origin_window=origin)
                self.assertFalse(out_4.pasted)
                self.assertFalse(out_4.clipboard)
                self.assertEqual(out_4.reason, "paste_not_sent")
                self.assertEqual(len(calls_4), 1)

                # 5) Already-exhausted deadline before primary paste RPC -> short-circuit without sending any RPC
                calls_5: list[dict[str, object]] = []

                def _rpc_must_not_send(
                    payload: dict[str, object],
                    timeout_sec: float = 5.0,
                    *,
                    allow_retry: bool = False,
                    deadline: float | None = None,
                    raise_not_sent: bool = False,
                    on_sent: object = None,
                ):
                    del timeout_sec, allow_retry, deadline, raise_not_sent, on_sent
                    calls_5.append(dict(payload))
                    return {"ok": True, "posted": True, "clipboard": True}

                plat._shim_rpc = _rpc_must_not_send  # type: ignore[method-assign]
                out_5 = plat._deliver_cmd_v_via_shim_clip(
                    "入参预算已耗尽",
                    origin_window=origin,
                    expected_fg=origin,
                    is_beep_suppressed=lambda: True,
                    deadline=now[0] + 0.3,
                )
                self.assertFalse(out_5.pasted)
                self.assertFalse(out_5.clipboard)
                self.assertEqual(out_5.reason, "paste_not_sent")
                self.assertEqual(calls_5, [])

    def test_platform_paste_settle_alignment_and_wsl_clipboard_changed(self) -> None:
        from agent_voice_input import daemon as daemon_mod
        from agent_voice_input import daemon_pipeline as dp_mod
        from agent_voice_input import platform_linux as linux_mod
        from agent_voice_input import platform_macos as mac_mod
        from agent_voice_input import platform_wsl as wsl_mod
        from agent_voice_input.config import Config
        from agent_voice_input.linux_env import LinuxSession
        from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome
        from agent_voice_input.platform_linux import LinuxPlatform
        from agent_voice_input.platform_macos import MacOSPlatform
        from agent_voice_input.platform_wsl import WslPlatform

        self.assertEqual(wsl_mod.WSL_CLIP_RESTORE_DELAY_SEC, 1.2)
        self.assertEqual(WslPlatform.clipboard_paste_settle_sec, 1.2)
        self.assertEqual(WslPlatform.async_clipboard_restore_sec, 1.2)
        self.assertEqual(mac_mod.MACOS_CLIP_RESTORE_DELAY_SEC, 2.5)
        self.assertEqual(MacOSPlatform.clipboard_paste_settle_sec, mac_mod.MACOS_CLIP_RESTORE_DELAY_SEC)
        self.assertEqual(MacOSPlatform.async_clipboard_restore_sec, mac_mod.MACOS_CLIP_RESTORE_DELAY_SEC)
        self.assertEqual(linux_mod.X11_CLIP_RESTORE_DELAY_SEC, 1.2)
        self.assertEqual(linux_mod.X11_PASTE_SETTLE_SEC, 1.2)

        class _PlainPlatform:
            def close(self) -> None:
                pass

        class _DummyAsr:
            provider_name = "dummy"

            def close(self) -> None:
                pass

        class _DummyRefiner:
            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            env_iso = {"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(Path(td) / "rt")}
            now = [100.0]
            cfg = Config()

            wsl_plat = WslPlatform(cfg, env=env_iso)
            mac_plat = MacOSPlatform(cfg, env=env_iso)
            x11_plat = LinuxPlatform(
                cfg,
                env={**env_iso, "DISPLAY": ":0"},
                session=LinuxSession(kind="x11", desktop="gnome", reason="x11_display", x11_display=":0"),
            )
            wayland_plat = LinuxPlatform(
                cfg,
                env={**env_iso, "WAYLAND_DISPLAY": "wayland-0"},
                session=LinuxSession(kind="wayland", desktop="gnome", reason="wayland_display", wayland_display="wayland-0"),
            )
            plain_plat = _PlainPlatform()
            try:
                self.assertEqual(x11_plat.clipboard_paste_settle_sec, 1.2)
                self.assertEqual(x11_plat.async_clipboard_restore_sec, 0.0)
                self.assertEqual(wayland_plat.clipboard_paste_settle_sec, 0.0)
                self.assertEqual(wayland_plat.async_clipboard_restore_sec, 0.0)

                d_wsl = daemon_mod.VoiceInputDaemon(
                    cfg,
                    env=env_iso,
                    runtime_dir=Path(td) / "rt_wsl",
                    platform=wsl_plat,
                    asr_provider=_DummyAsr(),  # type: ignore[arg-type]
                    refiner=_DummyRefiner(),  # type: ignore[arg-type]
                    clock_fn=lambda: now[0],
                    sleep_fn=lambda _: None,
                )
                d_mac = daemon_mod.VoiceInputDaemon(
                    cfg,
                    env=env_iso,
                    runtime_dir=Path(td) / "rt_mac",
                    platform=mac_plat,
                    asr_provider=_DummyAsr(),  # type: ignore[arg-type]
                    refiner=_DummyRefiner(),  # type: ignore[arg-type]
                    clock_fn=lambda: now[0],
                    sleep_fn=lambda _: None,
                )
                d_x11 = daemon_mod.VoiceInputDaemon(
                    cfg,
                    env=env_iso,
                    runtime_dir=Path(td) / "rt_x11",
                    platform=x11_plat,
                    asr_provider=_DummyAsr(),  # type: ignore[arg-type]
                    refiner=_DummyRefiner(),  # type: ignore[arg-type]
                    clock_fn=lambda: now[0],
                    sleep_fn=lambda _: None,
                )
                d_wayland = daemon_mod.VoiceInputDaemon(
                    cfg,
                    env=env_iso,
                    runtime_dir=Path(td) / "rt_wayland",
                    platform=wayland_plat,
                    asr_provider=_DummyAsr(),  # type: ignore[arg-type]
                    refiner=_DummyRefiner(),  # type: ignore[arg-type]
                    clock_fn=lambda: now[0],
                    sleep_fn=lambda _: None,
                )
                d_plain = daemon_mod.VoiceInputDaemon(
                    cfg,
                    env=env_iso,
                    runtime_dir=Path(td) / "rt_plain",
                    platform=plain_plat,
                    asr_provider=_DummyAsr(),  # type: ignore[arg-type]
                    refiner=_DummyRefiner(),  # type: ignore[arg-type]
                    clock_fn=lambda: now[0],
                    sleep_fn=lambda _: None,
                )
                d_override = daemon_mod.VoiceInputDaemon(
                    cfg,
                    env=env_iso,
                    runtime_dir=Path(td) / "rt_ov",
                    platform=wsl_plat,
                    asr_provider=_DummyAsr(),  # type: ignore[arg-type]
                    refiner=_DummyRefiner(),  # type: ignore[arg-type]
                    clock_fn=lambda: now[0],
                    sleep_fn=lambda _: None,
                    paste_settle_sec=0.0,
                )
                self.assertEqual(d_wsl._paste_settle_sec, 1.2)
                self.assertEqual(d_mac._paste_settle_sec, mac_mod.MACOS_CLIP_RESTORE_DELAY_SEC)
                self.assertEqual(d_x11._paste_settle_sec, 1.2)
                self.assertEqual(d_wayland._paste_settle_sec, 0.0)
                self.assertEqual(d_plain._paste_settle_sec, dp_mod.DEFAULT_PASTE_SETTLE_SEC)
                self.assertEqual(d_override._paste_settle_sec, 0.0)

                # _note_clipboard_paste paces consecutive clipboard pastes by platform restore window,
                # while direct delivery (used_clipboard_paste=False) adds 0 delay.
                d_wsl._note_clipboard_paste(PasteOutcome(True, False, "tmux", "WindowsTerminal", used_clipboard_paste=False))
                self.assertLess(d_wsl._clipboard_busy_until, 0.0)
                d_wsl._note_clipboard_paste(PasteOutcome(True, True, "ok", "WindowsTerminal", used_clipboard_paste=True))
                self.assertAlmostEqual(d_wsl._clipboard_busy_until, 101.2, places=6)
                d_mac._note_clipboard_paste(PasteOutcome(True, True, "ok", "Notes", used_clipboard_paste=True))
                self.assertAlmostEqual(
                    d_mac._clipboard_busy_until,
                    100.0 + mac_mod.MACOS_CLIP_RESTORE_DELAY_SEC,
                    places=6,
                )
                d_x11._note_clipboard_paste(PasteOutcome(True, True, "ok", "kitty", used_clipboard_paste=True))
                self.assertAlmostEqual(d_x11._clipboard_busy_until, 101.2, places=6)
                d_wayland._note_clipboard_paste(PasteOutcome(True, True, "ok", "kitty", used_clipboard_paste=True))
                self.assertAlmostEqual(d_wayland._clipboard_busy_until, 100.0, places=6)

                # WSL deliver_text propagates clipboard_changed cleanly and updates _last_clipboard_paste_mono only on used_clipboard_paste=True.
                origin = ForegroundWindow(77, "WindowsTerminal", "codex")
                wsl_plat._shim_rpc = lambda payload, **kw: (  # type: ignore[method-assign]
                    {"ok": True, "hotkey_held": False}
                    if payload.get("cmd") == "key_state"
                    else {"ok": True, "pasted": False, "clipboard": False, "reason": "clipboard_changed", "fg_process": "WindowsTerminal"}
                )
                out_chg = wsl_plat.deliver_text("hello", seq_id=1, target_hwnd=77, origin_window=origin)
                self.assertEqual((out_chg.pasted, out_chg.clipboard, out_chg.reason, out_chg.used_clipboard_paste), (False, False, "clipboard_changed", False))
                self.assertEqual(wsl_plat._last_clipboard_paste_mono, 0.0)

                wsl_plat._shim_rpc = lambda payload, **kw: (  # type: ignore[method-assign]
                    {"ok": True, "hotkey_held": False}
                    if payload.get("cmd") == "key_state"
                    else {"ok": True, "pasted": True, "clipboard": True, "reason": "ok", "fg_process": "WindowsTerminal"}
                )
                out_ok = wsl_plat.deliver_text("hello", seq_id=2, target_hwnd=77, origin_window=origin)
                self.assertEqual((out_ok.pasted, out_ok.clipboard, out_ok.reason, out_ok.used_clipboard_paste), (True, True, "ok", True))
                self.assertGreater(wsl_plat._last_clipboard_paste_mono, 0.0)
            finally:
                wsl_plat.close()
                mac_plat.close()
                x11_plat.close()
                wayland_plat.close()

    def test_cli_once_and_retry_wait_remaining_async_restore_before_close(self) -> None:
        from agent_voice_input import cli_run as cli_run_mod
        from agent_voice_input import daemon_pipeline as dp_mod
        from agent_voice_input.config import Config
        from agent_voice_input.platform_common import ForegroundWindow, PasteOutcome

        wav = self._voiced_wav()

        class _AsyncRestoreStubPlatform:
            def __init__(self, restore_sec: float) -> None:
                self.async_clipboard_restore_sec = restore_sec
                self._last_clipboard_paste_mono = 0.0
                self.events: list[tuple[str, float]] = []

            def probe_standalone_foreground_window(self) -> ForegroundWindow:
                return ForegroundWindow(101, "WindowsTerminal", "codex")

            def close(self) -> None:
                self.events.append(("close", 0.0))

        with tempfile.TemporaryDirectory() as td:
            wav_path = Path(td) / "sample.wav"
            wav_path.write_bytes(wav)
            env_iso = {"HOME": td, "AGENT_VOICE_INPUT_RUNTIME_DIR": str(Path(td) / "rt")}

            def _run_case(
                *,
                audio_source: str,
                dry_run: bool,
                restore_sec: float,
                paste_outcome: PasteOutcome | None,
                now_seq: list[float],
                paste_ts: float = 0.0,
                host_platform: str = "darwin",
                wsl_host: bool = False,
                extra_env: dict[str, str] | None = None,
                sleep_exc: BaseException | None = None,
            ) -> tuple[int | None, list[tuple[str, float]]]:
                plat = _AsyncRestoreStubPlatform(restore_sec)
                case_env = dict(env_iso)
                if extra_env:
                    case_env.update(extra_env)
                idx = [0]

                def _fake_mono() -> float:
                    i = min(idx[0], len(now_seq) - 1)
                    idx[0] += 1
                    return now_seq[i]

                def _fake_sleep(sec: float) -> None:
                    plat.events.append(("sleep", float(sec)))
                    if sleep_exc is not None:
                        raise sleep_exc

                def _fake_pipeline(raw_wav: object, **kw: object) -> dp_mod.PipelineResult:
                    del raw_wav, kw
                    if paste_ts > 0.0:
                        plat._last_clipboard_paste_mono = paste_ts
                    return dp_mod.PipelineResult(
                        seq_id=1,
                        audio_source=audio_source,
                        ok=True,
                        final_text="ok",
                        paste=paste_outcome,
                    )

                with (
                    mock.patch.object(cli_run_mod.sys, "platform", host_platform),
                    mock.patch("agent_voice_input.platform_wsl.is_wsl", return_value=wsl_host),
                    mock.patch("agent_voice_input.daemon.create_platform", return_value=plat),
                    mock.patch("agent_voice_input.daemon_pipeline.run_pipeline_once", side_effect=_fake_pipeline),
                    mock.patch.object(cli_run_mod.time, "monotonic", side_effect=_fake_mono),
                    mock.patch.object(cli_run_mod.time, "sleep", side_effect=_fake_sleep),
                ):
                    if sleep_exc is not None:
                        with self.assertRaises(type(sleep_exc)):
                            cli_run_mod._run_wav_or_live(
                                wav_file=wav_path,
                                audio_source=audio_source,
                                duration=0.0,
                                dry_run=dry_run,
                                title=None,
                                cfg=Config(),
                                env=case_env,
                            )
                        return None, plat.events
                    rc = cli_run_mod._run_wav_or_live(
                        wav_file=wav_path,
                        audio_source=audio_source,
                        duration=0.0,
                        dry_run=dry_run,
                        title=None,
                        cfg=Config(),
                        env=case_env,
                    )
                return rc, plat.events

            # 1) WSL retry with used_clipboard_paste=True and 0.12s already elapsed since deliver_text -> sleeps 1.08s BEFORE close()
            rc1, ev1 = _run_case(
                audio_source="retry",
                dry_run=False,
                restore_sec=1.2,
                paste_outcome=PasteOutcome(True, True, "ok", "WindowsTerminal", used_clipboard_paste=True),
                now_seq=[10.10, 10.12],
                paste_ts=10.00,
                host_platform="linux",
                wsl_host=True,
            )
            self.assertEqual(rc1, 0)
            self.assertEqual([e[0] for e in ev1], ["sleep", "close"])
            self.assertAlmostEqual(ev1[0][1], 1.08, places=4)

            # 2) macOS once with used_clipboard_paste=True (no explicit _last_clipboard_paste_mono) -> sleeps remaining <= 1.2s BEFORE close()
            rc2, ev2 = _run_case(
                audio_source="file",
                dry_run=False,
                restore_sec=1.2,
                paste_outcome=PasteOutcome(True, True, "ok", "Notes", used_clipboard_paste=True),
                now_seq=[20.00, 20.03],
                host_platform="darwin",
            )
            self.assertEqual(rc2, 0)
            self.assertEqual([e[0] for e in ev2], ["sleep", "close"])
            self.assertAlmostEqual(ev2[0][1], 1.17, places=4)

            # 2b) macOS synchronous pbcopy fallback sets async_clipboard_restore_sec=0.0 -> zero wasted 1200ms sleep
            rc2b, ev2b = _run_case(
                audio_source="file",
                dry_run=False,
                restore_sec=0.0,
                paste_outcome=PasteOutcome(True, True, "ok", "Notes", used_clipboard_paste=True),
                now_seq=[21.00, 21.01],
                paste_ts=0.0,
                host_platform="darwin",
            )
            self.assertEqual(rc2b, 0)
            self.assertEqual(ev2b, [("close", 0.0)])

            # 2c) Native Linux X11 once/retry with armed 1.2s async restore -> sleeps remaining 1.05s BEFORE close()
            rc2c, ev2c = _run_case(
                audio_source="retry",
                dry_run=False,
                restore_sec=1.2,
                paste_outcome=PasteOutcome(True, True, "ok", "kitty", used_clipboard_paste=True),
                now_seq=[25.10, 25.15],
                paste_ts=25.00,
                host_platform="linux",
                wsl_host=False,
                extra_env={"DISPLAY": ":0"},
            )
            self.assertEqual(rc2c, 0)
            self.assertEqual([e[0] for e in ev2c], ["sleep", "close"])
            self.assertAlmostEqual(ev2c[0][1], 1.05, places=4)

            # 3) Already past restore window (e.g. slow archive transcode) -> no extra sleep
            rc3, ev3 = _run_case(
                audio_source="retry",
                dry_run=False,
                restore_sec=1.2,
                paste_outcome=PasteOutcome(True, True, "ok", "WindowsTerminal", used_clipboard_paste=True),
                now_seq=[31.30, 31.31],
                paste_ts=30.00,
                host_platform="linux",
                wsl_host=True,
            )
            self.assertEqual(rc3, 0)
            self.assertEqual(ev3, [("close", 0.0)])

            xdg_wl = Path(td) / "xdg_wl"
            xdg_wl.mkdir(parents=True, exist_ok=True)
            (xdg_wl / "wayland-0").write_bytes(b"")

            # 4) Direct delivery (used_clipboard_paste=False), clipboard-only fallback, dry_run, Linux X11 no-backup, and Wayland -> zero wait
            for label, src, dr, rsec, pout, hplat, is_wsl_flag, env_ov in (
                ("direct_tmux", "retry", False, 1.2, PasteOutcome(True, False, "tmux", "Ghostty", used_clipboard_paste=False), "darwin", False, None),
                ("focus_fallback", "file", False, 1.2, PasteOutcome(False, True, "focus_changed", "Chrome", used_clipboard_paste=False), "linux", True, None),
                ("dry_run", "file", True, 1.2, None, "darwin", False, None),
                ("linux_x11_no_backup", "retry", False, 0.0, PasteOutcome(True, True, "ok", "kitty", used_clipboard_paste=True), "linux", False, {"DISPLAY": ":0"}),
                ("linux_wayland", "file", False, 0.0, PasteOutcome(False, True, "manual_paste", "", used_clipboard_paste=False), "linux", False, {"WAYLAND_DISPLAY": "wayland-0", "XDG_RUNTIME_DIR": str(xdg_wl)}),
            ):
                rc_no, ev_no = _run_case(
                    audio_source=src,
                    dry_run=dr,
                    restore_sec=rsec,
                    paste_outcome=pout,
                    now_seq=[40.0, 40.0],
                    host_platform=hplat,
                    wsl_host=is_wsl_flag,
                    extra_env=env_ov,
                )
                self.assertEqual(rc_no, 0, msg=label)
                self.assertEqual(ev_no, [("close", 0.0)], msg=label)

            # 5) KeyboardInterrupt during async clipboard restore wait still guarantees plat.close() and propagates interrupt
            rc_ki, ev_ki = _run_case(
                audio_source="retry",
                dry_run=False,
                restore_sec=1.2,
                paste_outcome=PasteOutcome(True, True, "ok", "WindowsTerminal", used_clipboard_paste=True),
                now_seq=[50.10, 50.12],
                paste_ts=50.00,
                host_platform="linux",
                wsl_host=True,
                sleep_exc=KeyboardInterrupt(),
            )
            self.assertIsNone(rc_ki)
            self.assertEqual([e[0] for e in ev_ki], ["sleep", "close"])
            self.assertAlmostEqual(ev_ki[0][1], 1.08, places=4)


if __name__ == "__main__":
    unittest.main()
