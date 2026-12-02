"""Deterministic tests for Phase 1B-1: _shim_rpc core, WSL/macOS focus & delivery safety."""
from __future__ import annotations

import inspect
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

    def _build_shim_cmd(self) -> list[str] | None:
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
            self.assertLess(dt, 0.45, f"queue.Empty must not retry or double timeout ({dt:.3f}s)")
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
            release_build.wait(timeout=5.0)
            return [sys.executable, "-u", "-c", ok_script]

        bridge = _TestShimBridge(_slow_factory, graceful=True)
        try:
            t0 = time.monotonic()
            res_cold = bridge._shim_rpc({"cmd": "ping"}, timeout_sec=0.12)
            dt = time.monotonic() - t0
            self.assertIsNone(res_cold)
            self.assertLess(dt, 0.45, f"hot-path _ensure_shim must fast-fail at deadline ({dt:.3f}s)")
            self.assertTrue(entered_build.wait(timeout=1.0), "background ensure must have started")

            # Once cold build finishes in background, subsequent hot-path RPC hits the ready shim.
            release_build.set()
            res_warm = bridge._shim_rpc({"cmd": "ping"}, timeout_sec=3.0)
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
            threading.Timer(0.05, lambda: tok.cancel("user_stop")).start()
            t0 = time.monotonic()
            with self.assertRaises(OperationCancelled) as cm:
                bridge._shim_rpc({"cmd": "hang"}, timeout_sec=5.0, cancel_token=tok)
            dt = time.monotonic() - t0
            self.assertEqual(cm.exception.reason, "user_stop")
            self.assertLess(dt, 0.4, f"cancel_token must wake pending RPC promptly ({dt:.3f}s)")
            with bridge._shim_lock:
                self.assertEqual(bridge._pending, {})
        finally:
            bridge.close()

        # Also wake _ensure_shim waiting on a slow cold start.
        release_build = threading.Event()
        bridge2 = _TestShimBridge(
            lambda: (release_build.wait(timeout=5.0), [sys.executable, "-u", "-c", hang_script])[1],
            graceful=True,
        )
        try:
            tok2 = CancelToken()
            threading.Timer(0.05, lambda: tok2.cancel("abort_cold")).start()
            t0 = time.monotonic()
            with self.assertRaises(OperationCancelled) as cm2:
                bridge2._shim_rpc({"cmd": "ping"}, timeout_sec=5.0, cancel_token=tok2)
            dt2 = time.monotonic() - t0
            self.assertEqual(cm2.exception.reason, "abort_cold")
            self.assertLess(dt2, 0.4, f"cancel_token must wake _ensure_shim wait promptly ({dt2:.3f}s)")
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

            def _rpc_timeout(payload: dict[str, object], timeout_sec: float = 3.0, *, allow_retry: bool = True):
                del payload, timeout_sec
                seen_retries.append(allow_retry)
                raise queue.Empty()

            plat._shim_rpc = _rpc_timeout  # type: ignore[method-assign]
            fg_to = plat.get_foreground_window()
            self.assertTrue(fg_to.origin_drifted)
            self.assertEqual(seen_retries, [False])

            plat._shim_rpc = lambda payload, timeout_sec=3.0, *, allow_retry=True: {  # type: ignore[method-assign]
                "ok": True,
                "hwnd": 0,
                "process": "",
                "title": "",
            }
            fg_empty = plat.get_foreground_window()
            self.assertTrue(fg_empty.origin_drifted)

            # 3) Passing failed origin_window into deliver_text MUST force clipboard-only (never blind paste)
            paste_reqs: list[dict[str, object]] = []

            def _fake_paste_rpc(payload: dict[str, object], timeout_sec: float = 5.0, *, allow_retry: bool = False):
                del timeout_sec, allow_retry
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
            plat._shim_rpc = lambda payload, timeout_sec=3.0, *, allow_retry=False: (  # type: ignore[method-assign]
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

        def _rpc_idle_stuck(payload: dict[str, object], timeout_sec: float = 5.0, *, allow_retry: bool = False):
            del allow_retry
            if payload.get("cmd") == "key_state":
                seen_ks_timeouts.append(float(timeout_sec))
                return {"ok": True, "hotkey_held": True}
            paste_reqs.append(dict(payload))
            return {"ok": True, "pasted": False, "clipboard": True, "reason": "hotkey_held", "fg_process": "WindowsTerminal"}

        plat._shim_rpc = _rpc_idle_stuck  # type: ignore[method-assign]
        with (
            mock.patch.object(wsl_mod.time, "monotonic", side_effect=lambda: fake_now[0]),
            mock.patch.object(wsl_mod, "sleep_cooperative", side_effect=_fake_sleep),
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
            fake_now[0] = 300.0
            paste_reqs.clear()
            plat._rec_mode = "winmm"
            self.assertTrue(plat.is_recording)

            def _rpc_long_ptt(payload: dict[str, object], timeout_sec: float = 5.0, *, allow_retry: bool = False):
                del timeout_sec, allow_retry
                if payload.get("cmd") == "key_state":
                    if fake_now[0] - 300.0 < 8.5:
                        plat._rec_mode = "winmm"
                        return {"ok": True, "hotkey_held": True}
                    plat._rec_mode = ""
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
        self.assertLess(time.monotonic() - t0, 0.05)
        self.assertEqual(enqueued, [{"cmd": "beep", "kind": "start", "seq_id": 0}])

        # stop_recording drain wakes immediately when close_evt is set (does not sleep full 3.0s).
        plat._rec_mode = "winmm"
        threading.Timer(0.05, plat._close_evt.set).start()
        t_drain0 = time.monotonic()
        wav, src = plat.stop_recording(drain=True)
        dt_drain = time.monotonic() - t_drain0
        self.assertEqual((wav, src), (b"", "winmm"))
        self.assertLess(dt_drain, 0.5, f"drain must wake on _close_evt instead of sleeping 3.0s ({dt_drain:.3f}s)")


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

            def _rpc_deadline_then_fb(payload: dict[str, object], timeout_sec: float = 5.0, *, allow_retry: bool = False):
                del timeout_sec, allow_retry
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
            out = plat.deliver_text("写前超时不丢字", seq_id=1, origin_window=origin, fallback_clipboard_text="兜底保字全文")
            self.assertFalse(out.pasted)
            self.assertTrue(out.clipboard, "pre-write paste_deadline_exceeded must safely persist clipboard")
            self.assertEqual(out.reason, "paste_deadline_exceeded")
            self.assertEqual(beeps, ["focus"])
            self.assertEqual(pbcopy_calls, [], "single pasteboard owner via shim force_clipboard_only, zero pbcopy")
            fb_rpcs = [r for r in rpc_log if r.get("cmd") == "paste_cmd_v" and r.get("force_clipboard_only")]
            self.assertEqual(len(fb_rpcs), 1)
            self.assertEqual(fb_rpcs[0].get("text"), "兜底保字全文")

    def test_macos_tmux_paste_timeout_unknown_never_falls_through_to_cmd_v(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Case 1: TMUX env branch (with AND without origin_window)
            env_tmux = {"HOME": td, "TMUX": "/tmp/fake-tmux,123,0", "AGENT_VOICE_INPUT_SWIFTC": "none"}
            plat1 = MacOSPlatform(Config(), env=env_tmux, cache_dir=Path(td) / "c1")
            fg_term = ForegroundWindow(hwnd=55, process="Terminal", title="zsh", bundle_id="com.apple.Terminal", pid=500, tty="/dev/ttys001")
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
            plat2._query_paste_foreground_window = lambda deadline=None: fg_term  # type: ignore[method-assign]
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

    def test_macos_unmanaged_audio_status_respects_short_timeout_and_never_compiles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plat = MacOSPlatform(Config(), env={"HOME": td}, cache_dir=Path(td) / "empty_cache")
            seen_timeouts: list[float] = []

            with (
                mock.patch.object(mac_mod.sys, "platform", "darwin"),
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


if __name__ == "__main__":
    unittest.main()
