from __future__ import annotations

import io
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

import agent_voice_input.cli as cli_mod
import agent_voice_input.cli_run as cli_run_mod
from agent_voice_input._vendor.py_zerokit import file_lock as _zerokit_file_lock
from agent_voice_input.config import ensure_secure_dir
from agent_voice_input.control_ipc import control_endpoint_path


class _VirtualClock:
    """Deterministic monotonic clock + sleep stub with zero real waiting."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        dt = float(seconds)
        self.sleeps.append(dt)
        self.now += max(0.0, dt)

    def as_time_module(self) -> _ScopedTimeModule:
        return _ScopedTimeModule(self)


class _ScopedTimeModule:
    """Module-scoped ``time`` proxy for ``cli_run`` that never mutates global ``time``."""

    def __init__(self, clock: _VirtualClock) -> None:
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock.monotonic()

    def sleep(self, seconds: float) -> None:
        self._clock.sleep(seconds)

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def _base_env(td: str, rt_dir: Path) -> dict[str, str]:
    home = ensure_secure_dir(Path(td) / "home")
    local_app = ensure_secure_dir(Path(td) / "local")
    return {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(local_app),
        "AGENT_VOICE_INPUT_RUNTIME_DIR": str(rt_dir),
        "DASHSCOPE_API_KEY": "sk-unit-dummy-000000",
    }


class RestartBusyGuardTests(unittest.TestCase):
    def _run_restart_cli(
        self,
        argv: list[str],
        env: dict[str, str],
        *,
        probe_side_effect: Any = None,
        clock: _VirtualClock | None = None,
        mac_preflight: cli_run_mod._MacosGuiPreflight | None = None,
        linux_err: str | None = None,
        stop_rc: int = 0,
        start_rc: int = 0,
    ) -> tuple[int, str, str, mock.MagicMock, mock.MagicMock, mock.MagicMock]:
        out, err = io.StringIO(), io.StringIO()
        pf = (
            cli_run_mod._MacosGuiPreflight(checked=False)
            if mac_preflight is None
            else mac_preflight
        )
        clk = clock or _VirtualClock()
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(cli_run_mod, "_macos_gui_preflight", return_value=pf),
            mock.patch.object(cli_run_mod, "_linux_desktop_preflight", return_value=linux_err),
            mock.patch.object(cli_run_mod, "_cmd_stop", return_value=stop_rc) as m_stop,
            mock.patch.object(cli_run_mod, "_wait_daemon_lock_free", return_value=True),
            mock.patch.object(cli_run_mod, "_cmd_start", return_value=start_rc) as m_start,
            mock.patch.object(cli_run_mod, "time", clk.as_time_module()),
            mock.patch("agent_voice_input.cli_common._is_macbook_laptop", return_value=False),
            mock.patch(
                "agent_voice_input.control_ipc.probe_daemon_status",
                side_effect=probe_side_effect,
            ) as m_probe,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = cli_mod.main(argv)
        return rc, out.getvalue(), err.getvalue(), m_probe, m_stop, m_start

    def test_restart_parser_supports_force_and_common_flags(self) -> None:
        parser = cli_mod._build_parser()
        ns_default = parser.parse_args(["restart"])
        self.assertEqual(ns_default.subcmd, "restart")
        self.assertFalse(ns_default.force)

        ns_force = parser.parse_args(
            ["restart", "--force", "--asr-model", "qwen3-asr-flash", "--effort", "low"]
        )
        self.assertTrue(ns_force.force)
        self.assertEqual(ns_force.asr_model, "qwen3-asr-flash")
        self.assertEqual(ns_force.effort, "low")

        help_text = parser.format_help()
        self.assertIn("restart", help_text)
        sub_actions = [a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)]
        restart_help = sub_actions[0].choices["restart"].format_help()
        self.assertIn("--force", restart_help)

    def test_classify_daemon_busy_status_matrix(self) -> None:
        fn = cli_run_mod._classify_daemon_busy_status
        self.assertEqual(fn({"ok": True, "state": "recording", "pending_count": 0}), ("recording", "recording", 0))
        self.assertEqual(fn({"ok": True, "state": "recording", "pending_count": 2}), ("recording", "recording", 2))
        self.assertEqual(fn({"ok": True, "state": "recognizing", "pending_count": 0}), ("inflight", "recognizing", 0))
        self.assertEqual(fn({"ok": True, "state": "refining", "pending_count": 1}), ("inflight", "refining", 1))
        self.assertEqual(fn({"ok": True, "state": "idle", "pending_count": 1}), ("inflight", "idle", 1))
        self.assertEqual(fn({"ok": True, "state": "idle", "pending_count": 0}), ("idle", "idle", 0))
        self.assertEqual(fn({"ok": True, "state": "starting", "pending_count": 0}), ("idle", "starting", 0))
        self.assertEqual(fn({"ok": True, "state": "idle", "pending_count": True}), ("idle", "idle", 0))
        self.assertEqual(fn({"ok": True, "state": "idle", "pending_count": "bad"}), ("idle", "idle", 0))
        self.assertEqual(fn({"ok": False, "state": "stopped"}), ("stopped", "stopped", 0))
        self.assertEqual(fn({"ok": False, "state": "unresponsive"}), ("unresponsive", "unresponsive", 0))
        self.assertEqual(fn({"ok": False, "state": "error"}), ("unresponsive", "error", 0))

    def test_recording_state_refuses_immediately_without_waiting_or_stopping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            clk = _VirtualClock()

            rc, _out, err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=[{"ok": True, "state": "recording", "pending_count": 0}],
                clock=clk,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(m_probe.call_count, 1)
            self.assertEqual(clk.sleeps, [])
            m_stop.assert_not_called()
            m_start.assert_not_called()
            self.assertIn("daemon busy", err)
            self.assertIn("recording", err)
            self.assertIn("untouched", err)
            self.assertIn("--force", err)

    def test_inflight_transitions_to_idle_and_completes_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            clk = _VirtualClock(start=10.0)
            statuses = [
                {"ok": True, "state": "recognizing", "pending_count": 1},
                {"ok": True, "state": "refining", "pending_count": 1},
                {"ok": True, "state": "idle", "pending_count": 1},
                {"ok": True, "state": "idle", "pending_count": 0},
            ]

            rc, _out, err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=statuses,
                clock=clk,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(m_probe.call_count, 4)
            self.assertEqual(clk.sleeps, [0.3, 0.3, 0.3])
            m_stop.assert_called_once()
            m_start.assert_called_once()
            self.assertIn("recognizing (pending=1)", err)
            self.assertIn("10s", err)
            self.assertIn("Ctrl+C", err)
            self.assertIn("--force", err)

    def test_idle_with_pending_count_waits_until_drained(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            clk = _VirtualClock()
            statuses = [
                {"ok": True, "state": "idle", "pending_count": 1},
                {"ok": True, "state": "idle", "pending_count": 0},
            ]

            rc, _out, err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=statuses,
                clock=clk,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(m_probe.call_count, 2)
            self.assertEqual(clk.sleeps, [0.3])
            m_stop.assert_called_once()
            m_start.assert_called_once()
            self.assertIn("idle (pending=1)", err)

    def test_inflight_timeout_exhausts_budget_and_refuses_without_stopping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            start = 50.0
            deadline = start + cli_run_mod.RESTART_INFLIGHT_WAIT_SEC
            clk = _VirtualClock(start=start)
            probe_timeouts: list[tuple[float, float]] = []

            def _always_refining(_rt: Path, *, timeout_sec: float = 1.0) -> dict[str, Any]:
                rem = deadline - clk.now
                probe_timeouts.append((timeout_sec, rem))
                self.assertGreater(rem, 0.0)
                self.assertGreater(timeout_sec, 0.0)
                self.assertLessEqual(timeout_sec, rem + 1e-9)
                self.assertAlmostEqual(
                    timeout_sec,
                    min(cli_run_mod.RESTART_PROBE_TIMEOUT_SEC, rem),
                    places=6,
                )
                return {"ok": True, "state": "refining", "pending_count": 1}

            rc, _out, err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=_always_refining,
                clock=clk,
            )
            self.assertEqual(rc, 1)
            self.assertLessEqual(clk.now - start, cli_run_mod.RESTART_INFLIGHT_WAIT_SEC + 1e-9)
            self.assertAlmostEqual(clk.now - start, cli_run_mod.RESTART_INFLIGHT_WAIT_SEC, places=6)
            self.assertGreaterEqual(m_probe.call_count, 2)
            # Final re-probe before deadline must shrink timeout_sec below 1.0s to fit remaining budget.
            self.assertLess(probe_timeouts[-1][0], cli_run_mod.RESTART_PROBE_TIMEOUT_SEC)
            m_stop.assert_not_called()
            m_start.assert_not_called()
            self.assertIn("daemon busy (refining (pending=1)): still not idle after 10s", err)
            self.assertIn("--force", err)

    def test_new_recording_during_wait_aborts_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            clk = _VirtualClock(start=0.0)
            statuses = [
                {"ok": True, "state": "recognizing", "pending_count": 1},
                {"ok": True, "state": "recording", "pending_count": 1},
            ]

            rc, _out, err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=statuses,
                clock=clk,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(m_probe.call_count, 2)
            self.assertEqual(clk.sleeps, [0.3])
            self.assertLess(clk.now, 1.0)
            m_stop.assert_not_called()
            m_start.assert_not_called()
            self.assertIn("daemon busy (recording", err)
            self.assertIn("new recording started", err)
            self.assertIn("--force", err)

    def test_transient_unresponsive_after_confirmed_busy_does_not_force_kill_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            clk = _VirtualClock()
            statuses = [
                {"ok": True, "state": "recognizing", "pending_count": 1},
                {"ok": False, "state": "unresponsive", "error": "timeout"},
                {"ok": True, "state": "idle", "pending_count": 0},
            ]

            rc, _out, _err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=statuses,
                clock=clk,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(m_probe.call_count, 3)
            self.assertEqual(clk.sleeps, [0.3, 0.3])
            m_stop.assert_called_once()
            m_start.assert_called_once()

    def test_persistent_unresponsive_after_confirmed_busy_refuses_safely_on_budget_exhaustion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            start = 20.0
            deadline = start + cli_run_mod.RESTART_INFLIGHT_WAIT_SEC
            clk = _VirtualClock(start=start)
            calls = [0]
            reprobe_timeouts: list[float] = []

            def _busy_then_unresponsive(_rt: Path, *, timeout_sec: float = 1.0) -> dict[str, Any]:
                calls[0] += 1
                if calls[0] == 1:
                    return {"ok": True, "state": "recognizing", "pending_count": 2}
                rem = deadline - clk.now
                self.assertGreater(rem, 0.0)
                self.assertLessEqual(timeout_sec, rem + 1e-9)
                self.assertAlmostEqual(
                    timeout_sec,
                    min(cli_run_mod.RESTART_PROBE_TIMEOUT_SEC, rem),
                    places=6,
                )
                reprobe_timeouts.append(timeout_sec)
                # Simulate a probe timing out after exactly its clamped timeout_sec
                clk.now += timeout_sec
                return {"ok": False, "state": "unresponsive", "error": "timed out"}

            rc, _out, err, _m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=_busy_then_unresponsive,
                clock=clk,
            )
            self.assertEqual(rc, 1)
            self.assertLessEqual(clk.now - start, cli_run_mod.RESTART_INFLIGHT_WAIT_SEC + 1e-9)
            self.assertAlmostEqual(clk.now - start, cli_run_mod.RESTART_INFLIGHT_WAIT_SEC, places=6)
            self.assertLess(reprobe_timeouts[-1], cli_run_mod.RESTART_PROBE_TIMEOUT_SEC)
            m_stop.assert_not_called()
            m_start.assert_not_called()
            self.assertIn("daemon busy", err)
            self.assertIn("recognizing (pending=2)", err)
            self.assertIn("unresponsive", err)
            self.assertIn("--force", err)

    def test_stopped_during_inflight_wait_proceeds_with_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            clk = _VirtualClock()
            statuses = [
                {"ok": True, "state": "refining", "pending_count": 1},
                {"ok": False, "state": "stopped"},
            ]

            rc, _out, _err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=statuses,
                clock=clk,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(m_probe.call_count, 2)
            self.assertEqual(clk.sleeps, [0.3])
            m_stop.assert_called_once()
            m_start.assert_called_once()

    def test_force_skips_busy_checks_for_recording_and_inflight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            clk = _VirtualClock()

            rc, _out, _err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart", "--force"],
                env,
                probe_side_effect=[{"ok": True, "state": "recording", "pending_count": 1}],
                clock=clk,
            )
            self.assertEqual(rc, 0)
            m_probe.assert_not_called()
            self.assertEqual(clk.sleeps, [])
            m_stop.assert_called_once()
            m_start.assert_called_once()

    def test_force_still_enforces_config_validation_and_desktop_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)

            # 1. Broken config exits 2 even with --force
            bad_cfg = Path(td) / "bad.toml"
            bad_cfg.write_text("[asr\nbroken = \n", encoding="utf-8")
            rc_cfg, _out, err_cfg, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart", "--force", "--config", str(bad_cfg)],
                env,
            )
            self.assertEqual(rc_cfg, 2)
            self.assertIn("config error", err_cfg)
            m_probe.assert_not_called()
            m_stop.assert_not_called()
            m_start.assert_not_called()

            # 2. macOS non-GUI preflight blocks with exit 1 before touching daemon even with --force
            blocked_mac = cli_run_mod._MacosGuiPreflight(
                checked=True,
                blocked_non_gui=True,
                block_error="error: refusing to start/restart daemon from a macOS non-GUI/SSH session",
            )
            rc_mac, _out, err_mac, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart", "--force"],
                env,
                mac_preflight=blocked_mac,
            )
            self.assertEqual(rc_mac, 1)
            self.assertIn("non-GUI/SSH", err_mac)
            m_probe.assert_not_called()
            m_stop.assert_not_called()
            m_start.assert_not_called()

            # 3. Native Linux desktop preflight blocks with exit 1 before touching daemon even with --force
            rc_lin, _out, err_lin, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart", "--force"],
                env,
                linux_err="error: native Linux SSH session has no desktop display",
            )
            self.assertEqual(rc_lin, 1)
            self.assertIn("no desktop display", err_lin)
            m_probe.assert_not_called()
            m_stop.assert_not_called()
            m_start.assert_not_called()

    def test_keyboard_interrupt_during_wait_returns_130_without_stopping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)

            class _InterruptClock(_VirtualClock):
                def sleep(self, seconds: float) -> None:
                    raise KeyboardInterrupt()

            rc, _out, err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=[{"ok": True, "state": "recognizing", "pending_count": 1}],
                clock=_InterruptClock(),
            )
            self.assertEqual(rc, 130)
            self.assertEqual(m_probe.call_count, 1)
            m_stop.assert_not_called()
            m_start.assert_not_called()
            self.assertIn("restart cancelled", err)
            self.assertIn("untouched", err)
            self.assertNotIn("Traceback", err)

    def test_keyboard_interrupt_during_initial_probe_returns_130_without_stopping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)

            rc, _out, err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=KeyboardInterrupt(),
            )
            self.assertEqual(rc, 130)
            self.assertEqual(m_probe.call_count, 1)
            m_stop.assert_not_called()
            m_start.assert_not_called()
            self.assertIn("restart cancelled", err)
            self.assertNotIn("Traceback", err)

    def test_empty_runtime_dir_skips_probe_and_restarts_with_zero_wait(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            env = _base_env(td, rt)
            clk = _VirtualClock()

            rc, _out, err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=AssertionError("must not probe empty runtime dir"),
                clock=clk,
            )
            self.assertEqual(rc, 0)
            m_probe.assert_not_called()
            self.assertEqual(clk.sleeps, [])
            m_stop.assert_called_once()
            m_start.assert_called_once()
            self.assertEqual(err, "")

    def test_initial_stopped_and_unresponsive_proceed_with_zero_wait(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)

            # 1. Initial stopped proceeds silently with zero wait
            clk1 = _VirtualClock()
            rc1, _out1, err1, m_probe1, m_stop1, m_start1 = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=[{"ok": False, "state": "stopped"}],
                clock=clk1,
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(m_probe1.call_count, 1)
            self.assertEqual(clk1.sleeps, [])
            m_stop1.assert_called_once()
            m_start1.assert_called_once()
            self.assertEqual(err1, "")

            # 2. Initial unresponsive (hung daemon) logs recovery note and proceeds immediately
            clk2 = _VirtualClock()
            rc2, _out2, err2, m_probe2, m_stop2, m_start2 = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=[{"ok": False, "state": "unresponsive", "error": "timed out"}],
                clock=clk2,
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(m_probe2.call_count, 1)
            self.assertEqual(clk2.sleeps, [])
            m_stop2.assert_called_once()
            m_start2.assert_called_once()
            self.assertIn("daemon unresponsive; proceeding with restart recovery", err2)

            # 3. Initial error also logs recovery note and proceeds immediately
            clk3 = _VirtualClock()
            rc3, _out3, err3, m_probe3, m_stop3, m_start3 = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=[{"ok": False, "state": "error", "error": "boom"}],
                clock=clk3,
            )
            self.assertEqual(rc3, 0)
            self.assertEqual(m_probe3.call_count, 1)
            self.assertEqual(clk3.sleeps, [])
            m_stop3.assert_called_once()
            m_start3.assert_called_once()
            self.assertIn("daemon error; proceeding with restart recovery", err3)

    def test_budget_strict_deadline_clamps_slow_probes_and_rejects_late_idle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")

            # 1. Slow probes (0.4s each) clamp final timeout_sec to remaining budget and never probe after deadline
            start1 = 10.0
            budget1 = 2.0
            deadline1 = start1 + budget1
            clk1 = _VirtualClock(start=start1)
            calls1 = [0]
            seen_timeouts1: list[float] = []

            def _slow_refining(_rt: Path, *, timeout_sec: float = 1.0) -> dict[str, Any]:
                calls1[0] += 1
                if calls1[0] == 1:
                    return {"ok": True, "state": "refining", "pending_count": 1, "pid": 111}
                rem = deadline1 - clk1.now
                self.assertGreater(rem, 0.0)
                self.assertLessEqual(timeout_sec, rem + 1e-9)
                seen_timeouts1.append(timeout_sec)
                clk1.now += min(0.4, timeout_sec)
                return {"ok": True, "state": "refining", "pending_count": 1, "pid": 111}

            err1 = io.StringIO()
            with redirect_stderr(err1):
                rc1 = cli_run_mod._guard_restart_if_busy(
                    rt,
                    wait_sec=budget1,
                    poll_sec=0.3,
                    probe_timeout_sec=1.0,
                    clock=clk1.monotonic,
                    sleep_fn=clk1.sleep,
                    probe_fn=_slow_refining,
                )
            self.assertEqual(rc1, 1)
            self.assertLessEqual(clk1.now - start1, budget1 + 1e-9)
            self.assertAlmostEqual(clk1.now - start1, budget1, places=6)
            # Schedule: 0.3s sleep + 0.4s probe (0.7) -> 0.3 + 0.4 (1.4) -> 0.3 sleep (1.7, rem=0.3) -> 0.3 probe (2.0)
            self.assertEqual(len(seen_timeouts1), 3)
            self.assertAlmostEqual(seen_timeouts1[-1], 0.3, places=6)

            # 2. Probe returning idle strictly after deadline (underlying overshoot) is rejected
            clk2 = _VirtualClock(start=0.0)
            calls2 = [0]

            def _late_idle(_rt: Path, *, timeout_sec: float = 1.0) -> dict[str, Any]:
                calls2[0] += 1
                if calls2[0] == 1:
                    return {"ok": True, "state": "refining", "pending_count": 1, "pid": 111}
                self.assertAlmostEqual(timeout_sec, 0.7, places=6)
                clk2.now += 0.75  # finishes at 1.05s > 1.0s deadline
                return {"ok": True, "state": "idle", "pending_count": 0, "pid": 111}

            err2 = io.StringIO()
            with redirect_stderr(err2):
                rc2 = cli_run_mod._guard_restart_if_busy(
                    rt,
                    wait_sec=1.0,
                    poll_sec=0.3,
                    probe_timeout_sec=1.0,
                    clock=clk2.monotonic,
                    sleep_fn=clk2.sleep,
                    probe_fn=_late_idle,
                )
            self.assertEqual(rc2, 1)
            self.assertEqual(calls2[0], 2)
            self.assertIn("still not idle after 1s", err2.getvalue())

            # 3. Probe returning idle exactly at deadline (clock() == deadline) is accepted
            clk3 = _VirtualClock(start=0.0)
            calls3 = [0]

            def _exact_deadline_idle(_rt: Path, *, timeout_sec: float = 1.0) -> dict[str, Any]:
                calls3[0] += 1
                if calls3[0] == 1:
                    return {"ok": True, "state": "refining", "pending_count": 1, "pid": 111}
                self.assertAlmostEqual(timeout_sec, 0.7, places=6)
                clk3.now += 0.7  # finishes at exactly 1.0s == deadline
                return {"ok": True, "state": "idle", "pending_count": 0, "pid": 111}

            err3 = io.StringIO()
            with redirect_stderr(err3):
                rc3 = cli_run_mod._guard_restart_if_busy(
                    rt,
                    wait_sec=1.0,
                    poll_sec=0.3,
                    probe_timeout_sec=1.0,
                    clock=clk3.monotonic,
                    sleep_fn=clk3.sleep,
                    probe_fn=_exact_deadline_idle,
                )
            self.assertEqual(rc3, 0)
            self.assertEqual(calls3[0], 2)

    def test_p1_scenario_a_pid_change_during_wait_aborts_without_touching_new_instance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            clk = _VirtualClock()
            statuses = [
                {"ok": True, "state": "refining", "pending_count": 1, "pid": 111},
                {"ok": True, "state": "idle", "pending_count": 0, "pid": 222},
            ]

            with mock.patch(
                "agent_voice_input.control_ipc.send_control_command",
                side_effect=AssertionError("shutdown IPC must not be sent"),
            ) as m_ipc:
                rc, _out, err, m_probe, m_stop, m_start = self._run_restart_cli(
                    ["restart"],
                    env,
                    probe_side_effect=statuses,
                    clock=clk,
                )
            self.assertEqual(rc, 1)
            self.assertEqual(m_probe.call_count, 2)
            self.assertEqual(clk.sleeps, [0.3])
            m_stop.assert_not_called()
            m_start.assert_not_called()
            m_ipc.assert_not_called()
            self.assertIn("111", err)
            self.assertIn("222", err)
            self.assertIn("untouched", err)

    def test_p1_scenario_b_new_instance_takes_over_before_cmd_stop_refuses_without_stopping_or_starting(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            clk = _VirtualClock()

            # Subcase 1: Old instance 111 transitions to stopped during wait, then new instance 222
            # acquires daemon.lock before _cmd_stop(expected_pid=111) runs.
            held_lock = _zerokit_file_lock.acquire(rt / "daemon.lock", blocking=False, mode=0o600)
            os.ftruncate(held_lock.fileno(), 0)
            os.write(held_lock.fileno(), b"222\n")
            try:
                calls = [0]

                def _probe_111_then_stopped(_rt: Path, *, timeout_sec: float = 1.0) -> dict[str, Any]:
                    del timeout_sec
                    calls[0] += 1
                    if calls[0] == 1:
                        return {"ok": True, "state": "refining", "pending_count": 1, "pid": 111}
                    return {"ok": False, "state": "stopped"}

                from agent_voice_input import control_ipc as control_ipc_mod

                orig_inspect = control_ipc_mod._inspect_daemon_lock_holder
                inspect_calls = [0]

                def _inspect_111_then_real_lock(rt_arg: Path) -> tuple[bool, int | None]:
                    inspect_calls[0] += 1
                    if inspect_calls[0] == 1:
                        return True, 111
                    return orig_inspect(rt_arg)

                out, err = io.StringIO(), io.StringIO()
                with (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.object(
                        cli_run_mod,
                        "_macos_gui_preflight",
                        return_value=cli_run_mod._MacosGuiPreflight(checked=False),
                    ),
                    mock.patch.object(cli_run_mod, "_linux_desktop_preflight", return_value=None),
                    mock.patch.object(cli_run_mod, "_cmd_start", return_value=0) as m_start,
                    mock.patch.object(cli_run_mod, "time", clk.as_time_module()),
                    mock.patch("agent_voice_input.cli_common._is_macbook_laptop", return_value=False),
                    mock.patch(
                        "agent_voice_input.control_ipc._inspect_daemon_lock_holder",
                        side_effect=_inspect_111_then_real_lock,
                    ),
                    mock.patch(
                        "agent_voice_input.control_ipc.probe_daemon_status",
                        side_effect=_probe_111_then_stopped,
                    ),
                    mock.patch(
                        "agent_voice_input.control_ipc.send_control_command",
                        side_effect=AssertionError("must not send shutdown to new instance 222"),
                    ) as m_ipc,
                    mock.patch.object(
                        cli_run_mod.os,
                        "kill",
                        side_effect=AssertionError("must not signal new instance 222"),
                    ) as m_kill,
                    mock.patch.object(
                        cli_run_mod._os_compat,
                        "terminate_process",
                        side_effect=AssertionError("must not terminate new instance 222"),
                    ) as m_term,
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    rc = cli_mod.main(["restart"])
                self.assertEqual(rc, 1)
                self.assertGreaterEqual(inspect_calls[0], 2)
                m_ipc.assert_not_called()
                m_kill.assert_not_called()
                m_term.assert_not_called()
                m_start.assert_not_called()
                self.assertIn("222", err.getvalue())
                self.assertIn("111", err.getvalue())
                self.assertIn("refusing to stop the new daemon instance", err.getvalue())
            finally:
                held_lock.release()

            # Subcase 2: New instance 222 wrote live daemon.pid without lock holder PID yet
            rt2 = ensure_secure_dir(Path(td) / "rt2")
            (rt2 / "daemon.pid").write_text("222\n", encoding="utf-8")
            env2 = _base_env(td, rt2)
            err2 = io.StringIO()
            with (
                mock.patch.object(cli_run_mod, "_probe_pid_liveness", return_value="alive"),
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    side_effect=AssertionError("must not send shutdown to live pid 222"),
                ) as m_ipc2,
                mock.patch.object(
                    cli_run_mod.os,
                    "kill",
                    side_effect=AssertionError("must not send SIGTERM to live pid 222"),
                ) as m_kill2,
                mock.patch.object(
                    cli_run_mod._os_compat,
                    "terminate_process",
                    side_effect=AssertionError("must not terminate live pid 222"),
                ) as m_term2,
                redirect_stderr(err2),
            ):
                rc2 = cli_run_mod._cmd_stop(env2, quiet=True, expected_pid=111)
            self.assertEqual(rc2, 1)
            m_ipc2.assert_not_called()
            m_kill2.assert_not_called()
            m_term2.assert_not_called()
            self.assertIn("222", err2.getvalue())
            self.assertIn("111", err2.getvalue())

    def test_p1_scenario_c_old_instance_exits_cleanly_allows_stop_and_start(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            sock = control_endpoint_path(rt)
            sock.write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            clk = _VirtualClock()
            calls = [0]

            def _probe_111_then_clean_exit(_rt: Path, *, timeout_sec: float = 1.0) -> dict[str, Any]:
                del timeout_sec
                calls[0] += 1
                if calls[0] == 1:
                    return {"ok": True, "state": "refining", "pending_count": 1, "pid": 111}
                # Simulate old daemon 111 cleanly unlinking control.sock before exit
                sock.unlink(missing_ok=True)
                return {"ok": False, "state": "stopped"}

            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(
                    cli_run_mod,
                    "_macos_gui_preflight",
                    return_value=cli_run_mod._MacosGuiPreflight(checked=False),
                ),
                mock.patch.object(cli_run_mod, "_linux_desktop_preflight", return_value=None),
                mock.patch.object(cli_run_mod, "_cmd_start", return_value=0) as m_start,
                mock.patch.object(cli_run_mod, "time", clk.as_time_module()),
                mock.patch("agent_voice_input.cli_common._is_macbook_laptop", return_value=False),
                mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status",
                    side_effect=_probe_111_then_clean_exit,
                ),
                mock.patch(
                    "agent_voice_input.control_ipc.send_control_command",
                    side_effect=AssertionError("no IPC needed when old daemon exited cleanly"),
                ) as m_ipc,
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                rc = cli_mod.main(["restart"])
            self.assertEqual(rc, 0, err.getvalue())
            m_ipc.assert_not_called()
            m_start.assert_called_once()
            self.assertEqual(m_start.call_args.kwargs.get("restarted_from_pid"), 111)

    def test_restart_forwards_expected_pid_to_cmd_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)
            stop_calls: list[tuple[bool, int | None]] = []

            def _recording_stop(
                _env: dict[str, str],
                *,
                quiet: bool = False,
                expected_pid: int | None = None,
            ) -> int:
                stop_calls.append((quiet, expected_pid))
                return 0

            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(
                    cli_run_mod,
                    "_macos_gui_preflight",
                    return_value=cli_run_mod._MacosGuiPreflight(checked=False),
                ),
                mock.patch.object(cli_run_mod, "_linux_desktop_preflight", return_value=None),
                mock.patch.object(cli_run_mod, "_cmd_stop", new=_recording_stop),
                mock.patch.object(cli_run_mod, "_wait_daemon_lock_free", return_value=True),
                mock.patch.object(cli_run_mod, "_cmd_start", return_value=0) as m_start,
                mock.patch("agent_voice_input.cli_common._is_macbook_laptop", return_value=False),
                mock.patch(
                    "agent_voice_input.control_ipc.probe_daemon_status",
                    return_value={"ok": True, "state": "idle", "pending_count": 0, "pid": 111},
                ),
            ):
                rc = cli_mod.main(["restart"])
            self.assertEqual(rc, 0)
            self.assertEqual(stop_calls, [(True, 111)])
            m_start.assert_called_once()
            self.assertEqual(m_start.call_args.kwargs.get("restarted_from_pid"), 111)

            # When no running daemon exists, expected_pid=None is passed directly.
            control_endpoint_path(rt).unlink()
            stop_calls.clear()
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(
                    cli_run_mod,
                    "_macos_gui_preflight",
                    return_value=cli_run_mod._MacosGuiPreflight(checked=False),
                ),
                mock.patch.object(cli_run_mod, "_linux_desktop_preflight", return_value=None),
                mock.patch.object(cli_run_mod, "_cmd_stop", new=_recording_stop),
                mock.patch.object(cli_run_mod, "_wait_daemon_lock_free", return_value=True),
                mock.patch.object(cli_run_mod, "_cmd_start", return_value=0) as m_start2,
                mock.patch("agent_voice_input.cli_common._is_macbook_laptop", return_value=False),
            ):
                rc2 = cli_mod.main(["restart"])
            self.assertEqual(rc2, 0)
            self.assertEqual(stop_calls, [(True, None)])
            m_start2.assert_called_once()
            self.assertIsNone(m_start2.call_args.kwargs.get("restarted_from_pid"))

    def test_p1_unresponsive_lock_holder_pid_change_during_wait_aborts_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)

            # Link A: PID 111 inflight enters wait -> first re-probe sees new instance 222 holding lock
            # while still initializing (unresponsive + lock_held=True + pid=222) -> aborts immediately.
            clk_a = _VirtualClock(start=10.0)
            statuses_a = [
                {"ok": True, "state": "refining", "pending_count": 1, "pid": 111},
                {"ok": False, "state": "unresponsive", "lock_held": True, "pid": 222, "error": "lock held"},
            ]
            with mock.patch(
                "agent_voice_input.control_ipc.send_control_command",
                side_effect=AssertionError("shutdown IPC must not be sent"),
            ) as m_ipc_a:
                rc_a, _out_a, err_a, m_probe_a, m_stop_a, m_start_a = self._run_restart_cli(
                    ["restart"],
                    env,
                    probe_side_effect=statuses_a,
                    clock=clk_a,
                )
            self.assertEqual(rc_a, 1)
            self.assertEqual(m_probe_a.call_count, 2)
            self.assertEqual(clk_a.sleeps, [0.3])
            self.assertLess(clk_a.now - 10.0, 1.0)
            m_stop_a.assert_not_called()
            m_start_a.assert_not_called()
            m_ipc_a.assert_not_called()
            self.assertIn("while waiting", err_a)
            self.assertIn("111", err_a)
            self.assertIn("222", err_a)
            self.assertIn("untouched", err_a)

            # Link B: Even if a subsequent probe would report stopped, the first re-probe with
            # unresponsive + lock_held=True + pid=222 already aborts with rc=1 and never starts a daemon.
            clk_b = _VirtualClock(start=20.0)
            statuses_b = [
                {"ok": True, "state": "recognizing", "pending_count": 1, "pid": 111},
                {"ok": False, "state": "unresponsive", "lock_held": True, "pid": 222, "error": "lock held"},
                {"ok": False, "state": "stopped"},
            ]
            rc_b, _out_b, err_b, m_probe_b, m_stop_b, m_start_b = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=statuses_b,
                clock=clk_b,
            )
            self.assertEqual(rc_b, 1)
            self.assertEqual(m_probe_b.call_count, 2)
            self.assertEqual(clk_b.sleeps, [0.3])
            m_stop_b.assert_not_called()
            m_start_b.assert_not_called()
            self.assertIn("111", err_b)
            self.assertIn("222", err_b)

    def test_unresponsive_same_pid_lock_holder_consumes_budget_and_initial_unresponsive_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rt = ensure_secure_dir(Path(td) / "rt")
            control_endpoint_path(rt).write_text("", encoding="utf-8")
            env = _base_env(td, rt)

            # Control 1: Same PID 111 unresponsive with lock_held=True during wait is NOT treated
            # as a takeover; it continues consuming the remaining 10s wait budget.
            start = 30.0
            clk = _VirtualClock(start=start)
            calls = [0]

            def _same_pid_unresponsive(_rt: Path, *, timeout_sec: float = 1.0) -> dict[str, Any]:
                calls[0] += 1
                if calls[0] == 1:
                    return {"ok": True, "state": "refining", "pending_count": 1, "pid": 111}
                clk.now += timeout_sec
                return {
                    "ok": False,
                    "state": "unresponsive",
                    "lock_held": True,
                    "pid": 111,
                    "error": "timed out",
                }

            rc, _out, err, m_probe, m_stop, m_start = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=_same_pid_unresponsive,
                clock=clk,
            )
            self.assertEqual(rc, 1)
            self.assertGreater(m_probe.call_count, 2)
            self.assertAlmostEqual(clk.now - start, cli_run_mod.RESTART_INFLIGHT_WAIT_SEC, places=6)
            m_stop.assert_not_called()
            m_start.assert_not_called()
            self.assertNotIn("instance changed", err)
            self.assertIn("still not idle after 10s", err)
            self.assertIn("unresponsive", err)

            # Control 2: Initial probe unresponsive with lock_held=True still proceeds with recovery
            # (even if expected_pid differs, initial unresponsive is never intercepted as waiting takeover).
            clk_init = _VirtualClock(start=40.0)
            rc_init, _out_init, err_init, m_probe_init, m_stop_init, m_start_init = self._run_restart_cli(
                ["restart"],
                env,
                probe_side_effect=[
                    {"ok": False, "state": "unresponsive", "lock_held": True, "pid": 111, "error": "hung"}
                ],
                clock=clk_init,
            )
            self.assertEqual(rc_init, 0)
            self.assertEqual(m_probe_init.call_count, 1)
            self.assertEqual(clk_init.sleeps, [])
            m_stop_init.assert_called_once()
            m_start_init.assert_called_once()
            self.assertIn("daemon unresponsive; proceeding with restart recovery", err_init)

            err_direct = io.StringIO()
            with redirect_stderr(err_direct):
                rc_direct = cli_run_mod._guard_restart_if_busy(
                    rt,
                    expected_pid=111,
                    probe_fn=lambda _rt, *, timeout_sec=1.0: {
                        "ok": False,
                        "state": "unresponsive",
                        "lock_held": True,
                        "pid": 222,
                        "error": "hung",
                    },
                )
            self.assertEqual(rc_direct, 0)
            self.assertIn("daemon unresponsive; proceeding with restart recovery", err_direct.getvalue())


if __name__ == "__main__":
    unittest.main()
