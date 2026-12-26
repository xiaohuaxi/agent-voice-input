"""Offline unit tests for native Linux desktop platform, GNOME hotkeys, and daemon seams."""

from __future__ import annotations

import errno
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_voice_input import (
    control_ipc,
    daemon as daemon_mod,
    daemon_pipeline,
    linux_env,
    linux_hotkeys,
    linux_hotkeys_common,
    linux_hotkeys_gnome,
    linux_hotkeys_kde,
    platform_linux,
    platform_macos,
    platform_wsl,
    session_ctx,
)
from agent_voice_input._tmux import (
    TmuxBufferDeliveryResult,
    TmuxClientInfo,
    TmuxPaneInfo,
    TmuxServerSnapshot,
)
from agent_voice_input.config import Config, HotkeyConfig, UiConfig
from agent_voice_input.platform_common import (
    ForegroundWindow,
    MicrophoneUnavailableError,
    NoMicrophoneError,
    PasteOutcome,
)


from contextlib import contextmanager


def _cp(stdout: str | bytes = "", stderr: str | bytes = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["fake"], returncode=returncode, stdout=stdout, stderr=stderr)


def _wait_control_sock_ready(runtime_dir: Path, *, timeout: float = 3.0) -> dict:
    """Wait until control.sock is listening and accepts a status RPC (avoids bind->listen race)."""
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = control_ipc.send_control_command(runtime_dir, {"cmd": "status"}, timeout_sec=2.0)
            if resp.get("ok"):
                return resp
        except Exception as exc:
            last_err = exc
        time.sleep(0.01)
    raise AssertionError(f"control.sock did not become ready within {timeout}s (last_err={last_err!r})")


@contextmanager
def _wayland_env_ctx(extra: dict[str, str] | None = None):
    """Create a real AF_UNIX Wayland socket inside a temp XDG_RUNTIME_DIR for authentic session detection."""
    with tempfile.TemporaryDirectory() as td:
        os.chmod(td, 0o700)
        sock_path = Path(td) / "wayland-0"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(sock_path))
            env = {
                "XDG_SESSION_TYPE": "wayland",
                "WAYLAND_DISPLAY": "wayland-0",
                "XDG_RUNTIME_DIR": td,
                "XDG_CURRENT_DESKTOP": "ubuntu:GNOME",
                "PATH": "/usr/bin:/bin",
            }
            if extra:
                env.update(extra)
            yield env
        finally:
            srv.close()


_WAYLAND_ENV = {
    "XDG_SESSION_TYPE": "wayland",
    "WAYLAND_DISPLAY": "wayland-0",
    "XDG_CURRENT_DESKTOP": "ubuntu:GNOME",
    "PATH": "/usr/bin:/bin",
}

_X11_ENV = {
    "XDG_SESSION_TYPE": "x11",
    "DISPLAY": ":0",
    "XDG_CURRENT_DESKTOP": "ubuntu:GNOME",
    "PATH": "/usr/bin:/bin",
}

_PACTL_INFO_PHYS = (
    "Server String: /run/user/1000/pulse/native\n"
    "Default Source: alsa_input.pci-0000_00_1f.3.analog-stereo\n"
)

_PACTL_LIST_PHYS_AND_MON = (
    "0\talsa_output.pci-0000_00_1f.3.analog-stereo.monitor\tPipeWire\ts16le 2ch 48000Hz\tIDLE\n"
    "1\talsa_input.pci-0000_00_1f.3.analog-stereo\tPipeWire\ts16le 2ch 48000Hz\tSUSPENDED\n"
)

_PACTL_SOURCES_PHYS_AND_MON = (
    "Source #0\n"
    "\tName: alsa_output.pci-0000_00_1f.3.analog-stereo.monitor\n"
    "\tMonitor of Sink: alsa_output.pci-0000_00_1f.3.analog-stereo\n"
    "Source #1\n"
    "\tName: alsa_input.pci-0000_00_1f.3.analog-stereo\n"
    "\tMonitor of Sink: n/a\n"
)

_PACTL_LIST_ONLY_MON = (
    "0\talsa_output.pci-0000_00_1f.3.analog-stereo.monitor\tPipeWire\ts16le 2ch 48000Hz\tIDLE\n"
)

_PACTL_SOURCES_BT = (
    "Source #0\n"
    "\tName: alsa_output.pci.monitor\n"
    "\tMonitor of Sink: alsa_output.pci\n"
    "Source #2\n"
    "\tName: bluez_input.AA_BB_CC_DD_EE_FF.0\n"
    "\tMonitor of Sink: n/a\n"
)


class _DummyRecorder:
    """Fast in-memory FfmpegWavRecorder double for unit tests."""

    def __init__(
        self,
        *,
        fail_exc: BaseException | None = None,
        wav_bytes: bytes = b"RIFF0000WAVEfmt ",
        last_stderr: str = "",
        last_returncode: int | None = None,
        start_hook=None,
    ) -> None:
        self.fail_exc = fail_exc
        self.wav_bytes = wav_bytes
        self.last_stderr = last_stderr
        self.last_returncode = last_returncode
        self.start_hook = start_hook
        self.start_calls: list[dict] = []
        self.stop_calls: list[float] = []
        self.aborted = False
        self.abort_event = threading.Event()

    def reset_abort(self) -> None:
        self.aborted = False
        self.abort_event.clear()

    def abort(self) -> None:
        self.aborted = True
        self.abort_event.set()

    def start(self, fmt, device, runtime_dir, env, **kwargs) -> None:
        self.start_calls.append(
            {"fmt": fmt, "device": device, "runtime_dir": runtime_dir, "env": dict(env), **kwargs}
        )
        if self.start_hook is not None:
            self.start_hook(self, kwargs)
        if self.fail_exc is not None:
            raise self.fail_exc

    def stop(self, *, drain_sec: float = 0.0) -> bytes:
        self.stop_calls.append(drain_sec)
        return self.wav_bytes

    def diagnostic_summary(self) -> str:
        return self.last_stderr or "dummy_diag"


# ---------------------------------------------------------------------------
# 1. Platform routing & lifecycle
# ---------------------------------------------------------------------------


class TestLinuxPlatformRouting(unittest.TestCase):
    def test_create_platform_routes_all_os_and_linux_sessions(self) -> None:
        cfg = Config()

        with mock.patch("sys.platform", "darwin"):
            plat_mac = daemon_mod.create_platform(cfg, env={})
            try:
                self.assertIsInstance(plat_mac, platform_macos.MacOSPlatform)
            finally:
                plat_mac.close()

        with (
            mock.patch("sys.platform", "linux"),
            mock.patch("agent_voice_input.daemon.is_wsl", return_value=True),
        ):
            plat_wsl = daemon_mod.create_platform(cfg, env={})
            try:
                self.assertIsInstance(plat_wsl, platform_wsl.WslPlatform)
            finally:
                plat_wsl.close()

        with (
            mock.patch("sys.platform", "linux"),
            mock.patch("agent_voice_input.daemon.is_wsl", return_value=False),
            _wayland_env_ctx() as wayland_env,
        ):
            plat_w = daemon_mod.create_platform(cfg, env=wayland_env)
            try:
                self.assertIsInstance(plat_w, platform_linux.LinuxPlatform)
                self.assertEqual(plat_w.session.kind, "wayland")
                self.assertTrue(plat_w.is_healthy())
                self.assertTrue(plat_w.is_shim_ok())
                info = plat_w.status_info()
                self.assertEqual(info["platform"], "linux")
                self.assertEqual(info["session_kind"], "wayland")
            finally:
                plat_w.stop()
            self.assertFalse(plat_w.is_healthy())

            with (
                mock.patch(
                    "agent_voice_input.platform_linux._is_local_x11_socket_reachable",
                    side_effect=lambda p: p == "/tmp/.X11-unix/X0",
                ),
                mock.patch(
                    "agent_voice_input.platform_linux._probe_x11_display_auth",
                    return_value=("ok", ""),
                ),
            ):
                plat_x = daemon_mod.create_platform(cfg, env=_X11_ENV)
                try:
                    self.assertIsInstance(plat_x, platform_linux.LinuxPlatform)
                    self.assertEqual(plat_x.session.kind, "x11")
                finally:
                    plat_x.close()

                with self.assertRaisesRegex(RuntimeError, "x11_socket_missing"):
                    daemon_mod.create_platform(
                        cfg, env={"XDG_SESSION_TYPE": "x11", "DISPLAY": ":199"}
                    )

            with self.assertRaisesRegex(RuntimeError, "inside an SSH session"):
                daemon_mod.create_platform(cfg, env={"SSH_CONNECTION": "1.2.3.4 22 5.6.7.8 54321"})

            with self.assertRaisesRegex(RuntimeError, "No Linux graphical desktop session detected"):
                daemon_mod.create_platform(cfg, env={})

            with self.assertRaisesRegex(RuntimeError, "Inconsistent"):
                daemon_mod.create_platform(cfg, env={"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"})

        with mock.patch("sys.platform", "freebsd14"):
            with self.assertRaisesRegex(RuntimeError, "Unsupported platform"):
                daemon_mod.create_platform(cfg, env={})


# ---------------------------------------------------------------------------
# 2. Audio capture, PulseAudio .monitor filtering, bluez timeout, pre-lock abort
# ---------------------------------------------------------------------------


class TestLinuxAudioCapture(unittest.TestCase):
    def test_build_linux_pulse_env_passes_pulse_server_and_never_sets_wslg(self) -> None:
        env = platform_linux._build_linux_pulse_env({"PULSE_SERVER": "unix:/tmp/custom-pulse"})
        self.assertEqual(env["PULSE_SERVER"], "unix:/tmp/custom-pulse")
        self.assertNotIn("/mnt/wslg/PulseServer", env.get("PULSE_SERVER", ""))

        # When XDG_RUNTIME_DIR is absent, valid owned 0700 /run/user/<uid> is populated.
        uid = os.getuid()
        fake_st = os.stat_result((stat.S_IFDIR | 0o700, 0, 0, 1, uid, 0, 0, 0, 0, 0))
        with mock.patch("agent_voice_input.platform_linux.os.lstat", return_value=fake_st):
            out = platform_linux._build_linux_pulse_env({"PATH": "/usr/bin"})
        self.assertEqual(out.get("XDG_RUNTIME_DIR"), f"/run/user/{uid}")

    def test_monitor_source_rejected_unless_loopback_and_lc_all_c_enforced(self) -> None:
        seen_envs: list[dict[str, str]] = []

        def fake_run(cmd, **kwargs):
            seen_envs.append(dict(kwargs.get("env") or {}))
            if cmd[1:] == ["info"]:
                return _cp("Default Source: alsa_output.pci.monitor\n")
            if cmd[1:3] == ["list", "short"]:
                return _cp(_PACTL_LIST_ONLY_MON)
            if cmd[1:3] == ["list", "sources"]:
                return _cp(
                    "Source #0\n\tName: alsa_output.pci.monitor\n\tMonitor of Sink: alsa_output.pci\n"
                )
            return _cp("")

        plat = platform_linux.LinuxPlatform(Config(), env={**_WAYLAND_ENV, "LC_ALL": "zh_CN.UTF-8"})
        rec = _DummyRecorder()
        try:
            with (
                tempfile.TemporaryDirectory() as td,
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_new_recorder", return_value=rec),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
            ):
                with self.assertRaises(NoMicrophoneError):
                    plat.start_recording(Path(td), loopback=False)
                self.assertTrue(seen_envs)
                self.assertTrue(all(e.get("LC_ALL") == "C" for e in seen_envs))

                # Loopback explicitly permits monitor source.
                plat.start_recording(Path(td), loopback=True)
                self.assertEqual(len(rec.start_calls), 1)
                self.assertEqual(rec.start_calls[0]["fmt"], "pulse")
                self.assertEqual(rec.start_calls[0]["device"], "alsa_output.pci.monitor")
                wav, src = plat.stop_recording(drain=True)
                self.assertEqual(src, "pulse")
                self.assertTrue(wav)
                self.assertAlmostEqual(rec.stop_calls[-1], 0.20, places=3)
        finally:
            plat.close()

    def test_bluez_timeout_4s_vs_normal_2_5s_and_source_cache_ttl(self) -> None:
        pactl_calls = 0

        def fake_run_bt(cmd, **kwargs):
            nonlocal pactl_calls
            pactl_calls += 1
            if cmd[1:] == ["get-default-source"]:
                return _cp("bluez_input.AA_BB_CC_DD_EE_FF.0\n")
            if cmd[1:] == ["info"]:
                return _cp("Default Source: bluez_input.AA_BB_CC_DD_EE_FF.0\n")
            if cmd[1:3] == ["list", "sources"]:
                return _cp(_PACTL_SOURCES_BT)
            return _cp("")

        with _wayland_env_ctx() as wayland_env:
            plat = platform_linux.LinuxPlatform(Config(), env=wayland_env)
            rec = _DummyRecorder()
            try:
                with (
                    tempfile.TemporaryDirectory() as td,
                    mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                    mock.patch.object(plat, "_new_recorder", return_value=rec),
                    mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run_bt),
                ):
                    plat.start_recording(Path(td), seq_id=7)
                    self.assertEqual(rec.start_calls[0]["startup_timeout_sec"], 8.0)
                    self.assertEqual(rec.start_calls[0]["stall_timeout_sec"], 1.8)
                    self.assertEqual(rec.start_calls[0]["device"], "bluez_input.AA_BB_CC_DD_EE_FF.0")
                    plat.stop_recording(drain=False)
                    self.assertEqual(rec.stop_calls[-1], 0.0)

                    # Second recording within 30s TTL hits cache (zero extra pactl invocations).
                    calls_after_first = pactl_calls
                    plat.start_recording(Path(td), seq_id=8)
                    self.assertEqual(pactl_calls, calls_after_first)
                    plat.stop_recording(drain=False)
            finally:
                plat.close()

        # Normal ALSA source uses 6.0s startup timeout (also tests list short sources fallback!).
        def fake_run_alsa(cmd, **kwargs):
            if cmd[1:] == ["get-default-source"]:
                return _cp("", stderr="unsupported", returncode=1)
            if cmd[1:] == ["info"]:
                return _cp(_PACTL_INFO_PHYS)
            if cmd[1:3] == ["list", "sources"]:
                return _cp("", stderr="too verbose", returncode=1)
            if cmd[1:3] == ["list", "short"]:
                return _cp(_PACTL_LIST_PHYS_AND_MON)
            return _cp("")

        with _wayland_env_ctx() as wayland_env:
            plat2 = platform_linux.LinuxPlatform(Config(), env=wayland_env)
            rec2 = _DummyRecorder()
            try:
                with (
                    tempfile.TemporaryDirectory() as td,
                    mock.patch.object(plat2, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                    mock.patch.object(plat2, "_new_recorder", return_value=rec2),
                    mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run_alsa),
                ):
                    plat2.start_recording(Path(td), seq_id=1)
                    self.assertEqual(rec2.start_calls[0]["startup_timeout_sec"], 6.0)
                    self.assertEqual(rec2.start_calls[0]["stall_timeout_sec"], 1.8)
                    plat2.stop_recording(drain=False)
            finally:
                plat2.close()

    def test_first_frame_failure_triggers_sync_reprobe_and_classifies_error(self) -> None:
        calls = 0

        def fake_run(cmd, **kwargs):
            nonlocal calls
            calls += 1
            if calls <= 2:
                # Initial cached probe looks healthy.
                if cmd[1:] == ["info"]:
                    return _cp(_PACTL_INFO_PHYS)
                return _cp(_PACTL_LIST_PHYS_AND_MON)
            # Re-probe after ffmpeg startup failure discovers PulseAudio Access denied.
            return _cp("", stderr="Connection failure: Access denied", returncode=1)

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        rec = _DummyRecorder(fail_exc=RuntimeError("ffmpeg produced 0 bytes"))
        try:
            with (
                tempfile.TemporaryDirectory() as td,
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_new_recorder", return_value=rec),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
            ):
                with self.assertRaises(MicrophoneUnavailableError) as ctx:
                    plat.start_recording(Path(td))
                self.assertEqual(ctx.exception.reason_code, "mic_permission")
                self.assertGreaterEqual(calls, 3)
        finally:
            plat.close()

    def test_unexpected_exit_forwards_seq_id_and_ignores_stale_gen(self) -> None:
        lost_events: list[int | None] = []
        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        plat.set_recorder_lost_callback(lambda seq_id=None: lost_events.append(seq_id))
        rec = _DummyRecorder()
        try:
            with (
                tempfile.TemporaryDirectory() as td,
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_new_recorder", return_value=rec),
                mock.patch.object(
                    plat,
                    "_resolve_effective_audio_source",
                    return_value=("alsa_input.mic", False, True),
                ),
            ):
                plat.start_recording(Path(td), seq_id=42)
                cb = rec.start_calls[0]["on_unexpected_exit"]
                cb()
                self.assertEqual(lost_events, [42])
                # Stale callback after stop does not double-fire.
                cb()
                self.assertEqual(lost_events, [42])
        finally:
            plat.close()

    def test_handle_cancel_pre_lock_aborts_blocking_recording_startup_fast(self) -> None:
        """Calling daemon.handle_cancel() must abort FfmpegWavRecorder startup BEFORE _trigger_lock (<100ms)."""
        with tempfile.TemporaryDirectory() as td:
            rt = Path(td)
            # Create a real blocking fake ffmpeg script that sleeps without outputting audio frames.
            fake_ffmpeg = rt / "fake_ffmpeg.py"
            fake_ffmpeg.write_text(
                "import sys, time\ntime.sleep(10.0)\n",
                encoding="utf-8",
            )
            os.chmod(fake_ffmpeg, 0o700)

            cfg = Config()
            cfg.audio.beep = False
            plat = platform_linux.LinuxPlatform(cfg, env=_WAYLAND_ENV)
            orig_new_rec = plat._new_recorder

            # Use real FfmpegWavRecorder pointed at python3 fake_ffmpeg.py (zero frames -> blocks 2.5s).
            from agent_voice_input.ffmpeg_recorder import FfmpegWavRecorder

            started_evt = threading.Event()

            waiting_startup_evt = threading.Event()

            class _ObservedRecorder(FfmpegWavRecorder):
                def __setattr__(self, name: str, value: object) -> None:
                    if name == "_startup_evt" and isinstance(value, threading.Event):
                        orig_wait = value.wait

                        def _spy_wait(timeout: float | None = None) -> bool:
                            waiting_startup_evt.set()
                            return orig_wait(timeout)

                        value.wait = _spy_wait  # type: ignore[method-assign]
                    super().__setattr__(name, value)

                def start(self, *args, **kwargs):
                    started_evt.set()
                    return super().start(*args, **kwargs)

            plat._new_recorder = lambda: _ObservedRecorder(
                cmd_factory=lambda fmt, dev: [sys.executable, str(fake_ffmpeg)]
            )  # type: ignore[method-assign]

            d = daemon_mod.VoiceInputDaemon(
                cfg, platform=plat, runtime_dir=rt, env={**plat.env, "GROQ_API_KEY": "gsk_test"}
            )
            d.hud = lambda *a, **kw: None  # type: ignore[method-assign]
            try:
                with mock.patch.object(
                    plat,
                    "_resolve_effective_audio_source",
                    return_value=("alsa_input.mic", False, True),
                ):
                    trigger_result: dict = {}

                    def _run_trigger() -> None:
                        trigger_result["res"] = d.handle_trigger("toggle")

                    t = threading.Thread(target=_run_trigger, daemon=True)
                    t.start()
                    self.assertTrue(
                        started_evt.wait(timeout=3.0),
                        f"recorder start did not begin; trigger_result={trigger_result!r}",
                    )
                    self.assertTrue(
                        waiting_startup_evt.wait(timeout=3.0),
                        "recorder did not enter _startup_evt.wait() after registering _proc",
                    )

                    t0 = time.monotonic()
                    cancel_res = d.handle_cancel()
                    t.join(timeout=2.0)
                    elapsed = time.monotonic() - t0

                    self.assertFalse(t.is_alive(), "handle_trigger stayed blocked on startup!")
                    self.assertLess(
                        elapsed,
                        1.2,
                        f"handle_cancel took {elapsed:.3f}s (expected fast pre-lock abort << 2.5s)",
                    )
                    self.assertTrue(cancel_res.get("ok"))
                    self.assertFalse(plat.is_recording)
            finally:
                d.close()
                plat._new_recorder = orig_new_rec  # type: ignore[method-assign]
                plat.close()


# ---------------------------------------------------------------------------
# 3. Real fork-inherited-fd non-hang regression test
# ---------------------------------------------------------------------------


class TestClipboardForkSafety(unittest.TestCase):
    def test_forking_clipboard_owner_does_not_hang_and_child_survives(self) -> None:
        """Real fork() child holding stdio fds must NOT hang _write_clipboard_fork_safe and must NOT be killed."""
        with tempfile.TemporaryDirectory() as td:
            pid_file = Path(td) / "child.pid"
            data_file = Path(td) / "stdin.txt"
            helper = Path(td) / "fake_xclip.py"
            helper.write_text(
                "import os, sys, time\n"
                "payload = sys.stdin.buffer.read()\n"
                f"open({str(data_file)!r}, 'wb').write(payload)\n"
                "pid = os.fork()\n"
                "if pid == 0:\n"
                "    # Detached clipboard owner staying resident with inherited fds.\n"
                "    time.sleep(5.0)\n"
                "    os._exit(0)\n"
                f"open({str(pid_file)!r}, 'w').write(str(pid))\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            child_pid: int | None = None
            try:
                t0 = time.monotonic()
                ok = platform_linux._write_clipboard_fork_safe(
                    [sys.executable, str(helper)],
                    b"hello linux clipboard",
                    env=os.environ,
                    timeout_sec=2.5,
                )
                elapsed = time.monotonic() - t0
                self.assertTrue(ok)
                self.assertLess(elapsed, 2.0, f"hung waiting on forked child ({elapsed:.2f}s)")
                self.assertEqual(data_file.read_bytes(), b"hello linux clipboard")
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                # Verify child was NOT killed on parent exit 0 (clipboard owner must stay resident).
                os.kill(child_pid, 0)
            finally:
                if child_pid is not None:
                    try:
                        os.kill(child_pid, 9)
                    except OSError:
                        pass

    def test_hung_clipboard_parent_times_out_and_is_cleaned_up(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            helper = Path(td) / "hang_clip.py"
            helper.write_text("import time\ntime.sleep(5.0)\n", encoding="utf-8")
            t0 = time.monotonic()
            ok = platform_linux._write_clipboard_fork_safe(
                [sys.executable, str(helper)],
                b"abc",
                env=os.environ,
                timeout_sec=0.15,
            )
            elapsed = time.monotonic() - t0
            self.assertFalse(ok)
            self.assertLess(elapsed, 1.0)


# ---------------------------------------------------------------------------
# 4. Foreground window probing, explicit tmux trigger & Wayland fail-closed
# ---------------------------------------------------------------------------


class TestLinuxForegroundAndWaylandFailClosed(unittest.TestCase):
    def test_wayland_without_tmux_trigger_returns_empty_without_probing_tmux(self) -> None:
        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        try:
            with (
                mock.patch("agent_voice_input.platform_linux.probe_tmux_snapshot") as mock_tmux,
                mock.patch("agent_voice_input.platform_linux.subprocess.run") as mock_run,
            ):
                win = plat.get_foreground_window()
                self.assertEqual(win, ForegroundWindow())
                mock_tmux.assert_not_called()
                mock_run.assert_not_called()
        finally:
            plat.close()

    def test_wayland_fail_closed_in_pipeline_even_for_agent_mode_and_retry(self) -> None:
        """Wayland without foreground/tmux evidence MUST NOT scan background tmux or workspace hotwords."""
        cfg = Config()
        cfg.refiner.enabled = True
        cfg.refiner.provider = "openai"
        with _wayland_env_ctx() as wayland_env, tempfile.TemporaryDirectory() as td:
            plat = platform_linux.LinuxPlatform(cfg, env=wayland_env)
            try:
                d = daemon_mod.VoiceInputDaemon(
                    cfg, platform=plat, runtime_dir=Path(td), env=wayland_env
                )
                empty_win = ForegroundWindow()

                # Both explicit_mode="agent" and audio_source="retry" must fail-closed to general!
                for mode, src in (("auto", "live"), ("agent", "live"), ("agent", "retry")):
                    should_sync, eff_mode = daemon_pipeline._resolve_pipeline_window_routing(
                        empty_win,
                        platform=plat,
                        origin_window=empty_win,
                        window_title_override=None,
                        audio_source=src,
                        explicit_mode=mode,
                    )
                    self.assertFalse(should_sync, f"expected fail-closed for mode={mode}, src={src}")
                    self.assertEqual(eff_mode, "general")

                # Verify _resolve_stage1_context does NOT call tracker.sync_session.
                st1 = daemon_pipeline._Stage1State(
                    t_total0=time.monotonic(),
                    win=empty_win,
                )
                with mock.patch.object(d.tracker, "sync_session") as mock_sync:
                    daemon_pipeline._resolve_stage1_context(
                        st1,
                        cfg=cfg,
                        env=wayland_env,
                        tracker=d.tracker,
                        platform=plat,
                        origin_window=empty_win,
                        window_title_override=None,
                        audio_source="retry",
                        explicit_mode="agent",
                        cancel_check=None,
                    )
                    mock_sync.assert_not_called()
                    self.assertEqual(st1.eff_mode, "general")
                    self.assertEqual(st1.workspace_cwd, "")

                # Contrast: verified explicit tmux_pane on Wayland DOES allow agent sync.
                tmux_win = ForegroundWindow(
                    process="tmux",
                    tmux_socket="/tmp/tmux-1000/default",
                    tmux_pane="%7",
                    tty="/dev/pts/903",
                )
                should_sync_t, eff_mode_t = daemon_pipeline._resolve_pipeline_window_routing(
                    tmux_win,
                    platform=plat,
                    origin_window=tmux_win,
                    window_title_override=None,
                    audio_source="live",
                    explicit_mode="auto",
                )
                self.assertTrue(should_sync_t)
                self.assertEqual(eff_mode_t, "agent")
            finally:
                plat.close()

    def test_explicit_tmux_trigger_validates_same_uid_socket_and_live_pane(self) -> None:
        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        with tempfile.TemporaryDirectory() as td:
            sock_path = Path(td) / "tmux.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(str(sock_path))
                live_pane = TmuxPaneInfo(
                    pane_id="%9",
                    session_id="$1",
                    window_id="@1",
                    window_active=True,
                    pane_active=True,
                    pane_tty="/dev/pts/9",
                    socket_path=str(sock_path),
                    current_path="/home/u/proj",
                    pane_title="codex",
                )
                live_client = TmuxClientInfo(
                    session_id="$1",
                    window_id="@1",
                    pane_id="%9",
                    activity=100.0,
                    client_tty="/dev/pts/2",
                    focused=True,
                    socket_path=str(sock_path),
                )
                snap = TmuxServerSnapshot(
                    clients=(live_client,),
                    panes=(live_pane,),
                )
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch("agent_voice_input.platform_linux.probe_tmux_snapshot", return_value=snap),
                ):
                    win = plat.resolve_tmux_trigger(
                        tmux_socket=str(sock_path),
                        tmux_pane="%9",
                        tmux_client_tty="/dev/pts/2",
                    )
                    self.assertIsNotNone(win)
                    assert win is not None
                    self.assertEqual(win.tmux_pane, "%9")
                    self.assertEqual(win.tmux_socket, str(sock_path))
                    self.assertEqual(win.tty, "/dev/pts/2")
                    self.assertEqual(win.cwd, "/home/u/proj")

                    # Mismatched client tty -> rejected (origin_drifted=True so caller never re-probes).
                    self.assertEqual(
                        plat.resolve_tmux_trigger(
                            tmux_socket=str(sock_path),
                            tmux_pane="%9",
                            tmux_client_tty="/dev/pts/99",
                        ),
                        ForegroundWindow(origin_drifted=True),
                    )
                    # Dead pane -> rejected.
                    self.assertEqual(
                        plat.resolve_tmux_trigger(
                            tmux_socket=str(sock_path),
                            tmux_pane="%404",
                            tmux_client_tty="/dev/pts/2",
                        ),
                        ForegroundWindow(origin_drifted=True),
                    )
                # [P1-2] Specified client_tty when snapshot has zero clients -> rejected.
                snap_no_clients = TmuxServerSnapshot(clients=(), panes=(live_pane,))
                with (
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch(
                        "agent_voice_input.platform_linux.probe_tmux_snapshot",
                        return_value=snap_no_clients,
                    ),
                ):
                    self.assertEqual(
                        plat.resolve_tmux_trigger(
                            tmux_socket=str(sock_path),
                            tmux_pane="%9",
                            tmux_client_tty="/dev/pts/2",
                        ),
                        ForegroundWindow(origin_drifted=True),
                    )
                # Regular file (not a Unix socket) -> rejected.
                not_sock = Path(td) / "plain.txt"
                not_sock.write_text("hi", encoding="utf-8")
                self.assertEqual(
                    plat.resolve_tmux_trigger(tmux_socket=str(not_sock), tmux_pane="%9"),
                    ForegroundWindow(origin_drifted=True),
                )
            finally:
                srv.close()
                plat.close()

    def test_x11_foreground_uses_proc_exe_never_comm_and_binds_single_tty_tmux(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td) / "proc"
            # PID 2000: gnome-terminal-server with truncated comm="gnome-terminal-" (MUST NOT be read!)
            p2000 = proc_root / "2000"
            p2000.mkdir(parents=True)
            real_bin = Path(td) / "gnome-terminal-server"
            real_bin.write_text("", encoding="utf-8")
            (p2000 / "exe").symlink_to(real_bin)
            (p2000 / "comm").write_text("gnome-terminal-\n", encoding="utf-8")
            (p2000 / "stat").write_text("2000 (gnome-terminal-) S 1 2000 2000 0 -1\n", encoding="utf-8")
            # Child PID 2001: bash on /dev/pts/4 (major 136, minor 4 -> tty_nr = (136 << 8) | 4)
            p2001 = proc_root / "2001"
            p2001.mkdir()
            tty_nr_4 = (136 << 8) | 4
            (p2001 / "stat").write_text(f"2001 (bash) S 2000 2001 2001 {tty_nr_4} -1\n", encoding="utf-8")

            # Verify fallback to cmdline when exe is unreadable (still never comm!).
            p3000 = proc_root / "3000"
            p3000.mkdir()
            (p3000 / "comm").write_text("truncated-comm\n", encoding="utf-8")
            (p3000 / "cmdline").write_bytes(b"/usr/libexec/gnome-terminal-server\x00--app-id\x00")
            self.assertEqual(
                platform_linux._read_same_uid_proc_name(proc_root, 3000, uid=os.getuid()),
                "gnome-terminal-server",
            )

            plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV, proc_root=proc_root)

            def fake_xprop(args, *, deadline, cap_sec):
                if "-root" in args:
                    return "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x2a00007\n"
                return (
                    "_NET_WM_PID(CARDINAL) = 2000\n"
                    'WM_CLASS(STRING) = "gnome-terminal-server", "Gnome-terminal"\n'
                    '_NET_WM_NAME(UTF8_STRING) = "codex — ~/proj"\n'
                )

            pane = TmuxPaneInfo(
                pane_id="%5",
                session_id="$1",
                window_id="@1",
                window_active=True,
                pane_active=True,
                pane_tty="/dev/pts/10",
                socket_path="/tmp/tmux-1000/default",
                current_path="/home/u/proj",
                pane_title="codex",
            )
            client = TmuxClientInfo(
                session_id="$1",
                window_id="@1",
                pane_id="%5",
                activity=99.0,
                client_tty="/dev/pts/4",
                focused=True,
                socket_path="/tmp/tmux-1000/default",
            )
            snap = TmuxServerSnapshot(clients=(client,), panes=(pane,))
            try:
                with (
                    mock.patch.object(plat, "_run_xprop", side_effect=fake_xprop),
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch("agent_voice_input.platform_linux.probe_tmux_snapshot", return_value=snap),
                ):
                    win = plat.get_foreground_window()
                    self.assertEqual(win.hwnd, 0x2A00007)
                    self.assertEqual(win.pid, 2000)
                    self.assertEqual(win.process, "gnome-terminal-server")
                    self.assertEqual(win.bundle_id, "gnome-terminal")
                    self.assertEqual(win.title, "codex — ~/proj")
                    self.assertEqual(win.tmux_pane, "%5")
                    self.assertEqual(win.tty, "/dev/pts/4")
                    self.assertFalse(win.origin_drifted)

                # Multi-TTY shared terminal (>1 pts descendants): must NOT guess tmux pane!
                p2002 = proc_root / "2002"
                p2002.mkdir()
                tty_nr_5 = (136 << 8) | 5
                (p2002 / "stat").write_text(f"2002 (zsh) S 2000 2002 2002 {tty_nr_5} -1\n", encoding="utf-8")
                with (
                    mock.patch.object(plat, "_run_xprop", side_effect=fake_xprop),
                    mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                    mock.patch("agent_voice_input.platform_linux.probe_tmux_snapshot", return_value=snap),
                ):
                    win_multi = plat.get_foreground_window()
                    self.assertEqual(win_multi.tmux_pane, "")
                    self.assertEqual(win_multi.tty, "")

                # Mid-probe active window change -> origin_drifted=True.
                xids = iter([0x2A00007, 0x9999999])
                with (
                    mock.patch.object(plat, "_query_x11_active_xid", side_effect=lambda **kw: next(xids)),
                    mock.patch.object(plat, "_run_xprop", side_effect=fake_xprop),
                ):
                    win_drifted = plat.get_foreground_window()
                    self.assertTrue(win_drifted.origin_drifted)
            finally:
                plat.close()


# ---------------------------------------------------------------------------
# 5. Delivery (all 5 branches + monotonic deadline wall-clock guard)
# ---------------------------------------------------------------------------


class TestLinuxDelivery(unittest.TestCase):
    def test_cancelled_and_origin_drifted_branches(self) -> None:
        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        try:
            out_cancel = plat.deliver_text("hello", seq_id=1, is_cancelled=lambda: True)
            self.assertEqual(out_cancel, PasteOutcome(False, False, "cancelled", ""))

            drifted = ForegroundWindow(process="firefox", origin_drifted=True)
            with mock.patch.object(plat, "_write_persistent_clipboard", return_value=True) as mock_clip:
                out_drift = plat.deliver_text("hello", seq_id=2, origin_window=drifted, suppress_beep=True)
                mock_clip.assert_called_once()
                self.assertEqual(out_drift.reason, "focus_changed")
                self.assertTrue(out_drift.clipboard)
                self.assertFalse(out_drift.pasted)
        finally:
            plat.close()

    def test_tmux_delivery_ok_switched_load_failed_and_outcome_unknown(self) -> None:
        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        origin = ForegroundWindow(
            process="tmux",
            tmux_socket="/tmp/tmux-1000/default",
            tmux_pane="%3",
            tty="/dev/pts/1",
        )
        live_pane = TmuxPaneInfo(
            pane_id="%3",
            session_id="$1",
            window_id="@1",
            window_active=True,
            pane_active=True,
            pane_tty="/dev/pts/7",
            socket_path="/tmp/tmux-1000/default",
            current_path="/tmp",
            pane_title="claude",
        )
        try:
            # 1) Verified tmux success.
            with (
                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                mock.patch.object(plat, "_verify_live_tmux_pane", return_value=(True, live_pane)),
                mock.patch(
                    "agent_voice_input.platform_linux.deliver_via_tmux_buffer",
                    return_value=TmuxBufferDeliveryResult(status="ok"),
                ),
            ):
                out = plat.deliver_text("hello", seq_id=1, origin_window=origin)
                self.assertTrue(out.pasted)
                self.assertEqual(out.reason, "tmux")

            # 2) outcome_unknown -> MUST NOT retry or write clipboard!
            with (
                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                mock.patch.object(plat, "_verify_live_tmux_pane", return_value=(True, live_pane)),
                mock.patch.object(plat, "_write_persistent_clipboard") as mock_clip,
                mock.patch(
                    "agent_voice_input.platform_linux.deliver_via_tmux_buffer",
                    return_value=TmuxBufferDeliveryResult(status="paste_timeout_unknown"),
                ) as mock_deliv,
            ):
                out_unk = plat.deliver_text("hello", seq_id=2, origin_window=origin, suppress_beep=True)
                self.assertFalse(out_unk.pasted)
                self.assertFalse(out_unk.clipboard)
                self.assertEqual(out_unk.reason, "tmux_paste_unconfirmed")
                self.assertEqual(mock_deliv.call_count, 1)
                mock_clip.assert_not_called()

            # 3) definitely_not_pasted (load_failed) -> falls back to clipboard.
            with (
                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                mock.patch.object(plat, "_verify_live_tmux_pane", return_value=(True, live_pane)),
                mock.patch.object(plat, "_write_persistent_clipboard", return_value=True) as mock_clip,
                mock.patch(
                    "agent_voice_input.platform_linux.deliver_via_tmux_buffer",
                    return_value=TmuxBufferDeliveryResult(status="load_failed"),
                ),
            ):
                out_fb = plat.deliver_text("hello", seq_id=3, origin_window=origin, suppress_beep=True)
                self.assertFalse(out_fb.pasted)
                self.assertTrue(out_fb.clipboard)
                self.assertEqual(out_fb.reason, "tmux_paste_failed")
                mock_clip.assert_called_once()

            # 4) Pane switched/dead -> falls back to clipboard focus_changed.
            with (
                mock.patch.object(plat, "_resolve_tmux_exe", return_value="/usr/bin/tmux"),
                mock.patch.object(plat, "_verify_live_tmux_pane", return_value=(False, None)),
                mock.patch.object(plat, "_write_persistent_clipboard", return_value=True) as mock_clip,
            ):
                out_sw = plat.deliver_text("hello", seq_id=4, origin_window=origin, suppress_beep=True)
                self.assertFalse(out_sw.pasted)
                self.assertTrue(out_sw.clipboard)
                self.assertEqual(out_sw.reason, "focus_changed")
                mock_clip.assert_called_once()
        finally:
            plat.close()

    def test_x11_auto_paste_terminal_vs_gui_backup_restore_and_xterm_fallback(self) -> None:
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        term_win = ForegroundWindow(hwnd=0x111, process="kitty", bundle_id="kitty")
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")
        xterm_win = ForegroundWindow(hwnd=0x333, process="xterm", bundle_id="xterm")

        try:
            # A) xterm skips xdotool completely -> manual_paste clipboard fallback.
            with (
                mock.patch.object(plat, "_write_persistent_clipboard", return_value=True) as mock_clip,
                mock.patch("agent_voice_input.platform_linux.subprocess.run") as mock_run,
            ):
                out_xt = plat.deliver_text("hi", seq_id=1, origin_window=xterm_win, suppress_beep=True)
                self.assertFalse(out_xt.pasted)
                self.assertTrue(out_xt.clipboard)
                self.assertEqual(out_xt.reason, "manual_paste")
                mock_clip.assert_called_once()
                mock_run.assert_not_called()

            # B) Terminal auto-paste with image/png backup -> ctrl+shift+v (no --clearmodifiers),
            #    returns immediately without synchronous sleep, and restores png asynchronously.
            writes: list[tuple[bytes, str]] = []
            xdotool_cmds: list[list[str]] = []
            png_bytes = b"\x89PNG\r\n\x1a\nfake-png"
            restored_evt = threading.Event()

            def fake_write(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
                writes.append((data, target))
                if target == "image/png":
                    restored_evt.set()
                return True

            def fake_run_xdotool(cmd, **kwargs):
                xdotool_cmds.append(list(cmd))
                return _cp("")

            with (
                mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 0.02),
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x111),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=("image/png", png_bytes)),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=fake_write),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run_xdotool),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    return_value=b"hello world",
                ),
            ):
                try:
                    out_t = plat.deliver_text("hello world", seq_id=2, origin_window=term_win)
                    self.assertTrue(out_t.pasted)
                    self.assertTrue(out_t.used_clipboard_paste)
                    self.assertEqual(plat.async_clipboard_restore_sec, 0.02)
                    self.assertGreater(plat._last_clipboard_paste_mono, 0.0)
                    self.assertEqual(xdotool_cmds, [["/usr/bin/xdotool", "key", "ctrl+shift+v"]])
                    for cmd in xdotool_cmds:
                        self.assertNotIn("--clearmodifiers", cmd)
                        self.assertNotIn("windowactivate", cmd)
                    self.assertTrue(restored_evt.wait(timeout=2.0), "async image/png restore timed out")
                    # Write 1 = speech UTF8_STRING, Write 2 = restored image/png.
                    self.assertEqual(writes, [(b"hello world", "UTF8_STRING"), (png_bytes, "image/png")])
                finally:
                    plat._cancel_pending_x11_restore()

            # C) GUI window uses ctrl+v; if user copied new text before restore fires, MUST NOT overwrite!
            writes.clear()
            xdotool_cmds.clear()
            read_called_evt = threading.Event()

            def _read_user_copy(*args, **kwargs):
                del args, kwargs
                if not plat._clip_restore_inflight:
                    return b"speech"
                read_called_evt.set()
                return b"user newly copied text"

            with (
                mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 0.02),
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old")),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=fake_write),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run_xdotool),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    side_effect=_read_user_copy,
                ),
            ):
                try:
                    out_g = plat.deliver_text("speech", seq_id=3, origin_window=gui_win)
                    self.assertTrue(out_g.pasted)
                    self.assertEqual(xdotool_cmds, [["/usr/bin/xdotool", "key", "ctrl+v"]])
                    self.assertTrue(read_called_evt.wait(timeout=2.0), "async restore readback did not run")
                    plat._wait_x11_restore_inflight()
                    # Only 1 write (speech), NO restore overwrite!
                    self.assertEqual(writes, [(b"speech", "UTF8_STRING")])
                finally:
                    plat._cancel_pending_x11_restore()

            # D) No backup (e.g. empty/rich/oversized clipboard) -> no timer armed, async_clipboard_restore_sec=0.0.
            writes.clear()
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=fake_write),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run_xdotool),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    return_value=b"speech",
                ) as mock_r,
            ):
                out_nobk = plat.deliver_text("speech", seq_id=4, origin_window=gui_win)
                self.assertTrue(out_nobk.pasted)
                self.assertTrue(out_nobk.used_clipboard_paste)
                self.assertEqual(plat.async_clipboard_restore_sec, 0.0)
                self.assertEqual(plat._last_clipboard_paste_mono, 0.0)
                self.assertIsNone(plat._clip_restore_timer)
                mock_r.assert_called_once()
                self.assertEqual(writes, [(b"speech", "UTF8_STRING")])

            # E) Modifier held past budget -> hotkey_held clipboard fallback.
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=True),
                mock.patch.object(plat, "_write_persistent_clipboard", return_value=True) as mock_clip,
            ):
                # Tight deadline leaves 0s mod_budget -> immediately returns hotkey_held without sleeping.
                out_mod = plat.deliver_text(
                    "speech",
                    seq_id=5,
                    origin_window=gui_win,
                    suppress_beep=True,
                    deadline=time.monotonic() + 2.0,
                )
                self.assertFalse(out_mod.pasted)
                self.assertTrue(out_mod.clipboard)
                self.assertEqual(out_mod.reason, "hotkey_held")
                mock_clip.assert_called_once()
        finally:
            plat.close()

    def test_x11_backup_skips_rich_html_and_oversized_payloads(self) -> None:
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        try:
            dl = time.monotonic() + 2.0
            with mock.patch(
                "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                return_value=b"TARGETS\ntext/html\nUTF8_STRING\n",
            ):
                self.assertIsNone(plat._backup_x11_clipboard("/usr/bin/xclip", deadline=dl))

            # Clean UTF8_STRING succeeds.
            with mock.patch(
                "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                side_effect=[b"TARGETS\nUTF8_STRING\nSTRING\n", b"plain backup"],
            ):
                self.assertEqual(
                    plat._backup_x11_clipboard("/usr/bin/xclip", deadline=dl),
                    ("UTF8_STRING", b"plain backup"),
                )
        finally:
            plat.close()

    def test_wayland_clipboard_uses_wl_copy_without_paste_once_and_handles_failure(self) -> None:
        seen_cmds: list[list[str]] = []

        def fake_clip_write(cmd, data, *, env, timeout_sec):
            seen_cmds.append(list(cmd))
            return True

        with _wayland_env_ctx({"DISPLAY": ":0"}) as wayland_env:
            plat = platform_linux.LinuxPlatform(Config(), env=wayland_env)
            try:
                with (
                    mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                    mock.patch(
                        "agent_voice_input.platform_linux._write_clipboard_fork_safe",
                        side_effect=fake_clip_write,
                    ),
                ):
                    out = plat.deliver_text("你好世界", seq_id=1, suppress_beep=True)
                    self.assertFalse(out.pasted)
                    self.assertTrue(out.clipboard)
                    self.assertEqual(out.reason, "manual_paste")
                    self.assertEqual(
                        seen_cmds,
                        [["/usr/bin/wl-copy", "--type", "text/plain;charset=utf-8"]],
                    )
                    self.assertNotIn("--paste-once", seen_cmds[0])

                # Missing wl-copy with DISPLAY set -> falls back to xclip.
                seen_cmds.clear()
                with (
                    mock.patch.object(
                        plat,
                        "_which",
                        side_effect=lambda n: "/usr/bin/xclip" if n == "xclip" else None,
                    ),
                    mock.patch(
                        "agent_voice_input.platform_linux._write_clipboard_fork_safe",
                        side_effect=fake_clip_write,
                    ),
                ):
                    out2 = plat.deliver_text("fallback", seq_id=2, suppress_beep=True)
                    self.assertTrue(out2.clipboard)
                    self.assertEqual(out2.reason, "manual_paste")
                    self.assertIn("/usr/bin/xclip", seen_cmds[0])

                # Write failure -> clipboard=False (so daemon stashes to failed/).
                with mock.patch.object(plat, "_which", return_value=None):
                    out3 = plat.deliver_text("fail", seq_id=3, suppress_beep=True)
                    self.assertFalse(out3.pasted)
                    self.assertFalse(out3.clipboard)
                    self.assertEqual(out3.reason, "clipboard_failed")
            finally:
                plat.close()

    def test_step_timeout_monotonic_deadline_guard(self) -> None:
        now = time.monotonic()
        self.assertIsNone(platform_linux._step_timeout(0.5, now - 0.1))
        self.assertIsNone(platform_linux._step_timeout(0.5, now + 0.2, reserve_sec=0.3))
        t = platform_linux._step_timeout(1.0, now + 0.25)
        self.assertIsNotNone(t)
        assert t is not None
        self.assertLessEqual(t, 0.26)

    def test_x11_settle_precedes_clipboard_backup_preserving_user_copy(self) -> None:
        """_ensure_settled() must run strictly before _backup_x11_clipboard() so user copies during settle are preserved."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")
        events: list[str] = []
        clip_state = {"data": b"stale before settle"}

        def _settle() -> bool:
            events.append("settle")
            clip_state["data"] = b"user copy during settle"
            return True

        def _fake_backup(xclip_bin: str, *, deadline: float) -> tuple[str, bytes] | None:
            del xclip_bin, deadline
            events.append("backup")
            return ("UTF8_STRING", clip_state["data"])

        def _fake_write(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del target, deadline, cap_sec
            events.append(f"write:{data.decode('utf-8')}")
            clip_state["data"] = data
            return True

        with (
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat, "_backup_x11_clipboard", side_effect=_fake_backup),
            mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_fake_write),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch(
                "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                side_effect=lambda *a, **kw: clip_state["data"],
            ),
        ):
            try:
                out = plat.deliver_text(
                    "speech",
                    seq_id=101,
                    origin_window=gui_win,
                    before_clipboard_write=_settle,
                )
            finally:
                # Drain pending async restore synchronously via close() inside mock context.
                plat.close()

        self.assertTrue(out.pasted)
        self.assertTrue(out.used_clipboard_paste)
        self.assertEqual(events[:2], ["settle", "backup"])
        self.assertEqual(events, ["settle", "backup", "write:speech", "write:user copy during settle"])
        self.assertEqual(clip_state["data"], b"user copy during settle")

    def test_x11_async_clipboard_restore_full_lifecycle(self) -> None:
        """Verify X11 1.2s async restore: timer fire, readback None, rapid-fire reuse, cancel safety, fallback cancel, close drain/inflight, real Wayland 0.0."""
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")

        # 0) Real Wayland session (session.kind == "wayland") uses manual_paste, keeps
        #    clipboard_paste_settle_sec=0.0, async_clipboard_restore_sec=0.0, and arms no restore timer.
        with _wayland_env_ctx() as wl_env:
            wl_plat = platform_linux.LinuxPlatform(Config(), env=wl_env)
            with (
                mock.patch.object(wl_plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch(
                    "agent_voice_input.platform_linux._write_clipboard_fork_safe",
                    return_value=True,
                ),
            ):
                try:
                    self.assertEqual(wl_plat.session.kind, "wayland")
                    self.assertEqual(wl_plat.clipboard_paste_settle_sec, 0.0)
                    self.assertEqual(wl_plat.async_clipboard_restore_sec, 0.0)
                    self.assertEqual(wl_plat._last_clipboard_paste_mono, 0.0)
                    out_wl = wl_plat.deliver_text("wl speech", seq_id=99, suppress_beep=True)
                    self.assertFalse(out_wl.pasted)
                    self.assertTrue(out_wl.clipboard)
                    self.assertEqual(out_wl.reason, "manual_paste")
                    self.assertIsNone(wl_plat._clip_restore_timer)
                    self.assertFalse(wl_plat._clip_restore_pending)
                    self.assertEqual(wl_plat.async_clipboard_restore_sec, 0.0)
                    self.assertEqual(wl_plat._last_clipboard_paste_mono, 0.0)
                finally:
                    wl_plat.close()

        # 1) Readback returns None -> async restore skips overwrite cleanly (never clobbers unknown clipboard).
        plat1 = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        self.assertEqual(plat1.clipboard_paste_settle_sec, 1.2)
        self.assertEqual(plat1.async_clipboard_restore_sec, 0.0)
        writes1: list[tuple[bytes, str]] = []
        read_evt1 = threading.Event()

        read_calls1 = [0]

        def _read_none(*args, **kwargs):
            del args, kwargs
            read_calls1[0] += 1
            if read_calls1[0] == 1:
                return b"speech1"
            read_evt1.set()
            return None

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 0.01),
            mock.patch.object(plat1, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat1, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat1, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat1, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig1")),
            mock.patch.object(
                plat1,
                "_write_x11_clipboard_bytes",
                side_effect=lambda data, *, target, deadline, cap_sec=0.4: (writes1.append((data, target)), True)[1],
            ),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", side_effect=_read_none),
        ):
            try:
                out1 = plat1.deliver_text("speech1", seq_id=1, origin_window=gui_win)
                self.assertTrue(out1.pasted and out1.used_clipboard_paste)
                self.assertTrue(read_evt1.wait(timeout=2.0))
            finally:
                plat1.close()
        self.assertEqual(writes1, [(b"speech1", "UTF8_STRING")])
        self.assertEqual(plat1.async_clipboard_restore_sec, 0.0)
        self.assertEqual(plat1._last_clipboard_paste_mono, 0.0)

        # 2) Rapid-fire reuse of pending_backup (user did NOT copy) AND _confirm_commit=False preserves utterance 1 timer!
        plat2 = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        clip2 = {"bytes": b"original-clip"}
        writes2: list[tuple[bytes, str]] = []
        backup_calls2 = [0]
        restored_evt2 = threading.Event()

        def _backup2(xclip_bin: str, *, deadline: float):
            del xclip_bin, deadline
            backup_calls2[0] += 1
            return ("UTF8_STRING", clip2["bytes"])

        def _write2(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del deadline, cap_sec
            writes2.append((data, target))
            clip2["bytes"] = data
            if data == b"original-clip":
                restored_evt2.set()
            return True

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 5.0),
            mock.patch.object(plat2, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat2, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat2, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat2, "_backup_x11_clipboard", side_effect=_backup2),
            mock.patch.object(plat2, "_write_x11_clipboard_bytes", side_effect=_write2),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch(
                "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                side_effect=lambda *a, **kw: clip2["bytes"],
            ),
        ):
            try:
                # Utterance 1 arms pending timer with backup=b"original-clip".
                out_u1 = plat2.deliver_text("utterance-1", seq_id=10, origin_window=gui_win)
                self.assertTrue(out_u1.pasted)
                self.assertEqual(backup_calls2[0], 1)
                tmr_u1 = plat2._clip_restore_timer
                self.assertIsNotNone(tmr_u1)

                # Utterance 2 is cancelled at _confirm_commit() -> MUST NOT cancel utterance 1's pending timer!
                out_u2_cancel = plat2.deliver_text(
                    "utterance-2-cancelled",
                    seq_id=11,
                    origin_window=gui_win,
                    before_commit=lambda: False,
                )
                self.assertEqual(out_u2_cancel.reason, "cancelled")
                self.assertTrue(plat2._clip_restore_pending)
                self.assertIs(plat2._clip_restore_timer, tmr_u1)
                # Rapid-fire check reused pending_backup without calling _backup_x11_clipboard!
                self.assertEqual(backup_calls2[0], 1)

                # Utterance 3 commits during pending window -> reuses original backup, cancels tmr_u1, arms new timer.
                out_u3 = plat2.deliver_text("utterance-3", seq_id=12, origin_window=gui_win)
                self.assertTrue(out_u3.pasted)
                self.assertEqual(backup_calls2[0], 1)
                tmr_u3 = plat2._clip_restore_timer
                self.assertIsNotNone(tmr_u3)
                self.assertIsNot(tmr_u3, tmr_u1)

                # close() flushes pending restore synchronously and joins timers within budget!
                plat2.close()
                self.assertTrue(restored_evt2.is_set())
                self.assertEqual(clip2["bytes"], b"original-clip")
                assert tmr_u1 is not None and tmr_u3 is not None
                self.assertFalse(tmr_u1.is_alive())
                self.assertFalse(tmr_u3.is_alive())
            finally:
                plat2.close()
        self.assertEqual(
            writes2,
            [
                (b"utterance-1", "UTF8_STRING"),
                (b"utterance-3", "UTF8_STRING"),
                (b"original-clip", "UTF8_STRING"),
            ],
        )

        # 3) Rapid-fire when user copied new content between utterance 1 and 2 -> discards old pending_backup, backs up new content.
        plat3 = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        clip3 = {"bytes": b"orig-before-u1"}
        backup_calls3 = [0]

        def _backup3(xclip_bin: str, *, deadline: float):
            del xclip_bin, deadline
            backup_calls3[0] += 1
            return ("UTF8_STRING", clip3["bytes"])

        def _write3(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del target, deadline, cap_sec
            clip3["bytes"] = data
            return True

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 5.0),
            mock.patch.object(plat3, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat3, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat3, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat3, "_backup_x11_clipboard", side_effect=_backup3),
            mock.patch.object(plat3, "_write_x11_clipboard_bytes", side_effect=_write3),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch(
                "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                side_effect=lambda *a, **kw: clip3["bytes"],
            ),
        ):
            try:
                self.assertTrue(plat3.deliver_text("u1", seq_id=20, origin_window=gui_win).pasted)
                # User manually copies new text before utterance 2 starts.
                clip3["bytes"] = b"fresh-user-copy"
                self.assertTrue(plat3.deliver_text("u2", seq_id=21, origin_window=gui_win).pasted)
                self.assertEqual(backup_calls3[0], 2)
                plat3.close()
                self.assertEqual(clip3["bytes"], b"fresh-user-copy")
            finally:
                plat3.close()

        # 4) Persistent write (_write_persistent_clipboard) & post-write fallback (_finish_post_write_fallback) cancel pending timer & zero attrs.
        plat4 = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        clip4 = {"bytes": b"orig-4"}
        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 5.0),
            mock.patch.object(plat4, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat4, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat4, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat4, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig-4")),
            mock.patch.object(
                plat4,
                "_write_x11_clipboard_bytes",
                side_effect=lambda data, *, target, deadline, cap_sec=0.4: (clip4.__setitem__("bytes", data), True)[1],
            ),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch(
                "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                side_effect=lambda *a, **kw: clip4["bytes"],
            ),
            mock.patch.object(plat4, "beep"),
        ):
            try:
                self.assertTrue(plat4.deliver_text("u1", seq_id=30, origin_window=gui_win).pasted)
                self.assertTrue(plat4._clip_restore_pending)
                self.assertGreater(plat4._last_clipboard_paste_mono, 0.0)
                self.assertEqual(plat4.async_clipboard_restore_sec, 5.0)

                # Persistent write via drifted origin cancels pending timer and zeroes attrs.
                drifted_win = ForegroundWindow(hwnd=0x222, process="code", origin_drifted=True)
                out_fb = plat4.deliver_text("persisted-text", seq_id=31, origin_window=drifted_win)
                self.assertFalse(out_fb.pasted)
                self.assertTrue(out_fb.clipboard)
                self.assertFalse(plat4._clip_restore_pending)
                self.assertEqual(plat4._last_clipboard_paste_mono, 0.0)
                self.assertEqual(plat4.async_clipboard_restore_sec, 0.0)
                self.assertEqual(clip4["bytes"], b"persisted-text")

                # Re-arm via auto-paste, then trigger xdotool failure -> _finish_post_write_fallback zeroes attrs & cancels timer.
                self.assertTrue(plat4.deliver_text("u2", seq_id=32, origin_window=gui_win).pasted)
                self.assertTrue(plat4._clip_restore_pending)
                with mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp(returncode=1)):
                    out_xd_fail = plat4.deliver_text("u3-fail", seq_id=33, origin_window=gui_win)
                self.assertFalse(out_xd_fail.pasted)
                self.assertTrue(out_xd_fail.clipboard)
                self.assertEqual(out_xd_fail.reason, "send_input_failed")
                self.assertFalse(plat4._clip_restore_pending)
                self.assertEqual(plat4._last_clipboard_paste_mono, 0.0)
                self.assertEqual(plat4.async_clipboard_restore_sec, 0.0)
                plat4.close()
                # Closing must NOT overwrite u3-fail with orig-4!
                self.assertEqual(clip4["bytes"], b"u3-fail")
            finally:
                plat4.close()

        # 5) Persistent write deterministically blocks in _wait_x11_restore_inflight until in-flight restore write finishes.
        plat5 = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        in_restore_write5 = threading.Event()
        allow_restore_finish5 = threading.Event()
        entered_wait5 = threading.Event()
        restore_write_count = [0]
        order_log: list[str] = []

        def _read5(*args, **kwargs):
            del args, kwargs
            if not plat5._clip_restore_inflight:
                return b"speech-inflight"
            order_log.append("restore_read_start")
            return b"speech-inflight"

        def _track_write5(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del target, deadline, cap_sec
            if data == b"orig-5":
                order_log.append("restore_write_start")
                in_restore_write5.set()
                allow_restore_finish5.wait(timeout=2.0)
                restore_write_count[0] += 1
                order_log.append("restore_write_done")
            else:
                order_log.append(f"write:{data.decode('utf-8')}")
            return True

        orig_wait5 = plat5._clip_restore_cv.wait

        def _wrapped_wait5(*args, **kwargs):
            entered_wait5.set()
            return orig_wait5(*args, **kwargs)

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 0.01),
            mock.patch.object(plat5, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat5, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat5, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat5, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig-5")),
            mock.patch.object(plat5, "_write_x11_clipboard_bytes", side_effect=_track_write5),
            mock.patch.object(plat5._clip_restore_cv, "wait", side_effect=_wrapped_wait5),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", side_effect=_read5),
        ):
            try:
                self.assertTrue(plat5.deliver_text("speech-inflight", seq_id=40, origin_window=gui_win).pasted)
                tmr5 = plat5._clip_restore_timer
                self.assertIsNotNone(tmr5)
                self.assertTrue(in_restore_write5.wait(timeout=2.0))

                # Launch persistent write concurrently while restore write is in-flight -> deterministically blocks in cv.wait!
                persist_done = threading.Event()
                pw_ok = [False]

                def _do_persist() -> None:
                    pw_ok[0] = plat5._write_persistent_clipboard("after-inflight")
                    persist_done.set()

                pw_th = threading.Thread(target=_do_persist, daemon=True)
                pw_th.start()
                self.assertTrue(entered_wait5.wait(timeout=2.0), "pw_th did not enter _wait_x11_restore_inflight")
                self.assertFalse(persist_done.is_set())
                allow_restore_finish5.set()
                self.assertTrue(persist_done.wait(timeout=3.0))
                pw_th.join(timeout=3.0)
                self.assertTrue(pw_ok[0])
                plat5.close()
                assert tmr5 is not None
                self.assertFalse(tmr5.is_alive())
            finally:
                allow_restore_finish5.set()
                plat5.close()
        self.assertEqual(restore_write_count[0], 1)
        self.assertEqual(
            order_log,
            [
                "write:speech-inflight",
                "restore_read_start",
                "restore_write_start",
                "restore_write_done",
                "write:after-inflight",
            ],
        )

        # 6) close() while restore write is in-flight deterministically blocks in wait, does NOT double-restore, and joins timer thread.
        plat6 = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        in_write6 = threading.Event()
        release6 = threading.Event()
        entered_wait6 = threading.Event()
        restore_writes6 = [0]

        def _write6(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del target, deadline, cap_sec
            if data == b"orig-6":
                in_write6.set()
                release6.wait(timeout=2.0)
                restore_writes6[0] += 1
            return True

        orig_wait6 = plat6._clip_restore_cv.wait

        def _wrapped_wait6(*args, **kwargs):
            entered_wait6.set()
            return orig_wait6(*args, **kwargs)

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 0.01),
            mock.patch.object(plat6, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat6, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat6, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat6, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig-6")),
            mock.patch.object(plat6, "_write_x11_clipboard_bytes", side_effect=_write6),
            mock.patch.object(plat6._clip_restore_cv, "wait", side_effect=_wrapped_wait6),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch(
                "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                return_value=b"speech-6",
            ),
        ):
            try:
                self.assertTrue(plat6.deliver_text("speech-6", seq_id=50, origin_window=gui_win).pasted)
                tmr6 = plat6._clip_restore_timer
                self.assertIsNotNone(tmr6)
                self.assertTrue(in_write6.wait(timeout=2.0))

                close_done = threading.Event()

                def _do_close() -> None:
                    plat6.close()
                    close_done.set()

                c_th = threading.Thread(target=_do_close, daemon=True)
                c_th.start()
                self.assertTrue(entered_wait6.wait(timeout=2.0), "c_th did not enter _wait_x11_restore_inflight")
                self.assertFalse(close_done.is_set())
                release6.set()
                self.assertTrue(close_done.wait(timeout=3.0))
                c_th.join(timeout=3.0)
                assert tmr6 is not None
                self.assertFalse(tmr6.is_alive())
            finally:
                release6.set()
                plat6.close()
        self.assertEqual(restore_writes6[0], 1)

        # 7) Exception inside async restore callback is swallowed cleanly and clears _clip_restore_inflight.
        plat7 = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        boom_evt = threading.Event()

        def _boom(*args, **kwargs):
            del args, kwargs
            if not plat7._clip_restore_inflight:
                return b"speech-7"
            boom_evt.set()
            raise RuntimeError("simulated xclip crash")

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 0.01),
            mock.patch.object(plat7, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat7, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat7, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat7, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig-7")),
            mock.patch.object(plat7, "_write_x11_clipboard_bytes", return_value=True),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", side_effect=_boom),
        ):
            try:
                self.assertTrue(plat7.deliver_text("speech-7", seq_id=60, origin_window=gui_win).pasted)
                self.assertTrue(boom_evt.wait(timeout=2.0))
                self.assertTrue(plat7._wait_x11_restore_inflight(cap_sec=1.0))
                self.assertFalse(plat7._clip_restore_inflight)
            finally:
                plat7.close()

    def test_x11_inflight_restore_timeout_refuses_competing_writes_and_aborts_late_write(self) -> None:
        """[P1-1] Timed-out inflight restore wait refuses competing writes (clipboard=False) and stale callback aborts late write."""
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")

        # A) _write_persistent_clipboard refuses competing write on timeout; late callback rechecks gen and aborts write.
        plat_a = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        in_read_a = threading.Event()
        release_a = threading.Event()
        writes_a: list[bytes] = []

        def _slow_read_a(*args, **kwargs):
            del args, kwargs
            if not plat_a._clip_restore_inflight:
                return b"u1-a"
            in_read_a.set()
            release_a.wait(timeout=2.0)
            return b"u1-a"

        def _write_a(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del target, deadline, cap_sec
            writes_a.append(data)
            return True

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 0.01),
            mock.patch.object(plat_a, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat_a, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat_a, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat_a, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig-a")),
            mock.patch.object(plat_a, "_write_x11_clipboard_bytes", side_effect=_write_a),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", side_effect=_slow_read_a),
        ):
            try:
                self.assertTrue(plat_a.deliver_text("u1-a", seq_id=1, origin_window=gui_win).pasted)
                self.assertTrue(in_read_a.wait(timeout=2.0))
                ok_persist = plat_a._write_persistent_clipboard(
                    "persist-blocked", deadline=time.monotonic() + 0.05
                )
                self.assertFalse(ok_persist)
                self.assertEqual(writes_a, [b"u1-a"])
                # Release old callback -> secondary expected_gen check MUST abort late orig-a write!
                release_a.set()
                self.assertTrue(plat_a._wait_x11_restore_inflight(cap_sec=1.0))
                self.assertEqual(writes_a, [b"u1-a"])
            finally:
                release_a.set()
                plat_a.close()

        # B) X11 auto-paste refuses competing write on inflight restore timeout -> clipboard=False, no xdotool, no late write.
        plat_b = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        in_read_b = threading.Event()
        release_b = threading.Event()
        writes_b: list[bytes] = []
        xdotool_b: list[list[str]] = []

        def _slow_read_b(*args, **kwargs):
            del args, kwargs
            if not plat_b._clip_restore_inflight:
                return b"u1-b"
            in_read_b.set()
            release_b.wait(timeout=2.0)
            return b"u1-b"

        def _write_b(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del target, deadline, cap_sec
            writes_b.append(data)
            return True

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 0.01),
            mock.patch.object(plat_b, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat_b, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat_b, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat_b, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig-b")),
            mock.patch.object(plat_b, "_write_x11_clipboard_bytes", side_effect=_write_b),
            mock.patch(
                "agent_voice_input.platform_linux.subprocess.run",
                side_effect=lambda cmd, **kw: (xdotool_b.append(list(cmd)), _cp(""))[1],
            ),
            mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", side_effect=_slow_read_b),
        ):
            try:
                self.assertTrue(plat_b.deliver_text("u1-b", seq_id=10, origin_window=gui_win).pasted)
                self.assertTrue(in_read_b.wait(timeout=2.0))
                out_b2 = plat_b.deliver_text(
                    "u2-blocked",
                    seq_id=11,
                    origin_window=gui_win,
                    deadline=time.monotonic() + 0.06,
                )
                self.assertFalse(out_b2.pasted)
                self.assertFalse(out_b2.clipboard)
                self.assertEqual(out_b2.reason, "clipboard_failed")
                self.assertEqual(writes_b, [b"u1-b"])
                self.assertEqual(len(xdotool_b), 1)
                # Release old callback -> secondary expected_gen check MUST abort late orig-b write!
                release_b.set()
                self.assertTrue(plat_b._wait_x11_restore_inflight(cap_sec=1.0))
                self.assertEqual(writes_b, [b"u1-b"])
            finally:
                release_b.set()
                plat_b.close()

    def test_x11_tight_deadline_close_prevents_late_callback_overwrite(self) -> None:
        """[P1-1 / P2-1] After tight-deadline close() times out waiting, _clip_restore_gen is bumped so late callback skips write."""
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        in_read = threading.Event()
        release_read = threading.Event()
        writes: list[bytes] = []

        def _slow_read(*args, **kwargs):
            del args, kwargs
            if not plat._clip_restore_inflight:
                return b"speech-before-close"
            in_read.set()
            release_read.wait(timeout=2.0)
            return b"speech-before-close"

        def _write(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del target, deadline, cap_sec
            writes.append(data)
            return True

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 0.01),
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig-stale")),
            mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_write),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", side_effect=_slow_read),
        ):
            try:
                self.assertTrue(plat.deliver_text("speech-before-close", seq_id=1, origin_window=gui_win).pasted)
                tmr = plat._clip_restore_timer
                self.assertIsNotNone(tmr)
                self.assertTrue(in_read.wait(timeout=2.0))

                # Tight deadline close() times out waiting, bumps _clip_restore_gen, and returns promptly.
                plat.close(deadline=time.monotonic() + 0.04)
                self.assertTrue(plat._closed)

                # Release the slow readback (which returns b"speech-before-close" as if read finished right before).
                # Secondary expected_gen check MUST prevent writing b"orig-stale" after close() returned!
                release_read.set()
                self.assertTrue(plat._wait_x11_restore_inflight(cap_sec=3.0))
                assert tmr is not None
                tmr.join(timeout=3.0)
                self.assertFalse(tmr.is_alive())
                self.assertEqual(writes, [b"speech-before-close"])
            finally:
                release_read.set()
                plat.close()

    def test_x11_normal_close_allows_inflight_readback_to_complete_restore(self) -> None:
        """[R2 P1-1] Normal close() while restore callback is in readback waits and lets it finish writing orig."""
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        in_read = threading.Event()
        release_read = threading.Event()
        close_entered_wait = threading.Event()
        writes: list[tuple[bytes, str]] = []

        def _slow_read(*args, **kwargs):
            del args, kwargs
            if not plat._clip_restore_inflight:
                return b"speech-in-read"
            in_read.set()
            release_read.wait(timeout=2.0)
            return b"speech-in-read"

        def _write(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del deadline, cap_sec
            writes.append((data, target))
            return True

        orig_wait = plat._clip_restore_cv.wait

        def _wrapped_wait(*args, **kwargs):
            close_entered_wait.set()
            return orig_wait(*args, **kwargs)

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 0.01),
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig-preserved")),
            mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_write),
            mock.patch.object(plat._clip_restore_cv, "wait", side_effect=_wrapped_wait),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", side_effect=_slow_read),
        ):
            try:
                self.assertTrue(plat.deliver_text("speech-in-read", seq_id=1, origin_window=gui_win).pasted)
                tmr = plat._clip_restore_timer
                self.assertIsNotNone(tmr)
                self.assertTrue(in_read.wait(timeout=2.0))

                close_done = threading.Event()

                def _do_close() -> None:
                    plat.close()
                    close_done.set()

                c_th = threading.Thread(target=_do_close, daemon=True)
                c_th.start()
                self.assertTrue(close_entered_wait.wait(timeout=2.0), "close() did not wait for in-flight restore")
                self.assertTrue(plat._closed)
                self.assertFalse(close_done.is_set())

                # Release readback -> secondary expected_gen check MUST pass (gen not bumped yet) and restore orig!
                release_read.set()
                self.assertTrue(close_done.wait(timeout=3.0), "close() did not finish after readback released")
                c_th.join(timeout=3.0)
                assert tmr is not None
                self.assertFalse(tmr.is_alive())
                self.assertFalse(plat._clip_restore_inflight)
                self.assertEqual(
                    writes,
                    [
                        (b"speech-in-read", "UTF8_STRING"),
                        (b"orig-preserved", "UTF8_STRING"),
                    ],
                )
            finally:
                release_read.set()
                plat.close()

    def test_x11_close_sync_flush_reserves_inflight_without_gap(self) -> None:
        """[R2 P2-1] close() atomically reserves _clip_restore_inflight before unlocking so concurrent writes block without gap."""
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        in_flush_read = threading.Event()
        release_flush = threading.Event()
        persist_entered_wait = threading.Event()
        cancel_probe_states: list[tuple[bool, bool]] = []
        order_log: list[str] = []

        def _flush_read(*args, **kwargs):
            del args, kwargs
            if not plat._clip_restore_inflight:
                return b"speech-flush"
            order_log.append("flush_read_start")
            self.assertFalse(plat._clip_restore_pending)
            self.assertTrue(plat._clip_restore_inflight)
            in_flush_read.set()
            release_flush.wait(timeout=15.0)
            return b"speech-flush"

        def _track_write(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del target, deadline, cap_sec
            order_log.append(f"write:{data.decode('utf-8')}")
            return True

        orig_wait = plat._clip_restore_cv.wait

        def _wrapped_wait(*args, **kwargs):
            persist_entered_wait.set()
            return orig_wait(*args, **kwargs)

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 5.0),
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig-flush")),
            mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_track_write),
            mock.patch.object(plat._clip_restore_cv, "wait", side_effect=_wrapped_wait),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", side_effect=_flush_read),
        ):
            try:
                self.assertTrue(plat.deliver_text("speech-flush", seq_id=1, origin_window=gui_win).pasted)
                tmr = plat._clip_restore_timer
                self.assertIsNotNone(tmr)
                assert tmr is not None
                orig_cancel = tmr.cancel

                def _probed_cancel() -> None:
                    # Immediately after close() releases the lock (where the old gap lived),
                    # _clip_restore_inflight MUST already be True while _clip_restore_pending is False.
                    cancel_probe_states.append((plat._clip_restore_pending, plat._clip_restore_inflight))
                    orig_cancel()

                close_done = threading.Event()
                with mock.patch.object(tmr, "cancel", side_effect=_probed_cancel):
                    def _do_close() -> None:
                        plat.close()
                        close_done.set()

                    c_th = threading.Thread(target=_do_close, daemon=True)
                    c_th.start()
                    self.assertTrue(in_flush_read.wait(timeout=10.0), "close() did not enter sync flush readback")
                    self.assertEqual(cancel_probe_states, [(False, True)])

                    # Launch a concurrent persistent write while sync flush is running -> MUST block in cv.wait!
                    persist_done = threading.Event()
                    pw_ok = [False]

                    def _do_persist() -> None:
                        pw_ok[0] = plat._write_persistent_clipboard("concurrent-persist")
                        persist_done.set()

                    pw_th = threading.Thread(target=_do_persist, daemon=True)
                    pw_th.start()
                    self.assertTrue(
                        persist_entered_wait.wait(timeout=10.0),
                        "concurrent persistent write did not wait for close() sync flush",
                    )
                    self.assertFalse(persist_done.is_set())

                    release_flush.set()
                    self.assertTrue(close_done.wait(timeout=10.0))
                    self.assertTrue(persist_done.wait(timeout=10.0))
                    c_th.join(timeout=10.0)
                    pw_th.join(timeout=10.0)
                    self.assertTrue(pw_ok[0])
                    self.assertFalse(tmr.is_alive())
                    self.assertFalse(plat._clip_restore_inflight)
            finally:
                release_flush.set()
                plat.close()

        self.assertEqual(
            order_log,
            [
                "write:speech-flush",
                "flush_read_start",
                "write:orig-flush",
                "write:concurrent-persist",
            ],
        )

    def test_x11_rapid_fire_reuse_invalidated_when_old_timer_fires_before_commit(self) -> None:
        """[P1-2] If user copies new content and old timer fires before utterance 2 commits, reuse_valid=False drops stale orig backup."""
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        clip = {"bytes": b"orig-before-u1"}
        writes: list[bytes] = []

        def _write(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del target, deadline, cap_sec
            writes.append(data)
            clip["bytes"] = data
            return True

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 5.0),
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig-before-u1")),
            mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_write),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch(
                "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                side_effect=lambda *a, **kw: clip["bytes"],
            ),
        ):
            try:
                self.assertTrue(plat.deliver_text("u1", seq_id=1, origin_window=gui_win).pasted)
                u1_gen = plat._clip_restore_gen
                self.assertTrue(plat._clip_restore_pending)

                def _fire_old_timer_with_fresh_user_copy() -> bool:
                    # Between utterance 2's rapid-fire readback (which saw u1) and _confirm_commit(),
                    # the user copies fresh text and utterance 1's timer wakes up and abandons restore.
                    clip["bytes"] = b"user-fresh-copy"
                    plat._run_x11_restore_timer(u1_gen)
                    return True

                out2 = plat.deliver_text(
                    "u2",
                    seq_id=2,
                    origin_window=gui_win,
                    before_commit=_fire_old_timer_with_fresh_user_copy,
                )
                self.assertTrue(out2.pasted)
                # Because reuse_valid=False, utterance 2 MUST NOT arm a restore timer with stale orig-before-u1!
                self.assertFalse(plat._clip_restore_pending)
                self.assertEqual(plat.async_clipboard_restore_sec, 0.0)
                plat.close()
                self.assertEqual(writes, [b"u1", b"u2"])
                self.assertNotIn(b"orig-before-u1", writes)
            finally:
                plat.close()

    def test_x11_rapid_fire_none_readback_skips_backup_never_captures_prior_speech(self) -> None:
        """[P1-2] When rapid-fire UTF8_STRING readback returns None, skip backup instead of recapturing prior speech u1."""
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        clip = {"bytes": b"orig-clip"}
        writes: list[bytes] = []
        backup_calls = [0]

        def _backup(xclip_bin: str, *, deadline: float):
            del xclip_bin, deadline
            backup_calls[0] += 1
            return ("UTF8_STRING", clip["bytes"])

        def _write(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
            del target, deadline, cap_sec
            writes.append(data)
            clip["bytes"] = data
            return True

        with (
            mock.patch.object(platform_linux, "X11_CLIP_RESTORE_DELAY_SEC", 5.0),
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
            mock.patch.object(plat, "_backup_x11_clipboard", side_effect=_backup),
            mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_write),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("")),
            mock.patch(
                "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                side_effect=[b"u1", None, b"u2"],
            ),
        ):
            try:
                self.assertTrue(plat.deliver_text("u1", seq_id=1, origin_window=gui_win).pasted)
                self.assertEqual(backup_calls[0], 1)
                self.assertEqual(clip["bytes"], b"u1")

                # Rapid-fire utterance 2: readback returns None -> MUST skip _backup_x11_clipboard() and arm no restore!
                out2 = plat.deliver_text("u2", seq_id=2, origin_window=gui_win)
                self.assertTrue(out2.pasted)
                self.assertEqual(backup_calls[0], 1)
                self.assertFalse(plat._clip_restore_pending)
                self.assertEqual(plat.async_clipboard_restore_sec, 0.0)
                plat.close()
                self.assertEqual(writes, [b"u1", b"u2"])
            finally:
                plat.close()

    def test_x11_modifier_pressed_during_settle_or_before_xdotool_downgrades_to_hotkey_held(self) -> None:
        """[P1-3] Settle wait runs before modifier check, and pre-key recheck catches late modifier press without calling xdotool."""
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")

        # A) Modifier starts released at entry, gets pressed during before_clipboard_write settle wait -> hotkey_held, no xdotool.
        plat_a = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        mod_a = {"held": False}
        order_a: list[str] = []
        persisted_a: list[str] = []

        def _settle_press_mod() -> bool:
            order_a.append("settle")
            mod_a["held"] = True
            return True

        def _check_mod_a() -> bool:
            order_a.append(f"mod:{mod_a['held']}")
            return mod_a["held"]

        with (
            mock.patch.object(plat_a, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat_a, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat_a, "_is_x11_modifier_held", side_effect=_check_mod_a),
            mock.patch.object(
                plat_a,
                "_write_persistent_clipboard",
                side_effect=lambda txt, **kw: (persisted_a.append(txt), True)[1],
            ),
            mock.patch(
                "agent_voice_input.platform_linux.subprocess.run",
                side_effect=AssertionError("xdotool must NOT run when modifier is held after settle"),
            ),
        ):
            try:
                out_a = plat_a.deliver_text(
                    "speech-settle-mod",
                    seq_id=1,
                    origin_window=gui_win,
                    before_clipboard_write=_settle_press_mod,
                    suppress_beep=True,
                    deadline=time.monotonic() + 2.0,
                )
            finally:
                plat_a.close()
        self.assertFalse(out_a.pasted)
        self.assertTrue(out_a.clipboard)
        self.assertFalse(out_a.used_clipboard_paste)
        self.assertEqual(out_a.reason, "hotkey_held")
        self.assertEqual(persisted_a, ["speech-settle-mod"])
        self.assertEqual(order_a[:2], ["settle", "mod:True"])

        # B) Modifier released during initial check, then pressed right before xdotool key -> post-write hotkey_held, no xdotool.
        plat_b = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        mod_b = {"held": False}

        def _write_then_press_mod(
            data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4
        ) -> bool:
            del data, target, deadline, cap_sec
            mod_b["held"] = True
            return True

        with (
            mock.patch.object(plat_b, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat_b, "_query_x11_active_xid", return_value=0x222),
            mock.patch.object(plat_b, "_is_x11_modifier_held", side_effect=lambda: mod_b["held"]),
            mock.patch.object(plat_b, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"orig")),
            mock.patch.object(plat_b, "_write_x11_clipboard_bytes", side_effect=_write_then_press_mod),
            mock.patch(
                "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                return_value=b"speech-late-mod",
            ),
            mock.patch(
                "agent_voice_input.platform_linux.subprocess.run",
                side_effect=AssertionError("xdotool must NOT run when modifier is pressed before key"),
            ),
        ):
            try:
                out_b = plat_b.deliver_text(
                    "speech-late-mod",
                    seq_id=2,
                    origin_window=gui_win,
                    suppress_beep=True,
                )
            finally:
                plat_b.close()
        self.assertFalse(out_b.pasted)
        self.assertTrue(out_b.clipboard)
        self.assertFalse(out_b.used_clipboard_paste)
        self.assertEqual(out_b.reason, "hotkey_held")

    def test_x11_post_write_fallback_keeps_single_write_without_backlog_concat(self) -> None:
        """v0.27.14: Linux X11 never performs a second backlog concat write on post-write focus drift or xdotool failure."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")
        try:
            # 1) Focus drift after transient write -> keeps single clean write, reports focus_changed & clipboard=True.
            writes_a: list[bytes] = []

            def _record_write_a(
                data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4
            ) -> bool:
                del target, deadline, cap_sec
                writes_a.append(data)
                return True

            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", side_effect=[0x222, 0x333]),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old")),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_record_write_a),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    return_value=b"second",
                ),
                mock.patch.object(plat, "beep") as m_beep_a,
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=AssertionError("xdotool must not run after focus drift"),
                ),
            ):
                out_a = plat.deliver_text(
                    "second",
                    seq_id=201,
                    origin_window=gui_win,
                )

            self.assertFalse(out_a.pasted)
            self.assertTrue(out_a.clipboard)
            self.assertFalse(out_a.used_clipboard_paste)
            self.assertEqual(out_a.reason, "focus_changed")
            self.assertEqual(writes_a, [b"second"])
            m_beep_a.assert_called_once_with("focus")

            # 2) xdotool key failure -> keeps single clean write, reports send_input_failed & clipboard=True.
            writes_b: list[bytes] = []

            def _record_write_b(
                data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4
            ) -> bool:
                del target, deadline, cap_sec
                writes_b.append(data)
                return True

            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old")),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_record_write_b),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    return_value=b"second",
                ),
                mock.patch.object(plat, "beep") as m_beep_b,
                mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp(returncode=1)),
            ):
                out_b = plat.deliver_text(
                    "second",
                    seq_id=202,
                    origin_window=gui_win,
                )

            self.assertFalse(out_b.pasted)
            self.assertTrue(out_b.clipboard)
            self.assertFalse(out_b.used_clipboard_paste)
            self.assertEqual(out_b.reason, "send_input_failed")
            self.assertEqual(writes_b, [b"second"])
            m_beep_b.assert_called_once_with("focus")
        finally:
            plat.close()

    def test_x11_post_write_fallback_preserves_user_copy_on_readback_mismatch_or_none(self) -> None:
        """If the user copies new text or oversized payload after focus drift, post-write fallback reports clipboard_changed without overwriting."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")
        try:
            for second_readback in (b"user copied after switch", platform_linux._X11_CLIPBOARD_TOO_LARGE):
                writes: list[bytes] = []

                def _record_write(
                    data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4
                ) -> bool:
                    del target, deadline, cap_sec
                    writes.append(data)
                    return True

                with (
                    mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                    mock.patch.object(plat, "_query_x11_active_xid", side_effect=[0x222, 0x333]),
                    mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                    mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old")),
                    mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_record_write),
                    mock.patch(
                        "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                        side_effect=[b"second", second_readback],
                    ),
                    mock.patch.object(plat, "beep") as m_beep,
                    mock.patch(
                        "agent_voice_input.platform_linux.subprocess.run",
                        side_effect=AssertionError("xdotool must not run after focus drift"),
                    ),
                ):
                    out = plat.deliver_text(
                        "second",
                        seq_id=204,
                        origin_window=gui_win,
                    )

                self.assertFalse(out.pasted, msg=second_readback)
                self.assertFalse(out.clipboard, msg=second_readback)
                self.assertFalse(out.used_clipboard_paste, msg=second_readback)
                self.assertEqual(out.reason, "clipboard_changed", msg=second_readback)
                self.assertEqual(writes, [b"second"], msg=second_readback)
                m_beep.assert_not_called()
        finally:
            plat.close()

    def test_x11_post_write_fallback_preserves_user_copy_without_backlog(self) -> None:
        """Without backlog text, user copy after focus drift must report clipboard_changed (never fake clipboard=True)."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        gui_win = ForegroundWindow(hwnd=0x222, process="code", bundle_id="code")
        writes: list[bytes] = []

        def _record_write(
            data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4
        ) -> bool:
            del target, deadline, cap_sec
            writes.append(data)
            return True

        try:
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", side_effect=[0x222, 0x333]),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old")),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_record_write),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    side_effect=[b"speech", b"user copied after switch"],
                ),
                mock.patch.object(plat, "beep") as m_beep,
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=AssertionError("xdotool must not run after focus drift"),
                ),
            ):
                out = plat.deliver_text(
                    "speech",
                    seq_id=205,
                    origin_window=gui_win,
                )

            self.assertFalse(out.pasted)
            self.assertFalse(out.clipboard)
            self.assertFalse(out.used_clipboard_paste)
            self.assertEqual(out.reason, "clipboard_changed")
            self.assertEqual(out.fg_process, "code")
            self.assertEqual(writes, [b"speech"])
            m_beep.assert_not_called()

            # Control: if xclip readback returns None (timeout/oversized/error), preserve conservative fallback.
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", side_effect=[0x222, 0x333]),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old")),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    side_effect=[b"speech", None],
                ),
                mock.patch.object(plat, "beep") as m_beep_fallback,
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=AssertionError("xdotool must not run after focus drift"),
                ),
            ):
                out_none = plat.deliver_text(
                    "speech",
                    seq_id=206,
                    origin_window=gui_win,
                )

            self.assertFalse(out_none.pasted)
            self.assertTrue(out_none.clipboard)
            self.assertFalse(out_none.used_clipboard_paste)
            self.assertEqual(out_none.reason, "focus_changed")
            m_beep_fallback.assert_called_once_with("focus")
        finally:
            plat.close()

    def test_x11_pre_paste_clipboard_changed_stops_xdotool_preserves_copy_and_skips_restore(self) -> None:
        """Same-window X11 paste must verify clipboard ownership before xdotool key and never paste user's new copy."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        term_win = ForegroundWindow(hwnd=0x111, process="konsole", bundle_id="org.kde.konsole", title="repo")
        writes: list[bytes] = []
        clip_state = [b"old clipboard"]

        def _record_write(
            data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4
        ) -> bool:
            del target, deadline, cap_sec
            writes.append(data)
            # Simulate user copying fresh text immediately after speech write, before pre-paste readback.
            clip_state[0] = b"user fresh copy"
            return True

        try:
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x111),
                mock.patch.object(plat, "_query_x11_window_title", return_value="repo"),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old clipboard")),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=_record_write),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    side_effect=lambda *a, **kw: clip_state[0],
                ) as m_read,
                mock.patch.object(plat, "beep") as m_beep,
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=AssertionError("xdotool must NOT run after concurrent clipboard overwrite"),
                ),
            ):
                out = plat.deliver_text("dictated speech", seq_id=207, origin_window=term_win)

            self.assertFalse(out.pasted)
            self.assertFalse(out.clipboard)
            self.assertFalse(out.used_clipboard_paste)
            self.assertEqual(out.reason, "clipboard_changed")
            self.assertEqual(out.fg_process, "konsole")
            self.assertEqual(writes, [b"dictated speech"])
            self.assertEqual(clip_state[0], b"user fresh copy")
            self.assertIsNone(plat._clip_restore_timer)
            self.assertEqual(m_read.call_count, 1)
            m_beep.assert_not_called()

            # R1 fail-closed: if pre-paste readback returns None (e.g. user copied image/non-UTF8 causing
            # `xclip -o -t UTF8_STRING` failure, or timeout), abort paste without overwriting clipboard or restoring.
            writes_none: list[bytes] = []
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x111),
                mock.patch.object(plat, "_query_x11_window_title", return_value="repo"),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old clipboard")),
                mock.patch.object(
                    plat,
                    "_write_x11_clipboard_bytes",
                    side_effect=lambda data, **kw: (writes_none.append(data), True)[1],
                ),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    return_value=None,
                ),
                mock.patch.object(plat, "beep") as m_beep_none,
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=AssertionError("xdotool must NOT run when pre-paste readback returns None"),
                ),
            ):
                out_none = plat.deliver_text("dictated speech", seq_id=208, origin_window=term_win)

            self.assertFalse(out_none.pasted)
            self.assertFalse(out_none.clipboard)
            self.assertFalse(out_none.used_clipboard_paste)
            self.assertEqual(out_none.reason, "clipboard_changed")
            self.assertEqual(writes_none, [b"dictated speech"])
            self.assertIsNone(plat._clip_restore_timer)
            m_beep_none.assert_not_called()
        finally:
            plat.close()

    def test_x11_pre_paste_oversized_streaming_clipboard_aborts_paste(self) -> None:
        """M1 regression: real streaming xclip readback >4096B returns _X11_CLIPBOARD_TOO_LARGE and aborts paste."""
        with tempfile.TemporaryDirectory(prefix="avi-x11-m1-") as td:
            payload_file = Path(td) / "clip.bin"
            fake_xclip = Path(td) / "xclip"
            fake_xclip.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "data = open(os.environ['AVI_FAKE_CLIP_FILE'], 'rb').read()\n"
                "try:\n"
                "    sys.stdout.buffer.write(data)\n"
                "    sys.stdout.buffer.flush()\n"
                "except BrokenPipeError:\n"
                "    pass\n",
                encoding="utf-8",
            )
            fake_xclip.chmod(0o755)
            env = {**_X11_ENV, "AVI_FAKE_CLIP_FILE": str(payload_file)}
            plat = platform_linux.LinuxPlatform(Config(), env=env)
            term_win = ForegroundWindow(hwnd=0x111, process="konsole", bundle_id="org.kde.konsole", title="repo")

            try:
                # Direct streaming helper check: default returns None, sentinel returns _X11_CLIPBOARD_TOO_LARGE.
                payload_file.write_bytes(b"X" * 4097)
                self.assertIsNone(
                    platform_linux._read_x11_clipboard_bytes(
                        str(fake_xclip), "UTF8_STRING", env=env, timeout_sec=1.0, max_bytes=4096
                    )
                )
                self.assertIs(
                    platform_linux._read_x11_clipboard_bytes(
                        str(fake_xclip),
                        "UTF8_STRING",
                        env=env,
                        timeout_sec=1.0,
                        max_bytes=4096,
                        oversized_sentinel=platform_linux._X11_CLIPBOARD_TOO_LARGE,
                    ),
                    platform_linux._X11_CLIPBOARD_TOO_LARGE,
                )

                # End-to-end deliver_text with REAL _read_x11_clipboard_bytes for 0B, 4096B, 4097B, 8000B user copies.
                for new_clip in (b"", b"Z" * 4096, b"Z" * 4097, b"Z" * 8000):
                    payload_file.write_bytes(new_clip)
                    with (
                        mock.patch.object(
                            plat, "_which", side_effect=lambda n: str(fake_xclip) if n == "xclip" else f"/usr/bin/{n}"
                        ),
                        mock.patch.object(plat, "_query_x11_active_xid", return_value=0x111),
                        mock.patch.object(plat, "_query_x11_window_title", return_value="repo"),
                        mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                        mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old")),
                        mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                        mock.patch.object(plat, "beep") as m_beep,
                        mock.patch(
                            "agent_voice_input.platform_linux.subprocess.run",
                            side_effect=AssertionError(f"xdotool must NOT run for len={len(new_clip)}"),
                        ),
                    ):
                        out = plat.deliver_text("short speech", seq_id=2071, origin_window=term_win)
                    self.assertFalse(out.pasted, msg=f"len={len(new_clip)}")
                    self.assertFalse(out.clipboard, msg=f"len={len(new_clip)}")
                    self.assertFalse(out.used_clipboard_paste, msg=f"len={len(new_clip)}")
                    self.assertEqual(out.reason, "clipboard_changed", msg=f"len={len(new_clip)}")
                    self.assertIsNone(plat._clip_restore_timer)
                    m_beep.assert_not_called()

                # Matching speech still pastes normally via real _read_x11_clipboard_bytes.
                payload_file.write_bytes(b"short speech")
                xdotool_cmds: list[list[str]] = []
                with (
                    mock.patch.object(
                        plat, "_which", side_effect=lambda n: str(fake_xclip) if n == "xclip" else f"/usr/bin/{n}"
                    ),
                    mock.patch.object(plat, "_query_x11_active_xid", return_value=0x111),
                    mock.patch.object(plat, "_query_x11_window_title", return_value="repo"),
                    mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                    mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                    mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                    mock.patch(
                        "agent_voice_input.platform_linux.subprocess.run",
                        side_effect=lambda cmd, **kw: (xdotool_cmds.append(list(cmd)), _cp(""))[1],
                    ),
                ):
                    out_ok = plat.deliver_text("short speech", seq_id=2072, origin_window=term_win)
                self.assertTrue(out_ok.pasted)
                self.assertEqual(out_ok.reason, "ok")
                self.assertEqual(xdotool_cmds, [["/usr/bin/xdotool", "key", "ctrl+shift+v"]])
            finally:
                plat.close()

    def test_x11_pre_paste_readback_precedes_final_focus_and_modifier_checks(self) -> None:
        """M2 regression: blocking clipboard readback runs BEFORE final title/XID/modifier checks."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        term_win = ForegroundWindow(hwnd=0x111, process="konsole", bundle_id="org.kde.konsole", title="tab-a")
        try:
            # 1) Happy path verifies exact ordering: write -> read_clip -> title -> xid -> mod -> xdotool.
            events: list[str] = []
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", side_effect=lambda **kw: (events.append("xid"), 0x111)[1]),
                mock.patch.object(plat, "_query_x11_window_title", side_effect=lambda *a, **kw: (events.append("title"), "tab-a")[1]),
                mock.patch.object(plat, "_is_x11_modifier_held", side_effect=lambda: (events.append("mod"), False)[1]),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(
                    plat, "_write_x11_clipboard_bytes", side_effect=lambda *a, **kw: (events.append("write"), True)[1]
                ),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    side_effect=lambda *a, **kw: (events.append("read_clip"), b"hello")[1],
                ),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: (events.append("xdotool"), _cp(""))[1],
                ),
            ):
                out_ok = plat.deliver_text("hello", seq_id=2080, origin_window=term_win)
            self.assertTrue(out_ok.pasted)
            write_idx = events.index("write")
            self.assertEqual(
                events[write_idx:],
                ["write", "read_clip", "title", "xid", "mod", "xdotool"],
            )

            # 2) Window switch, tab title change, or modifier press DURING clipboard readback must block xdotool.
            for scenario, expected_reason in (
                ("switch_xid", "focus_changed"),
                ("change_title", "focus_changed"),
                ("press_mod", "hotkey_held"),
            ):
                state = {"xid": 0x111, "title": "tab-a", "mod": False, "reads": 0}

                def _read_mutating_state(*args, **kwargs):
                    del args, kwargs
                    state["reads"] += 1
                    if state["reads"] == 1:
                        if scenario == "switch_xid":
                            state["xid"] = 0x999
                        elif scenario == "change_title":
                            state["title"] = "tab-b"
                        elif scenario == "press_mod":
                            state["mod"] = True
                    return b"hello"

                with (
                    mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                    mock.patch.object(plat, "_query_x11_active_xid", side_effect=lambda **kw: state["xid"]),
                    mock.patch.object(plat, "_query_x11_window_title", side_effect=lambda *a, **kw: state["title"]),
                    mock.patch.object(plat, "_is_x11_modifier_held", side_effect=lambda: state["mod"]),
                    mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old")),
                    mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                    mock.patch(
                        "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                        side_effect=_read_mutating_state,
                    ),
                    mock.patch.object(plat, "beep"),
                    mock.patch(
                        "agent_voice_input.platform_linux.subprocess.run",
                        side_effect=AssertionError(f"xdotool must NOT run on {scenario}"),
                    ),
                ):
                    out_blk = plat.deliver_text("hello", seq_id=2081, origin_window=term_win)
                self.assertFalse(out_blk.pasted, msg=scenario)
                self.assertTrue(out_blk.clipboard, msg=scenario)
                self.assertEqual(out_blk.reason, expected_reason, msg=scenario)
        finally:
            plat.close()

    def test_x11_dedicated_ssh_client_title_drift_guard_keeps_ctrl_v(self) -> None:
        """Dedicated SSH clients (e.g. Termius/SecureCRT) on X11 enforce title drift without expanding Ctrl+Shift+V."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        ssh_origin = ForegroundWindow(hwnd=0x444, process="termius", bundle_id="termius", title="prod")
        self.assertFalse(plat.is_allowed_terminal(ssh_origin))
        try:
            # 1) Same-window remote tab switch (prod -> dev) -> focus_changed, zero xdotool
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x444),
                mock.patch.object(plat, "_query_x11_window_title", return_value="dev"),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_write_persistent_clipboard", return_value=True) as m_clip,
                mock.patch.object(plat, "beep"),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=AssertionError("xdotool must NOT run after SSH tab switch"),
                ),
            ):
                out_drift = plat.deliver_text("rm -rf /tmp/demo", seq_id=209, origin_window=ssh_origin)
            self.assertFalse(out_drift.pasted)
            self.assertTrue(out_drift.clipboard)
            self.assertEqual(out_drift.reason, "focus_changed")
            m_clip.assert_called_once()

            # 2) Same tab (prod -> ⠙ prod) -> succeeds with ctrl+v (not ctrl+shift+v)
            xdotool_cmds: list[list[str]] = []
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x444),
                mock.patch.object(plat, "_query_x11_window_title", return_value="\u2819 prod"),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    return_value=b"ls -la",
                ),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: (xdotool_cmds.append(list(cmd)), _cp(""))[1],
                ),
            ):
                out_ok = plat.deliver_text("ls -la", seq_id=210, origin_window=ssh_origin)
            self.assertTrue(out_ok.pasted)
            self.assertEqual(xdotool_cmds, [["/usr/bin/xdotool", "key", "ctrl+v"]])
        finally:
            plat.close()

    def test_pipeline_clipboard_changed_skips_general_history_and_stashes_audio(self) -> None:
        """m4: real finalize_commit_slot_outcome invokes stash_fn once, skips general_history, and sets HUD for stash ok/fail."""
        from agent_voice_input.cancel import CancelToken
        from agent_voice_input.config import GeneralHistoryConfig
        from agent_voice_input.daemon_pipeline import (
            _Stage1State,
            build_pipeline_summary,
            finalize_commit_slot_outcome,
        )
        from agent_voice_input.general_history import GeneralHistoryStore
        from agent_voice_input.llm_common import AsrResult
        from agent_voice_input.refiner_core import RefinerResult

        class _Task:
            def __init__(self, seq_id: int) -> None:
                self.seq_id = seq_id
                self.audio_source = "pulse"
                self.no_paste = False
                self.recorder_lost = False
                self.cancel_token = CancelToken()

        paste_out = PasteOutcome(False, False, "clipboard_changed", "konsole", used_clipboard_paste=False)
        for seq_id, stashed_path, expected_hud in (
            (301, "/tmp/fake_stashed.wav", "paste_failed_retry"),
            (302, "", "paste_failed"),
        ):
            gh = GeneralHistoryStore(GeneralHistoryConfig(enabled=True))
            st = _Stage1State(
                t_total0=time.monotonic(),
                win=ForegroundWindow(hwnd=0x222, process="code", bundle_id="code"),
                eff_mode="general",
                asr_res=AsrResult(text="hello", provider="mock", model="m", latency_ms=10),
            )
            ref_res = RefinerResult(text="hello", provider="openai", model="m", latency_ms=10)
            stash_calls = [0]
            captured_res: list[Any] = []

            def _stash() -> str:
                stash_calls[0] += 1
                return stashed_path

            def _summarize(res: Any, sid: int = seq_id) -> dict[str, Any]:
                captured_res.append(res)
                return build_pipeline_summary(sid, res)

            outcome = finalize_commit_slot_outcome(
                task=_Task(seq_id),
                st=st,
                slot_exc=None,
                stage2_ref_res=ref_res,
                stop_evt=threading.Event(),
                platform=object(),
                tracker=None,
                env={},
                asr_provider=None,
                refiner=None,
                redact_fn=lambda exc: str(exc),
                summarize_fn=_summarize,
                stash_fn=_stash,
                deliver_fn=lambda t, txt, w, v: paste_out,
                general_history=gh,
                refiner_provider="openai",
            )
            self.assertIsNotNone(outcome)
            assert outcome is not None
            summary, hud_st, _hud_dur, beep_k = outcome
            self.assertEqual(stash_calls[0], 1, msg=f"seq={seq_id}")
            self.assertFalse(summary["ok"], msg=f"seq={seq_id}")
            self.assertEqual(summary["skipped_reason"], "clipboard_changed", msg=f"seq={seq_id}")
            self.assertEqual(len(captured_res), 1, msg=f"seq={seq_id}")
            self.assertEqual(captured_res[0].saved_audio, stashed_path, msg=f"seq={seq_id}")
            self.assertEqual(hud_st, expected_hud, msg=f"seq={seq_id}")
            self.assertEqual(beep_k, "error", msg=f"seq={seq_id}")
            self.assertEqual(gh.snapshot(process="code", bundle_id="code"), (), msg=f"seq={seq_id}")


# ---------------------------------------------------------------------------
# 6. Daemon IPC desktop_hotkey / tmux_trigger & session_ctx explicit socket
# ---------------------------------------------------------------------------


class TestLinuxDaemonIpcAndDesktopHotkey(unittest.TestCase):
    def test_control_ipc_maps_tmux_client_tty_to_window_tty(self) -> None:
        win = control_ipc._window_from_mapping(
            {
                "tmux_socket": "/tmp/tmux-1000/custom",
                "tmux_pane": "%4",
                "tmux_client_tty": "/dev/pts/8",
            }
        )
        self.assertIsNotNone(win)
        assert win is not None
        self.assertEqual(win.tmux_socket, "/tmp/tmux-1000/custom")
        self.assertEqual(win.tmux_pane, "%4")
        self.assertEqual(win.tty, "/dev/pts/8")

    def test_desktop_hotkey_debounce_350ms_and_wayland_scope_guard(self) -> None:
        cfg = Config()
        cfg.hotkey.debounce_ms = 180
        cfg.audio.beep = False
        cfg.hotkey.scope = "terminals"
        hud_calls: list[tuple] = []
        clock_now = [100.0]
        with _wayland_env_ctx() as wayland_env, tempfile.TemporaryDirectory() as td:
            plat = platform_linux.LinuxPlatform(cfg, env=wayland_env)
            try:
                d = daemon_mod.VoiceInputDaemon(
                    cfg,
                    platform=plat,
                    runtime_dir=Path(td),
                    env={**wayland_env, "DASHSCOPE_API_KEY": "sk-test", "GROQ_API_KEY": "gsk_x"},
                    clock_fn=lambda: clock_now[0],
                )
                d._hud = lambda *a, **kw: hud_calls.append((a, kw))  # type: ignore[method-assign]

                # Wayland + scope="terminals" + no tmux trigger -> rejected with clear HUD.
                res = d.handle_control({"cmd": "toggle", "desktop_hotkey": True})
                self.assertEqual(res.get("ignored"), "wayland_scope_unsupported")
                self.assertTrue(hud_calls)
                self.assertEqual(hud_calls[-1][0][0], "wayland_scope_unsupported")

                # Advance clock past 350ms debounce floor.
                clock_now[0] += 0.50

                # Wayland + scope="terminals" + verified tmux trigger -> allowed!
                verified_win = ForegroundWindow(
                    process="tmux",
                    tmux_socket="/tmp/tmux-1000/default",
                    tmux_pane="%2",
                    tty="/dev/pts/901",
                )
                with (
                    mock.patch.object(plat, "resolve_tmux_trigger", return_value=verified_win),
                    mock.patch.object(plat, "start_recording"),
                ):
                    res_ok = d.handle_control(
                        {
                            "cmd": "toggle",
                            "desktop_hotkey": True,
                            "tmux_socket": "/tmp/tmux-1000/default",
                            "tmux_pane": "%2",
                            "tmux_client_tty": "/dev/pts/901",
                        }
                    )
                    self.assertTrue(res_ok.get("ok"), res_ok)
                    self.assertEqual(res_ok.get("state"), "recording")

                    # Second desktop_hotkey toggle at +250ms (> cfg.debounce_ms=180 but < 350ms floor) -> debounced!
                    clock_now[0] += 0.25
                    res_deb = d.handle_control({"cmd": "toggle", "desktop_hotkey": True})
                    self.assertEqual(res_deb.get("ignored"), "debounced")
            finally:
                plat.close()

    def test_desktop_hotkey_missing_asr_key_preflight_and_x11_ignore_apps(self) -> None:
        cfg = Config()
        cfg.audio.beep = False
        cfg.hotkey.ignore_apps = ("keepassxc",)
        plat = platform_linux.LinuxPlatform(cfg, env=_X11_ENV)
        hud_calls: list[tuple] = []
        try:
            with tempfile.TemporaryDirectory() as td:
                # 1) Missing ASR key -> rejected before recording.
                d_nokey = daemon_mod.VoiceInputDaemon(
                    cfg, platform=plat, runtime_dir=Path(td), env=_X11_ENV
                )
                d_nokey._hud = lambda *a, **kw: hud_calls.append((a, kw))  # type: ignore[method-assign]
                with mock.patch.object(plat, "start_recording") as mock_rec:
                    res_nk = d_nokey.handle_control({"cmd": "toggle", "desktop_hotkey": True})
                    self.assertFalse(res_nk.get("ok"))
                    self.assertEqual(res_nk.get("ignored"), "missing_asr_key")
                    mock_rec.assert_not_called()

                # 2) X11 ignored app -> ignored cleanly.
                d_x11 = daemon_mod.VoiceInputDaemon(
                    cfg,
                    platform=plat,
                    runtime_dir=Path(td),
                    env={**_X11_ENV, "DASHSCOPE_API_KEY": "sk-test", "GROQ_API_KEY": "gsk_x"},
                )
                d_x11._hud = lambda *a, **kw: hud_calls.append((a, kw))  # type: ignore[method-assign]
                with (
                    mock.patch.object(
                        plat,
                        "get_foreground_window",
                        return_value=ForegroundWindow(hwnd=1, process="keepassxc", bundle_id="keepassxc"),
                    ),
                    mock.patch.object(plat, "start_recording") as mock_rec,
                ):
                    res_ign = d_x11.handle_control({"cmd": "toggle", "desktop_hotkey": True})
                    self.assertEqual(res_ign.get("ignored"), "ignored_app")
                    mock_rec.assert_not_called()
        finally:
            plat.close()

    def test_session_ctx_passes_explicit_tmux_socket_to_probe(self) -> None:
        seen_kwargs: list[dict] = []

        def fake_probe_tmux(rt_dirs=(), *, explicit_socket=""):
            seen_kwargs.append({"rt_dirs": rt_dirs, "explicit_socket": explicit_socket})
            return TmuxServerSnapshot()

        with tempfile.TemporaryDirectory() as td:
            tracker = session_ctx.SessionTracker(
                home_dir=Path(td),
                runtime_dir=Path(td),
                proc_root=Path(td) / "no_proc",
                env=_WAYLAND_ENV,
            )
            with mock.patch.object(tracker, "_probe_tmux", side_effect=fake_probe_tmux):
                tracker.sync_session(
                    window_tty="/dev/pts/5",
                    tmux_pane="%11",
                    tmux_socket="/tmp/tmux-1000/isolated",
                )
        self.assertEqual(len(seen_kwargs), 1)
        self.assertEqual(seen_kwargs[0]["explicit_socket"], "/tmp/tmux-1000/isolated")


# ---------------------------------------------------------------------------
# 7. Lightweight gdbus HUD & pacat/pw-cat beep
# ---------------------------------------------------------------------------


class TestLinuxHudAndBeep(unittest.TestCase):
    def test_gdbus_dual_slot_replace_close_ignore_level_and_backoff(self) -> None:
        calls: list[list[str]] = []
        call_evt = threading.Event()
        next_id = iter([101, 202, 101])

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if any("Notify" in c for c in cmd):
                nid = next(next_id, 101)
                call_evt.set()
                return _cp(f"(uint32 {nid},)\n")
            if any("CloseNotification" in c for c in cmd):
                call_evt.set()
                return _cp("()\n")
            return _cp("")

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        try:
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
                mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
            ):
                # hud_level is strictly a no-op.
                plat.hud_level(0.75)
                self.assertEqual(calls, [])

                # 1) Main slot first Notify -> gets id 101.
                call_evt.clear()
                plat.hud("recording", text="Recording...")
                self.assertTrue(call_evt.wait(timeout=2.0))

                # 2) Toast slot ("error") Notify -> independent id 202 (replaces_id='0').
                call_evt.clear()
                plat.hud("error", text="Transient error", duration_ms=0)
                self.assertTrue(call_evt.wait(timeout=2.0))

                # 3) Main slot update ("recognizing") -> replaces main id 101 (NOT toast id 202)!
                call_evt.clear()
                plat.hud("recognizing", text="Recognizing...")
                self.assertTrue(call_evt.wait(timeout=2.0))

                notify_calls = [c for c in calls if any("Notify" in x for x in c)]
                self.assertEqual(len(notify_calls), 3)
                # 3rd Notify replaces main slot id 101.
                self.assertIn("101", notify_calls[2])
                for nc in notify_calls:
                    self.assertTrue(any("transient" in x and "<true>" in x for x in nc))

                # 4) Hide closes main notification via CloseNotification(101).
                call_evt.clear()
                plat.hud("hide")
                self.assertTrue(call_evt.wait(timeout=2.0))
                self.assertTrue(any("CloseNotification" in x for c in calls for x in c))
        finally:
            plat.close()

        # Exponential backoff (5s -> 10s -> ... -> 60s) and reset on success.
        plat2 = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        try:
            plat2._record_hud_failure()
            self.assertEqual(plat2._hud_backoff_sec, 5.0)
            plat2._record_hud_failure()
            self.assertEqual(plat2._hud_backoff_sec, 10.0)
            for _ in range(10):
                plat2._record_hud_failure()
            self.assertEqual(plat2._hud_backoff_sec, 60.0)
            plat2._record_hud_success()
            self.assertEqual(plat2._hud_backoff_sec, 0.0)
        finally:
            plat2.close()

    def test_initial_silence_toast_persists_with_zero_expire_and_closes_or_replaces_in_place(self) -> None:
        events: list[tuple[str, object]] = []
        step_evt = threading.Event()
        next_id = iter([301, 301, 302])

        def fake_notify(*, replaces_id: int, summary: str, expire_ms: int, urgency: int = 1) -> tuple[bool, int | None]:
            del urgency
            nid = next(next_id, 302)
            events.append(("notify", (replaces_id, summary, expire_ms, nid)))
            step_evt.set()
            return True, nid

        def fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            events.append(("close", notify_id))
            step_evt.set()
            return True

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        with (
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=fake_close),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) initial_silence toast emits expire_ms=0 and schedules NO auto-close timer
                step_evt.clear()
                plat.hud(
                    "initial_silence",
                    text="! No mic signal — check mute/device",
                    layer="toast",
                    clear_main=False,
                )
                self.assertTrue(step_evt.wait(timeout=3.0))
                # Wait briefly for worker to finish post-notify state update
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl:
                    with plat._hud_cv:
                        if plat._hud_toast_id == 301:
                            break
                    time.sleep(0.005)
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 301)
                    self.assertNotIn("toast", plat._hud_timers)
                self.assertEqual(
                    events[-1],
                    ("notify", (0, "! No mic signal — check mute/device", 0, 301)),
                )

                # 2) Other toast (mic_no_stream) replaces in-place with replaces_id=301 and keeps 2600ms auto-hide
                step_evt.clear()
                plat.hud("mic_no_stream", clear_main=False)
                self.assertTrue(step_evt.wait(timeout=3.0))
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl:
                    with plat._hud_cv:
                        if "toast" in plat._hud_timers:
                            break
                    time.sleep(0.005)
                with plat._hud_cv:
                    self.assertIn("toast", plat._hud_timers)
                kind, payload = events[-1]
                self.assertEqual(kind, "notify")
                self.assertEqual(payload[0], 301)
                self.assertEqual(payload[2], 4500)

                # 3) Re-emitting initial_silence cancels prior toast auto-close timer and hide_toast closes it via CloseNotification
                step_evt.clear()
                plat.hud("initial_silence", text="! No speech detected yet — check mic", layer="toast", clear_main=False)
                self.assertTrue(step_evt.wait(timeout=3.0))
                dl = time.monotonic() + 3.0
                while time.monotonic() < dl:
                    with plat._hud_cv:
                        if plat._hud_toast_id == 302:
                            break
                    time.sleep(0.005)
                with plat._hud_cv:
                    self.assertNotIn("toast", plat._hud_timers)
                self.assertEqual(events[-1][1][2], 0)

                step_evt.clear()
                plat.hud("hide_toast")
                self.assertTrue(step_evt.wait(timeout=2.0))
                self.assertEqual(events[-1], ("close", 302))
            finally:
                plat.close()

    def test_initial_silence_toast_preserves_id_when_close_fails_or_hits_backoff(self) -> None:
        real_monotonic = time.monotonic
        clock = [1000.0]
        events: list[tuple[str, object]] = []
        notify_evt = threading.Event()
        close_evt = threading.Event()
        close_backoff_checked = threading.Event()
        arm_backoff_check = [False]
        close_should_succeed = [False]

        def fake_monotonic() -> float:
            val = clock[0]
            if arm_backoff_check[0]:
                arm_backoff_check[0] = False
                close_backoff_checked.set()
            return val

        def fake_notify(*, replaces_id: int, summary: str, expire_ms: int, urgency: int = 1) -> tuple[bool, int | None]:
            del urgency
            nid = 401 if replaces_id == 0 else replaces_id
            events.append(("notify", (replaces_id, summary, expire_ms, nid)))
            notify_evt.set()
            return True, nid

        def fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            events.append(("close", (notify_id, close_should_succeed[0])))
            close_evt.set()
            return close_should_succeed[0]

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)

        def _wait_hud_cond(pred) -> bool:
            dl = real_monotonic() + 2.0
            while real_monotonic() < dl:
                with plat._hud_cv:
                    if pred():
                        return True
                time.sleep(0.005)
            with plat._hud_cv:
                return bool(pred())

        with (
            mock.patch("agent_voice_input.platform_linux.time.monotonic", side_effect=fake_monotonic),
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=fake_close),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) Emit persistent initial_silence toast -> id 401
                notify_evt.clear()
                plat.hud(
                    "initial_silence",
                    text="! No mic signal — check mute/device",
                    layer="toast",
                    clear_main=False,
                )
                self.assertTrue(notify_evt.wait(timeout=2.0))
                self.assertTrue(_wait_hud_cond(lambda: plat._hud_toast_id == 401))

                # 2) CloseNotification fails -> schedules per-entry retry (no global backoff) and MUST keep _hud_toast_id=401
                close_should_succeed[0] = False
                close_evt.clear()
                plat.hud("hide_toast")
                self.assertTrue(close_evt.wait(timeout=2.0))
                self.assertTrue(
                    _wait_hud_cond(
                        lambda: len(plat._hud_pending_closes) == 1
                        and plat._hud_pending_closes[0][3] == 1
                        and plat._hud_pending_closes[0][4] > 1000.0
                    )
                )
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 401)
                    self.assertEqual(plat._hud_backoff_until, 0.0)
                    retry_due = plat._hud_pending_closes[0][4]

                # 3) Duplicate hide_toast before retry_due -> keeps per-entry backoff (no duplicate close) and _hud_toast_id=401
                clock[0] = retry_due - 0.5
                close_evt.clear()
                close_backoff_checked.clear()
                arm_backoff_check[0] = True
                plat.hud("hide_toast")
                self.assertTrue(close_backoff_checked.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 401)
                    self.assertEqual(len(plat._hud_pending_closes), 1)
                    self.assertEqual(plat._hud_pending_closes[0][0], "toast")
                    self.assertEqual(plat._hud_pending_closes[0][2], 401)
                    self.assertEqual(plat._hud_pending_closes[0][3], 1)
                self.assertEqual(len([e for e in events if e[0] == "close"]), 1)

                # 4) Once retry window passes, new toast still replaces id 401 in place and supersedes the stale close
                clock[0] = retry_due + 1.0
                notify_evt.clear()
                plat.hud("mic_no_stream", clear_main=False)
                self.assertTrue(notify_evt.wait(timeout=2.0))
                self.assertTrue(_wait_hud_cond(lambda: not plat._hud_pending_closes))
                kind, payload = events[-1]
                self.assertEqual(kind, "notify")
                self.assertEqual(payload[0], 401)
                self.assertEqual(len([e for e in events if e[0] == "close"]), 1)
            finally:
                close_should_succeed[0] = True
                plat.close()

    def test_hud_close_still_closes_known_persistent_ids_during_backoff(self) -> None:
        notify_evt = threading.Event()
        closed_calls: list[tuple[int, float]] = []

        def fake_notify(*, replaces_id: int, summary: str, expire_ms: int, urgency: int = 1) -> tuple[bool, int | None]:
            del replaces_id, summary, expire_ms, urgency
            notify_evt.set()
            return True, 501

        def fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            closed_calls.append((notify_id, timeout_sec))
            return True

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        closed = False
        with (
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=fake_close),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                plat.hud(
                    "initial_silence",
                    text="! No mic signal — check mute/device",
                    layer="toast",
                    clear_main=False,
                )
                self.assertTrue(notify_evt.wait(timeout=2.0))
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with plat._hud_cv:
                        if plat._hud_toast_id == 501:
                            break
                    time.sleep(0.005)
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 501)

                # Enter HUD backoff before teardown
                plat._record_hud_failure()
                self.assertGreater(plat._hud_backoff_until, time.monotonic())

                plat.close(deadline=time.monotonic() + 2.0)
                closed = True
            finally:
                if not closed:
                    plat.close()

        self.assertEqual(len(closed_calls), 1)
        nid, to_sec = closed_calls[0]
        self.assertEqual(nid, 501)
        self.assertGreater(to_sec, 0.0)
        self.assertLessEqual(to_sec, min(platform_linux.HUD_CLOSE_TIMEOUT_SEC, 0.3))

    def test_inflight_notify_after_hide_toast_registers_id_and_closes_on_teardown_even_after_backoff(self) -> None:
        notify_entered = threading.Event()
        allow_notify_return = threading.Event()
        close_attempted = threading.Event()
        close_calls: list[int] = []
        close_should_succeed = [False]

        def fake_notify(*, replaces_id: int, summary: str, expire_ms: int, urgency: int = 1) -> tuple[bool, int | None]:
            del replaces_id, summary, expire_ms, urgency
            notify_entered.set()
            allow_notify_return.wait(timeout=2.0)
            return True, 601

        def fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            close_calls.append(notify_id)
            close_attempted.set()
            return close_should_succeed[0]

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        closed = False
        with (
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=fake_close),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                plat.hud(
                    "initial_silence",
                    text="! No mic signal — check mute/device",
                    layer="toast",
                    clear_main=False,
                )
                self.assertTrue(notify_entered.wait(timeout=2.0))

                # hide_toast advances _hud_toast_gen while Notify is still in flight
                plat.hud("hide_toast")
                allow_notify_return.set()

                # Pending close runs and fails -> schedules per-entry retry (without global backoff),
                # yet _hud_toast_id keeps 601
                self.assertTrue(close_attempted.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(
                        plat._hud_cv.wait_for(
                            lambda: plat._hud_toast_id == 601
                            and len(plat._hud_pending_closes) == 1
                            and plat._hud_pending_closes[0][3] == 1,
                            timeout=2.0,
                        )
                    )
                    self.assertEqual(plat._hud_toast_id, 601)
                    self.assertEqual(plat._hud_backoff_until, 0.0)
                    self.assertGreater(plat._hud_pending_closes[0][4], time.monotonic())

                # Even if global HUD backoff is also active, teardown still closes 601
                plat._record_hud_failure()
                self.assertGreater(plat._hud_backoff_until, time.monotonic())

                close_should_succeed[0] = True
                plat.close(deadline=time.monotonic() + 2.0)
                closed = True
            finally:
                allow_notify_return.set()
                if not closed:
                    plat.close()

        self.assertEqual(close_calls, [601, 601])

    def test_retryable_failure_notifications_are_non_transient_and_isolated_from_toast_lifecycle(
        self,
    ) -> None:
        notify_cmds: list[list[str]] = []
        closed_ids: list[int] = []
        id_seq = iter([700, 701, 801, 802, 901, 902, 803, 902, 902])

        def fake_run(cmd, **kwargs):
            del kwargs
            c = list(cmd)
            if any("Notify" in x for x in c):
                notify_cmds.append(c)
                nid = next(id_seq, 999)
                return _cp(f"(uint32 {nid},)\n")
            if any("CloseNotification" in x for x in c):
                closed_ids.append(int(c[-1]))
                return _cp("()\n")
            return _cp("")

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)

        def _wait_for(pred) -> bool:
            dl = time.monotonic() + 2.0
            while time.monotonic() < dl:
                if pred():
                    return True
                time.sleep(0.005)
            return bool(pred())

        with (
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) Active main slot (700) + transient toast (701)
                plat.hud("recognizing", text="Transcribing...")
                self.assertTrue(_wait_for(lambda: len(notify_cmds) == 1 and plat._hud_main_id == 700))
                plat.hud("initial_silence", text="! No speech detected yet", layer="toast", clear_main=False)
                self.assertTrue(_wait_for(lambda: len(notify_cmds) == 2 and plat._hud_toast_id == 701))

                # 2) Retryable failure (error_retry, clear_main=True) closes prior main (700) & transient toast (701),
                #    then emits a standalone non-transient notification (801) with replaces_id=0 and expire_ms=5000.
                plat.hud("error_retry", clear_main=True)
                self.assertTrue(_wait_for(lambda: len(notify_cmds) == 3))
                self.assertIn(700, closed_ids)
                self.assertIn(701, closed_ids)

                alert1 = notify_cmds[2]
                # gdbus Notify args: [..., app_name, replaces_id, icon, summary, body, actions, hints, expire_ms]
                self.assertEqual(alert1[-7], "0")
                self.assertIn("'transient': <false>", alert1[-2])
                self.assertNotIn("<true>", alert1[-2])
                self.assertEqual(alert1[-1], "15000")
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 0)
                    self.assertNotIn("toast", plat._hud_timers)

                # 3) Second retryable failure (partial_asr_copied) also emits standalone (802) with replaces_id=0
                plat.hud("partial_asr_copied", clear_main=True)
                self.assertTrue(_wait_for(lambda: len(notify_cmds) == 4))
                alert2 = notify_cmds[3]
                self.assertEqual(alert2[-7], "0")
                self.assertIn("'transient': <false>", alert2[-2])
                self.assertEqual(alert2[-1], "15000")

                # 4) Subsequent ordinary/hotword-style toast uses transient=True and replaces_id=0 (901),
                #    never replacing or closing standalone failure IDs 801 / 802.
                plat.hud("copied", text="Copied", layer="toast", clear_main=False)
                self.assertTrue(_wait_for(lambda: len(notify_cmds) == 5 and plat._hud_toast_id == 901))
                toast_cmd = notify_cmds[4]
                self.assertEqual(toast_cmd[-7], "0")
                self.assertIn("'transient': <true>", toast_cmd[-2])
                self.assertNotIn(801, closed_ids)
                self.assertNotIn(802, closed_ids)

                # 5) Plain hide_toast (e.g. normal silence-alert dismissal) closes ordinary toast 901
                #    while preserving active standalone failure alerts 801 / 802; explicit cancel
                #    (hide_toast with clear_toast=True) closes 801 / 802 immediately.
                plat.hud("hide_toast")
                self.assertTrue(_wait_for(lambda: 901 in closed_ids))
                self.assertNotIn(801, closed_ids)
                self.assertNotIn(802, closed_ids)
                self.assertTrue(plat.has_pending_or_active_alerts())

                plat.hud("hide_toast", clear_toast=True)
                self.assertTrue(_wait_for(lambda: {901, 801, 802}.issubset(set(closed_ids))))
                self.assertFalse(plat.has_pending_or_active_alerts())

                # 6) Recording bg_count refresh with clear_toast=False preserves a new standalone alert (803),
                #    while fresh recording (default clear_toast=True) closes it immediately.
                plat.hud("recording", text="Recording...", clear_toast=False)
                self.assertTrue(_wait_for(lambda: len(notify_cmds) == 6 and plat._hud_main_id == 902))
                plat.hud("error_retry", clear_main=False, clear_toast=False)
                self.assertTrue(_wait_for(lambda: len(notify_cmds) == 7 and 803 in plat._hud_alert_ids))
                plat.hud("recording", text="Recording bg...", clear_toast=False, bg_count=1)
                self.assertTrue(_wait_for(lambda: len(notify_cmds) == 8))
                self.assertNotIn(803, closed_ids)

                # Fresh recording (clear_toast=None -> True) closes active standalone alert 803
                plat.hud("recording", text="Recording fresh...")
                self.assertTrue(_wait_for(lambda: 803 in closed_ids))
                plat.hud("hide_all")
                self.assertTrue(_wait_for(lambda: 902 in closed_ids))
            finally:
                plat.close()

        self.assertTrue({801, 802, 803}.issubset(set(closed_ids)))

    def test_retryable_failure_notification_covers_exact_five_states_redacts_and_skips_close_on_teardown(
        self,
    ) -> None:
        notify_cmds: list[list[str]] = []
        closed_ids: list[int] = []
        inflight_entered = threading.Event()
        release_inflight = threading.Event()
        gate_next = [False]
        next_nid = [1000]

        def fake_run(cmd, **kwargs):
            del kwargs
            c = list(cmd)
            if any("Notify" in x for x in c):
                notify_cmds.append(c)
                if gate_next[0]:
                    gate_next[0] = False
                    inflight_entered.set()
                    release_inflight.wait(timeout=2.0)
                next_nid[0] += 1
                return _cp(f"(uint32 {next_nid[0]},)\n")
            if any("CloseNotification" in x for x in c):
                closed_ids.append(int(c[-1]))
                return _cp("()\n")
            return _cp("")

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)

        def _wait_count(n: int) -> bool:
            dl = time.monotonic() + 2.0
            while time.monotonic() < dl:
                if len(notify_cmds) >= n:
                    return True
                time.sleep(0.005)
            return len(notify_cmds) >= n

        with (
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) All 5 retryable failure states emit non-transient 15000ms standalone alerts
                #    and all 5 are centered alerts escalating to urgency=<byte 2>.
                retry_states = (
                    ("error_retry", "'urgency': <byte 2>"),
                    ("asr_empty_retry", "'urgency': <byte 2>"),
                    ("paste_failed_retry", "'urgency': <byte 2>"),
                    ("partial_asr", "'urgency': <byte 2>"),
                    ("partial_asr_copied", "'urgency': <byte 2>"),
                )
                for idx, (st, exp_urg) in enumerate(retry_states, start=1):
                    plat.hud(st, clear_main=True)
                    self.assertTrue(_wait_count(idx), st)
                    nc = notify_cmds[idx - 1]
                    self.assertEqual(nc[-7], "0", st)
                    self.assertIn("'transient': <false>", nc[-2], st)
                    self.assertIn(exp_urg, nc[-2], st)
                    self.assertEqual(nc[-1], "15000", st)

                # 2) Non-retryable terminal failure states keep transient=True, 15000ms, and urgency=<byte 2>.
                base_n = len(notify_cmds)
                for offset, (st, exp_ms, exp_urg) in enumerate(
                    (
                        ("error", "15000", "'urgency': <byte 2>"),
                        ("asr_empty", "15000", "'urgency': <byte 2>"),
                        ("paste_failed", "15000", "'urgency': <byte 2>"),
                        ("partial_asr_unsaved", "15000", "'urgency': <byte 2>"),
                        ("partial_asr_copied_unsaved", "15000", "'urgency': <byte 2>"),
                    ),
                    start=1,
                ):
                    plat.hud(st, clear_main=True)
                    self.assertTrue(_wait_count(base_n + offset), st)
                    nc = notify_cmds[base_n + offset - 1]
                    self.assertIn("'transient': <true>", nc[-2], st)
                    self.assertIn(exp_urg, nc[-2], st)
                    self.assertEqual(nc[-1], exp_ms, st)

                # 3) Secret redaction safeguard on standalone failure summary
                red_idx = len(notify_cmds) + 1
                plat.hud(
                    "error_retry",
                    text="✕ API key sk-1234567890abcdef1234567890 failed",
                    clear_main=True,
                )
                self.assertTrue(_wait_count(red_idx))
                self.assertNotIn("sk-1234567890abcdef1234567890", notify_cmds[red_idx - 1][-5])

                # 4) In-flight standalone failure: plain hide_toast MUST NOT revoke it or clear
                #    pending alerts, while explicit cancel (hide_toast clear_toast=True) clears
                #    pending alerts and closes the in-flight ID immediately upon return.
                gate_next[0] = True
                plat.hud("error_retry", clear_main=True)
                self.assertTrue(inflight_entered.wait(timeout=2.0))
                self.assertTrue(plat.has_pending_or_active_alerts())
                cancelled_alert_id = next_nid[0] + 1
                plat.hud("partial_asr", clear_main=False)
                plat.hud("hide_toast")
                with plat._hud_cv:
                    self.assertEqual(len(plat._hud_pending_alerts), 1)
                plat.hud("hide_toast", clear_toast=True)
                with plat._hud_cv:
                    self.assertEqual(plat._hud_pending_alerts, [])
                release_inflight.set()
                dl_c = time.monotonic() + 2.0
                while time.monotonic() < dl_c and cancelled_alert_id not in closed_ids:
                    time.sleep(0.005)
                self.assertIn(cancelled_alert_id, closed_ids)

                # 4b) P2-1: Revoked in-flight alert returning AFTER close() sets _hud_stop=True
                #     (both before and after _hud_closed_done) MUST still be closed cleanly.
                inflight_entered.clear()
                release_inflight.clear()
                gate_next[0] = True
                plat.hud("error_retry", clear_main=True)
                self.assertTrue(inflight_entered.wait(timeout=2.0))
                revoked_during_close_id = next_nid[0] + 1
                plat.hud("hide_toast", clear_toast=True)
                t_close_revoked = threading.Thread(
                    target=lambda: plat.close(deadline=time.monotonic() + 2.0),
                    daemon=True,
                )
                t_close_revoked.start()
                with plat._hud_cv:
                    stopped_rev = plat._hud_cv.wait_for(lambda: plat._hud_stop, timeout=2.0)
                self.assertTrue(stopped_rev)
                release_inflight.set()
                t_close_revoked.join(timeout=3.0)
                self.assertFalse(t_close_revoked.is_alive())
                self.assertIn(revoked_during_close_id, closed_ids)

                # 5) Fresh platform: unrevoked in-flight standalone failure completing during
                #    close() teardown must NOT be closed (direct-teardown retention contract).
                plat2 = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
                inflight_entered.clear()
                release_inflight.clear()
                gate_next[0] = True
                try:
                    with mock.patch.object(plat2, "_which", side_effect=lambda n: f"/usr/bin/{n}"):
                        plat2.hud("error_retry", clear_main=True)
                        self.assertTrue(inflight_entered.wait(timeout=2.0))
                        inflight_id = next_nid[0] + 1
                        t_close = threading.Thread(
                            target=lambda: plat2.close(deadline=time.monotonic() + 2.0),
                            daemon=True,
                        )
                        t_close.start()
                        with plat2._hud_cv:
                            stopped = plat2._hud_cv.wait_for(lambda: plat2._hud_stop, timeout=2.0)
                        self.assertTrue(stopped)
                        release_inflight.set()
                        t_close.join(timeout=3.0)
                        self.assertFalse(t_close.is_alive())
                finally:
                    release_inflight.set()
                    plat2.close()
            finally:
                release_inflight.set()
                plat.close()

        self.assertNotIn(inflight_id, closed_ids)

    def test_r2_linux_silence_dismiss_preserves_standalone_alert_delayed_cancel_and_late_close(
        self,
    ) -> None:
        """R2 regressions P1-1, P1-4, P2-1:
        - P1-1: Ordinary silence-alert dismissal (active / normal stop -> plain hide_toast)
          MUST NOT close an active OR queued standalone failure alert from another utterance,
          while explicit cancel (hide_toast clear_toast=True) and fresh recording still close it.
        - P1-4: After D-Bus backoff delays a queued standalone alert past daemon's 15s enqueue
          timestamp, idle handle_cancel(seq_id=None) still sees has_pending_or_active_alerts()
          and cancels it before backoff recovers.
        - P2-1: Revoked in-flight alert returning AFTER close() join timeout (_hud_closed_done=True)
          still issues a bounded best-effort CloseNotification without raising.
        """
        from agent_voice_input.config import AsrConfig, AudioConfig, HotkeyConfig, RefinerConfig
        from agent_voice_input.daemon import VoiceInputDaemon
        from agent_voice_input.session_ctx import SessionTracker

        # --- Part 1 (P1-1): Active & queued standalone alerts survive silence dismissal ---
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rt = base / "rt"
            rt.mkdir(mode=0o700)
            now_box = [1000.0]
            env = {"HOME": str(base), "DASHSCOPE_API_KEY": "sk-test-key", **_WAYLAND_ENV}
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="off", include_git_status=False),
                audio=AudioConfig(beep=False, tail_drain_sec=0.0),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            lplat = platform_linux.LinuxPlatform(cfg, env=env)
            next_id = [400]
            notifies: list[dict[str, Any]] = []
            closes: list[int] = []
            notify_ev = threading.Event()
            close_ev = threading.Event()

            def _fake_notify(
                *,
                replaces_id: int,
                summary: str,
                expire_ms: int,
                transient: bool = True,
                urgency: int = 1,
            ) -> tuple[bool, int | None]:
                next_id[0] += 1
                nid = replaces_id if replaces_id > 0 else next_id[0]
                notifies.append(
                    {
                        "nid": nid,
                        "replaces_id": replaces_id,
                        "summary": summary,
                        "expire_ms": expire_ms,
                        "transient": transient,
                        "urgency": urgency,
                    }
                )
                notify_ev.set()
                return True, nid

            def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
                del timeout_sec
                closes.append(notify_id)
                close_ev.set()
                return True

            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=lplat,
                tracker=SessionTracker(home_dir=base, runtime_dir=rt, proc_root=None, env=env),
                clock_fn=lambda: now_box[0],
                paste_settle_sec=0.0,
            )
            with (
                mock.patch.object(lplat, "_run_gdbus_notify", side_effect=_fake_notify),
                mock.patch.object(lplat, "_run_gdbus_close", side_effect=_fake_close),
                mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
            ):
                try:
                    # Simulate active recording B with initial_silence toast shown
                    with daemon._lock:
                        daemon._recording_active = True
                        daemon._recording_seq_id = 2
                        daemon._capture_phase = "live"
                    with daemon._hud_lock:
                        daemon._last_main_hud = daemon._last_main_hud.__class__(state="recording")
                    notify_ev.clear()
                    daemon._on_initial_silence_state(2, "all_zero")
                    self.assertTrue(notify_ev.wait(timeout=3.0))
                    silence_nid = notifies[-1]["nid"]

                    # Utterance A emits standalone error_retry alert (active)
                    notify_ev.clear()
                    daemon._hud("error_retry", clear_main=False)
                    self.assertTrue(notify_ev.wait(timeout=3.0))
                    alert_a_nid = notifies[-1]["nid"]
                    self.assertFalse(notifies[-1]["transient"])
                    self.assertGreater(daemon._active_standalone_alert_until, now_box[0])

                    # Recording B resumes speech ("active") -> plain hide_toast closes silence_nid ONLY
                    close_ev.clear()
                    daemon._on_initial_silence_state(2, "active")
                    self.assertTrue(close_ev.wait(timeout=3.0))
                    self.assertIn(silence_nid, closes)
                    self.assertNotIn(alert_a_nid, closes)
                    self.assertTrue(lplat.has_pending_or_active_alerts())
                    self.assertGreater(daemon._active_standalone_alert_until, now_box[0])

                    # Recording B finishes normally -> idle cancel (seq_id=None) closes alert_a_nid
                    with daemon._lock:
                        daemon._recording_active = False
                        daemon._capture_phase = "idle"
                    close_ev.clear()
                    res_cancel = daemon.handle_cancel()
                    self.assertTrue(res_cancel["ok"] and res_cancel.get("dismissed_toast"))
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and alert_a_nid not in closes:
                        time.sleep(0.005)
                    self.assertIn(alert_a_nid, closes)
                    self.assertFalse(lplat.has_pending_or_active_alerts())

                    # Queued alert case: hold alert in _hud_pending_alerts during min-interval wait,
                    # dismiss silence via plain hide_toast, confirm queued alert is NOT wiped.
                    with daemon._lock:
                        daemon._recording_active = True
                        daemon._recording_seq_id = 3
                        daemon._capture_phase = "live"
                    with daemon._hud_lock:
                        daemon._last_main_hud = daemon._last_main_hud.__class__(state="recording")
                    notify_ev.clear()
                    daemon._on_initial_silence_state(3, "low_level")
                    self.assertTrue(notify_ev.wait(timeout=3.0))
                    silence_nid2 = notifies[-1]["nid"]
                    with mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.25):
                        lplat._hud_last_send_ts = time.monotonic()
                        daemon._hud("error_retry", clear_main=False)
                        with lplat._hud_cv:
                            self.assertEqual(len(lplat._hud_pending_alerts), 1)
                        # Plain silence dismissal MUST NOT clear queued alert
                        daemon._dismiss_initial_silence_toast(3)
                        with lplat._hud_cv:
                            self.assertEqual(len(lplat._hud_pending_alerts), 1)
                        # Wait for min-interval to expire and queued alert to be sent
                        notify_ev.clear()
                        self.assertTrue(notify_ev.wait(timeout=3.0))
                        queued_alert_nid = notifies[-1]["nid"]
                        self.assertFalse(notifies[-1]["transient"])
                        self.assertNotIn(queued_alert_nid, closes)
                        self.assertIn(silence_nid2, closes)
                    # Fresh recording (clear_toast=True) closes queued_alert_nid immediately
                    lplat.hud("recording", text="Recording fresh...")
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl and queued_alert_nid not in closes:
                        time.sleep(0.005)
                    self.assertIn(queued_alert_nid, closes)
                finally:
                    daemon.close()

        # --- Part 2 (P1-4): Backoff-delayed standalone alert still cancels on idle cancel past 15s ---
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rt = base / "rt"
            rt.mkdir(mode=0o700)
            now_box = [2000.0]
            env = {"HOME": str(base), "DASHSCOPE_API_KEY": "sk-test-key", **_WAYLAND_ENV}
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="off", include_git_status=False),
                audio=AudioConfig(beep=False, tail_drain_sec=0.0),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            lplat_bo = platform_linux.LinuxPlatform(cfg, env=env)
            sent_after_backoff: list[str] = []

            def _bo_notify(
                *,
                replaces_id: int,
                summary: str,
                expire_ms: int,
                transient: bool = True,
                urgency: int = 1,
            ) -> tuple[bool, int | None]:
                del replaces_id, expire_ms, transient, urgency
                sent_after_backoff.append(summary)
                return True, 777

            daemon_bo = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=lplat_bo,
                tracker=SessionTracker(home_dir=base, runtime_dir=rt, proc_root=None, env=env),
                clock_fn=lambda: now_box[0],
                paste_settle_sec=0.0,
            )
            with (
                mock.patch.object(lplat_bo, "_run_gdbus_notify", side_effect=_bo_notify),
                mock.patch.object(lplat_bo, "_run_gdbus_close", return_value=True),
                mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
            ):
                try:
                    # Simulate D-Bus backoff (e.g. 25s) while standalone alert is queued
                    lplat_bo._hud_backoff_until = time.monotonic() + 25.0
                    daemon_bo._hud("error_retry", clear_main=False)
                    self.assertTrue(lplat_bo.has_pending_or_active_alerts())

                    # Advance daemon clock by 20s (>15s daemon enqueue timer) while still in backoff
                    now_box[0] += 20.0
                    res_bo_cancel = daemon_bo.handle_cancel()
                    self.assertTrue(res_bo_cancel["ok"], res_bo_cancel)
                    self.assertTrue(res_bo_cancel.get("dismissed_toast"), res_bo_cancel)
                    self.assertFalse(lplat_bo.has_pending_or_active_alerts())

                    # Release backoff and wake worker -> revoked alert must NEVER appear
                    with lplat_bo._hud_cv:
                        lplat_bo._hud_backoff_until = 0.0
                        lplat_bo._hud_cv.notify_all()
                    time.sleep(0.05)
                    self.assertEqual(sent_after_backoff, [])
                finally:
                    daemon_bo.close()

        # --- Part 3 (P2-1): Revoked in-flight alert returning AFTER close() join timeout ---
        plat_late = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        late_entered = threading.Event()
        late_release = threading.Event()
        late_closed: list[int] = []
        late_close_ev = threading.Event()

        def _late_notify(
            *,
            replaces_id: int,
            summary: str,
            expire_ms: int,
            transient: bool = True,
            urgency: int = 1,
        ) -> tuple[bool, int | None]:
            del replaces_id, summary, expire_ms, transient, urgency
            late_entered.set()
            late_release.wait(timeout=3.0)
            return True, 9991

        def _late_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            late_closed.append(notify_id)
            late_close_ev.set()
            return True

        with (
            mock.patch.object(plat_late, "_run_gdbus_notify", side_effect=_late_notify),
            mock.patch.object(plat_late, "_run_gdbus_close", side_effect=_late_close),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                plat_late.hud("error_retry", clear_main=True)
                self.assertTrue(late_entered.wait(timeout=2.0))
                plat_late.hud("hide_toast", clear_toast=True)
                # Close with short deadline so join finishes and sets _hud_closed_done=True first
                plat_late.close(deadline=time.monotonic() + 0.06)
                with plat_late._hud_cv:
                    self.assertTrue(plat_late._hud_closed_done)
                late_release.set()
                self.assertTrue(late_close_ev.wait(timeout=2.0))
                self.assertIn(9991, late_closed)
            finally:
                late_release.set()
                plat_late.close()

    def test_retryable_failure_alert_survives_prior_close_backoff_and_wakes_on_shutdown(self) -> None:
        notify_cmds: list[list[str]] = []
        close_attempts: list[int] = []
        close_failed_evt = threading.Event()
        alert_sent_evt = threading.Event()
        next_nid = [300]

        def fake_run(cmd, **kwargs):
            del kwargs
            c = list(cmd)
            if any("Notify" in x for x in c):
                notify_cmds.append(c)
                next_nid[0] += 1
                if "'transient': <false>" in c[-2]:
                    alert_sent_evt.set()
                return _cp(f"(uint32 {next_nid[0]},)\n")
            if any("CloseNotification" in x for x in c):
                close_attempts.append(int(c[-1]))
                close_failed_evt.set()
                # Simulate notification server rejecting CloseNotification (isolated from global HUD backoff)
                return _cp("", stderr="Error: failed to close notification", returncode=1)
            return _cp("")

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        with (
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
            mock.patch("agent_voice_input.platform_linux.HUD_BACKOFF_INITIAL_SEC", 0.05),
        ):
            try:
                # 1) Active transient toast (301)
                plat.hud("initial_silence", text="! No speech detected yet", layer="toast", clear_main=False)
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with plat._hud_cv:
                        if plat._hud_toast_id == 301:
                            break
                    time.sleep(0.005)
                self.assertEqual(plat._hud_toast_id, 301)

                # 2) Emit error_retry: CloseNotification(301) fails without polluting global backoff;
                #    the standalone failure alert MUST be sent immediately and exactly once.
                plat.hud("error_retry", clear_main=True)
                self.assertTrue(close_failed_evt.wait(timeout=2.0))
                self.assertTrue(alert_sent_evt.wait(timeout=2.0))
                alerts = [c for c in notify_cmds if "'transient': <false>" in c[-2]]
                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0][-7], "0")
                self.assertEqual(alerts[0][-1], "15000")
                # Alert dispatches ahead of close retries (bounded by HUD_CLOSE_MAX_RETRIES + 1 total attempts).
                self.assertGreaterEqual(len(close_attempts), 1)
                self.assertLessEqual(len(close_attempts), platform_linux.HUD_CLOSE_MAX_RETRIES + 1)
                self.assertTrue(all(nid == 301 for nid in close_attempts))
            finally:
                plat.close()

        # 3) Long backoff wait for unsent standalone alert must wake immediately and exit worker on close()
        real_monotonic = time.monotonic
        worker_entered_backoff = threading.Event()
        worker_ref: list[threading.Thread | None] = [None]

        def tracked_monotonic() -> float:
            if threading.current_thread().name == "avi-linux-hud":
                worker_entered_backoff.set()
            return real_monotonic()

        plat2 = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        with (
            mock.patch.object(plat2, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=_cp("(uint32 401,)\n")),
            mock.patch("agent_voice_input.platform_linux.time.monotonic", side_effect=tracked_monotonic),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
            mock.patch("agent_voice_input.platform_linux.HUD_BACKOFF_INITIAL_SEC", 30.0),
        ):
            plat2._record_hud_failure()
            plat2.hud("error_retry", clear_main=True)
            with plat2._hud_cv:
                worker_ref[0] = plat2._hud_worker
            self.assertIsNotNone(worker_ref[0])
            self.assertTrue(worker_entered_backoff.wait(timeout=2.0))
            # Wait until worker releases _hud_cv to enter Condition.wait(timeout=backoff_wait)
            with plat2._hud_cv:
                self.assertEqual(len(plat2._hud_pending_alerts), 1)
            plat2.close(deadline=real_monotonic() + 2.0)
            assert worker_ref[0] is not None
            self.assertFalse(worker_ref[0].is_alive())

    def test_inflight_same_id_toast_replace_deduplicates_close_before_standalone_failure_alert(
        self,
    ) -> None:
        notify_cmds: list[list[str]] = []
        close_ids: list[int] = []
        replace_inflight = threading.Event()
        release_replace = threading.Event()
        alert_sent = threading.Event()
        notify_call = [0]

        def fake_run(cmd, **kwargs):
            del kwargs
            c = list(cmd)
            if any("Notify" in x for x in c):
                notify_cmds.append(c)
                notify_call[0] += 1
                if notify_call[0] == 1:
                    return _cp("(uint32 31,)\n")
                if notify_call[0] == 2:
                    # In-place toast replace returning the same notification ID 31
                    replace_inflight.set()
                    release_replace.wait(timeout=2.0)
                    return _cp("(uint32 31,)\n")
                alert_sent.set()
                return _cp("(uint32 42,)\n")
            if any("CloseNotification" in x for x in c):
                nid = int(c[-1])
                close_ids.append(nid)
                # First close succeeds; a duplicate close on the same ID fails (triggering backoff if sent)
                if close_ids.count(nid) > 1:
                    return _cp("", stderr="Error: already closed", returncode=1)
                return _cp("()\n")
            return _cp("")

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        with (
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) First transient toast gets ID 31
                plat.hud("initial_silence", text="! No speech detected yet", layer="toast", clear_main=False)
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with plat._hud_cv:
                        if plat._hud_toast_id == 31:
                            break
                    time.sleep(0.005)
                self.assertEqual(plat._hud_toast_id, 31)

                # 2) Start in-place replacement (replaces_id=31) and hold it in flight
                plat.hud("mic_no_stream", clear_main=False)
                self.assertTrue(replace_inflight.wait(timeout=2.0))

                # 3) While replace(31) is still in flight, error_retry arrives (queues close for 31 + standalone alert)
                plat.hud("error_retry", clear_main=True)
                release_replace.set()

                # 4) CloseNotification(31) must be deduplicated to a single call with zero backoff,
                #    and error_retry standalone alert must be emitted once cleanly.
                self.assertTrue(alert_sent.wait(timeout=2.0))
                self.assertEqual(close_ids, [31])
                self.assertEqual(plat._hud_backoff_sec, 0.0)
                alerts = [c for c in notify_cmds if "'transient': <false>" in c[-2]]
                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0][-7], "0")
                self.assertEqual(alerts[0][-1], "15000")
            finally:
                release_replace.set()
                plat.close()

    def test_inflight_close_notification_deduplicates_concurrent_close_and_clears_slot(
        self,
    ) -> None:
        notify_cmds: list[list[str]] = []
        close_ids: list[int] = []
        close_inflight = threading.Event()
        release_close = threading.Event()
        alert_sent = threading.Event()
        followup_toast_sent = threading.Event()
        next_nid = [30]

        def fake_run(cmd, **kwargs):
            del kwargs
            c = list(cmd)
            if any("Notify" in x for x in c):
                notify_cmds.append(c)
                next_nid[0] += 1
                nid = next_nid[0]
                if "'transient': <false>" in c[-2]:
                    alert_sent.set()
                elif len(notify_cmds) >= 3:
                    followup_toast_sent.set()
                return _cp(f"(uint32 {nid},)\n")
            if any("CloseNotification" in x for x in c):
                nid = int(c[-1])
                close_ids.append(nid)
                if len(close_ids) == 1:
                    close_inflight.set()
                    release_close.wait(timeout=2.0)
                    return _cp("()\n")
                # Duplicate close on already-closed ID fails -> would trigger 5s backoff if ever sent
                return _cp("", stderr="Error: already closed", returncode=1)
            return _cp("")

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        with (
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) Active transient toast gets ID 31
                plat.hud("initial_silence", text="! No speech detected yet", layer="toast", clear_main=False)
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with plat._hud_cv:
                        if plat._hud_toast_id == 31:
                            break
                    time.sleep(0.005)
                self.assertEqual(plat._hud_toast_id, 31)

                # 2) hide_toast starts CloseNotification(31) and holds it in flight
                plat.hud("hide_toast")
                self.assertTrue(close_inflight.wait(timeout=2.0))

                # 3) Concurrent error_retry arrives while CloseNotification(31) is still in flight,
                #    advancing _hud_toast_gen and enqueueing a second close for ID 31 + standalone alert
                plat.hud("error_retry", clear_main=False)
                release_close.set()

                # 4) Once CloseNotification(31) completes, duplicate close for 31 is purged,
                #    _hud_toast_id is cleared to 0, backoff stays 0.0, alert sends once,
                #    and a follow-up transient toast still dispatches immediately with replaces_id=0.
                self.assertTrue(alert_sent.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 0)
                    self.assertEqual(plat._hud_pending_closes, [])
                self.assertEqual(close_ids, [31])
                self.assertEqual(plat._hud_backoff_sec, 0.0)

                plat.hud("cancelled", clear_main=False)
                self.assertTrue(followup_toast_sent.wait(timeout=2.0))
                self.assertEqual(notify_cmds[-1][-7], "0")
                self.assertEqual(close_ids, [31])
            finally:
                release_close.set()
                plat.close()

    def test_beep_uses_pacat_or_pw_cat_and_silently_skips_when_disabled_or_missing(self) -> None:
        cfg = Config()
        cfg.audio.beep = True
        plat = platform_linux.LinuxPlatform(cfg, env=_WAYLAND_ENV)
        seen: list[tuple[list[str], bytes]] = []
        done = threading.Event()

        def fake_run(cmd, **kwargs):
            seen.append((list(cmd), bytes(kwargs.get("input") or b"")))
            done.set()
            return _cp("")

        try:
            # 1. pw-cat fallback sends a RIFF WAV header without version-specific raw flags.
            with (
                mock.patch.object(
                    plat,
                    "_which",
                    side_effect=lambda n: "/usr/bin/pw-cat" if n == "pw-cat" else None,
                ),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
            ):
                plat.beep("start")
                self.assertTrue(done.wait(timeout=2.0))
                self.assertEqual(seen[0][0], ["/usr/bin/pw-cat", "--playback", "-"])
                # 44-byte RIFF/WAVE header + 80ms @ 16kHz * 2 bytes/sample (2560 bytes) = 2604 bytes.
                self.assertTrue(seen[0][1].startswith(b"RIFF"))
                self.assertEqual(seen[0][1][8:12], b"WAVE")
                self.assertEqual(len(seen[0][1]), 44 + 2560)

            # 2. pacat takes priority and receives raw s16le PCM.
            seen.clear()
            done.clear()
            with (
                mock.patch.object(
                    plat,
                    "_which",
                    side_effect=lambda n: "/usr/bin/pacat" if n == "pacat" else "/usr/bin/pw-cat",
                ),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
            ):
                plat.beep("stop")
                self.assertTrue(done.wait(timeout=2.0))
                self.assertEqual(
                    seen[0][0],
                    ["/usr/bin/pacat", "--playback", "--format=s16le", "--rate=16000", "--channels=1", "--raw"],
                )
                self.assertEqual(len(seen[0][1]), 2560)

            # Disabled beep does nothing.
            cfg.audio.beep = False
            seen.clear()
            plat.beep("start")
            self.assertEqual(seen, [])
        finally:
            plat.close()


# ---------------------------------------------------------------------------
# 8. GNOME Hotkeys executor (linux_hotkeys.py)
# ---------------------------------------------------------------------------


class _FakeGSettingsStore:
    """In-memory gsettings double simulating GNOME relocatable custom keybindings + conflict schemas."""

    def __init__(self, initial_custom: list[str] | None = None, conflicts: dict[tuple[str, str], str] | None = None):
        self.data: dict[tuple[str, str], str] = {}
        self.write_log: list[tuple[str, str, str]] = []
        if initial_custom is None:
            self.data[("org.gnome.settings-daemon.plugins.media-keys", "custom-keybindings")] = "@as []"
        else:
            self.data[("org.gnome.settings-daemon.plugins.media-keys", "custom-keybindings")] = (
                "[" + ", ".join(f"'{p}'" for p in initial_custom) + "]" if initial_custom else "@as []"
            )
        if conflicts:
            self.data.update(conflicts)

    def run(self, cmd, **kwargs) -> subprocess.CompletedProcess:
        op = cmd[1]
        schema = cmd[2]
        if op == "get":
            key = cmd[3]
            if (schema, key) in self.data:
                return _cp(self.data[(schema, key)] + "\n")
            return _cp("''\n")
        if op == "list-recursively":
            lines = []
            for (sc, k), v in self.data.items():
                if sc == schema:
                    lines.append(f"{sc} {k} {v}")
            return _cp("\n".join(lines) + ("\n" if lines else ""))
        if op == "set":
            key, val = cmd[3], cmd[4]
            self.data[(schema, key)] = val
            self.write_log.append(("set", schema, key))
            return _cp("")
        if op == "reset":
            key = cmd[3]
            self.data.pop((schema, key), None)
            self.write_log.append(("reset", schema, key))
            return _cp("")
        return _cp("", stderr="unknown op", returncode=1)


class TestGnomeHotkeys(unittest.TestCase):
    def test_setup_idempotent_preserves_custom0_custom1_and_write_order(self) -> None:
        c0 = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
        c1 = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom1/"
        store = _FakeGSettingsStore(
            initial_custom=[c0, c1],
            conflicts={
                (f"{linux_env.GNOME_CUSTOM_KEYBINDING_SCHEMA}:{c0}", "binding"): "'<Super>t'",
                (f"{linux_env.GNOME_CUSTOM_KEYBINDING_SCHEMA}:{c1}", "binding"): "'<Super>e'",
            },
        )
        env = {
            "PATH": "/usr/bin:/bin",
            "AGENT_VOICE_INPUT_HOME": "/home/u/.avi-custom",
            "AGENT_VOICE_INPUT_CONFIG": "/home/u/cfg.toml",
        }
        with mock.patch("agent_voice_input.linux_hotkeys_gnome._resolve_gsettings_bin", return_value="/usr/bin/gsettings"):
            res1 = linux_hotkeys_gnome.setup_gnome_hotkeys(
                binding="<Super><Alt>v",
                cancel_binding="<Super><Alt>x",
                cli_path="/opt/bin/agent-voice-input",
                env=env,
                run_fn=store.run,
            )
            self.assertTrue(res1["ok"], res1)
            self.assertEqual(res1["paths"][:2], [c0, c1])
            self.assertIn(linux_env.AVI_GNOME_TOGGLE_PATH, res1["paths"])
            self.assertIn(linux_env.AVI_GNOME_CANCEL_PATH, res1["paths"])
            self.assertIn("/usr/bin/env", res1["toggle_command"])
            self.assertIn("AGENT_VOICE_INPUT_HOME=/home/u/.avi-custom", res1["toggle_command"])
            self.assertIn("/opt/bin/agent-voice-input toggle --desktop-hotkey", res1["toggle_command"])

            # Child keys MUST be written BEFORE parent custom-keybindings array!
            parent_idx = next(
                i for i, w in enumerate(store.write_log) if w == ("set", linux_env.GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings")
            )
            self.assertGreater(parent_idx, 0)
            self.assertEqual(parent_idx, len(store.write_log) - 1)

            # Second call is 100% idempotent (no duplicate paths, no self-conflict).
            res2 = linux_hotkeys_gnome.setup_gnome_hotkeys(
                binding="<Super><Alt>v",
                cancel_binding="<Super><Alt>x",
                cli_path="/opt/bin/agent-voice-input",
                env=env,
                run_fn=store.run,
            )
            self.assertTrue(res2["ok"], res2)
            self.assertEqual(res2["paths"], res1["paths"])

            # Status reports configured=True, zero conflicts.
            st = linux_hotkeys_gnome.get_gnome_hotkey_status(env=env, run_fn=store.run)
            self.assertTrue(st["ok"])
            self.assertTrue(st["configured"])
            self.assertEqual(st["conflicts"], [])

            # Remove detaches parent array BEFORE resetting child keys and preserves custom0/custom1!
            store.write_log.clear()
            rem = linux_hotkeys_gnome.remove_gnome_hotkeys(env=env, run_fn=store.run)
            self.assertTrue(rem["ok"], rem)
            self.assertEqual(rem["remaining_paths"], [c0, c1])
            self.assertEqual(
                store.write_log[0],
                ("set", linux_env.GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings"),
            )
            self.assertTrue(all(w[0] == "reset" for w in store.write_log[1:]))

    def test_setup_handles_empty_as_list_and_detects_conflicts(self) -> None:
        store = _FakeGSettingsStore(
            initial_custom=None,  # @as []
            conflicts={
                ("org.gnome.desktop.wm.keybindings", "switch-windows"): "['<Alt><Super>v']",
            },
        )
        with mock.patch("agent_voice_input.linux_hotkeys_gnome._resolve_gsettings_bin", return_value="/usr/bin/gsettings"):
            # Normalized conflict (<Super><Alt>v == <Alt><Super>v) refuses write without force.
            res_conf = linux_hotkeys_gnome.setup_gnome_hotkeys(
                binding="<Super><Alt>v",
                cancel_binding="<Super><Alt>x",
                cli_path="/usr/bin/agent-voice-input",
                run_fn=store.run,
            )
            self.assertFalse(res_conf["ok"])
            self.assertEqual(res_conf["error"], "hotkey_conflict")
            self.assertTrue(res_conf["conflicts"])
            self.assertEqual(store.write_log, [])

            # force=True proceeds even with conflict.
            res_force = linux_hotkeys_gnome.setup_gnome_hotkeys(
                binding="<Super><Alt>v",
                cancel_binding="<Super><Alt>x",
                cli_path="/usr/bin/agent-voice-input",
                force=True,
                run_fn=store.run,
            )
            self.assertTrue(res_force["ok"])

    def test_setup_default_bindings_use_f9_and_shift_f9_with_conflict_check(self) -> None:
        store = _FakeGSettingsStore(
            initial_custom=None,
            conflicts={
                ("org.gnome.desktop.wm.keybindings", "switch-panels"): "['<Alt>F6']",
            },
        )
        with mock.patch("agent_voice_input.linux_hotkeys_gnome._resolve_gsettings_bin", return_value="/usr/bin/gsettings"):
            res = linux_hotkeys_gnome.setup_gnome_hotkeys(
                cli_path="/usr/bin/agent-voice-input",
                run_fn=store.run,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["toggle_binding"], "F9")
            self.assertEqual(res["cancel_binding"], "<Shift>F9")
            st = linux_hotkeys_gnome.get_gnome_hotkey_status(run_fn=store.run)
            self.assertTrue(st["ok"])
            self.assertTrue(st["configured"])
            self.assertEqual(st["toggle"]["binding"], "F9")
            self.assertEqual(st["cancel"]["binding"], "<Shift>F9")
            self.assertEqual(st["conflicts"], [])

        store_conf = _FakeGSettingsStore(
            initial_custom=None,
            conflicts={
                ("org.gnome.shell.keybindings", "custom-f9"): "['f9']",
            },
        )
        with mock.patch("agent_voice_input.linux_hotkeys_gnome._resolve_gsettings_bin", return_value="/usr/bin/gsettings"):
            res_c = linux_hotkeys_gnome.setup_gnome_hotkeys(
                cli_path="/usr/bin/agent-voice-input",
                run_fn=store_conf.run,
            )
            self.assertFalse(res_c["ok"])
            self.assertEqual(res_c["error"], "hotkey_conflict")
            self.assertEqual(res_c["conflicts"][0]["slot"], "toggle")


# ---------------------------------------------------------------------------
# 9. Read-only probe_linux_host across 4+ session modes
# ---------------------------------------------------------------------------


class TestProbeLinuxHost(unittest.TestCase):
    def test_probe_linux_host_four_session_modes_strictly_read_only(self) -> None:
        invoked_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            invoked_cmds.append(list(cmd))
            exe = os.path.basename(cmd[0])
            if exe == "pactl":
                if cmd[1:] == ["get-default-source"]:
                    return _cp("alsa_input.pci-0000_00_1f.3.analog-stereo\n")
                if cmd[1:] == ["info"]:
                    return _cp(_PACTL_INFO_PHYS)
                if cmd[1:3] == ["list", "sources"]:
                    return _cp(_PACTL_SOURCES_PHYS_AND_MON)
                return _cp("")
            if exe == "gdbus":
                return _cp("('gnome-shell', 'GNOME', '46', '1.2')\n")
            return _cp("")

        fake_snap = TmuxServerSnapshot(clients=(), panes=())

        with (
            _wayland_env_ctx() as wayland_env,
            mock.patch("agent_voice_input.platform_linux.shutil.which", side_effect=lambda n, **kw: f"/usr/bin/{n}"),
            mock.patch("agent_voice_input.platform_linux.resolve_tmux_bin", return_value="/usr/bin/tmux"),
            mock.patch("agent_voice_input.platform_linux.probe_tmux_snapshot", return_value=fake_snap),
            mock.patch(
                "agent_voice_input.platform_linux.get_gnome_hotkey_status",
                return_value={"ok": True, "configured": True, "conflicts": []},
            ),
            mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run),
        ):
            # 1) Wayland
            w_info = platform_linux.probe_linux_host(Config(), env=wayland_env)
            self.assertEqual(w_info["session_kind"], "wayland")
            self.assertEqual(w_info["delivery_mode"], "wayland_clipboard_only")
            self.assertTrue(w_info["pulse_ok"])
            self.assertTrue(w_info["has_physical_mic"])
            self.assertTrue(w_info["notify_ok"])
            self.assertFalse(w_info["notify_skipped"])

            # 2) X11
            x_info = platform_linux.probe_linux_host(Config(), env=_X11_ENV)
            self.assertEqual(x_info["session_kind"], "x11")
            self.assertEqual(x_info["delivery_mode"], "x11_auto_paste")
            self.assertTrue(x_info["is_desktop"])

            # 3) SSH
            s_info = platform_linux.probe_linux_host(
                Config(), env={"SSH_CONNECTION": "1.2.3.4 22 5.6.7.8 9999"}
            )
            self.assertEqual(s_info["session_kind"], "ssh")
            self.assertFalse(s_info["is_desktop"])
            self.assertTrue(s_info["notify_skipped"])
            self.assertTrue(s_info["hotkey_status"].get("skipped"))

            # 4) Headless
            h_info = platform_linux.probe_linux_host(Config(), env={"PATH": "/usr/bin"})
            self.assertEqual(h_info["session_kind"], "headless")
            self.assertFalse(h_info["is_desktop"])
            self.assertTrue(h_info["notify_skipped"])

            # 5) Inconsistent
            i_info = platform_linux.probe_linux_host(
                Config(), env={"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"}
            )
            self.assertEqual(i_info["session_kind"], "inconsistent")
            self.assertFalse(i_info["is_desktop"])

        # Strictly read-only: NEVER calls wl-copy, xclip, xdotool, or ffmpeg!
        for c in invoked_cmds:
            base = os.path.basename(c[0])
            self.assertNotIn(base, {"wl-copy", "xclip", "xdotool", "ffmpeg"})


# ---------------------------------------------------------------------------
# 10. R1 Cold-Review Regressions (P0-1, P1-1..P1-7, P2-1..P2-5)
# ---------------------------------------------------------------------------


class TestLinuxR1ColdReviewRegressions(unittest.TestCase):
    def test_p0_1_shared_terminal_ambiguous_tty_and_truncated_proc_never_bind_bg_tmux(self) -> None:
        """[P0-1] Multi-tab gnome-terminal-server or truncated /proc scan must never bind background tmux."""
        with tempfile.TemporaryDirectory() as td:
            proc_root = Path(td) / "proc"
            p2000 = proc_root / "2000"
            p2000.mkdir(parents=True)
            real_bin = Path(td) / "gnome-terminal-server"
            real_bin.write_text("", encoding="utf-8")
            (p2000 / "exe").symlink_to(real_bin)
            (p2000 / "stat").write_text("2000 (gnome-terminal-) S 1 2000 2000 0 -1\n", encoding="utf-8")
            # Two tabs: /dev/pts/204 (plain foreground shell) and /dev/pts/205 (background tmux repo A)
            for pid_num, pts_minor in ((2001, 204), (2002, 205)):
                p = proc_root / str(pid_num)
                p.mkdir()
                tty_nr = (136 << 8) | pts_minor
                (p / "stat").write_text(f"{pid_num} (bash) S 2000 {pid_num} {pid_num} {tty_nr} -1\n", encoding="utf-8")

            plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV, proc_root=proc_root)
            try:
                def fake_xprop(args, *, deadline, cap_sec):
                    if "-root" in args:
                        return "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x2a00009\n"
                    return (
                        "_NET_WM_PID(CARDINAL) = 2000\n"
                        'WM_CLASS(STRING) = "gnome-terminal-server", "Gnome-terminal"\n'
                        '_NET_WM_NAME(UTF8_STRING) = "user@ubuntu: ~"\n'
                    )

                with mock.patch.object(plat, "_run_xprop", side_effect=fake_xprop):
                    win = plat.get_foreground_window()
                self.assertEqual(win.tty, "")
                self.assertTrue(win.tty_ambiguous)
                self.assertEqual(win.process, "gnome-terminal-server")

                # Routing skips sync_session even in agent mode when tty_ambiguous and no title hint!
                should_sync_auto, mode_auto = daemon_pipeline._resolve_pipeline_window_routing(
                    win,
                    platform=plat,
                    origin_window=win,
                    window_title_override=None,
                    audio_source="live",
                    explicit_mode="auto",
                )
                self.assertFalse(should_sync_auto)
                self.assertEqual(mode_auto, "general")

                should_sync_agent, mode_agent = daemon_pipeline._resolve_pipeline_window_routing(
                    win,
                    platform=plat,
                    origin_window=win,
                    window_title_override=None,
                    audio_source="live",
                    explicit_mode="agent",
                )
                self.assertFalse(should_sync_agent)
                self.assertEqual(mode_agent, "agent")

                # Truncated /proc scan (expired deadline) with single TTY still marks tty_ambiguous=True.
                p_single = Path(td) / "proc_single"
                (p_single / "3000").mkdir(parents=True)
                (p_single / "3000" / "stat").write_text("3000 (gnome-terminal-) S 1 3000 3000 0 -1\n", encoding="utf-8")
                (p_single / "3001").mkdir()
                (p_single / "3001" / "stat").write_text(f"3001 (bash) S 3000 3001 3001 {(136 << 8) | 7} -1\n", encoding="utf-8")
                _ttys, _pids, truncated = platform_linux._collect_linux_proc_tty_tree(
                    p_single, 3000, deadline=time.monotonic() - 1.0
                )
                self.assertTrue(truncated)

                # Direct SessionTracker guard: allow_unscoped_fallback=False blocks background tmux binding
                # when tty is empty and no title hint matches.
                bg_pane = TmuxPaneInfo(
                    pane_id="%1",
                    session_id="$1",
                    window_id="@1",
                    window_active=True,
                    pane_active=True,
                    pane_tty="/dev/pts/910",
                    socket_path="/tmp/tmux-1000/default",
                    current_path="/repo-a",
                    pane_title="claude",
                )
                bg_client = TmuxClientInfo(
                    session_id="$1",
                    window_id="@1",
                    pane_id="%1",
                    activity=100.0,
                    client_tty="/dev/pts/205",
                    focused=True,
                    socket_path="/tmp/tmux-1000/default",
                )
                tracker = session_ctx.SessionTracker(
                    home_dir=Path(td),
                    env=_X11_ENV,
                    tmux_probe_fn=lambda: TmuxServerSnapshot(clients=(bg_client,), panes=(bg_pane,)),
                )
                with (
                    mock.patch(
                        "agent_voice_input.session_ctx._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch(
                        "agent_voice_input.session_registry._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch("agent_voice_input.session_discovery.ps_proc_info_with_start", return_value=None),
                ):
                    match = tracker.resolve_session(
                        window_title="user@ubuntu: ~",
                        window_tty="",
                        window_pid=2000,
                        window_process="gnome-terminal-server",
                        allow_unscoped_fallback=False,
                    )
                self.assertIsNone(match)
            finally:
                plat.close()

    def test_p1_1_x11_terminal_same_xid_tab_title_drift_vs_spinner_vs_empty_title(self) -> None:
        """[P1-1 / L1 / L2] Same-XID terminal tab/empty drift -> focus_changed; spinner/token match & untitled origin -> auto-paste."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        try:
            self.assertFalse(hasattr(platform_linux, "_X11_SPINNER_PREFIX_RE"))
            self.assertTrue(
                platform_linux._x11_terminal_title_drifted("[claude:repo-a] ~/a", "[claude:repo-b] ~/b")
            )
            self.assertFalse(
                platform_linux._x11_terminal_title_drifted("⠋ Claude Code", "⠙ Claude Code")
            )
            self.assertFalse(platform_linux._x11_terminal_title_drifted("", "anything"))
            # L1 fail-closed: titled origin becoming empty/timeout must drift
            self.assertTrue(platform_linux._x11_terminal_title_drifted("anything", ""))
            # L2 token priority: same [#token] ignores status changes; mismatch/loss drifts
            self.assertFalse(
                platform_linux._x11_terminal_title_drifted(
                    "claude · ~/a [#a1b2c3d4]", "claude · ~/a · thinking [#a1b2c3d4]"
                )
            )
            self.assertTrue(
                platform_linux._x11_terminal_title_drifted(
                    "claude · ~/a [#a1b2c3d4]", "claude · ~/a [#deadbeef]"
                )
            )
            self.assertTrue(
                platform_linux._x11_terminal_title_drifted("claude · ~/a [#a1b2c3d4]", "claude · ~/a")
            )
            self.assertTrue(
                platform_linux._x11_terminal_title_drifted("claude · ~/a", "claude · ~/a [#a1b2c3d4]")
            )

            # 1) Tab A -> Tab B on same XID: refuses xdotool key, copies persistently as focus_changed.
            orig_win = ForegroundWindow(
                hwnd=0x2A00010, process="gnome-terminal-server", title="[claude:repo-a] ~/a"
            )
            xdotool_calls: list[list[str]] = []
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x2A00010),
                mock.patch.object(plat, "_query_x11_window_title", return_value="[claude:repo-b] ~/b"),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_write_persistent_clipboard", return_value=True) as m_persist,
                mock.patch.object(plat, "beep"),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: (xdotool_calls.append(list(cmd)), _cp())[1],
                ),
            ):
                out_drift = plat.deliver_text("hello", seq_id=1, origin_window=orig_win)
            self.assertFalse(out_drift.pasted)
            self.assertTrue(out_drift.clipboard)
            self.assertEqual(out_drift.reason, "focus_changed")
            self.assertEqual(m_persist.call_count, 1)
            self.assertEqual(xdotool_calls, [])

            # 2) Same tab with TUI spinner prefix change -> auto-paste succeeds!
            orig_spin = ForegroundWindow(
                hwnd=0x2A00010, process="gnome-terminal-server", title="⠋ Claude Code"
            )
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x2A00010),
                mock.patch.object(plat, "_query_x11_window_title", return_value="⠙ Claude Code"),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", return_value=b"hello"),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: (xdotool_calls.append(list(cmd)), _cp())[1],
                ),
            ):
                out_spin = plat.deliver_text("hello", seq_id=2, origin_window=orig_spin)
            self.assertTrue(out_spin.pasted)
            self.assertTrue(any("ctrl+shift+v" in c for c in xdotool_calls))

            # 2b) Same X11 terminal title with leading/trailing NBSP or ideographic space must auto-paste (no false focus_changed)
            for edge_title in ("proj\u00a0", "\u3000proj"):
                xdotool_calls.clear()
                orig_edge = ForegroundWindow(
                    hwnd=0x2A00010, process="gnome-terminal-server", title=edge_title
                )
                with (
                    mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                    mock.patch.object(plat, "_query_x11_active_xid", return_value=0x2A00010),
                    mock.patch.object(plat, "_query_x11_window_title", return_value=edge_title),
                    mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                    mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                    mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                    mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", return_value=b"hello"),
                    mock.patch(
                        "agent_voice_input.platform_linux.subprocess.run",
                        side_effect=lambda cmd, **kw: (xdotool_calls.append(list(cmd)), _cp())[1],
                    ),
                ):
                    out_edge = plat.deliver_text("hello", seq_id=21, origin_window=orig_edge)
                self.assertTrue(out_edge.pasted, msg=f"{edge_title!r} -> {out_edge}")
                self.assertTrue(any("ctrl+shift+v" in c for c in xdotool_calls))

            # 3) Plain X11 terminal with empty OSC title -> auto-paste succeeds without false drift!
            xdotool_calls.clear()
            orig_empty = ForegroundWindow(hwnd=0x2A00010, process="gnome-terminal-server", title="")
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x2A00010),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", return_value=b"hello"),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: (xdotool_calls.append(list(cmd)), _cp())[1],
                ),
            ):
                out_empty = plat.deliver_text("hello", seq_id=3, origin_window=orig_empty)
            self.assertTrue(out_empty.pasted)

            # 4) L1 fail-closed: titled X11 terminal whose title becomes empty (or pure spinner) -> focus_changed!
            for degraded_title in ("", "⠙"):
                xdotool_calls.clear()
                orig_titled = ForegroundWindow(
                    hwnd=0x2A00010, process="gnome-terminal-server", title="⠋ Claude Code"
                )
                with (
                    mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                    mock.patch.object(plat, "_query_x11_active_xid", return_value=0x2A00010),
                    mock.patch.object(plat, "_query_x11_window_title", return_value=degraded_title),
                    mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                    mock.patch.object(plat, "_write_persistent_clipboard", return_value=True) as m_p,
                    mock.patch.object(plat, "beep"),
                    mock.patch(
                        "agent_voice_input.platform_linux.subprocess.run",
                        side_effect=lambda cmd, **kw: (xdotool_calls.append(list(cmd)), _cp())[1],
                    ),
                ):
                    out_deg = plat.deliver_text("hello", seq_id=4, origin_window=orig_titled)
                self.assertFalse(out_deg.pasted, msg=repr(degraded_title))
                self.assertTrue(out_deg.clipboard)
                self.assertEqual(out_deg.reason, "focus_changed")
                self.assertEqual(m_p.call_count, 1)
                self.assertEqual(xdotool_calls, [])

            # 5) L2 token priority: same [#token] with changed status text -> auto-paste succeeds!
            xdotool_calls.clear()
            orig_tok = ForegroundWindow(
                hwnd=0x2A00010, process="gnome-terminal-server", title="claude · ~/repo [#a1b2c3d4]"
            )
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x2A00010),
                mock.patch.object(
                    plat, "_query_x11_window_title", return_value="claude · ~/repo · running [#a1b2c3d4]"
                ),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", return_value=b"hello"),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: (xdotool_calls.append(list(cmd)), _cp())[1],
                ),
            ):
                out_tok = plat.deliver_text("hello", seq_id=5, origin_window=orig_tok)
            self.assertTrue(out_tok.pasted)

            # 6) M1 regression: bare UUID inside POSIX/Windows path segments must NOT bypass cross-tab title check
            path_uid = "12345678-1111-4222-8333-444444444444"
            for orig_t, cur_t in (
                (f"[1/2] dev@box:/mnt/{path_uid}", f"[2/2] root@box:/mnt/{path_uid}"),
                (rf"[1/2] dev@win:C:\mnt\{path_uid}", rf"[2/2] root@win:C:\mnt\{path_uid}"),
            ):
                self.assertTrue(platform_linux._x11_terminal_title_drifted(orig_t, cur_t), msg=(orig_t, cur_t))
                xdotool_calls.clear()
                orig_path_win = ForegroundWindow(
                    hwnd=0x2A00010, process="gnome-terminal-server", title=orig_t
                )
                with (
                    mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                    mock.patch.object(plat, "_query_x11_active_xid", return_value=0x2A00010),
                    mock.patch.object(plat, "_query_x11_window_title", return_value=cur_t),
                    mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                    mock.patch.object(plat, "_write_persistent_clipboard", return_value=True) as m_path_p,
                    mock.patch.object(plat, "beep"),
                    mock.patch(
                        "agent_voice_input.platform_linux.subprocess.run",
                        side_effect=lambda cmd, **kw: (xdotool_calls.append(list(cmd)), _cp())[1],
                    ),
                ):
                    out_path_drift = plat.deliver_text("hello", seq_id=6, origin_window=orig_path_win)
                self.assertFalse(out_path_drift.pasted, msg=(orig_t, cur_t))
                self.assertTrue(out_path_drift.clipboard)
                self.assertEqual(out_path_drift.reason, "focus_changed")
                self.assertEqual(m_path_p.call_count, 1)
                self.assertEqual(xdotool_calls, [])

            # 7) Standalone Codex thread-id (not adjacent to / or \) still allows dynamic status updates
            xdotool_calls.clear()
            codex_uid = "0196abcd-1111-4222-8333-444444444444"
            orig_codex = ForegroundWindow(
                hwnd=0x2A00010, process="gnome-terminal-server", title=f"codex {codex_uid} thinking"
            )
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x2A00010),
                mock.patch.object(plat, "_query_x11_window_title", return_value=f"{codex_uid} - codex done"),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes", return_value=b"hello"),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: (xdotool_calls.append(list(cmd)), _cp())[1],
                ),
            ):
                out_codex = plat.deliver_text("hello", seq_id=7, origin_window=orig_codex)
            self.assertTrue(out_codex.pasted)
        finally:
            plat.close()

    def test_p1_2_failed_explicit_tmux_binding_never_recaptures_foreground_window(self) -> None:
        """[P1-2] Failed explicit tmux trigger preserves origin_drifted=True and never calls get_foreground_window."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        try:
            drifted = plat.resolve_tmux_trigger(tmux_socket="/nonexistent/tmux.sock", tmux_pane="%99")
            self.assertTrue(drifted.origin_drifted)
            with mock.patch.object(
                plat, "get_foreground_window", side_effect=AssertionError("MUST NOT re-probe foreground")
            ):
                resolved = plat.resolve_foreground_window(drifted)
            self.assertTrue(resolved.origin_drifted)
            probe = daemon_pipeline._OriginWindowProbe(plat, drifted, seq_id=1)
            with mock.patch.object(
                plat, "get_foreground_window", side_effect=AssertionError("MUST NOT re-probe foreground")
            ):
                res2 = probe.resolve(0.5)
            self.assertTrue(res2.origin_drifted)
        finally:
            plat.close()

    def test_p1_3_real_control_sock_cancel_aborts_blocking_startup_and_next_round_recovers(self) -> None:
        """[P1-3] Real control.sock toggle+cancel interrupts blocking first-frame startup <500ms; next toggle works."""
        from agent_voice_input.ffmpeg_recorder import FfmpegWavRecorder

        with tempfile.TemporaryDirectory(prefix="avi-p13-") as td:
            rt = Path(td)
            fake_block = rt / "fake_block.py"
            fake_block.write_text("import time\ntime.sleep(10.0)\n", encoding="utf-8")
            os.chmod(fake_block, 0o700)

            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            plat = platform_linux.LinuxPlatform(cfg, env=_WAYLAND_ENV)
            started_evt = threading.Event()
            mode_box = {"blocking": True}

            waiting_startup_p13 = threading.Event()

            class _ObservedBlockRec(FfmpegWavRecorder):
                def __setattr__(self, name: str, value: object) -> None:
                    if name == "_startup_evt" and isinstance(value, threading.Event):
                        orig_wait = value.wait

                        def _spy_wait(timeout: float | None = None) -> bool:
                            waiting_startup_p13.set()
                            return orig_wait(timeout)

                        value.wait = _spy_wait  # type: ignore[method-assign]
                    super().__setattr__(name, value)

                def start(self, *args, **kwargs):
                    started_evt.set()
                    return super().start(*args, **kwargs)

            def _make_rec():
                if mode_box["blocking"]:
                    return _ObservedBlockRec(cmd_factory=lambda fmt, dev: [sys.executable, str(fake_block)])
                return _DummyRecorder()

            d = daemon_mod.VoiceInputDaemon(
                cfg, platform=plat, runtime_dir=rt, env={**plat.env, "GROQ_API_KEY": "gsk_test"}
            )
            d.hud = lambda *a, **kw: None  # type: ignore[method-assign]
            try:
                with (
                    mock.patch.object(plat, "_new_recorder", side_effect=_make_rec),
                    mock.patch.object(
                        plat,
                        "_resolve_effective_audio_source",
                        return_value=("alsa_input.mic", False, True),
                    ),
                ):
                    srv_th = threading.Thread(target=d.serve_forever, daemon=True)
                    srv_th.start()
                    _wait_control_sock_ready(rt)
                    try:
                        toggle_box: dict = {}

                        def _send_toggle() -> None:
                            toggle_box["resp"] = control_ipc.send_control_command(
                                rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0
                            )

                        th = threading.Thread(target=_send_toggle, daemon=True)
                        th.start()
                        self.assertTrue(started_evt.wait(timeout=3.0), "blocking recorder never started")
                        self.assertTrue(
                            waiting_startup_p13.wait(timeout=3.0),
                            "blocking recorder did not enter _startup_evt.wait() after registering _proc",
                        )

                        t0 = time.monotonic()
                        cancel_resp = control_ipc.send_control_command(
                            rt, {"cmd": "cancel", "silent_hud": True}, timeout_sec=2.0
                        )
                        th.join(timeout=2.0)
                        elapsed = time.monotonic() - t0

                        self.assertFalse(th.is_alive(), "toggle stayed stuck on control.sock!")
                        self.assertLess(elapsed, 1.2, f"control.sock cancel took {elapsed:.3f}s")
                        self.assertTrue(cancel_resp.get("ok"), f"unexpected cancel resp: {cancel_resp}")
                        self.assertEqual(cancel_resp.get("cancelled_recording"), 1)
                        self.assertFalse(plat.is_recording)

                        # Next round over control.sock must succeed cleanly!
                        mode_box["blocking"] = False
                        next_resp = control_ipc.send_control_command(
                            rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=2.0
                        )
                        self.assertTrue(next_resp.get("ok"), f"next toggle failed: {next_resp}")
                        self.assertEqual(next_resp.get("state"), "recording")
                        self.assertTrue(plat.is_recording)
                        # Cleanly cancel second round before teardown.
                        c2 = control_ipc.send_control_command(
                            rt, {"cmd": "cancel", "silent_hud": True}, timeout_sec=2.0
                        )
                        self.assertTrue(c2.get("ok"))
                    finally:
                        d._stop_evt.set()
                        srv_th.join(timeout=2.0)
            finally:
                plat.close()

    def test_p1_4_clipboard_write_times_out_when_child_ignores_large_stdin(self) -> None:
        """[P1-4] Large payload (> pipe buffer) to a child that never reads stdin must time out cleanly."""
        with tempfile.TemporaryDirectory() as td:
            sleeper = Path(td) / "ignore_stdin.py"
            sleeper.write_text("import time\ntime.sleep(10.0)\n", encoding="utf-8")
            big_payload = b"X" * (512 * 1024)
            t0 = time.monotonic()
            ok = platform_linux._write_clipboard_fork_safe(
                [sys.executable, str(sleeper)],
                big_payload,
                env=os.environ,
                timeout_sec=0.2,
            )
            elapsed = time.monotonic() - t0
            self.assertFalse(ok)
            self.assertLess(elapsed, 1.0, f"clipboard write blocked for {elapsed:.3f}s")

    def test_p1_6_x11_commit_gate_precedes_clipboard_write(self) -> None:
        """[P1-6] Winning cancel writes 0 times; winning commit never reports cancelled."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        orig_win = ForegroundWindow(hwnd=0x2A00020, process="gedit", title="notes.txt")
        try:
            # Case 1: before_commit returns False (cancel won) -> clipboard write NEVER called.
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x2A00020),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True) as m_write,
            ):
                out_c = plat.deliver_text(
                    "secret voice",
                    seq_id=10,
                    origin_window=orig_win,
                    before_commit=lambda: False,
                )
            self.assertEqual(out_c.reason, "cancelled")
            self.assertFalse(out_c.pasted)
            self.assertFalse(out_c.clipboard)
            self.assertEqual(m_write.call_count, 0)

            # Case 2: before_commit returns True -> even if cancel arrives right after, never returns cancelled.
            cancel_flag = {"c": False}

            def _commit_then_late_cancel() -> bool:
                cancel_flag["c"] = True
                return True

            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", side_effect=[0x2A00020, 0x9999999]),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True) as m_write2,
                mock.patch.object(
                    platform_linux,
                    "_read_x11_clipboard_bytes",
                    return_value=b"committed voice",
                ),
                mock.patch.object(plat, "beep"),
            ):
                out_ok = plat.deliver_text(
                    "committed voice",
                    seq_id=11,
                    origin_window=orig_win,
                    is_cancelled=lambda: cancel_flag["c"],
                    before_commit=_commit_then_late_cancel,
                )
            self.assertGreaterEqual(m_write2.call_count, 1)
            self.assertNotEqual(out_ok.reason, "cancelled")
            self.assertTrue(out_ok.clipboard)
        finally:
            plat.close()

    def test_p1_7_is_local_x11_socket_reachable_live_vs_stale_vs_missing(self) -> None:
        """[P1-7] Real AF_UNIX socket reachability distinguishes listening server from stale socket file."""
        with tempfile.TemporaryDirectory(prefix="avi-p17-") as td:
            live_sock = Path(td) / "X77"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(str(live_sock))
                srv.listen(1)
                self.assertTrue(platform_linux._is_local_x11_socket_reachable(str(live_sock)))
            finally:
                srv.close()
            # Socket file still exists on disk but server is closed -> stale -> False!
            self.assertTrue(live_sock.exists())
            self.assertFalse(platform_linux._is_local_x11_socket_reachable(str(live_sock)))
            # Regular file -> False; missing path -> False.
            reg = Path(td) / "plain"
            reg.write_text("x", encoding="utf-8")
            self.assertFalse(platform_linux._is_local_x11_socket_reachable(str(reg)))
            self.assertFalse(platform_linux._is_local_x11_socket_reachable(str(Path(td) / "missing")))
            self.assertFalse(platform_linux._is_local_x11_socket_reachable(""))

    def test_p2_1_early_unexpected_exit_during_start_fires_lost_callback(self) -> None:
        """[P2-1] EOF/exit callback firing before rec.start() returns must still notify daemon."""
        lost_evt = threading.Event()
        lost_ids: list[int | None] = []

        def _on_lost(seq_id=None):
            lost_ids.append(seq_id)
            lost_evt.set()

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        plat.set_recorder_lost_callback(_on_lost)
        rec = _DummyRecorder(start_hook=lambda _r, kw: kw["on_unexpected_exit"]())
        try:
            with (
                tempfile.TemporaryDirectory() as td,
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_new_recorder", return_value=rec),
                mock.patch.object(
                    plat, "_resolve_effective_audio_source", return_value=("alsa_input.mic", False, True)
                ),
            ):
                plat.start_recording(Path(td), seq_id=77)
                self.assertFalse(plat.is_recording)
                self.assertTrue(plat._last_stop_recorder_lost)
                self.assertTrue(lost_evt.wait(timeout=3.0), "early unexpected exit callback never fired")
                self.assertEqual(lost_ids, [77])
        finally:
            plat.close()

    def test_p2_2_hud_close_closes_in_flight_notify_id(self) -> None:
        """[P2-2] Notification whose gdbus Notify finishes during close() must still receive CloseNotification."""
        notify_entered = threading.Event()
        release_notify = threading.Event()
        closed_ids: list[int] = []

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)

        def fake_notify(*, replaces_id, summary, expire_ms, body="", timeout_sec=0.5):
            notify_entered.set()
            release_notify.wait(timeout=2.0)
            return True, 321

        def fake_close(nid, *, timeout_sec):
            closed_ids.append(nid)
            return True

        with (
            mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=fake_close),
        ):
            plat.hud("recording")
            self.assertTrue(notify_entered.wait(timeout=3.0))

            def _release_soon() -> None:
                with plat._hud_cv:
                    plat._hud_cv.wait_for(lambda: plat._hud_stop, timeout=3.0)
                release_notify.set()

            th = threading.Thread(target=_release_soon, daemon=True)
            th.start()
            plat.close()
            th.join(timeout=2.0)
        self.assertIn(321, closed_ids)

    def test_p2_3_unknown_x11_modifier_state_downgrades_to_persistent_clipboard(self) -> None:
        """[P2-3] _is_x11_modifier_held() returning None conservatively downgrades to persistent clipboard."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        orig_win = ForegroundWindow(hwnd=0x2A00030, process="gedit", title="doc.txt")
        try:
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x2A00030),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=None),
                mock.patch.object(plat, "_write_persistent_clipboard", return_value=True) as m_persist,
                mock.patch.object(plat, "beep"),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=AssertionError("MUST NOT invoke xdotool when modifier state is unknown"),
                ),
            ):
                out = plat.deliver_text("hello", seq_id=20, origin_window=orig_win)
            self.assertFalse(out.pasted)
            self.assertTrue(out.clipboard)
            self.assertEqual(out.reason, "hotkey_held")
            self.assertEqual(m_persist.call_count, 1)
        finally:
            plat.close()

    def test_p2_4_read_x11_clipboard_aborts_streaming_oversized_payload_early(self) -> None:
        """[P2-4] Streaming xclip stdout exceeding max_bytes terminates early without buffering full output."""
        with tempfile.TemporaryDirectory() as td:
            fake_xclip = Path(td) / "xclip"
            fake_xclip.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "chunk = b'A' * 65536\n"
                "for _ in range(64):\n"
                "    try:\n"
                "        sys.stdout.buffer.write(chunk)\n"
                "        sys.stdout.buffer.flush()\n"
                "    except BrokenPipeError:\n"
                "        break\n",
                encoding="utf-8",
            )
            fake_xclip.chmod(0o755)
            data = platform_linux._read_x11_clipboard_bytes(
                str(fake_xclip),
                target="image/png",
                env=os.environ,
                timeout_sec=1.0,
                max_bytes=4096,
            )
            self.assertIsNone(data)

    def test_p2_5_audio_probe_failure_and_empty_sources_use_short_error_cooldown(self) -> None:
        """[P2-5] Failed or monitor-only pulse probe recovers synchronously after short error TTL (2s)."""
        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        try:
            # Seed a failed probe cache entry aged 3.0s (> 2.0s error TTL, << 30.0s healthy TTL).
            now = time.monotonic()
            plat._source_cache_ts = now - 3.0
            plat._source_cache_pactl_ok = False
            plat._source_cache_default = ""
            plat._source_cache_sources = ()
            plat._source_cache_error = "daemon_starting"

            healthy_tuple = (
                True,
                "alsa_input.usb_mic",
                (platform_linux.PulseSourceInfo(name="alsa_input.usb_mic", is_monitor=False),),
                "",
            )
            with mock.patch.object(plat, "_probe_pulse_sources_sync", return_value=healthy_tuple) as m_sync:
                res = plat._get_cached_or_probe_sources()
            self.assertEqual(m_sync.call_count, 1)
            self.assertTrue(res[0])
            self.assertEqual(res[1], "alsa_input.usb_mic")

            # Seed a healthy probe cache aged 5.0s (< 30.0s healthy TTL) -> returns cache without re-probing.
            plat._source_cache_ts = time.monotonic() - 5.0
            plat._source_cache_pactl_ok = True
            plat._source_cache_default = "alsa_input.usb_mic"
            plat._source_cache_sources = healthy_tuple[2]
            plat._source_cache_error = ""
            with mock.patch.object(plat, "_probe_pulse_sources_sync") as m_sync2:
                res2 = plat._get_cached_or_probe_sources()
            self.assertEqual(m_sync2.call_count, 0)
            self.assertEqual(res2[1], "alsa_input.usb_mic")
        finally:
            plat.close()


class TestLinuxR2ColdReviewRegressions(unittest.TestCase):
    def test_p0_r2_1_stale_title_hint_in_shared_terminal_never_probes_bg_ssh(self) -> None:
        """[P0-R2-1] Stale [#id] in shared-PID terminal must never leak to background SSH or remote prefetch."""
        from agent_voice_input.asr_providers import AsrResult
        from agent_voice_input.audio_proc import AudioGateResult
        from agent_voice_input.config import RemoteConfig, RemoteHostConfig
        from agent_voice_input.refiner_core import RefinerResult

        with tempfile.TemporaryDirectory(prefix="avi-p0r21-") as td:
            root = Path(td)
            proc_root = root / "proc"
            # Shared gnome-terminal-server (PID 2000) with two tabs:
            # - Tab 1 (PID 2001): foreground local shell with stale title hint [#deadbeef]
            # - Tab 2 (PID 2002): background direct `ssh prod-box` (descendant of PID 2000)
            # - Tab 3 (PID 2003): background tmux client attached to pane running `ssh prod-box`
            (proc_root / "2000").mkdir(parents=True)
            (proc_root / "2000" / "stat").write_text("2000 (gnome-terminal-) S 1 2000 2000 0 -1\n", encoding="utf-8")
            (proc_root / "2001").mkdir()
            (proc_root / "2001" / "stat").write_text(f"2001 (bash) S 2000 2001 2001 {(136 << 8) | 204} 2001\n", encoding="utf-8")
            (proc_root / "2002").mkdir()
            (proc_root / "2002" / "stat").write_text(f"2002 (ssh) S 2000 2002 2002 {(136 << 8) | 205} 2002\n", encoding="utf-8")
            (proc_root / "2002" / "cmdline").write_bytes(b"ssh\x00prod-box\x00")
            (proc_root / "2003").mkdir()
            (proc_root / "2003" / "stat").write_text(f"2003 (tmux) S 2000 2003 2003 {(136 << 8) | 206} 2003\n", encoding="utf-8")
            (proc_root / "2004").mkdir()
            (proc_root / "2004" / "stat").write_text(f"2004 (ssh) S 2003 2004 2004 {(136 << 8) | 207} 2004\n", encoding="utf-8")
            (proc_root / "2004" / "cmdline").write_bytes(b"ssh\x00prod-box\x00")

            bg_pane = TmuxPaneInfo(
                pane_id="%9",
                session_id="$1",
                window_id="@1",
                pane_tty="/dev/pts/207",
                pane_pid=2004,
                current_path=str(root),
                pane_title="[user@prod-box] /srv/secret-remote-repo",
                pane_active=True,
                window_active=True,
                socket_path="/tmp/tmux-1000/default",
            )
            bg_client = TmuxClientInfo(
                session_id="$1",
                window_id="@1",
                pane_id="%9",
                activity=100.0,
                client_tty="/dev/pts/206",
                client_pid=2003,
                focused=True,
                socket_path="/tmp/tmux-1000/default",
            )
            rcfg = RemoteConfig(
                hosts=(RemoteHostConfig(name="prod-box", ssh_target="prod-box"),),
            )
            probe_calls: list[dict] = []

            class _SpyRemoteMgr:
                def start_prefetch(self, *a, **kw):
                    probe_calls.append({"kind": "prefetch", "args": a, "kw": kw})
                    return True

                def probe_sync(self, *a, **kw):
                    probe_calls.append({"kind": "sync", "args": a, "kw": kw})
                    return {"ok": True}

                def close(self) -> None:
                    pass

            # 1) Direct descendant SSH + background tmux SSH both blocked when allow_unscoped_fallback=False
            for snap in (
                TmuxServerSnapshot(clients=(), panes=()),
                TmuxServerSnapshot(clients=(bg_client,), panes=(bg_pane,)),
            ):
                tracker = session_ctx.SessionTracker(
                    home_dir=root,
                    runtime_dir=root / "rt",
                    proc_root=proc_root,
                    env=_X11_ENV,
                    remote_cfg=rcfg,
                    tmux_probe_fn=lambda s=snap: s,
                )
                tracker.remote_manager = _SpyRemoteMgr()  # type: ignore[assignment]
                with (
                    mock.patch(
                        "agent_voice_input.session_ctx._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch(
                        "agent_voice_input.session_registry._list_tty_processes_detailed",
                        return_value=(set(), [], False, {}, {}, []),
                    ),
                    mock.patch("agent_voice_input.session_discovery.ps_proc_info_with_start", return_value=None),
                ):
                    match = tracker.resolve_session(
                        window_title="[claude:stale] ~/local [#deadbeef]",
                        window_tty="",
                        window_pid=2000,
                        window_process="gnome-terminal-server",
                        allow_unscoped_fallback=False,
                    )
                self.assertIsNone(match, f"stale [#id] leaked background SSH: {match!r}")
                self.assertFalse(tracker.last_sync_remote_vetoed)

                pref_ok = tracker.prefetch_remote_session(
                    "[claude:stale] ~/local [#deadbeef]",
                    window_tty="",
                    window_pid=2000,
                    window_process="gnome-terminal-server",
                    seq_id=1,
                    allow_unscoped_fallback=False,
                )
                self.assertFalse(pref_ok)
                self.assertEqual(probe_calls, [])

            # 2) Daemon remote prefetch passes allow_unscoped_fallback=False for tty_ambiguous windows
            cfg = Config()
            cfg.remote = rcfg
            plat = platform_linux.LinuxPlatform(cfg, env=_X11_ENV)
            try:
                d = daemon_mod.VoiceInputDaemon(
                    cfg, platform=plat, runtime_dir=root / "rt", env={**_X11_ENV, "GROQ_API_KEY": "gsk_test"}
                )
                recorded_pref_kw: list[dict] = []
                pref_called_evt = threading.Event()

                def _spy_prefetch(title, **kw):
                    recorded_pref_kw.append({"title": title, **kw})
                    pref_called_evt.set()
                    return False

                d.tracker.prefetch_remote_session = _spy_prefetch  # type: ignore[method-assign]
                ambig_win = ForegroundWindow(
                    hwnd=0x2A00009,
                    pid=2000,
                    process="gnome-terminal-server",
                    title="[claude:stale] ~/local [#deadbeef]",
                    tty="",
                    tty_ambiguous=True,
                )
                d._recording_seq_id = 7
                d._maybe_prefetch_remote(ambig_win, seq_id=7)
                self.assertTrue(pref_called_evt.wait(timeout=2.0), "_maybe_prefetch_remote did not invoke prefetch")
                self.assertEqual(len(recorded_pref_kw), 1)
                self.assertIs(recorded_pref_kw[0].get("allow_unscoped_fallback"), False)

                # 3) Full run_pipeline_once with stale [#id] + background SSH fires NO remote probe
                #    and passes session=None to the refiner.
                tracker_full = session_ctx.SessionTracker(
                    home_dir=root,
                    runtime_dir=root / "rt",
                    proc_root=proc_root,
                    env=_X11_ENV,
                    remote_cfg=rcfg,
                    tmux_probe_fn=lambda: TmuxServerSnapshot(clients=(bg_client,), panes=(bg_pane,)),
                )
                tracker_full.remote_manager = _SpyRemoteMgr()  # type: ignore[assignment]
                refine_calls: list[dict] = []

                class _FakeAsr:
                    def transcribe(self, *_a, **_kw):
                        return AsrResult(text="check status", provider="groq", model="whisper", latency_ms=5)

                class _FakeRefiner:
                    def refine(self, raw_text, *, session=None, mode="agent", vocabulary_hints="", **_kw):
                        refine_calls.append({"session": session, "mode": mode, "hints": vocabulary_hints})
                        return RefinerResult(text="check status", provider="openai", model="gpt-5-mini", latency_ms=5)

                import io as _io
                import wave as _wave

                wbuf = _io.BytesIO()
                with _wave.open(wbuf, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(16000)
                    wf.writeframes(b"\x01\x00" * 1600)
                valid_wav = wbuf.getvalue()
                fake_gate = AudioGateResult(
                    passed=True,
                    reason="ok",
                    wav_bytes=valid_wav,
                    duration_sec=1.0,
                    voiced_sec=0.8,
                    rms_dbfs=-20.0,
                    gain_db=0.0,
                )
                with mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=fake_gate):
                    daemon_pipeline.run_pipeline_once(
                        valid_wav,
                        cfg=cfg,
                        env=_X11_ENV,
                        platform=plat,
                        asr_provider=_FakeAsr(),
                        refiner=_FakeRefiner(),
                        tracker=tracker_full,
                        origin_window=ambig_win,
                        audio_source="live",
                        dry_run=True,
                    )
                self.assertEqual(probe_calls, [], f"remote probe fired unexpectedly: {probe_calls}")
                self.assertEqual(len(refine_calls), 1)
                self.assertIsNone(refine_calls[0]["session"])
                self.assertNotIn("secret-remote-repo", str(refine_calls[0]["hints"]))
            finally:
                d.tracker.close()
                plat.close()

    def test_p1_r2_1_ipc_cancel_preserves_fifo_and_queue_full_has_no_side_effect(self) -> None:
        """[P1-R2-1] Queued toggle ahead of cancel preserves FIFO; full queue has zero abort side effect; targeted seq cancel preserves newer recording."""
        with tempfile.TemporaryDirectory(prefix="avi-p1r21-") as td:
            rt = Path(td)
            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            plat = platform_linux.LinuxPlatform(cfg, env=_WAYLAND_ENV)

            # Part A: toggle A blocks in startup; toggle B is queued ahead of cancel -> cancel MUST NOT pre-abort A.
            a_entered = threading.Event()
            release_a = threading.Event()
            seen_cancel_tokens: list[object] = []
            start_seqs: list[int] = []

            def _fake_start(runtime_dir, *, loopback=False, seq_id=None, cancel_token=None):
                start_seqs.append(int(seq_id or 0))
                seen_cancel_tokens.append(cancel_token)
                if seq_id == 1:
                    a_entered.set()
                    release_a.wait(timeout=3.0)
                    if cancel_token is not None and cancel_token.is_cancelled():
                        raise MicrophoneUnavailableError(
                            "recording startup cancelled", reason_code="cancelled", hud_state="cancelled"
                        )
                plat._is_recording = True

            def _fake_stop():
                plat._is_recording = False
                return b"", "test"

            def _fake_cancel():
                plat._is_recording = False

            d = daemon_mod.VoiceInputDaemon(
                cfg, platform=plat, runtime_dir=rt, env={**plat.env, "GROQ_API_KEY": "gsk_test"}
            )
            d.hud = lambda *a, **kw: None  # type: ignore[method-assign]
            try:
                with (
                    mock.patch.object(plat, "start_recording", side_effect=_fake_start),
                    mock.patch.object(plat, "stop_recording", side_effect=_fake_stop),
                    mock.patch.object(plat, "cancel_recording", side_effect=_fake_cancel),
                    mock.patch.object(d, "_enqueue_utterance_locked", side_effect=lambda _t: None),
                ):
                    srv_th = threading.Thread(target=d.serve_forever, daemon=True)
                    srv_th.start()
                    _wait_control_sock_ready(rt)
                    try:
                        res_a: dict = {}
                        res_b: dict = {}
                        res_c: dict = {}

                        th_a = threading.Thread(
                            target=lambda: res_a.update(
                                control_ipc.send_control_command(rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0)
                            ),
                            daemon=True,
                        )
                        th_a.start()
                        self.assertTrue(a_entered.wait(timeout=2.0))

                        # Queue toggle B while A is still blocked in startup.
                        th_b = threading.Thread(
                            target=lambda: res_b.update(
                                control_ipc.send_control_command(rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0)
                            ),
                            daemon=True,
                        )
                        th_b.start()
                        wait_q = time.monotonic() + 2.0
                        while time.monotonic() < wait_q:
                            with d._capture_cv:
                                if len(d._capture_q) >= 1:
                                    break
                            time.sleep(0.01)
                        with d._capture_cv:
                            self.assertEqual(len(d._capture_q), 1)

                        # Now send cancel behind toggle B -> MUST NOT pre-abort A!
                        th_c = threading.Thread(
                            target=lambda: res_c.update(
                                control_ipc.send_control_command(rt, {"cmd": "cancel", "silent_hud": True}, timeout_sec=5.0)
                            ),
                            daemon=True,
                        )
                        th_c.start()
                        wait_q2 = time.monotonic() + 2.0
                        while time.monotonic() < wait_q2:
                            with d._capture_cv:
                                if len(d._capture_q) >= 2:
                                    break
                            time.sleep(0.01)
                        self.assertEqual(len(seen_cancel_tokens), 1)
                        self.assertFalse(
                            seen_cancel_tokens[0].is_cancelled(),  # type: ignore[union-attr]
                            "cancel ahead-aborted A despite queued toggle B!",
                        )

                        # Release A cleanly -> A starts (seq=1), toggle B stops A (seq=1), cancel sees no second recording!
                        release_a.set()
                        th_a.join(timeout=3.0)
                        th_b.join(timeout=3.0)
                        th_c.join(timeout=3.0)
                        self.assertEqual(start_seqs, [1], f"unexpected recording starts: {start_seqs}")
                        self.assertTrue(res_a.get("ok"), f"res_a={res_a}")
                        self.assertEqual(res_a.get("state"), "recording")
                        self.assertTrue(res_b.get("ok"), f"res_b={res_b}")
                        self.assertEqual(res_b.get("seq_id"), 1)
                        self.assertTrue(res_c.get("ok"), f"res_c={res_c}")
                        self.assertEqual(res_c.get("cancelled_ids"), [])

                        # Part B: Full control queue -> rejected cancel MUST NOT cancel active startup token!
                        from agent_voice_input.cancel import CancelToken

                        d_full = daemon_mod.VoiceInputDaemon(
                            cfg, platform=plat, runtime_dir=rt / "full", env={**plat.env, "GROQ_API_KEY": "gsk_test"}
                        )
                        full_tok = CancelToken()
                        with d_full._lock:
                            d_full._recording_active = True
                            d_full._recording_seq_id = 99
                            d_full._capture_phase = "starting"
                            d_full._startup_session = daemon_mod._StartupSession(
                                seq_id=99, startup_tok=full_tok, silent_hud=True
                            )
                        s_dummy_pairs: list[tuple[socket.socket, socket.socket]] = []
                        try:
                            with d_full._capture_cv:
                                for _ in range(d_full._CTRL_TRIGGER_QUEUE_MAXLEN):
                                    s1, s2 = socket.socketpair()
                                    s_dummy_pairs.append((s1, s2))
                                    d_full._capture_q.append(
                                        daemon_mod._CaptureCommand(
                                            kind="control_ipc",
                                            payload={"req": {"cmd": "toggle"}, "arrival_ts": 0.0},
                                            conn=s1,
                                        )
                                    )
                            s_rej_srv, s_rej_cli = socket.socketpair()
                            try:
                                accepted = d_full._dispatch_control_trigger(s_rej_srv, {"cmd": "cancel"})
                                self.assertFalse(accepted)
                                self.assertFalse(
                                    full_tok.is_cancelled(),
                                    "full queue cancel must have zero abort side effect!",
                                )
                                raw_reply = s_rej_cli.recv(4096).decode("utf-8")
                                self.assertIn("control queue full", raw_reply)
                            finally:
                                s_rej_srv.close()
                                s_rej_cli.close()
                        finally:
                            with d_full._capture_cv:
                                d_full._capture_q.clear()
                            for s1, s2 in s_dummy_pairs:
                                s1.close()
                                s2.close()
                            d_full.close()

                        # Part C: Targeted cancel for seq_id=1 must NOT touch newer active recording seq=2!
                        with d._lock:
                            d._recording_active = True
                            d._recording_seq_id = 2
                            d._rec_seq_id = 2
                            d._capture_phase = "live"
                            d.seq_id = 2
                        resp_bound = d.handle_cancel(seq_id=1, silent_hud=True)
                        self.assertFalse(resp_bound.get("ok"))
                        self.assertEqual(resp_bound.get("ignored"), "not_found")
                        self.assertEqual(resp_bound.get("cancelled_ids"), [])
                        with d._lock:
                            self.assertTrue(d._recording_active, "targeted cancel for seq=1 must NOT cancel seq=2!")
                            self.assertEqual(d._recording_seq_id, 2)
                            d._recording_active = False
                            d._recording_seq_id = -1
                            d._capture_phase = "idle"
                    finally:
                        d._stop_evt.set()
                        srv_th.join(timeout=2.0)
            finally:
                plat.close()

    def test_p1_r2_2_x11_final_recheck_checks_title_before_active_xid(self) -> None:
        """[P1-R2-2] If active XID switches during final title query, final XID check catches it before xdotool key."""
        plat = platform_linux.LinuxPlatform(Config(), env=_X11_ENV)
        try:
            orig_win = ForegroundWindow(
                hwnd=0x2A00010, process="gnome-terminal-server", title="[claude:repo-a] ~/a"
            )
            state = {"active_xid": 0x2A00010, "title_calls": 0}
            events: list[str] = []
            xdotool_calls: list[list[str]] = []

            def _fake_active_xid(*_a, **_kw):
                events.append(f"xid:{hex(state['active_xid'])}")
                return state["active_xid"]

            def _fake_title(*_a, **_kw):
                state["title_calls"] += 1
                events.append(f"title:{state['title_calls']}")
                # Simulate user switching to window B during the FINAL (2nd) title query!
                if state["title_calls"] == 2:
                    state["active_xid"] = 0x2A00999
                return "[claude:repo-a] ~/a"

            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", side_effect=_fake_active_xid),
                mock.patch.object(plat, "_query_x11_window_title", side_effect=_fake_title),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=None),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", return_value=True),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    return_value=b"hello",
                ),
                mock.patch.object(plat, "beep"),
                mock.patch(
                    "agent_voice_input.platform_linux.subprocess.run",
                    side_effect=lambda cmd, **kw: (xdotool_calls.append(list(cmd)), _cp())[1],
                ),
            ):
                out = plat.deliver_text("hello", seq_id=1, origin_window=orig_win)
            self.assertFalse(out.pasted, "MUST NOT paste after focus switched during final title query!")
            self.assertTrue(out.clipboard)
            self.assertEqual(out.reason, "focus_changed")
            self.assertEqual(xdotool_calls, [])
            # Verify final title check occurred BEFORE final XID check!
            self.assertEqual(events[-2:], ["title:2", "xid:0x2a00999"])
        finally:
            plat.close()

    def test_p1_r2_4_x11_auth_probe_and_session_validation(self) -> None:
        """[P1-R2-4 / P1-2] 3-state X11 auth probe & strict restart vs cold-start validation."""
        with mock.patch("agent_voice_input.platform_linux.shutil.which", return_value="/usr/bin/xprop"):
            with mock.patch(
                "agent_voice_input.platform_linux.subprocess.run",
                return_value=_cp(
                    stderr=b"Authorization required, but no authorization protocol specified\nxprop: unable to open display ':0'\n",
                    returncode=1,
                ),
            ):
                st, err = platform_linux._probe_x11_display_auth({"DISPLAY": ":0"})
            self.assertEqual(st, "auth_failed")
            self.assertIn("Authorization required", err)

            with mock.patch(
                "agent_voice_input.platform_linux.subprocess.run",
                return_value=_cp(stderr=b"Invalid MIT-MAGIC-COOKIE-1 key", returncode=1),
            ):
                st2, err2 = platform_linux._probe_x11_display_auth({"DISPLAY": ":0"})
            self.assertEqual(st2, "auth_failed")
            self.assertIn("MIT-MAGIC-COOKIE", err2)

            with mock.patch(
                "agent_voice_input.platform_linux.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["xprop"], timeout=0.3),
            ):
                st_to, err_to = platform_linux._probe_x11_display_auth({"DISPLAY": ":0"})
            self.assertEqual(st_to, "auth_failed")
            self.assertEqual(err_to, "x11_auth_timeout")

            with mock.patch(
                "agent_voice_input.platform_linux.subprocess.run",
                return_value=_cp(returncode=0),
            ):
                st_good, err_good = platform_linux._probe_x11_display_auth({"DISPLAY": ":0"})
            self.assertEqual(st_good, "ok")
            self.assertEqual(err_good, "")

            # Non-English / unrecognized non-zero exit -> unverifiable (NEVER silently "ok")
            with mock.patch(
                "agent_voice_input.platform_linux.subprocess.run",
                return_value=_cp(stderr="xprop: 无法打开显示 ':0'\n".encode("utf-8"), returncode=1),
            ):
                st_loc, err_loc = platform_linux._probe_x11_display_auth({"DISPLAY": ":0"})
            self.assertEqual(st_loc, "unverifiable")
            self.assertIn("无法打开显示", err_loc)

            # Spawn OSError -> unverifiable (NEVER silently "ok")
            with mock.patch(
                "agent_voice_input.platform_linux.subprocess.run",
                side_effect=OSError("Permission denied"),
            ):
                st_os, err_os = platform_linux._probe_x11_display_auth({"DISPLAY": ":0"})
            self.assertEqual(st_os, "unverifiable")
            self.assertIn("Permission denied", err_os)

        # Missing xprop -> unverifiable (NEVER silently "ok")
        with mock.patch("agent_voice_input.platform_linux.shutil.which", return_value=None):
            st_nox, err_nox = platform_linux._probe_x11_display_auth({"DISPLAY": ":0"})
            self.assertEqual(st_nox, "unverifiable")
            self.assertEqual(err_nox, "xprop_missing")

        with (
            mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
            mock.patch(
                "agent_voice_input.platform_linux._probe_x11_display_auth",
                return_value=("auth_failed", "Authorization required"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "x11_auth_failed"):
                platform_linux.validate_linux_desktop_session({"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"})
            with self.assertRaisesRegex(RuntimeError, "x11_auth_failed"):
                platform_linux.validate_linux_desktop_session(
                    {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"}, require_verified_x11=True
                )

        # Unverifiable X11 auth: cold start allows it, restart (require_verified_x11=True) rejects it!
        with (
            mock.patch("agent_voice_input.platform_linux._is_local_x11_socket_reachable", return_value=True),
            mock.patch(
                "agent_voice_input.platform_linux._probe_x11_display_auth",
                return_value=("unverifiable", "xprop_missing"),
            ),
        ):
            sess_cold = platform_linux.validate_linux_desktop_session(
                {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"}, require_verified_x11=False
            )
            self.assertEqual(sess_cold.kind, "x11")
            with self.assertRaisesRegex(RuntimeError, "x11_auth_unverifiable"):
                platform_linux.validate_linux_desktop_session(
                    {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"}, require_verified_x11=True
                )

    def test_p2_r2_1_pure_spinner_title_animation_not_drifted(self) -> None:
        """[P2-R2-1 / L1] Pure spinner origin allows animation; titled origin degrading to pure spinner fails closed."""
        self.assertFalse(platform_linux._x11_terminal_title_drifted("⠋", "⠙"))
        self.assertFalse(platform_linux._x11_terminal_title_drifted("⠋", "⠙ Claude"))
        self.assertTrue(platform_linux._x11_terminal_title_drifted("⠋ Claude", "⠙"))
        self.assertFalse(platform_linux._x11_terminal_title_drifted("⠋ Claude", "⠙ Claude"))
        self.assertTrue(platform_linux._x11_terminal_title_drifted("⠋ Claude", "⠙ Codex"))

    def test_p2_r2_3_configured_usb_mic_missing_with_builtin_present_uses_short_cooldown(self) -> None:
        """[P2-R2-3] Missing configured USB mic while built-in mic is present re-probes after 2s short cooldown."""
        cfg = Config()
        cfg.audio.linux_source = "alsa_input.usb_mic"
        plat = platform_linux.LinuxPlatform(cfg, env=_WAYLAND_ENV)
        try:
            builtin = platform_linux.PulseSourceInfo(name="alsa_input.builtin", is_monitor=False)
            usb_mic = platform_linux.PulseSourceInfo(name="alsa_input.usb_mic", is_monitor=False)

            # Cache aged 1.0s (< 2.0s short cooldown) with built-in mic only -> raises without re-probing.
            plat._source_cache_ts = time.monotonic() - 1.0
            plat._source_cache_pactl_ok = True
            plat._source_cache_default = "alsa_input.builtin"
            plat._source_cache_sources = (builtin,)
            plat._source_cache_error = ""
            with mock.patch.object(plat, "_probe_pulse_sources_sync") as m_early:
                with self.assertRaises(NoMicrophoneError):
                    plat._resolve_effective_audio_source(loopback=False)
            self.assertEqual(m_early.call_count, 0)

            # Cache aged 3.0s (> 2.0s short cooldown, << 30.0s healthy TTL) -> synchronously re-probes and recovers!
            plat._source_cache_ts = time.monotonic() - 3.0
            replugged = (True, "alsa_input.builtin", (builtin, usb_mic), "")
            with mock.patch.object(plat, "_probe_pulse_sources_sync", return_value=replugged) as m_reprobe:
                src_name, is_bt, has_known = plat._resolve_effective_audio_source(loopback=False)
            self.assertEqual(m_reprobe.call_count, 1)
            self.assertEqual(src_name, "alsa_input.usb_mic")
            self.assertFalse(is_bt)
            self.assertTrue(has_known)
        finally:
            plat.close()

    def test_p1_r3_1_ipc_cancel_during_stop_probe_still_cancels_inflight_utterance(self) -> None:
        """[P1-1] CancelToken aborts active startup cleanly; IPC cancel during stop probe queues and cancels inflight A too."""
        from agent_voice_input.cancel import CancelToken, OperationCancelled

        # Part A: CancelToken aborts active LinuxPlatform.start_recording startup; committed token cannot cancel live recording.
        cfg_a = Config()
        cfg_a.audio.beep = False
        plat_a = platform_linux.LinuxPlatform(cfg_a, env=_WAYLAND_ENV)
        try:
            entered_start = threading.Event()
            aborted_rec = threading.Event()
            rec_err: list[BaseException] = []

            class _BlockingRec:
                last_stderr = ""
                last_returncode = None

                def reset_abort(self) -> None:
                    aborted_rec.clear()

                def abort(self) -> None:
                    aborted_rec.set()

                def start(self, *_a, **_kw) -> None:
                    entered_start.set()
                    aborted_rec.wait(timeout=3.0)
                    if aborted_rec.is_set():
                        raise RuntimeError("aborted")

                def stop(self, **_kw) -> bytes:
                    return b""

                def diagnostic_summary(self) -> str:
                    return ""

            tok7 = CancelToken()
            with (
                mock.patch.object(plat_a, "_resolve_effective_audio_source", return_value=("default", False, True)),
                mock.patch.object(plat_a, "_new_recorder", return_value=_BlockingRec()),
            ):
                th_st = threading.Thread(
                    target=lambda: self._capture_exc(
                        lambda: plat_a.start_recording(Path("/tmp"), seq_id=7, cancel_token=tok7), rec_err
                    ),
                    daemon=True,
                )
                th_st.start()
                self.assertTrue(entered_start.wait(timeout=2.0))
                self.assertTrue(tok7.cancel("cancelled"))
                self.assertFalse(tok7.cancel("cancelled"))
                th_st.join(timeout=2.0)
            self.assertEqual(len(rec_err), 1)
            self.assertIsInstance(rec_err[0], OperationCancelled)

            # Once startup succeeds and token commits, cancel() returns False without touching live recording.
            class _QuickRec:
                last_stderr = ""
                last_returncode = None

                def reset_abort(self) -> None:
                    pass

                def start(self, *_a, **_kw) -> None:
                    pass

                def stop(self, **_kw) -> bytes:
                    return b""

                def diagnostic_summary(self) -> str:
                    return ""

            tok8 = CancelToken()
            with (
                mock.patch.object(plat_a, "_resolve_effective_audio_source", return_value=("default", False, True)),
                mock.patch.object(plat_a, "_new_recorder", return_value=_QuickRec()),
            ):
                plat_a.start_recording(Path("/tmp"), seq_id=8, cancel_token=tok8)
                self.assertTrue(tok8.try_commit())
                self.assertTrue(plat_a._is_recording)
                self.assertFalse(tok8.cancel("cancelled"))
                self.assertTrue(plat_a._is_recording)
                plat_a.stop_recording(drain=False)
        finally:
            plat_a.close()

        # Part B: Utterance A in background refiner (uncommitted) + Utterance B recording & stopping
        #         inside tmux stop probe (control queue empty) -> IPC cancel MUST cancel A too!
        with tempfile.TemporaryDirectory(prefix="avi-p1r31-") as td:
            rt = Path(td)
            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            cfg.audio.min_speech_sec = 0.0
            cfg.audio.min_rms = 0.0
            plat = platform_linux.LinuxPlatform(cfg, env=_WAYLAND_ENV)

            import io as _io
            import wave as _wave

            wav_buf = _io.BytesIO()
            with _wave.open(wav_buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(platform_linux._generate_sine_pcm16(440.0, duration_ms=600, amplitude=0.35))
            valid_wav = wav_buf.getvalue()

            a_in_refiner = threading.Event()
            release_refiner = threading.Event()
            probe_entered = threading.Event()
            release_probe = threading.Event()
            delivered: list[tuple[int | None, str]] = []

            from agent_voice_input.asr_providers import AsrResult
            from agent_voice_input.audio_proc import AudioGateResult
            from agent_voice_input.refiner_core import RefinerResult

            fake_gate = AudioGateResult(
                passed=True,
                reason="ok",
                wav_bytes=valid_wav,
                duration_sec=0.6,
                voiced_sec=0.5,
                rms_dbfs=-18.0,
                gain_db=0.0,
            )

            class _FakeASR:
                def transcribe(self, wav_bytes: bytes, **kw) -> AsrResult:
                    return AsrResult(text="utterance text", provider="groq", model="whisper", latency_ms=5)

            class _SlowRefiner:
                def refine(self, text: str, **kw) -> RefinerResult:
                    a_in_refiner.set()
                    release_refiner.wait(timeout=5.0)
                    return RefinerResult(text=text, provider="openai", model="gpt-5-mini", latency_ms=5)

            def _fake_resolve_tmux(**_kw) -> ForegroundWindow:
                probe_entered.set()
                release_probe.wait(timeout=3.0)
                return ForegroundWindow(process="tmux", title="tmux")

            def _fake_deliver(text: str, *, seq_id: int | None = None, **_kw) -> PasteOutcome:
                delivered.append((seq_id, text))
                return PasteOutcome(pasted=True, clipboard=True, reason="ok")

            class _QuickRecB:
                last_stderr = ""
                last_returncode = None

                def reset_abort(self) -> None:
                    pass

                def start(self, *_a, **_kw) -> None:
                    pass

                def stop(self, **_kw) -> bytes:
                    return valid_wav

                def diagnostic_summary(self) -> str:
                    return ""

            d = daemon_mod.VoiceInputDaemon(
                cfg,
                platform=plat,
                asr_provider=_FakeASR(),
                refiner=_SlowRefiner(),
                runtime_dir=rt,
                env={**plat.env, "GROQ_API_KEY": "gsk_test"},
            )
            d.hud = lambda *a, **kw: None  # type: ignore[method-assign]
            try:
                with (
                    mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=fake_gate),
                    mock.patch.object(plat, "_resolve_effective_audio_source", return_value=("default", False, True)),
                    mock.patch.object(plat, "_new_recorder", return_value=_QuickRecB()),
                    mock.patch.object(plat, "resolve_tmux_trigger", side_effect=_fake_resolve_tmux),
                    mock.patch.object(plat, "deliver_text", side_effect=_fake_deliver),
                    mock.patch.object(d, "_maybe_prefetch_remote", return_value=None),
                ):
                    srv_th = threading.Thread(target=d.serve_forever, daemon=True)
                    srv_th.start()
                    _wait_control_sock_ready(rt)
                    try:
                        # 1. Start and stop utterance A (seq=1); wait until A is blocked in refiner.
                        r_a1 = control_ipc.send_control_command(rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0)
                        self.assertTrue(r_a1.get("ok"), r_a1)
                        seq_a = r_a1["seq_id"]
                        r_a2 = control_ipc.send_control_command(rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0)
                        self.assertTrue(r_a2.get("ok"), r_a2)
                        self.assertTrue(a_in_refiner.wait(timeout=3.0), "utterance A did not enter refiner")

                        # 2. Start utterance B (seq=2) and verify startup finished (_startup_cancel_evt is None).
                        r_b1 = control_ipc.send_control_command(rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0)
                        self.assertTrue(r_b1.get("ok"), r_b1)
                        seq_b = r_b1["seq_id"]
                        self.assertNotEqual(seq_a, seq_b)

                        # 3. Send tmux toggle to stop B; worker pops it (queue empty!) and pauses in resolve_tmux_trigger.
                        res_stop_b: dict = {}
                        th_stop = threading.Thread(
                            target=lambda: res_stop_b.update(
                                control_ipc.send_control_command(
                                    rt,
                                    {"cmd": "toggle", "tmux_pane": "%1", "silent_hud": True},
                                    timeout_sec=5.0,
                                )
                            ),
                            daemon=True,
                        )
                        th_stop.start()
                        self.assertTrue(probe_entered.wait(timeout=2.0), "stop tmux probe did not start")

                        # 4. Send IPC cancel while stop probe is running (queue empty, B still _recording_active).
                        res_cancel: dict = {}
                        th_cancel = threading.Thread(
                            target=lambda: res_cancel.update(
                                control_ipc.send_control_command(
                                    rt, {"cmd": "cancel", "silent_hud": True}, timeout_sec=5.0
                                )
                            ),
                            daemon=True,
                        )
                        th_cancel.start()
                        wq = time.monotonic() + 2.0
                        queued_kinds: list[str] = []
                        while time.monotonic() < wq:
                            with d._capture_cv:
                                if len(d._capture_q) >= 1:
                                    queued_kinds = [item.kind for item in d._capture_q]
                                    break
                            time.sleep(0.01)
                        self.assertEqual(
                            queued_kinds,
                            ["cancel"],
                            f"cancel during stop probe must queue onto capture_lane: {queued_kinds}",
                        )
                        with d._lock:
                            self.assertIsNone(d._startup_session)

                        # 5. Release stop probe -> B stops -> cancel runs and cancels BOTH A and B!
                        release_probe.set()
                        th_stop.join(timeout=3.0)
                        th_cancel.join(timeout=3.0)
                        release_refiner.set()
                        idle_dl = time.monotonic() + 3.0
                        while time.monotonic() < idle_dl:
                            with d._lock:
                                if d._inflight_or_queued_count_locked() == 0:
                                    break
                            time.sleep(0.01)

                        self.assertTrue(res_cancel.get("ok"), f"res_cancel={res_cancel}")
                        cancelled_ids = res_cancel.get("cancelled_ids") or []
                        self.assertIn(
                            seq_a,
                            cancelled_ids,
                            f"inflight utterance A (seq={seq_a}) was leaked by cancel: {res_cancel}",
                        )
                        self.assertIn(
                            seq_b,
                            cancelled_ids,
                            f"utterance B (seq={seq_b}) was not cancelled: {res_cancel}",
                        )
                        self.assertEqual(delivered, [], f"cancelled utterances must NOT deliver: {delivered}")
                    finally:
                        release_probe.set()
                        release_refiner.set()
                        d._stop_evt.set()
                        srv_th.join(timeout=2.0)
            finally:
                plat.close()

    def test_p1_r4_1_cancel_during_start_focus_probe_skips_recorder_and_preserves_inflight_a(self) -> None:
        """[R4 P1] Cancel arriving during X11 start focus probe must skip start_recording() and keep inflight A."""
        from agent_voice_input import control_ipc, daemon as daemon_mod
        from agent_voice_input.asr_providers import AsrResult
        from agent_voice_input.audio_proc import AudioGateResult
        from agent_voice_input.refiner_core import RefinerResult

        with tempfile.TemporaryDirectory(prefix="avi-p1r41-", dir="/tmp") as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            cfg.hotkey.scope = "all"
            plat = platform_linux.LinuxPlatform(cfg, env={**_X11_ENV, "PATH": "/usr/bin"})
            import io as _io
            import wave as _wave

            wav_buf = _io.BytesIO()
            with _wave.open(wav_buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(platform_linux._generate_sine_pcm16(440.0, duration_ms=600, amplitude=0.35))
            valid_wav = wav_buf.getvalue()
            a_in_refiner = threading.Event()
            release_refiner = threading.Event()
            fg_probe_entered = threading.Event()
            release_fg_probe = threading.Event()
            delivered: list[tuple[int | None, str]] = []
            start_rec_seqs: list[int | None] = []
            fake_clock = [100.0]

            fake_gate = AudioGateResult(
                passed=True,
                reason="ok",
                wav_bytes=valid_wav,
                duration_sec=0.6,
                voiced_sec=0.5,
                rms_dbfs=-18.0,
                gain_db=0.0,
            )

            class _FakeASR:
                def transcribe(self, wav_bytes: bytes, **kw) -> AsrResult:
                    return AsrResult(text="keep utterance A", provider="groq", model="whisper", latency_ms=5)

            class _SlowRefiner:
                def refine(self, asr_res: AsrResult, **kw) -> RefinerResult:
                    a_in_refiner.set()
                    release_refiner.wait(timeout=5.0)
                    raw_txt = asr_res.text if hasattr(asr_res, "text") else str(asr_res)
                    return RefinerResult(text=raw_txt, provider="openai", model="gpt-5-mini", latency_ms=5)

            orig_start_recording = plat.start_recording

            def _counting_start_recording(*args, **kwargs):
                start_rec_seqs.append(kwargs.get("seq_id"))
                return orig_start_recording(*args, **kwargs)

            def _blocking_fg_window() -> ForegroundWindow:
                if a_in_refiner.is_set():
                    fg_probe_entered.set()
                    release_fg_probe.wait(timeout=3.0)
                return ForegroundWindow(process="gnome-terminal", title="Terminal")

            delivered_evt = threading.Event()

            def _fake_deliver(text: str, *, seq_id: int | None = None, **_kw) -> PasteOutcome:
                delivered.append((seq_id, text))
                delivered_evt.set()
                return PasteOutcome(pasted=True, clipboard=True, reason="ok")

            class _QuickRec:
                last_stderr = ""
                last_returncode = None

                def reset_abort(self) -> None:
                    pass

                def start(self, *_a, **_kw) -> None:
                    pass

                def stop(self, **_kw) -> bytes:
                    return valid_wav

                def diagnostic_summary(self) -> str:
                    return ""

            d = daemon_mod.VoiceInputDaemon(
                cfg,
                platform=plat,
                asr_provider=_FakeASR(),
                refiner=_SlowRefiner(),
                runtime_dir=rt,
                env={**plat.env, "GROQ_API_KEY": "gsk_test"},
                clock_fn=lambda: fake_clock[0],
            )
            d.hud = lambda *a, **kw: None  # type: ignore[method-assign]
            try:
                with (
                    mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=fake_gate),
                    mock.patch.object(plat, "_resolve_effective_audio_source", return_value=("default", False, True)),
                    mock.patch.object(plat, "_new_recorder", return_value=_QuickRec()),
                    mock.patch.object(plat, "start_recording", side_effect=_counting_start_recording),
                    mock.patch.object(plat, "get_foreground_window", side_effect=_blocking_fg_window),
                    mock.patch.object(plat, "deliver_text", side_effect=_fake_deliver),
                    mock.patch.object(d, "_maybe_prefetch_remote", return_value=None),
                ):
                    srv_th = threading.Thread(target=d.serve_forever, daemon=True)
                    srv_th.start()
                    _wait_control_sock_ready(rt)
                    try:
                        # 1. Start and stop utterance A (seq=1); wait until A is in refiner.
                        r_a1 = control_ipc.send_control_command(rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0)
                        self.assertTrue(r_a1.get("ok"), r_a1)
                        seq_a = r_a1["seq_id"]
                        fake_clock[0] += 1.0
                        r_a2 = control_ipc.send_control_command(rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0)
                        self.assertTrue(r_a2.get("ok"), r_a2)
                        self.assertTrue(a_in_refiner.wait(timeout=3.0), "utterance A did not enter refiner")
                        self.assertEqual(start_rec_seqs, [seq_a])

                        # 2. Send X11 desktop_hotkey toggle for B; pauses in get_foreground_window().
                        fake_clock[0] += 1.0
                        res_start_b: dict = {}
                        th_start_b = threading.Thread(
                            target=lambda: res_start_b.update(
                                control_ipc.send_control_command(
                                    rt,
                                    {"cmd": "toggle", "desktop_hotkey": True, "silent_hud": True},
                                    timeout_sec=5.0,
                                )
                            ),
                            daemon=True,
                        )
                        th_start_b.start()
                        self.assertTrue(fg_probe_entered.wait(timeout=2.0), "X11 start focus probe did not enter")

                        # 3. Send IPC cancel while start focus probe is running; verify it sits at queue head.
                        res_cancel: dict = {}
                        th_cancel = threading.Thread(
                            target=lambda: res_cancel.update(
                                control_ipc.send_control_command(
                                    rt, {"cmd": "cancel", "silent_hud": True}, timeout_sec=5.0
                                )
                            ),
                            daemon=True,
                        )
                        th_cancel.start()
                        wq = time.monotonic() + 2.0
                        queued_cmds: list[str] = []
                        while time.monotonic() < wq:
                            with d._capture_cv:
                                if len(d._capture_q) >= 1:
                                    queued_cmds = [item.kind for item in d._capture_q]
                                    break
                            time.sleep(0.01)
                        self.assertEqual(queued_cmds, ["cancel"])

                        # 4. Release start focus probe -> B must consume queued cancel WITHOUT calling start_recording().
                        release_fg_probe.set()
                        th_start_b.join(timeout=3.0)
                        th_cancel.join(timeout=3.0)

                        self.assertEqual(
                            start_rec_seqs,
                            [seq_a],
                            f"B must NOT call start_recording() after queued cancel: {start_rec_seqs}",
                        )
                        self.assertFalse(res_start_b.get("ok"), res_start_b)
                        self.assertEqual(res_start_b.get("ignored"), "cancelled", res_start_b)
                        seq_b = res_start_b.get("seq_id")
                        self.assertTrue(res_cancel.get("ok"), res_cancel)
                        self.assertEqual(res_cancel.get("cancelled_recording"), seq_b, res_cancel)
                        self.assertEqual(res_cancel.get("cancelled_ids"), [seq_b], res_cancel)

                        # 5. Release refiner -> inflight utterance A MUST still complete and deliver!
                        release_refiner.set()
                        self.assertTrue(delivered_evt.wait(timeout=3.0), "utterance A did not deliver in time")
                        self.assertEqual(
                            delivered,
                            [(seq_a, "keep utterance A")],
                            f"inflight utterance A must NOT be cancelled by B's cancel: {delivered}",
                        )
                    finally:
                        release_fg_probe.set()
                        release_refiner.set()
                        d._stop_evt.set()
                        srv_th.join(timeout=2.0)
            finally:
                plat.close()

    def test_p1_r5_cancel_after_queue_unlock_before_start_recording_aborts_b_without_ffmpeg_or_a(self) -> None:
        """[R5 P1] Cancel arriving while B is in starting before start_recording() must fast-cancel B via CancelToken, skip ffmpeg, and keep A."""
        from agent_voice_input import control_ipc, daemon as daemon_mod
        from agent_voice_input.asr_providers import AsrResult
        from agent_voice_input.audio_proc import AudioGateResult
        from agent_voice_input.refiner_core import RefinerResult

        with tempfile.TemporaryDirectory(prefix="avi-p1r5-", dir="/tmp") as td:
            rt = Path(td) / "rt"
            rt.mkdir(mode=0o700)
            cfg = Config()
            cfg.audio.beep = False
            cfg.hotkey.debounce_ms = 0
            cfg.hotkey.scope = "all"
            plat = platform_linux.LinuxPlatform(cfg, env={**_X11_ENV, "PATH": "/usr/bin"})
            import io as _io
            import wave as _wave

            wav_buf = _io.BytesIO()
            with _wave.open(wav_buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(platform_linux._generate_sine_pcm16(440.0, duration_ms=600, amplitude=0.35))
            valid_wav = wav_buf.getvalue()
            a_in_refiner = threading.Event()
            release_refiner = threading.Event()
            before_start_rec = threading.Event()
            release_before_start_rec = threading.Event()
            delivered: list[tuple[int | None, str]] = []
            new_rec_calls: list[int] = []
            fake_clock = [100.0]

            fake_gate = AudioGateResult(
                passed=True,
                reason="ok",
                wav_bytes=valid_wav,
                duration_sec=0.6,
                voiced_sec=0.5,
                rms_dbfs=-18.0,
                gain_db=0.0,
            )

            class _FakeASR:
                def transcribe(self, wav_bytes: bytes, **kw) -> AsrResult:
                    return AsrResult(text="keep utterance A", provider="groq", model="whisper", latency_ms=5)

            class _SlowRefiner:
                def refine(self, asr_res: AsrResult, **kw) -> RefinerResult:
                    a_in_refiner.set()
                    release_refiner.wait(timeout=5.0)
                    raw_txt = asr_res.text if hasattr(asr_res, "text") else str(asr_res)
                    return RefinerResult(text=raw_txt, provider="openai", model="gpt-5-mini", latency_ms=5)

            class _QuickRec:
                last_stderr = ""
                last_returncode = None

                def reset_abort(self) -> None:
                    pass

                def start(self, *_a, **_kw) -> None:
                    pass

                def stop(self, **_kw) -> bytes:
                    return valid_wav

                def diagnostic_summary(self) -> str:
                    return ""

            orig_start_recording = plat.start_recording

            def _barrier_start_recording(*args, **kwargs):
                if a_in_refiner.is_set():
                    # Strictly after capture_lane transitioned to starting and before orig_start_recording() enters.
                    before_start_rec.set()
                    release_before_start_rec.wait(timeout=3.0)
                return orig_start_recording(*args, **kwargs)

            def _counting_new_rec() -> _QuickRec:
                new_rec_calls.append(1)
                return _QuickRec()

            delivered_evt = threading.Event()

            def _fake_deliver(text: str, *, seq_id: int | None = None, **_kw) -> PasteOutcome:
                delivered.append((seq_id, text))
                delivered_evt.set()
                return PasteOutcome(pasted=True, clipboard=True, reason="ok")

            d = daemon_mod.VoiceInputDaemon(
                cfg,
                platform=plat,
                asr_provider=_FakeASR(),
                refiner=_SlowRefiner(),
                runtime_dir=rt,
                env={**plat.env, "GROQ_API_KEY": "gsk_test"},
                clock_fn=lambda: fake_clock[0],
            )
            d.hud = lambda *a, **kw: None  # type: ignore[method-assign]
            try:
                with (
                    mock.patch("agent_voice_input.daemon_pipeline.process_wav", return_value=fake_gate),
                    mock.patch.object(plat, "_resolve_effective_audio_source", return_value=("default", False, True)),
                    mock.patch.object(plat, "_new_recorder", side_effect=_counting_new_rec),
                    mock.patch.object(plat, "start_recording", side_effect=_barrier_start_recording),
                    mock.patch.object(
                        plat,
                        "get_foreground_window",
                        return_value=ForegroundWindow(process="gnome-terminal", title="Terminal"),
                    ),
                    mock.patch.object(plat, "deliver_text", side_effect=_fake_deliver),
                    mock.patch.object(d, "_maybe_prefetch_remote", return_value=None),
                ):
                    srv_th = threading.Thread(target=d.serve_forever, daemon=True)
                    srv_th.start()
                    _wait_control_sock_ready(rt)
                    try:
                        # 1. Start and stop utterance A; wait until A enters refiner.
                        r_a1 = control_ipc.send_control_command(rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0)
                        self.assertTrue(r_a1.get("ok"), r_a1)
                        seq_a = r_a1["seq_id"]
                        fake_clock[0] += 1.0
                        r_a2 = control_ipc.send_control_command(rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0)
                        self.assertTrue(r_a2.get("ok"), r_a2)
                        self.assertTrue(a_in_refiner.wait(timeout=3.0), "utterance A did not enter refiner")
                        self.assertEqual(len(new_rec_calls), 1)

                        # 2. Start utterance B -> pauses right after entering starting, before orig_start_recording().
                        fake_clock[0] += 1.0
                        res_start_b: dict = {}
                        th_start_b = threading.Thread(
                            target=lambda: res_start_b.update(
                                control_ipc.send_control_command(
                                    rt, {"cmd": "toggle", "silent_hud": True}, timeout_sec=5.0
                                )
                            ),
                            daemon=True,
                        )
                        th_start_b.start()
                        self.assertTrue(before_start_rec.wait(timeout=2.0), "B did not reach pre-start_recording barrier")
                        with d._lock:
                            seq_b = d._recording_seq_id
                            sess_b = d._startup_session
                        self.assertIsNotNone(sess_b)
                        assert sess_b is not None

                        # 3. Send real IPC cancel while B is paused at the barrier -> fast-cancels startup_tok immediately!
                        res_cancel: dict = {}
                        th_cancel = threading.Thread(
                            target=lambda: res_cancel.update(
                                control_ipc.send_control_command(
                                    rt, {"cmd": "cancel", "silent_hud": True}, timeout_sec=5.0
                                )
                            ),
                            daemon=True,
                        )
                        cancelled_b_evt = threading.Event()
                        sess_b.startup_tok.bind_event(cancelled_b_evt)
                        try:
                            th_cancel.start()
                            self.assertTrue(cancelled_b_evt.wait(timeout=3.0))
                        finally:
                            sess_b.startup_tok.unbind_event(cancelled_b_evt)
                        self.assertTrue(sess_b.startup_tok.is_cancelled())
                        with d._lock:
                            self.assertIsNotNone(sess_b.cancel_winner)

                        # 4. Release barrier -> start_recording() sees cancelled cancel_token, skips ffmpeg, cancels only B.
                        release_before_start_rec.set()
                        th_start_b.join(timeout=3.0)
                        th_cancel.join(timeout=3.0)

                        self.assertEqual(
                            len(new_rec_calls),
                            1,
                            f"B must NOT open ffmpeg/recorder after fast startup cancel: {new_rec_calls}",
                        )
                        self.assertFalse(res_start_b.get("ok"), res_start_b)
                        self.assertEqual(res_start_b.get("seq_id"), seq_b, res_start_b)
                        self.assertTrue(res_cancel.get("ok"), res_cancel)
                        self.assertEqual(res_cancel.get("cancelled_recording"), seq_b, res_cancel)
                        self.assertEqual(res_cancel.get("cancelled_ids"), [seq_b], res_cancel)
                        with d._lock:
                            self.assertIsNone(d._startup_session)
                            self.assertEqual(d._capture_phase, "idle")

                        # 5. Release refiner -> inflight utterance A MUST still complete and deliver!
                        release_refiner.set()
                        self.assertTrue(delivered_evt.wait(timeout=3.0), "utterance A did not deliver in time")
                        self.assertEqual(
                            delivered,
                            [(seq_a, "keep utterance A")],
                            f"inflight utterance A must NOT be cancelled by B's cancel: {delivered}",
                        )
                    finally:
                        release_before_start_rec.set()
                        release_refiner.set()
                        d._stop_evt.set()
                        srv_th.join(timeout=2.0)
            finally:
                plat.close()

    @staticmethod
    def _capture_exc(fn, out: list[BaseException]) -> None:
        try:
            fn()
        except BaseException as exc:
            out.append(exc)


class TestLinuxRecordingHudHotkeyLabel(unittest.TestCase):
    """Verify Ubuntu/Linux recording notification cards show actual GNOME shortcut or generic prompt (never Right Ctrl)."""

    def _capture_recording_summary(
        self,
        *,
        env: dict[str, str],
        cfg: Config,
        gnome_status: dict[str, object] | None,
        warm_start: bool = True,
    ) -> tuple[str, int]:
        summaries: list[str] = []
        notified = threading.Event()
        calls = {"gnome": 0}

        def fake_gnome_status(**_kw):
            calls["gnome"] += 1
            return gnome_status or {"ok": True, "configured": False, "toggle": {}, "cancel": {}}

        def fake_notify(*, replaces_id, summary, expire_ms):
            summaries.append(summary)
            notified.set()
            return True, 101

        plat = platform_linux.LinuxPlatform(cfg, env=env)
        try:
            with (
                mock.patch(
                    "agent_voice_input.platform_linux.get_gnome_hotkey_status",
                    side_effect=fake_gnome_status,
                ),
                mock.patch.object(plat, "_probe_pulse_sources_sync", return_value=(True, "", (), "")),
                mock.patch.object(plat, "_run_gdbus_notify", side_effect=fake_notify),
                mock.patch.object(plat, "_run_gdbus_close", return_value=True),
            ):
                if warm_start:
                    plat.start()
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl:
                        with plat._hotkey_label_lock:
                            if plat._hotkey_label_ts > 0.0 and not plat._hotkey_label_refresh_inflight:
                                break
                        time.sleep(0.005)
                plat.hud("recording")
                self.assertTrue(notified.wait(timeout=3.0), "recording notification not dispatched")
        finally:
            plat.close()
        return summaries[-1], calls["gnome"]

    def test_recording_hud_shows_registered_f9_and_custom_super_z_never_rcontrol(self) -> None:
        with _wayland_env_ctx() as wl_env:
            # 1) Registered F9 (even with cfg.hotkey.key='RControl' and trigger_mode='ptt')
            cfg_zh = Config(
                hotkey=HotkeyConfig(key="RControl", trigger_mode="ptt"),
                ui=UiConfig(language="zh"),
            )
            cfg_en = Config(
                hotkey=HotkeyConfig(key="RControl", trigger_mode="ptt"),
                ui=UiConfig(language="en"),
            )
            f9_status = {
                "ok": True,
                "configured": True,
                "toggle": {"registered": True, "binding": "F9", "command": "/usr/bin/avi"},
            }
            zh_f9, n_zh = self._capture_recording_summary(env=wl_env, cfg=cfg_zh, gnome_status=f9_status)
            en_f9, n_en = self._capture_recording_summary(env=wl_env, cfg=cfg_en, gnome_status=f9_status)
            self.assertEqual(zh_f9, "🔴 录音中… (按 F9 结束)")
            self.assertEqual(en_f9, "🔴 Listening… (press F9 to end)")
            self.assertNotIn("右 Ctrl", zh_f9)
            self.assertNotIn("RControl", zh_f9)
            self.assertNotIn("Right Ctrl", en_f9)
            self.assertEqual(n_zh, 1)
            self.assertEqual(n_en, 1)

            # 2) Registered custom <Super>z -> Super+Z
            super_z_status = {
                "ok": True,
                "configured": True,
                "toggle": {"registered": True, "binding": "<Super>z", "command": "/usr/bin/avi"},
            }
            zh_sz, _ = self._capture_recording_summary(env=wl_env, cfg=cfg_zh, gnome_status=super_z_status)
            en_sz, _ = self._capture_recording_summary(env=wl_env, cfg=cfg_en, gnome_status=super_z_status)
            self.assertEqual(zh_sz, "🔴 录音中… (按 Super+Z 结束)")
            self.assertEqual(en_sz, "🔴 Listening… (press Super+Z to end)")

            # 3) Unregistered GNOME shortcut -> generic prompt (never RControl / 右 Ctrl)
            unreg_status = {
                "ok": True,
                "configured": False,
                "toggle": {"registered": False, "binding": "", "command": ""},
            }
            zh_unreg, _ = self._capture_recording_summary(env=wl_env, cfg=cfg_zh, gnome_status=unreg_status)
            en_unreg, _ = self._capture_recording_summary(env=wl_env, cfg=cfg_en, gnome_status=unreg_status)
            self.assertEqual(zh_unreg, "🔴 录音中… (再按快捷键结束)")
            self.assertEqual(en_unreg, "🔴 Listening… (press hotkey to end)")
            self.assertNotIn("右 Ctrl", zh_unreg)
            self.assertNotIn("RControl", zh_unreg)
            self.assertNotIn("Right Ctrl", en_unreg)

            # 4) Non-GNOME/non-KDE desktop (e.g. Sway) -> skips hotkey probing and shows generic prompt
            sway_env = {**wl_env, "XDG_CURRENT_DESKTOP": "sway"}
            zh_sway, n_sway = self._capture_recording_summary(
                env=sway_env, cfg=cfg_zh, gnome_status=f9_status, warm_start=False
            )
            self.assertEqual(zh_sway, "🔴 录音中… (再按快捷键结束)")
            self.assertEqual(n_sway, 0)

            # 5) KDE Plasma desktop -> probes get_kde_hotkey_status and renders 🔴 with real KDE key label
            kde_env = {**wl_env, "XDG_CURRENT_DESKTOP": "KDE"}
            kde_status = {
                "ok": True,
                "configured": True,
                "toggle": {"registered": True, "binding": "F9", "command": "/usr/bin/avi"},
            }
            kde_summaries: list[str] = []
            kde_notified = threading.Event()
            plat_kde = platform_linux.LinuxPlatform(cfg_zh, env=kde_env)
            try:
                with (
                    mock.patch(
                        "agent_voice_input.platform_linux.get_kde_hotkey_status",
                        return_value=kde_status,
                    ) as m_kde_st,
                    mock.patch.object(plat_kde, "_probe_pulse_sources_sync", return_value=(True, "", (), "")),
                    mock.patch.object(
                        plat_kde,
                        "_run_gdbus_notify",
                        side_effect=lambda *, replaces_id, summary, expire_ms: (
                            kde_summaries.append(summary),
                            kde_notified.set(),
                            (True, 303),
                        )[-1],
                    ),
                    mock.patch.object(plat_kde, "_run_gdbus_close", return_value=True),
                ):
                    plat_kde.start()
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl:
                        with plat_kde._hotkey_label_lock:
                            if plat_kde._hotkey_label_ts > 0.0 and not plat_kde._hotkey_label_refresh_inflight:
                                break
                        time.sleep(0.005)
                    plat_kde.hud("recording")
                    self.assertTrue(kde_notified.wait(timeout=3.0))
                    m_kde_st.assert_called_once()
            finally:
                plat_kde.close()
            self.assertEqual(kde_summaries[-1], "🔴 录音中… (按 F9 结束)")

    def test_recording_hud_is_nonblocking_when_gsettings_slow_and_refreshes_on_ttl(self) -> None:
        with _wayland_env_ctx() as wl_env:
            cfg = Config(hotkey=HotkeyConfig(key="RControl"), ui=UiConfig(language="zh"))
            plat = platform_linux.LinuxPlatform(cfg, env=wl_env)
            entered = threading.Event()
            release = threading.Event()
            summaries: list[str] = []
            notified = threading.Event()
            bindings_seq = iter(["F9", "<Super>z"])

            def slow_gnome_status(**_kw):
                entered.set()
                release.wait(timeout=2.0)
                b = next(bindings_seq, "<Super>z")
                return {
                    "ok": True,
                    "configured": True,
                    "toggle": {"registered": True, "binding": b, "command": "/usr/bin/avi"},
                }

            def fake_notify(*, replaces_id, summary, expire_ms):
                summaries.append(summary)
                notified.set()
                return True, 202

            try:
                with (
                    mock.patch(
                        "agent_voice_input.platform_linux.get_gnome_hotkey_status",
                        side_effect=slow_gnome_status,
                    ),
                    mock.patch.object(plat, "_run_gdbus_notify", side_effect=fake_notify),
                    mock.patch.object(plat, "_run_gdbus_close", return_value=True),
                ):
                    # First hud("recording") while gsettings is blocked MUST return immediately (0ms non-blocking)
                    t0 = time.monotonic()
                    plat.hud("recording")
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 1.5, f"hud('recording') blocked for {elapsed:.3f}s")
                    self.assertTrue(notified.wait(timeout=3.0))
                    self.assertEqual(summaries[-1], "🔴 录音中… (再按快捷键结束)")
                    self.assertTrue(entered.wait(timeout=3.0))

                    # Release background refresh -> next recording shows F9
                    release.set()
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl:
                        with plat._hotkey_label_lock:
                            if plat._hotkey_label == "F9" and not plat._hotkey_label_refresh_inflight:
                                break
                        time.sleep(0.005)
                    notified.clear()
                    plat.hud("recording")
                    self.assertTrue(notified.wait(timeout=3.0))
                    self.assertEqual(summaries[-1], "🔴 录音中… (按 F9 结束)")

                    # Expire TTL -> triggers async refresh to <Super>z without blocking current call
                    with plat._hotkey_label_lock:
                        plat._hotkey_label_ts -= platform_linux.LINUX_HOTKEY_LABEL_CACHE_TTL_SEC + 1.0
                    notified.clear()
                    plat.hud("recording")
                    self.assertTrue(notified.wait(timeout=3.0))
                    dl2 = time.monotonic() + 3.0
                    while time.monotonic() < dl2:
                        with plat._hotkey_label_lock:
                            if plat._hotkey_label == "Super+Z" and not plat._hotkey_label_refresh_inflight:
                                break
                        time.sleep(0.005)
                    notified.clear()
                    plat.hud("recording")
                    self.assertTrue(notified.wait(timeout=3.0))
                    self.assertEqual(summaries[-1], "🔴 录音中… (按 Super+Z 结束)")
            finally:
                release.set()
                plat.close()

    def test_gnome_hotkey_cache_preserves_last_label_when_slot_read_times_out(self) -> None:
        """Timeout during _read_custom_slot must return ok=False and keep previous cached HUD label."""
        toggle_schema = f"{linux_env.GNOME_CUSTOM_KEYBINDING_SCHEMA}:{linux_env.AVI_GNOME_TOGGLE_PATH}"
        cancel_schema = f"{linux_env.GNOME_CUSTOM_KEYBINDING_SCHEMA}:{linux_env.AVI_GNOME_CANCEL_PATH}"
        store = _FakeGSettingsStore(
            initial_custom=[linux_env.AVI_GNOME_TOGGLE_PATH, linux_env.AVI_GNOME_CANCEL_PATH],
            conflicts={
                (toggle_schema, "name"): "'Agent Voice Input (Toggle)'",
                (toggle_schema, "command"): "'/usr/bin/agent-voice-input toggle --desktop-hotkey'",
                (toggle_schema, "binding"): "'F9'",
                (cancel_schema, "name"): "'Agent Voice Input (Cancel)'",
                (cancel_schema, "command"): "'/usr/bin/agent-voice-input cancel'",
                (cancel_schema, "binding"): "'<Shift>F9'",
            },
        )
        timeout_toggle_binding = {"active": False}

        def flaky_run(cmd, **kwargs):
            if (
                timeout_toggle_binding["active"]
                and len(cmd) >= 4
                and cmd[1] == "get"
                and cmd[2] == toggle_schema
                and cmd[3] == "binding"
            ):
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 0.4))
            return store.run(cmd, **kwargs)

        with _wayland_env_ctx() as wl_env:
            cfg = Config(hotkey=HotkeyConfig(key="RControl"), ui=UiConfig(language="zh"))
            plat = platform_linux.LinuxPlatform(cfg, env=wl_env)
            try:
                with (
                    mock.patch("agent_voice_input.linux_hotkeys_gnome._resolve_gsettings_bin", return_value="/usr/bin/gsettings"),
                    mock.patch("agent_voice_input.linux_hotkeys_gnome.subprocess.run", side_effect=flaky_run),
                ):
                    # 1) Normal read populates cached label "F9"
                    self.assertEqual(plat._probe_gnome_hotkey_label_sync(timeout_sec=1.0), "F9")

                    # 2) Timeout while reading toggle slot returns ok=False and preserves cached "F9"
                    timeout_toggle_binding["active"] = True
                    st_timeout = linux_hotkeys_gnome.get_gnome_hotkey_status(env=wl_env, run_fn=flaky_run)
                    self.assertFalse(st_timeout["ok"])
                    self.assertIn("timed out", st_timeout["error"])
                    self.assertEqual(plat._probe_gnome_hotkey_label_sync(timeout_sec=1.0), "F9")

                    # 3) Deadline exhausted mid-read also returns ok=False and preserves cached "F9"
                    timeout_toggle_binding["active"] = False
                    calls = {"n": 0}
                    base_mono = time.monotonic()

                    def fake_mono() -> float:
                        calls["n"] += 1
                        # First check (_read_custom_keybinding_paths) succeeds; slot read exhausts deadline
                        return base_mono if calls["n"] <= 2 else base_mono + 10.0

                    with mock.patch("agent_voice_input.linux_hotkeys_gnome.time.monotonic", side_effect=fake_mono):
                        st_deadline = linux_hotkeys_gnome.get_gnome_hotkey_status(
                            env=wl_env,
                            deadline=base_mono + 0.5,
                            run_fn=store.run,
                        )
                    self.assertFalse(st_deadline["ok"])
                    self.assertEqual(plat._hotkey_label, "F9")
            finally:
                plat.close()


class _FakeKGlobalAccelStore:
    """In-memory ``org.kde.kglobalaccel`` gdbus double enforcing Spike D-Bus contracts."""

    def __init__(
        self,
        *,
        external_bindings: dict[int, tuple[str, str, str, str]] | None = None,
        external_multi_chord_bindings: list[tuple[tuple[int, ...], tuple[str, str, str, str]]] | None = None,
        unload_polls_before_gone: int = 1,
    ) -> None:
        self.external_bindings: dict[int, tuple[str, str, str, str]] = dict(external_bindings or {})
        self.external_multi_chord_bindings: list[tuple[tuple[int, ...], tuple[str, str, str, str]]] = list(
            external_multi_chord_bindings or []
        )
        self.components: dict[str, dict[str, Any]] = {}
        self.unloading_polls: dict[str, int] = {}
        self.unload_polls_before_gone = unload_polls_before_gone
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.fail_methods: dict[str, tuple[int, str]] = {}

    def _assert_four_elem_keyseqs(self, raw_gv: str) -> list[tuple[int, int, int, int]]:
        import re as _re

        if raw_gv.strip() == "@a(ai) []":
            return []
        matches = _re.findall(r"\(\s*\[([^\[\]]*)\]\s*,?\s*\)", raw_gv)
        assert matches, f"missing (ai) QKeySequence in {raw_gv!r}"
        seqs: list[tuple[int, int, int, int]] = []
        for inner in matches:
            nums = [int(x.strip()) for x in inner.split(",") if x.strip()]
            assert len(nums) == 4, f"REDLINE: expected 4-element [k0,k1,k2,k3], got {nums!r}"
            seqs.append((nums[0], nums[1], nums[2], nums[3]))
        return seqs

    @staticmethod
    def _strip_seq(seq: tuple[int, int, int, int]) -> tuple[int, ...]:
        out: list[int] = []
        for n in seq:
            if n <= 0:
                break
            out.append(n)
        return tuple(out)

    def _has_external_conflict(self, seq: tuple[int, int, int, int]) -> bool:
        stripped = self._strip_seq(seq)
        if not stripped:
            return False
        if len(stripped) == 1 and stripped[0] in self.external_bindings:
            return True
        for ext_seq, _owner in self.external_multi_chord_bindings:
            if ext_seq[: len(stripped)] == stripped or stripped[: len(ext_seq)] == ext_seq:
                return True
        return False

    def run(self, cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        m_idx = cmd.index("--method")
        method_full = cmd[m_idx + 1]
        assert not method_full.endswith("globalShortcutsByKey"), "REDLINE: globalShortcutsByKey forbidden!"
        method = method_full.rsplit(".", 1)[-1]
        args = tuple(cmd[m_idx + 2 :])
        self.calls.append((method, args))

        if method in self.fail_methods:
            rc, err = self.fail_methods[method]
            return subprocess.CompletedProcess(cmd, rc, "", err)

        if method == "actionList":
            seq = self._assert_four_elem_keyseqs(args[0])[0]
            stripped = self._strip_seq(seq)
            if len(stripped) == 1 and stripped[0] in self.external_bindings:
                owner = self.external_bindings[stripped[0]]
                return subprocess.CompletedProcess(cmd, 0, f"({list(owner)!r},)\n", "")
            # Mirror KF5.92: actionList only performs exact key-sequence match (misses multi-chord prefixes).
            for ext_seq, owner in self.external_multi_chord_bindings:
                if ext_seq == stripped:
                    return subprocess.CompletedProcess(cmd, 0, f"({list(owner)!r},)\n", "")
            for comp, cdata in self.components.items():
                if seq in cdata.get("seqs", []):
                    fr = cdata["friendly"]
                    return subprocess.CompletedProcess(cmd, 0, f"([{comp!r}, '_launch', {fr!r}, {fr!r}],)\n", "")
            return subprocess.CompletedProcess(cmd, 0, "(@as [],)\n", "")

        if method == "doRegister":
            action_id = linux_env.parse_gsettings_str_list(args[0])
            comp, act, friendly = action_id[0], action_id[1], action_id[2]
            # Mirror KF5.92 KGlobalAccelD::doRegister: while a half-unloaded component
            # still exists awaiting GC (comp in unloading_polls), an empty-action
            # doRegister does NOT reload the .desktop file or recreate _launch.
            if comp in self.unloading_polls:
                return subprocess.CompletedProcess(cmd, 0, "()\n", "")
            self.components.setdefault(comp, {"friendly": friendly, "seqs": [], "placeholder": act == ""})
            return subprocess.CompletedProcess(cmd, 0, "()\n", "")

        if method == "unregister":
            comp = linux_hotkeys_gnome._unquote_gvariant_str(args[0])
            act = linux_hotkeys_gnome._unquote_gvariant_str(args[1])
            if comp not in self.components:
                return subprocess.CompletedProcess(cmd, 0, "(false,)\n", "")
            if act == "":
                self.components[comp]["placeholder"] = False
                return subprocess.CompletedProcess(cmd, 0, "(true,)\n", "")
            if act == "_launch":
                self.components.pop(comp, None)
                self.unloading_polls[comp] = self.unload_polls_before_gone
                return subprocess.CompletedProcess(cmd, 0, "(true,)\n", "")
            return subprocess.CompletedProcess(cmd, 0, "(false,)\n", "")

        if method == "getComponent":
            comp = linux_hotkeys_gnome._unquote_gvariant_str(args[0])
            if comp in self.unloading_polls:
                rem = self.unloading_polls[comp]
                if rem > 0:
                    self.unloading_polls[comp] = rem - 1
                    return subprocess.CompletedProcess(cmd, 0, f"(objectpath '/component/{comp}',)\n", "")
                self.unloading_polls.pop(comp, None)
            if comp in self.components:
                return subprocess.CompletedProcess(cmd, 0, f"(objectpath '/component/{comp}',)\n", "")
            return subprocess.CompletedProcess(
                cmd,
                1,
                "",
                "Error: GDBus.Error:org.kde.kglobalaccel.NoSuchComponent: Component not found\n",
            )

        if method == "setForeignShortcutKeys":
            assert len(args) == 2, f"setForeignShortcutKeys takes exactly 2 args, got {len(args)}: {args!r}"
            action_id = linux_env.parse_gsettings_str_list(args[0])
            comp, _act, friendly = action_id[0], action_id[1], action_id[2]
            seqs = self._assert_four_elem_keyseqs(args[1])
            # Mirror KF5.92 KGlobalAccelD::setForeignShortcutKeys: when the component or its
            # _launch action is missing (including half-unloaded state), returns rc=0 silently
            # WITHOUT creating the component or persisting keys.
            if comp not in self.components:
                return subprocess.CompletedProcess(cmd, 0, "()\n", "")
            # Mirror KF5.92 GlobalShortcut::setKeys: clears old keys first, then rejects external
            # (or other-component) exact/prefix conflicts with [0, 0, 0, 0].
            other_held = [
                osq
                for ocomp, ocdata in self.components.items()
                if ocomp != comp
                for osq in ocdata.get("seqs", [])
            ]
            conflict = any(
                self._has_external_conflict(s) or s in other_held for s in seqs
            )
            if conflict:
                self.components[comp] = {"friendly": friendly, "seqs": [(0, 0, 0, 0)]}
            else:
                self.components[comp] = {"friendly": friendly, "seqs": list(seqs)}
            return subprocess.CompletedProcess(cmd, 0, "()\n", "")

        if method == "shortcutKeys":
            action_id = linux_env.parse_gsettings_str_list(args[0])
            comp = action_id[0]
            cdata = self.components.get(comp)
            if not cdata or not cdata.get("seqs"):
                return subprocess.CompletedProcess(cmd, 0, "(@a(ai) [],)\n", "")
            tuples = ", ".join(f"([{s[0]}, {s[1]}, {s[2]}, {s[3]}],)" for s in cdata["seqs"])
            return subprocess.CompletedProcess(cmd, 0, f"([{tuples}],)\n", "")

        return subprocess.CompletedProcess(cmd, 1, "", f"unknown method {method}")


class KdeHotkeysAndNotificationTests(unittest.TestCase):
    def test_kde_kglobalaccel_lifecycle_conflict_exec_refresh_and_safe_remove(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xdg_data = root / "xdg_data"
            fake_cli = root / "bin" / "agent-voice-input"
            fake_cli.parent.mkdir(parents=True)
            fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_cli.chmod(0o755)
            fake_cli_v2 = root / "bin" / "agent-voice-input-v2"
            fake_cli_v2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_cli_v2.chmod(0o755)

            kde_env = {
                "HOME": str(root),
                "XDG_DATA_HOME": str(xdg_data),
                "XDG_CURRENT_DESKTOP": "KDE",
                "XDG_SESSION_TYPE": "wayland",
                "PATH": "/usr/bin:/bin",
            }
            f10_qt = 0x01000039
            store = _FakeKGlobalAccelStore(
                external_bindings={
                    f10_qt: ("fake-external.desktop", "_launch", "Fake External App", "Fake External App")
                },
                unload_polls_before_gone=1,
            )

            with (
                mock.patch("agent_voice_input.linux_hotkeys_kde._resolve_gdbus_bin", return_value="/usr/bin/gdbus"),
                mock.patch("agent_voice_input.linux_hotkeys_kde.time.sleep", return_value=None),
            ):
                # 1. Fresh setup (F9 / <Shift>F9 -> Shift+F9)
                res = linux_hotkeys.setup_linux_hotkeys(
                    cli_path=fake_cli, env=kde_env, run_fn=store.run
                )
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["toggle_binding"], "F9")
                self.assertEqual(res["cancel_binding"], "Shift+F9")
                t_file = xdg_data / "kglobalaccel" / linux_env.KDE_TOGGLE_COMPONENT
                c_file = xdg_data / "kglobalaccel" / linux_env.KDE_CANCEL_COMPONENT
                self.assertTrue(t_file.is_file())
                self.assertTrue(c_file.is_file())
                t_txt = t_file.read_text(encoding="utf-8")
                self.assertIn("X-AgentVoiceInput-Managed=1", t_txt)
                self.assertIn("StartupNotify=false", t_txt)
                self.assertNotIn("X-KDE-Shortcuts", t_txt)

                # 2. Read-only status reflects active bindings & valid executable
                st = linux_hotkeys.get_linux_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertTrue(st["ok"], st)
                self.assertTrue(st["configured"])
                self.assertEqual(st["toggle"]["binding"], "F9")
                self.assertEqual(st["cancel"]["binding"], "Shift+F9")
                self.assertTrue(st["toggle"]["command_valid"])
                self.assertTrue(st["cancel"]["command_valid"])

                # 3. External conflict on F10 rejected EVEN with force=True + suggests clean free key
                res_conf = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F10",
                    cancel_binding="Shift+F9",
                    cli_path=fake_cli,
                    env=kde_env,
                    force=True,
                    run_fn=store.run,
                )
                self.assertFalse(res_conf["ok"])
                self.assertEqual(res_conf["error"], "hotkey_conflict")
                self.assertTrue(res_conf["force_rejected"])
                self.assertEqual(res_conf["conflicts"][0]["component"], "fake-external.desktop")
                self.assertEqual(res_conf["suggested_binding"], "Meta+Shift+V")

                # 4. Exec= change triggers unregister -> poll getComponent -> re-register with new Exec=
                store.calls.clear()
                res_v2 = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9",
                    cancel_binding="Shift+F9",
                    cli_path=fake_cli_v2,
                    env=kde_env,
                    run_fn=store.run,
                )
                self.assertTrue(res_v2["ok"], res_v2)
                self.assertIn(str(fake_cli_v2), t_file.read_text(encoding="utf-8"))
                called_methods = [m for m, _a in store.calls]
                self.assertIn("getComponent", called_methods)
                self.assertLess(called_methods.index("unregister"), called_methods.index("doRegister"))

                # 5. D-Bus failure during remove MUST preserve .desktop files (zero orphan keybinding)
                store.fail_methods["unregister"] = (1, "org.freedesktop.DBus.Error.NoReply")
                res_rm_fail = linux_hotkeys_kde.remove_kde_hotkeys(env=kde_env, run_fn=store.run)
                self.assertFalse(res_rm_fail["ok"])
                self.assertTrue(t_file.is_file(), ".desktop MUST NOT be deleted when unregister fails")
                self.assertTrue(c_file.is_file(), ".desktop MUST NOT be deleted when unregister fails")

                # 6. Clean remove unregisters first, then deletes managed .desktop files
                store.fail_methods.clear()
                res_rm = linux_hotkeys.remove_linux_hotkeys(env=kde_env, run_fn=store.run)
                self.assertTrue(res_rm["ok"], res_rm)
                self.assertFalse(t_file.exists())
                self.assertFalse(c_file.exists())
                st_after = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertTrue(st_after["ok"])
                self.assertFalse(st_after["configured"])

                # 7. Unmanaged .desktop file protection (never overwrite or delete)
                t_file.parent.mkdir(parents=True, exist_ok=True)
                t_file.write_text("[Desktop Entry]\nType=Application\nName=UserOwned\nExec=/bin/true\n", encoding="utf-8")
                res_unm = linux_hotkeys_kde.setup_kde_hotkeys(cli_path=fake_cli, env=kde_env, run_fn=store.run)
                self.assertFalse(res_unm["ok"])
                self.assertIn("unmanaged", res_unm["error"].lower())
                res_rm_unm = linux_hotkeys_kde.remove_kde_hotkeys(env=kde_env, run_fn=store.run)
                self.assertTrue(res_rm_unm["ok"])
                self.assertTrue(t_file.is_file(), "unmanaged .desktop must not be deleted")

                # 8. Invalid Exec character (%) fails fast before touching D-Bus
                bad_env = {**kde_env, "AGENT_VOICE_INPUT_HOME": "/tmp/bad%home"}
                res_bad = linux_hotkeys_kde.setup_kde_hotkeys(cli_path=fake_cli, env=bad_env, run_fn=store.run)
                self.assertFalse(res_bad["ok"])
                self.assertIn("%", res_bad["error"])

                # 9. Unsupported desktop ("other") returns clean error via unified dispatchers
                other_env = {**kde_env, "XDG_CURRENT_DESKTOP": "sway"}
                self.assertFalse(linux_hotkeys.setup_linux_hotkeys(env=other_env, run_fn=store.run)["ok"])
                self.assertFalse(linux_hotkeys.get_linux_hotkey_status(env=other_env, run_fn=store.run)["ok"])
                self.assertFalse(linux_hotkeys.remove_linux_hotkeys(env=other_env, run_fn=store.run)["ok"])

    def test_kde_notification_excess_generation_does_not_trigger_backoff(self) -> None:
        with _wayland_env_ctx() as wl_env:
            kde_env = {**wl_env, "XDG_CURRENT_DESKTOP": "KDE"}
            plat = platform_linux.LinuxPlatform(Config(), env=kde_env)
            try:
                throttled_proc = subprocess.CompletedProcess(
                    ["gdbus"],
                    1,
                    "",
                    "Error: GDBus.Error:org.freedesktop.Notifications.Error.ExcessNotificationGeneration: throttled\n",
                )
                with (
                    mock.patch.object(plat, "_which", return_value="/usr/bin/gdbus"),
                    mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=throttled_proc),
                ):
                    ok, nid = plat._run_gdbus_notify(replaces_id=42, summary="🔴 录音中… (按 F9 结束)", expire_ms=0)
                self.assertTrue(ok)
                self.assertEqual(nid, 42)
                self.assertEqual(plat._hud_backoff_sec, 0.0)

                # Non-throttle D-Bus error still fails and would enter backoff in worker
                err_proc = subprocess.CompletedProcess(
                    ["gdbus"], 1, "", "Error: GDBus.Error:org.freedesktop.DBus.Error.ServiceUnknown\n"
                )
                with (
                    mock.patch.object(plat, "_which", return_value="/usr/bin/gdbus"),
                    mock.patch("agent_voice_input.platform_linux.subprocess.run", return_value=err_proc),
                ):
                    ok_err, nid_err = plat._run_gdbus_notify(replaces_id=42, summary="test", expire_ms=0)
                self.assertFalse(ok_err)
                self.assertIsNone(nid_err)
            finally:
                plat.close()

    def test_probe_linux_host_reports_kde_hotkey_status(self) -> None:
        with _wayland_env_ctx() as wl_env:
            kde_env = {**wl_env, "XDG_CURRENT_DESKTOP": "KDE"}
            fake_kde_st = {
                "ok": True,
                "gdbus_available": True,
                "configured": True,
                "toggle": {"registered": True, "binding": "F9", "command": "/bin/avi", "command_valid": True},
                "cancel": {"registered": True, "binding": "Shift+F9", "command": "/bin/avi", "command_valid": True},
                "conflicts": [],
            }
            with (
                mock.patch("agent_voice_input.platform_linux.get_kde_hotkey_status", return_value=fake_kde_st) as m_kde,
                mock.patch("agent_voice_input.platform_linux._probe_pulse_with_pactl", return_value=(True, "mic", (), "")),
                mock.patch("agent_voice_input.platform_linux.shutil.which", return_value=""),
            ):
                info = platform_linux.probe_linux_host(Config(), env=kde_env)
            m_kde.assert_called_once()
            self.assertEqual(info["desktop"], "kde")
            self.assertTrue(info["hotkey_status"]["configured"])
            self.assertEqual(info["hotkey_status"]["toggle"]["binding"], "F9")

    def test_kde_cold_review_unmanaged_protection_rollback_no_cancel_and_status(self) -> None:
        import inspect

        # Info #10: setup_kde_hotkeys default cancel_binding uses DEFAULT_KDE_CANCEL_BINDING
        sig = inspect.signature(linux_hotkeys_kde.setup_kde_hotkeys)
        self.assertEqual(sig.parameters["cancel_binding"].default, linux_env.DEFAULT_KDE_CANCEL_BINDING)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xdg_data = root / "xdg_data"
            kga_dir = xdg_data / "kglobalaccel"
            kga_dir.mkdir(parents=True)
            fake_cli = root / "bin" / "agent-voice-input"
            fake_cli.parent.mkdir(parents=True)
            fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_cli.chmod(0o755)
            fake_cli_v2 = root / "bin" / "agent-voice-input-v2"
            fake_cli_v2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_cli_v2.chmod(0o755)
            kde_env = {
                "HOME": str(root),
                "XDG_DATA_HOME": str(xdg_data),
                "XDG_CURRENT_DESKTOP": "KDE",
                "XDG_SESSION_TYPE": "wayland",
                "PATH": "/usr/bin:/bin",
            }
            t_file = kga_dir / linux_env.KDE_TOGGLE_COMPONENT
            c_file = kga_dir / linux_env.KDE_CANCEL_COMPONENT

            # 1. P0 #1: remove_kde_hotkeys & setup --no-cancel MUST NOT call unregister on unmanaged entries
            t_file.write_text("[Desktop Entry]\nType=Application\nName=UserToggle\nExec=/bin/true\n", encoding="utf-8")
            c_file.write_text("[Desktop Entry]\nType=Application\nName=UserCancel\nExec=/bin/true\n", encoding="utf-8")
            store = _FakeKGlobalAccelStore()
            store.components[linux_env.KDE_TOGGLE_COMPONENT] = {
                "friendly": "UserToggle",
                "seqs": [(16777272, 0, 0, 0)],
            }
            store.components[linux_env.KDE_CANCEL_COMPONENT] = {
                "friendly": "UserCancel",
                "seqs": [(50331704, 0, 0, 0)],
            }
            with (
                mock.patch("agent_voice_input.linux_hotkeys_kde._resolve_gdbus_bin", return_value="/usr/bin/gdbus"),
                mock.patch("agent_voice_input.linux_hotkeys_kde.time.sleep", return_value=None),
            ):
                res_rm = linux_hotkeys_kde.remove_kde_hotkeys(env=kde_env, run_fn=store.run)
                self.assertTrue(res_rm["ok"], res_rm)
                unreg_calls = [c for c in store.calls if c[0] == "unregister"]
                self.assertEqual(len(unreg_calls), 0, f"unregister MUST NOT be called on unmanaged entries: {unreg_calls}")
                self.assertTrue(t_file.is_file())
                self.assertTrue(c_file.is_file())
                self.assertIn(linux_env.KDE_TOGGLE_COMPONENT, store.components)
                self.assertIn(linux_env.KDE_CANCEL_COMPONENT, store.components)

                # Now make toggle managed (or absent) while cancel remains unmanaged -> --no-cancel must refuse with 0 unregister calls
                t_file.unlink()
                store.components.pop(linux_env.KDE_TOGGLE_COMPONENT, None)
                store.calls.clear()
                res_nc_unm = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding=None, cli_path=fake_cli, env=kde_env, run_fn=store.run
                )
                self.assertFalse(res_nc_unm["ok"])
                self.assertIn("unmanaged", res_nc_unm["error"].lower())
                self.assertEqual([c for c in store.calls if c[0] == "unregister"], [])
                self.assertTrue(c_file.is_file())
                self.assertEqual(store.components[linux_env.KDE_CANCEL_COMPONENT]["seqs"], [(50331704, 0, 0, 0)])

                # Symlink on cancel desktop entry -> inspect_err rejects before unregister
                c_file.unlink()
                symlink_target = root / "outside.desktop"
                symlink_target.write_text("[Desktop Entry]\nType=Application\n", encoding="utf-8")
                c_file.symlink_to(symlink_target)
                store.calls.clear()
                res_nc_sym = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding=None, cli_path=fake_cli, env=kde_env, run_fn=store.run
                )
                self.assertFalse(res_nc_sym["ok"])
                self.assertIn("symlink", res_nc_sym["error"].lower())
                self.assertEqual([c for c in store.calls if c[0] == "unregister"], [])
                store.calls.clear()
                res_rm_sym = linux_hotkeys_kde.remove_kde_hotkeys(env=kde_env, run_fn=store.run)
                self.assertFalse(res_rm_sym["ok"])
                cancel_sym_unregs = [
                    c for c in store.calls if c[0] == "unregister" and linux_env.KDE_CANCEL_COMPONENT in c[1][0]
                ]
                self.assertEqual(cancel_sym_unregs, [])
                self.assertIn(linux_env.KDE_CANCEL_COMPONENT, store.components)
                c_file.unlink()
                store.components.pop(linux_env.KDE_CANCEL_COMPONENT, None)

                # 2. P0/P1 #2: External multi-chord prefix conflict (Ctrl+K, Ctrl+C) clears key on setForeignShortcutKeys,
                #    setup MUST detect readback failure AND restore original F9 binding!
                ctrl_k = linux_env.QT_CTRL_MOD | ord("K")
                ctrl_c = linux_env.QT_CTRL_MOD | ord("C")
                store = _FakeKGlobalAccelStore(
                    external_multi_chord_bindings=[
                        ((ctrl_k, ctrl_c), ("kate.desktop", "comment", "Kate", "Comment"))
                    ]
                )
                res_init = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store.run
                )
                self.assertTrue(res_init["ok"], res_init)
                res_prefix = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="Ctrl+K", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store.run
                )
                self.assertFalse(res_prefix["ok"])
                self.assertIn("readback", res_prefix["error"].lower())
                st_after_prefix = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertTrue(st_after_prefix["ok"])
                self.assertEqual(st_after_prefix["toggle"]["binding"], "F9", "original F9 MUST be restored")
                self.assertEqual(st_after_prefix["cancel"]["binding"], "Shift+F9")

                # 3. P1 #3: setup --no-cancel MUST NOT swallow unregister or unlink failures
                def _fail_cancel_unreg(cmd, **kw):
                    if "--method" in cmd and cmd[cmd.index("--method") + 1].endswith(".unregister"):
                        if linux_env.KDE_CANCEL_COMPONENT in " ".join(cmd):
                            return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    return store.run(cmd, **kw)

                res_nc_db_err = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding=None, cli_path=fake_cli, env=kde_env, run_fn=_fail_cancel_unreg
                )
                self.assertFalse(res_nc_db_err["ok"])
                self.assertIn("unregister", res_nc_db_err["error"].lower())
                self.assertTrue(c_file.is_file(), "cancel .desktop must remain when unregister fails")

                # Unexpected unregister stdout (not true/false) must also fail explicitly
                def _bad_unreg_reply(cmd, **kw):
                    if "--method" in cmd and cmd[cmd.index("--method") + 1].endswith(".unregister"):
                        if linux_env.KDE_CANCEL_COMPONENT in " ".join(cmd):
                            return subprocess.CompletedProcess(cmd, 0, "(garbage,)\n", "")
                    return store.run(cmd, **kw)

                res_nc_bad_reply = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding=None, cli_path=fake_cli, env=kde_env, run_fn=_bad_unreg_reply
                )
                self.assertFalse(res_nc_bad_reply["ok"])
                self.assertIn("unexpected unregister reply", res_nc_bad_reply["error"].lower())

                # unlink() OSError on --no-cancel MUST return ok=False
                orig_unlink = Path.unlink

                def _fail_cancel_unlink(self_path: Path, *args: Any, **kwargs: Any) -> None:
                    if self_path == c_file:
                        raise PermissionError("EACCES simulated")
                    orig_unlink(self_path, *args, **kwargs)

                with mock.patch.object(Path, "unlink", _fail_cancel_unlink):
                    res_nc_unlink_err = linux_hotkeys_kde.setup_kde_hotkeys(
                        binding="F9", cancel_binding=None, cli_path=fake_cli, env=kde_env, run_fn=store.run
                    )
                self.assertFalse(res_nc_unlink_err["ok"])
                self.assertIn("failed removing", res_nc_unlink_err["error"].lower())

                # Re-register cancel cleanly before testing P1 #4 (KF5 GC completes between invocations)
                store.unloading_polls.clear()
                res_re = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store.run
                )
                self.assertTrue(res_re["ok"], res_re)

                # 4. P1 #4: Exec= update processes slots sequentially; ENOSPC on toggle MUST NOT
                #    unregister cancel and MUST restore toggle's old F9 binding!
                store.calls.clear()
                with mock.patch(
                    "agent_voice_input.linux_hotkeys_kde._atomic_write_kde_desktop_file",
                    side_effect=OSError("No space left on device"),
                ):
                    res_enospc = linux_hotkeys_kde.setup_kde_hotkeys(
                        binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli_v2, env=kde_env, run_fn=store.run
                    )
                self.assertFalse(res_enospc["ok"])
                self.assertIn("no space", res_enospc["error"].lower())
                cancel_unregs = [
                    a for m, a in store.calls if m == "unregister" and linux_env.KDE_CANCEL_COMPONENT in a[0]
                ]
                self.assertEqual(cancel_unregs, [], "cancel slot must not be pre-unregistered when toggle write fails")
                st_after_enospc = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertTrue(st_after_enospc["configured"])
                self.assertEqual(st_after_enospc["toggle"]["binding"], "F9")
                self.assertEqual(st_after_enospc["cancel"]["binding"], "Shift+F9")
                self.assertEqual(
                    linux_env.parse_desktop_exec_line(t_file.read_text(encoding="utf-8")),
                    linux_env.format_kde_exec_line(
                        linux_hotkeys_common.build_hotkey_argv(
                            ["toggle", "--desktop-hotkey"], env=kde_env, cli_path=fake_cli
                        )
                    ),
                )
                self.assertNotIn(str(fake_cli_v2), t_file.read_text(encoding="utf-8"))

                # Second slot fails during Exec= update -> toggle keeps v2, cancel restored to v1 + Shift+F9
                def _fail_cancel_set(cmd, **kw):
                    if "--method" in cmd and cmd[cmd.index("--method") + 1].endswith(".setForeignShortcutKeys"):
                        if linux_env.KDE_CANCEL_COMPONENT in " ".join(cmd) and str(fake_cli_v2) in c_file.read_text(encoding="utf-8"):
                            return subprocess.CompletedProcess(cmd, 1, "", "simulated cancel set fail")
                    return store.run(cmd, **kw)

                res_c_fail = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli_v2, env=kde_env, run_fn=_fail_cancel_set
                )
                self.assertFalse(res_c_fail["ok"])
                st_partial = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertEqual(st_partial["toggle"]["binding"], "F9")
                self.assertEqual(st_partial["cancel"]["binding"], "Shift+F9", "cancel slot MUST be restored on failure")
                self.assertEqual(
                    linux_env.parse_desktop_exec_line(c_file.read_text(encoding="utf-8")),
                    linux_env.format_kde_exec_line(
                        linux_hotkeys_common.build_hotkey_argv(["cancel"], env=kde_env, cli_path=fake_cli)
                    ),
                )
                self.assertNotIn(str(fake_cli_v2), c_file.read_text(encoding="utf-8"))

                # Cross-slot swap (F9 <-> Shift+F9) succeeds AND rolls back cleanly if second slot fails
                res_swap = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="Shift+F9", cancel_binding="F9", cli_path=fake_cli_v2, env=kde_env, run_fn=store.run
                )
                self.assertTrue(res_swap["ok"], res_swap)
                st_swapped = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertEqual(st_swapped["toggle"]["binding"], "Shift+F9")
                self.assertEqual(st_swapped["cancel"]["binding"], "F9")

                swap_fail_once = {"armed": True}

                def _fail_second_swap_slot(cmd, **kw):
                    if (
                        swap_fail_once["armed"]
                        and "--method" in cmd
                        and cmd[cmd.index("--method") + 1].endswith(".setForeignShortcutKeys")
                        and linux_env.KDE_CANCEL_COMPONENT in " ".join(cmd)
                    ):
                        swap_fail_once["armed"] = False
                        return subprocess.CompletedProcess(cmd, 1, "", "swap second slot error")
                    return store.run(cmd, **kw)

                res_swap_rb = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli_v2, env=kde_env, run_fn=_fail_second_swap_slot
                )
                self.assertFalse(res_swap_rb["ok"])
                st_swap_rb = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertEqual(st_swap_rb["toggle"]["binding"], "Shift+F9")
                self.assertEqual(st_swap_rb["cancel"]["binding"], "F9")

                # 5. P2 #8: Unmapped media key & multi-chord sequence in Plasma -> status/HUD stay registered & intact
                media_key = 0x01000080
                store.components[linux_env.KDE_TOGGLE_COMPONENT]["seqs"] = [(media_key, 0, 0, 0)]
                store.components[linux_env.KDE_CANCEL_COMPONENT]["seqs"] = [(ctrl_k, ctrl_c, 0, 0)]
                st_custom = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertTrue(st_custom["ok"], st_custom)
                self.assertTrue(st_custom["configured"])
                self.assertTrue(st_custom["toggle"]["registered"])
                self.assertEqual(st_custom["toggle"]["binding"], "0x1000080")
                self.assertTrue(st_custom["cancel"]["registered"])
                self.assertEqual(st_custom["cancel"]["binding"], "Ctrl+K, Ctrl+C")

                # HUD label preserves hex fallback & multi-chord labels on KDE
                with _wayland_env_ctx() as wl_env:
                    hud_env = {**wl_env, "XDG_CURRENT_DESKTOP": "KDE"}
                    plat = platform_linux.LinuxPlatform(Config(), env=hud_env)
                    try:
                        with mock.patch("agent_voice_input.platform_linux.get_kde_hotkey_status", return_value=st_custom):
                            self.assertEqual(plat._probe_hotkey_label_sync(timeout_sec=1.0), "0x1000080")
                        st_chord_toggle = dict(st_custom, toggle=dict(st_custom["toggle"], binding="Ctrl+K, Ctrl+C"))
                        with mock.patch("agent_voice_input.platform_linux.get_kde_hotkey_status", return_value=st_chord_toggle):
                            self.assertEqual(plat._probe_hotkey_label_sync(timeout_sec=1.0), "Ctrl+K, Ctrl+C")
                    finally:
                        plat.close()

    def test_kde_directory_sync_error_rolls_back_created_and_overwritten_desktop_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xdg_data = root / "xdg_data"
            kga_dir = xdg_data / "kglobalaccel"
            kga_dir.mkdir(parents=True)
            fake_cli = root / "bin" / "agent-voice-input"
            fake_cli.parent.mkdir(parents=True)
            fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_cli.chmod(0o755)
            fake_cli_v2 = root / "bin" / "agent-voice-input-v2"
            fake_cli_v2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_cli_v2.chmod(0o755)
            kde_env = {
                "HOME": str(root),
                "XDG_DATA_HOME": str(xdg_data),
                "XDG_CURRENT_DESKTOP": "KDE",
                "XDG_SESSION_TYPE": "wayland",
                "PATH": "/usr/bin:/bin",
            }
            t_file = kga_dir / linux_env.KDE_TOGGLE_COMPONENT
            c_file = kga_dir / linux_env.KDE_CANCEL_COMPONENT
            orig_fsync = os.fsync

            def _make_once_dir_fsync_eio() -> Any:
                state = {"calls": 0}

                def _patched_fsync(fd: int) -> None:
                    state["calls"] += 1
                    # 1st fsync is the temp file; 2nd fsync is the parent dir after os.replace().
                    if state["calls"] == 2:
                        raise OSError(errno.EIO, "simulated dir fsync failure")
                    orig_fsync(fd)

                return _patched_fsync

            with (
                mock.patch("agent_voice_input.linux_hotkeys_kde._resolve_gdbus_bin", return_value="/usr/bin/gdbus"),
                mock.patch("agent_voice_input.linux_hotkeys_kde.time.sleep", return_value=None),
            ):
                # 1. Create path: os.replace() commits brand-new .desktop, then dir fsync raises
                #    DirectorySyncError -> rollback must unlink the newly created .desktop file.
                store = _FakeKGlobalAccelStore()
                self.assertFalse(t_file.exists())
                with mock.patch("os.fsync", side_effect=_make_once_dir_fsync_eio()):
                    res_create = linux_hotkeys_kde.setup_kde_hotkeys(
                        binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store.run
                    )
                self.assertFalse(res_create["ok"])
                self.assertIn("failed writing", res_create["error"].lower())
                self.assertFalse(
                    t_file.exists(),
                    "brand-new .desktop file committed before DirectorySyncError must be removed on rollback",
                )
                self.assertFalse(c_file.exists())
                self.assertEqual(list(kga_dir.glob("*.tmp")), [])

                # 2. Overwrite path: seed valid v1 setup, then overwrite with v2 and fail dir fsync ->
                #    rollback must restore original v1 .desktop content and bindings.
                res_seed = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store.run
                )
                self.assertTrue(res_seed["ok"], res_seed)
                old_toggle_content = t_file.read_text(encoding="utf-8")
                old_cancel_content = c_file.read_text(encoding="utf-8")
                self.assertIn(str(fake_cli), old_toggle_content)

                with mock.patch("os.fsync", side_effect=_make_once_dir_fsync_eio()):
                    res_overwrite = linux_hotkeys_kde.setup_kde_hotkeys(
                        binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli_v2, env=kde_env, run_fn=store.run
                    )
                self.assertFalse(res_overwrite["ok"])
                self.assertIn("failed writing", res_overwrite["error"].lower())
                self.assertEqual(
                    t_file.read_text(encoding="utf-8"),
                    old_toggle_content,
                    "overwritten .desktop file committed before DirectorySyncError must be restored on rollback",
                )
                self.assertEqual(c_file.read_text(encoding="utf-8"), old_cancel_content)
                self.assertNotIn(str(fake_cli_v2), t_file.read_text(encoding="utf-8"))
                st_after = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertTrue(st_after["configured"])
                self.assertEqual(st_after["toggle"]["binding"], "F9")
                self.assertEqual(st_after["cancel"]["binding"], "Shift+F9")

    def test_kde_r2_rollback_empty_snapshot_and_deadline_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xdg_data = root / "xdg_data"
            kga_dir = xdg_data / "kglobalaccel"
            kga_dir.mkdir(parents=True)
            fake_cli = root / "bin" / "agent-voice-input"
            fake_cli.parent.mkdir(parents=True)
            fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_cli.chmod(0o755)
            fake_cli_v2 = root / "bin" / "agent-voice-input-v2"
            fake_cli_v2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_cli_v2.chmod(0o755)
            kde_env = {
                "HOME": str(root),
                "XDG_DATA_HOME": str(xdg_data),
                "XDG_CURRENT_DESKTOP": "KDE",
                "XDG_SESSION_TYPE": "wayland",
                "PATH": "/usr/bin:/bin",
            }
            t_file = kga_dir / linux_env.KDE_TOGGLE_COMPONENT
            c_file = kga_dir / linux_env.KDE_CANCEL_COMPONENT

            with (
                mock.patch("agent_voice_input.linux_hotkeys_kde._resolve_gdbus_bin", return_value="/usr/bin/gdbus"),
                mock.patch("agent_voice_input.linux_hotkeys_kde.time.sleep", return_value=None),
            ):
                # 1. R2 P0 #1: One-way steal (toggle steals cancel's Shift+F9) + Exec= change;
                #    cancel is pre-unloaded, then toggle unregister fails -> MUST restore cancel & keep toggle!
                store = _FakeKGlobalAccelStore()
                res_seed = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store.run
                )
                self.assertTrue(res_seed["ok"], res_seed)

                def _fail_toggle_unreg_only(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    if "--method" in cmd and cmd[cmd.index("--method") + 1].endswith(".unregister"):
                        if linux_env.KDE_TOGGLE_COMPONENT in " ".join(cmd):
                            return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    return store.run(cmd, **kw)

                res_p0 = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="Shift+F9",
                    cancel_binding="F10",
                    cli_path=fake_cli_v2,
                    env=kde_env,
                    run_fn=_fail_toggle_unreg_only,
                )
                self.assertFalse(res_p0["ok"])
                self.assertIn("failed unregistering", res_p0["error"].lower())
                st_p0 = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertTrue(st_p0["configured"])
                self.assertEqual(st_p0["toggle"]["binding"], "F9")
                self.assertEqual(st_p0["cancel"]["binding"], "Shift+F9", "pre_unloaded cancel MUST be restored")

                # Same P0 #1 when toggle unregister timed out AFTER mutating remote state into
                # KF5 half-unloaded state (_launch deleted, component still awaiting GC).
                drop_once = {"armed": True}

                def _timeout_toggle_unreg_after_drop(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    if (
                        drop_once["armed"]
                        and "--method" in cmd
                        and cmd[cmd.index("--method") + 1].endswith(".unregister")
                        and linux_env.KDE_TOGGLE_COMPONENT in " ".join(cmd)
                    ):
                        drop_once["armed"] = False
                        store.run(cmd, **kw)
                        return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    return store.run(cmd, **kw)

                res_p0_drop = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="Shift+F9",
                    cancel_binding="F10",
                    cli_path=fake_cli_v2,
                    env=kde_env,
                    run_fn=_timeout_toggle_unreg_after_drop,
                )
                self.assertFalse(res_p0_drop["ok"])
                self.assertNotIn("rollback incomplete", res_p0_drop["error"].lower())
                st_p0_drop = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store.run)
                self.assertEqual(st_p0_drop["toggle"]["binding"], "F9")
                self.assertEqual(st_p0_drop["cancel"]["binding"], "Shift+F9")

                # 2. R2 P1 #2: Fresh install rollback MUST unregister remote BEFORE unlinking managed .desktop.
                #    When rollback unregister fails, keep managed .desktop so `hotkey remove` can clean up!
                store2 = _FakeKGlobalAccelStore()
                t_file.unlink(missing_ok=True)
                c_file.unlink(missing_ok=True)
                readback_armed = {"fail_after_set": False}

                def _fresh_readback_and_unreg_fail(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    m = cmd[cmd.index("--method") + 1].rsplit(".", 1)[-1]
                    if m == "setForeignShortcutKeys":
                        readback_armed["fail_after_set"] = True
                        return store2.run(cmd, **kw)
                    if m == "shortcutKeys" and readback_armed["fail_after_set"]:
                        readback_armed["fail_after_set"] = False
                        return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    if m == "unregister" and "'_launch'" in cmd:
                        return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    return store2.run(cmd, **kw)

                res_p1_keep = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9",
                    cancel_binding="Shift+F9",
                    cli_path=fake_cli,
                    env=kde_env,
                    run_fn=_fresh_readback_and_unreg_fail,
                )
                self.assertFalse(res_p1_keep["ok"])
                self.assertIn("rollback incomplete", res_p1_keep["error"].lower())
                self.assertTrue(
                    t_file.is_file(),
                    "managed .desktop MUST be kept when fresh-install rollback unregister fails",
                )
                # Subsequent `hotkey remove` can now cleanly remove both remote shortcut and .desktop
                res_cleanup = linux_hotkeys_kde.remove_kde_hotkeys(env=kde_env, run_fn=store2.run)
                self.assertTrue(res_cleanup["ok"], res_cleanup)
                self.assertFalse(t_file.is_file())
                self.assertNotIn(linux_env.KDE_TOGGLE_COMPONENT, store2.components)

                # Contrast: when rollback unregister succeeds, fresh-install .desktop IS unlinked cleanly
                store2.unloading_polls.clear()
                readback_armed2 = {"fail_after_set": False}

                def _fresh_readback_fail_unreg_ok(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    m = cmd[cmd.index("--method") + 1].rsplit(".", 1)[-1]
                    if m == "setForeignShortcutKeys":
                        readback_armed2["fail_after_set"] = True
                        return store2.run(cmd, **kw)
                    if m == "shortcutKeys" and readback_armed2["fail_after_set"]:
                        readback_armed2["fail_after_set"] = False
                        return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    return store2.run(cmd, **kw)

                res_p1_del = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9",
                    cancel_binding="Shift+F9",
                    cli_path=fake_cli,
                    env=kde_env,
                    run_fn=_fresh_readback_fail_unreg_ok,
                )
                self.assertFalse(res_p1_del["ok"])
                self.assertNotIn("rollback incomplete", res_p1_del["error"].lower())
                self.assertFalse(t_file.is_file(), "managed .desktop should be unlinked once unregister succeeds")
                self.assertNotIn(linux_env.KDE_TOGGLE_COMPONENT, store2.components)

                # 3. R2 P1 #3: Existing managed .desktop with EMPTY (disabled) bindings snapshot ->
                #    if readback fails after setForeignShortcutKeys, rollback MUST clear keys (@a(ai) [])!
                store3 = _FakeKGlobalAccelStore()
                res_seed3 = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store3.run
                )
                self.assertTrue(res_seed3["ok"], res_seed3)
                # Simulate user clearing toggle binding in Plasma System Settings while keeping managed .desktop
                store3.components[linux_env.KDE_TOGGLE_COMPONENT]["seqs"] = []
                empty_rb_armed = {"fail_once": False}

                def _fail_first_readback_after_set(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    m = cmd[cmd.index("--method") + 1].rsplit(".", 1)[-1]
                    if m == "setForeignShortcutKeys" and linux_env.KDE_TOGGLE_COMPONENT in " ".join(cmd):
                        if "@a(ai) []" not in " ".join(cmd):
                            empty_rb_armed["fail_once"] = True
                        return store3.run(cmd, **kw)
                    if m == "shortcutKeys" and empty_rb_armed["fail_once"]:
                        empty_rb_armed["fail_once"] = False
                        return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    return store3.run(cmd, **kw)

                res_empty_rb = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9",
                    cancel_binding="Shift+F9",
                    cli_path=fake_cli,
                    env=kde_env,
                    run_fn=_fail_first_readback_after_set,
                )
                self.assertFalse(res_empty_rb["ok"])
                st_empty_after = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store3.run)
                self.assertTrue(st_empty_after["ok"])
                self.assertFalse(
                    st_empty_after["toggle"]["registered"],
                    "previously disabled (empty-snapshot) toggle MUST stay disabled after rollback",
                )
                self.assertEqual(st_empty_after["toggle"]["binding"], "")
                clear_calls = [
                    a for m, a in store3.calls if m == "setForeignShortcutKeys" and "@a(ai) []" in a[1]
                ]
                self.assertTrue(clear_calls, f"expected @a(ai) [] clear call during rollback: {store3.calls}")

                # 4. Deadline budget invariant: rollback MUST NEVER extend past caller's absolute deadline.
                fake_clock = {"t": 100.0}
                caller_deadline = 104.0  # 4s total -> 1s rollback reserve, forward_deadline=103.0
                observed_timeouts: list[tuple[str, float, float]] = []
                store4 = _FakeKGlobalAccelStore()
                res_seed4 = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store4.run
                )
                self.assertTrue(res_seed4["ok"], res_seed4)

                def _clock_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    m = cmd[cmd.index("--method") + 1].rsplit(".", 1)[-1]
                    t_arg = float(kw["timeout"])
                    now_t = fake_clock["t"]
                    observed_timeouts.append((m, now_t, t_arg))
                    # Advance clock on setForeignShortcutKeys so forward_deadline (103.0) expires for readback,
                    # leaving [103.1, 104.0] strictly inside caller_deadline for rollback!
                    if m == "setForeignShortcutKeys" and "@a(ai) []" not in " ".join(cmd) and fake_clock["t"] < 103.0:
                        fake_clock["t"] = 103.1
                    return store4.run(cmd, **kw)

                with mock.patch("agent_voice_input.linux_hotkeys_kde.time.monotonic", side_effect=lambda: fake_clock["t"]):
                    res_dl = linux_hotkeys_kde.setup_kde_hotkeys(
                        binding="F8",
                        cancel_binding="Shift+F9",
                        cli_path=fake_cli,
                        env=kde_env,
                        deadline=caller_deadline,
                        run_fn=_clock_run,
                    )
                self.assertFalse(res_dl["ok"])
                self.assertTrue(observed_timeouts)
                for m_name, call_t, t_out in observed_timeouts:
                    self.assertLessEqual(
                        call_t + t_out,
                        caller_deadline + 1e-6,
                        f"{m_name} timeout={t_out} at t={call_t} exceeded caller deadline {caller_deadline}",
                    )
                # Confirm rollback actually ran inside the reserved [103.1, 104.0] window and restored F9
                st_dl = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store4.run)
                self.assertEqual(st_dl["toggle"]["binding"], "F9")

    def test_kde_r3_state_driven_rollback_half_unloaded_swap_new_slot_and_empty_exec(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xdg_data = root / "xdg_data"
            kga_dir = xdg_data / "kglobalaccel"
            kga_dir.mkdir(parents=True)
            fake_cli = root / "bin" / "agent-voice-input"
            fake_cli.parent.mkdir(parents=True)
            fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_cli.chmod(0o755)
            fake_cli_v2 = root / "bin" / "agent-voice-input-v2"
            fake_cli_v2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_cli_v2.chmod(0o755)
            kde_env = {
                "HOME": str(root),
                "XDG_DATA_HOME": str(xdg_data),
                "XDG_CURRENT_DESKTOP": "KDE",
                "XDG_SESSION_TYPE": "wayland",
                "PATH": "/usr/bin:/bin",
            }
            t_file = kga_dir / linux_env.KDE_TOGGLE_COMPONENT
            c_file = kga_dir / linux_env.KDE_CANCEL_COMPONENT

            with (
                mock.patch("agent_voice_input.linux_hotkeys_kde._resolve_gdbus_bin", return_value="/usr/bin/gdbus"),
                mock.patch("agent_voice_input.linux_hotkeys_kde.time.sleep", return_value=None),
            ):
                # 1. R3 P0: Half-unloaded KF5 window (_launch deleted, component STILL present
                #    for multiple getComponent polls) after unregister reply is lost.
                store_p0 = _FakeKGlobalAccelStore(unload_polls_before_gone=2)
                res_seed = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store_p0.run
                )
                self.assertTrue(res_seed["ok"], res_seed)

                # Confirm simulator faithfully reproduces KF5.92 half-unloaded trap:
                # empty-action doRegister does NOT recreate _launch and setForeignShortcutKeys silently drops writes.
                store_p0.calls.clear()
                drop_p0 = {"armed": True}

                def _half_unloaded_reply_lost(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    m = cmd[cmd.index("--method") + 1].rsplit(".", 1)[-1]
                    if (
                        drop_p0["armed"]
                        and m == "unregister"
                        and linux_env.KDE_TOGGLE_COMPONENT in " ".join(cmd)
                        and "'_launch'" in cmd
                    ):
                        drop_p0["armed"] = False
                        # Server deletes _launch & starts GC timer (unloading_polls=2), but D-Bus reply is lost.
                        store_p0.run(cmd, **kw)
                        return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    return store_p0.run(cmd, **kw)

                res_p0 = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="Shift+F9",
                    cancel_binding="F10",
                    cli_path=fake_cli_v2,
                    env=kde_env,
                    run_fn=_half_unloaded_reply_lost,
                )
                self.assertFalse(res_p0["ok"])
                self.assertNotIn("rollback incomplete", res_p0["error"].lower())
                st_p0 = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store_p0.run)
                self.assertEqual(st_p0["toggle"]["binding"], "F9", "toggle F9 MUST be restored after half-unloaded GC")
                self.assertEqual(st_p0["cancel"]["binding"], "Shift+F9")
                # Verify rollback waited for getComponent(NoSuchComponent) before doRegister on toggle
                toggle_methods = [
                    m for m, a in store_p0.calls if any(linux_env.KDE_TOGGLE_COMPONENT in x for x in a)
                ]
                self.assertIn("getComponent", toggle_methods)
                self.assertIn("doRegister", toggle_methods)
                self.assertLess(toggle_methods.index("getComponent"), toggle_methods.index("doRegister"))

                # Same half-unloaded window when component never unloads before deadline -> MUST name the slot
                store_p0_stuck = _FakeKGlobalAccelStore(unload_polls_before_gone=999)
                res_seed_s = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store_p0_stuck.run
                )
                self.assertTrue(res_seed_s["ok"], res_seed_s)
                drop_stuck = {"armed": True}
                fake_clock = {"t": 200.0}

                def _stuck_half_unloaded(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    m = cmd[cmd.index("--method") + 1].rsplit(".", 1)[-1]
                    fake_clock["t"] += 0.15
                    if (
                        drop_stuck["armed"]
                        and m == "unregister"
                        and linux_env.KDE_TOGGLE_COMPONENT in " ".join(cmd)
                        and "'_launch'" in cmd
                    ):
                        drop_stuck["armed"] = False
                        store_p0_stuck.run(cmd, **kw)
                        return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    return store_p0_stuck.run(cmd, **kw)

                with mock.patch("agent_voice_input.linux_hotkeys_kde.time.monotonic", side_effect=lambda: fake_clock["t"]):
                    res_stuck = linux_hotkeys_kde.setup_kde_hotkeys(
                        binding="F9",
                        cancel_binding="Shift+F9",
                        cli_path=fake_cli_v2,
                        env=kde_env,
                        deadline=202.0,
                        run_fn=_stuck_half_unloaded,
                    )
                self.assertFalse(res_stuck["ok"])
                self.assertIn("rollback incomplete", res_stuck["error"].lower())
                self.assertIn(linux_env.KDE_TOGGLE_COMPONENT, res_stuck["error"])

                # 2. R3 P1: Swap rollback where ONLY cancel existed beforehand (toggle is brand-new,
                #    existed=False), toggle steals cancel's Shift+F9 and succeeds, then cancel fails
                #    AND rollback unregister of toggle fails -> MUST keep toggle.desktop & report incomplete!
                t_file.unlink(missing_ok=True)
                c_file.unlink(missing_ok=True)
                store_p1 = _FakeKGlobalAccelStore()
                res_seed_p1 = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store_p1.run
                )
                self.assertTrue(res_seed_p1["ok"], res_seed_p1)
                # Simulate prior partial cleanup where toggle was removed but cancel remained
                t_file.unlink()
                store_p1.components.pop(linux_env.KDE_TOGGLE_COMPONENT, None)
                store_p1.unloading_polls.clear()

                def _swap_new_toggle_fail_cancel_and_unreg(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    m = cmd[cmd.index("--method") + 1].rsplit(".", 1)[-1]
                    joined = " ".join(cmd)
                    if m == "setForeignShortcutKeys" and linux_env.KDE_CANCEL_COMPONENT in joined:
                        return subprocess.CompletedProcess(cmd, 1, "", "simulated cancel set error")
                    if m == "unregister" and linux_env.KDE_TOGGLE_COMPONENT in joined and "'_launch'" in cmd:
                        return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    return store_p1.run(cmd, **kw)

                res_p1 = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="Shift+F9",
                    cancel_binding="F10",
                    cli_path=fake_cli,
                    env=kde_env,
                    run_fn=_swap_new_toggle_fail_cancel_and_unreg,
                )
                self.assertFalse(res_p1["ok"])
                self.assertIn("rollback incomplete", res_p1["error"].lower())
                self.assertTrue(
                    t_file.is_file(),
                    "brand-new toggle .desktop MUST be preserved when swap rollback unregister fails",
                )
                # Subsequent `hotkey remove` can cleanly unregister & delete the preserved file
                res_p1_rm = linux_hotkeys_kde.remove_kde_hotkeys(env=kde_env, run_fn=store_p1.run)
                self.assertTrue(res_p1_rm["ok"], res_p1_rm)
                self.assertFalse(t_file.exists())
                self.assertFalse(c_file.exists())

                # 3. R3 Item 3: Empty-snapshot slot + Exec= update + rollback unregister fails ->
                #    MUST still clear newly written key via @a(ai) [] so new key does not stay active!
                store_emp = _FakeKGlobalAccelStore()
                res_seed_e = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9", cancel_binding="Shift+F9", cli_path=fake_cli, env=kde_env, run_fn=store_emp.run
                )
                self.assertTrue(res_seed_e["ok"], res_seed_e)
                # User disabled toggle shortcut while keeping managed .desktop
                store_emp.components[linux_env.KDE_TOGGLE_COMPONENT]["seqs"] = []
                emp_state = {"after_set": False}

                def _empty_exec_fail_readback_and_rb_unreg(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
                    m = cmd[cmd.index("--method") + 1].rsplit(".", 1)[-1]
                    joined = " ".join(cmd)
                    if m == "setForeignShortcutKeys" and linux_env.KDE_TOGGLE_COMPONENT in joined:
                        if "@a(ai) []" not in joined:
                            emp_state["after_set"] = True
                        return store_emp.run(cmd, **kw)
                    if m == "shortcutKeys" and emp_state["after_set"]:
                        emp_state["after_set"] = False
                        return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    if (
                        m == "unregister"
                        and linux_env.KDE_TOGGLE_COMPONENT in joined
                        and "'_launch'" in cmd
                        and str(fake_cli_v2) in t_file.read_text(encoding="utf-8")
                    ):
                        # Fail ONLY the rollback unregister after new Exec= was written
                        return subprocess.CompletedProcess(cmd, 1, "", "DBus.Error.NoReply")
                    return store_emp.run(cmd, **kw)

                res_emp = linux_hotkeys_kde.setup_kde_hotkeys(
                    binding="F9",
                    cancel_binding="Shift+F9",
                    cli_path=fake_cli_v2,
                    env=kde_env,
                    run_fn=_empty_exec_fail_readback_and_rb_unreg,
                )
                self.assertFalse(res_emp["ok"])
                self.assertIn("rollback incomplete", res_emp["error"].lower())
                st_emp = linux_hotkeys_kde.get_kde_hotkey_status(env=kde_env, run_fn=store_emp.run)
                self.assertFalse(
                    st_emp["toggle"]["registered"],
                    "newly written F9 MUST be cleared even when Exec= rollback unregister fails",
                )
                self.assertEqual(st_emp["toggle"]["binding"], "")
                clear_calls = [
                    a for m, a in store_emp.calls if m == "setForeignShortcutKeys" and "@a(ai) []" in a[1]
                ]
                self.assertTrue(clear_calls, f"expected @a(ai) [] clear call: {store_emp.calls}")

    def test_scenario5_linux_center_hud_urgency_close_and_standalone_alert_protection(self) -> None:
        """Scenario 5: Linux maps all 23 CENTER_HUD_STATES to urgency=('byte', 2) (non-center
        stays urgency=1; retryable failure states keep standalone alert with transient=False,
        expire_ms=15000, and replaces_id=0 while 'error' stays transient toast with urgency=2
        and expire_ms=15000), initial_silence uses expire_ms=0 and CloseNotification on
        hide_toast, and during active center protection (both initial_silence and timed
        max_duration) all 5 RETRYABLE_FAILURE_HUD_STATES route to standalone alert with
        clear_toast=False without bumping _hud_toast_gen, clearing pending toast, cancelling
        toast timer, or closing the active centered toast.
        """
        from agent_voice_input.config import AsrConfig, AudioConfig, HotkeyConfig, RefinerConfig
        from agent_voice_input.daemon import VoiceInputDaemon
        from agent_voice_input.hud import (
            CENTER_HUD_STATES,
            RETRYABLE_FAILURE_HUD_STATES,
            TERMINAL_FAILURE_HUD_STATES,
        )
        from agent_voice_input.session_ctx import SessionTracker

        # 1. Verify _run_gdbus_notify encodes urgency=('byte', 2) vs ('byte', 1) on the real gdbus argv
        plat_cmd = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        captured_cmds: list[list[str]] = []

        def _fake_subproc_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            captured_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "(uint32 701,)\n", "")

        try:
            with (
                mock.patch.object(plat_cmd, "_which", return_value="/usr/bin/gdbus"),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=_fake_subproc_run),
            ):
                ok_u2, nid_u2 = plat_cmd._run_gdbus_notify(
                    replaces_id=0, summary="center alert", expire_ms=4000, urgency=2
                )
                ok_u1, nid_u1 = plat_cmd._run_gdbus_notify(
                    replaces_id=0, summary="normal toast", expire_ms=2200, urgency=1
                )
            self.assertTrue(ok_u2)
            self.assertEqual(nid_u2, 701)
            self.assertTrue(ok_u1)
            self.assertEqual(nid_u1, 701)
            self.assertIn("'urgency': <byte 2>", " ".join(captured_cmds[0]))
            self.assertIn("'urgency': <byte 1>", " ".join(captured_cmds[1]))
        finally:
            plat_cmd.close()

        # 2. Verify all 17 CENTER_HUD_STATES emit urgency=2 (retryable failure subset stays on
        #    detached non-transient alert slot with replaces_id=0; 'error' and other 13 stay on
        #    transient toast slot), non-center emits urgency=1, and initial_silence uses expire_ms=0
        #    + exact CloseNotification on hide_toast.
        notify_log: list[dict[str, Any]] = []
        close_log: list[int] = []
        notify_ev = threading.Event()
        close_ev = threading.Event()
        next_id = [800]

        def _fake_notify(
            *,
            replaces_id: int,
            summary: str,
            expire_ms: int,
            transient: bool = True,
            urgency: int = 1,
        ) -> tuple[bool, int | None]:
            next_id[0] += 1
            nid = replaces_id if replaces_id > 0 else next_id[0]
            notify_log.append(
                {
                    "replaces_id": replaces_id,
                    "summary": summary,
                    "expire_ms": expire_ms,
                    "transient": transient,
                    "urgency": urgency,
                    "nid": nid,
                }
            )
            notify_ev.set()
            return True, nid

        def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            close_log.append(notify_id)
            close_ev.set()
            return True

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        with (
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                for st in sorted(CENTER_HUD_STATES):
                    notify_ev.clear()
                    plat.hud(st, clear_main=False)
                    self.assertTrue(notify_ev.wait(timeout=3.0), f"center state {st} did not notify")
                    self.assertEqual(notify_log[-1]["urgency"], 2, f"{st} must use urgency=2")
                    if st in RETRYABLE_FAILURE_HUD_STATES:
                        self.assertFalse(
                            notify_log[-1]["transient"],
                            f"{st} must stay on standalone non-transient alert slot",
                        )
                        self.assertEqual(notify_log[-1]["replaces_id"], 0, f"{st} must use replaces_id=0")
                    else:
                        self.assertTrue(notify_log[-1]["transient"], f"{st} must stay on transient toast slot")
                    if st in TERMINAL_FAILURE_HUD_STATES:
                        self.assertEqual(notify_log[-1]["expire_ms"], 15000, f"{st} must use 15000ms")
                    if st == "initial_silence":
                        self.assertEqual(notify_log[-1]["expire_ms"], 0)
                        silence_nid = notify_log[-1]["nid"]
                        plat.hud("hide_toast")
                        dl_s = time.monotonic() + 3.0
                        while time.monotonic() < dl_s and silence_nid not in close_log:
                            time.sleep(0.005)
                        self.assertIn(silence_nid, close_log)
                    elif st == "max_duration_warn":
                        self.assertEqual(notify_log[-1]["expire_ms"], 15000)
                        warn_nid = notify_log[-1]["nid"]
                        plat.hud("hide_toast")
                        dl_w = time.monotonic() + 3.0
                        while time.monotonic() < dl_w and warn_nid not in close_log:
                            time.sleep(0.005)
                        self.assertIn(warn_nid, close_log)

                for normal_st in (
                    "recording",
                    "done",
                    "copied",
                    "empty",
                    "cancelled",
                    "audio_recovered",
                    "refiner_fallback",
                ):
                    notify_ev.clear()
                    plat.hud(normal_st, clear_main=False)
                    self.assertTrue(notify_ev.wait(timeout=3.0), f"normal state {normal_st} did not notify")
                    self.assertEqual(notify_log[-1]["urgency"], 1, f"{normal_st} must keep urgency=1")
            finally:
                plat.close()

        # 3. Daemon + LinuxPlatform: during active initial_silence AND timed max_duration protection,
        #    all 5 RETRYABLE_FAILURE_HUD_STATES route to standalone alert (transient=False) with
        #    clear_toast=False, preserving _hud_toast_gen, _hud_pending_toast, toast timer, and
        #    never closing the active centered toast!
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rt = base / "rt"
            rt.mkdir(mode=0o700)
            now_box = [500.0]
            env = {"HOME": str(base), "DASHSCOPE_API_KEY": "sk-test-key", **_WAYLAND_ENV}
            cfg = Config(
                asr=AsrConfig(provider="dashscope"),
                refiner=RefinerConfig(provider="off", include_git_status=False),
                audio=AudioConfig(beep=False, tail_drain_sec=0.0),
                hotkey=HotkeyConfig(debounce_ms=0, scope="all"),
            )
            lplat = platform_linux.LinuxPlatform(cfg, env=env)
            self.assertTrue(getattr(lplat, "_hud_has_standalone_failure_slot", False))

            alert_notify_log: list[dict[str, Any]] = []
            alert_close_log: list[int] = []
            ev_n = threading.Event()
            gate_armed = [False]
            in_notify_ev = threading.Event()
            release_notify_ev = threading.Event()
            release_notify_ev.set()

            def _notify_2(
                *,
                replaces_id: int,
                summary: str,
                expire_ms: int,
                transient: bool = True,
                urgency: int = 1,
            ) -> tuple[bool, int | None]:
                if gate_armed[0]:
                    gate_armed[0] = False
                    in_notify_ev.set()
                    release_notify_ev.wait(timeout=5.0)
                next_id[0] += 1
                nid = replaces_id if replaces_id > 0 else next_id[0]
                alert_notify_log.append(
                    {
                        "replaces_id": replaces_id,
                        "summary": summary,
                        "expire_ms": expire_ms,
                        "transient": transient,
                        "urgency": urgency,
                        "nid": nid,
                    }
                )
                ev_n.set()
                return True, nid

            def _close_2(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
                del timeout_sec
                alert_close_log.append(notify_id)
                return True

            daemon = VoiceInputDaemon(
                cfg,
                env=env,
                runtime_dir=rt,
                platform=lplat,
                tracker=SessionTracker(home_dir=base, runtime_dir=rt, proc_root=None, env=env),
                clock_fn=lambda: now_box[0],
                paste_settle_sec=0.0,
            )
            with (
                mock.patch.object(lplat, "_run_gdbus_notify", side_effect=_notify_2),
                mock.patch.object(lplat, "_run_gdbus_close", side_effect=_close_2),
                mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
            ):
                try:
                    # Activate timed center protection: max_duration (5000ms) -> arms toast auto-close timer
                    ev_n.clear()
                    daemon._hud("max_duration", clear_main=False)
                    self.assertTrue(ev_n.wait(timeout=3.0))
                    self.assertEqual(alert_notify_log[-1]["urgency"], 2)
                    dl = time.monotonic() + 3.0
                    while time.monotonic() < dl:
                        with lplat._hud_cv:
                            if lplat._hud_toast_id > 0 and "toast" in lplat._hud_timers:
                                break
                        time.sleep(0.005)
                    with lplat._hud_cv:
                        saved_toast_id = lplat._hud_toast_id
                        saved_toast_gen = lplat._hud_toast_gen
                        saved_timer = lplat._hud_timers.get("toast")
                        self.assertGreater(saved_toast_id, 0)
                        self.assertIsNotNone(saved_timer)

                    # Emit all 5 RETRYABLE_FAILURE_HUD_STATES during active max_duration protection
                    for rf_st in sorted(RETRYABLE_FAILURE_HUD_STATES):
                        ev_n.clear()
                        daemon._hud(rf_st, clear_main=False)
                        self.assertTrue(ev_n.wait(timeout=3.0), f"{rf_st} did not emit standalone alert")
                        rec = alert_notify_log[-1]
                        self.assertFalse(rec["transient"], f"{rf_st} must use standalone persistent alert")
                        self.assertEqual(rec["replaces_id"], 0)
                        expected_urg = 2 if rf_st in CENTER_HUD_STATES else 1
                        self.assertEqual(rec["urgency"], expected_urg, f"{rf_st} urgency mismatch")

                    # Verify active centered toast was untouched (gen, id, timer intact, zero CloseNotification)
                    with lplat._hud_cv:
                        self.assertEqual(lplat._hud_toast_id, saved_toast_id)
                        self.assertEqual(lplat._hud_toast_gen, saved_toast_gen)
                        self.assertIs(lplat._hud_timers.get("toast"), saved_timer)
                    self.assertNotIn(saved_toast_id, alert_close_log)

                    # Regression: when a new utterance activates persistent initial_silence protection,
                    # a prior background utterance hitting any RETRYABLE_FAILURE_HUD_STATES (including
                    # the newly centered error_retry / asr_empty_retry / paste_failed_retry) MUST NOT
                    # be swallowed by daemon's initial_silence guard on Linux; it must still emit to
                    # the standalone alert slot with clear_toast=False while keeping initial_silence intact.
                    ev_n.clear()
                    with daemon._hud_lock:
                        daemon._emit_initial_silence_toast_unlocked(seq_id=42, state="low_level")
                    self.assertTrue(ev_n.wait(timeout=3.0), "initial_silence did not notify")
                    with lplat._hud_cv:
                        sil_published = lplat._hud_cv.wait_for(
                            lambda: (
                                lplat._hud_toast_id > 0
                                and lplat._hud_toast_id_gen == lplat._hud_toast_gen
                                and "toast" not in lplat._hud_timers
                            ),
                            timeout=3.0,
                        )
                        self.assertTrue(sil_published, "initial_silence did not publish to toast slot")
                        sil_toast_id = lplat._hud_toast_id
                        sil_toast_gen = lplat._hud_toast_gen
                        self.assertGreater(sil_toast_id, 0)
                    for rf_st in sorted(RETRYABLE_FAILURE_HUD_STATES):
                        ev_n.clear()
                        daemon._hud(rf_st, clear_main=False)
                        self.assertTrue(
                            ev_n.wait(timeout=3.0),
                            f"{rf_st} was swallowed during active initial_silence on Linux",
                        )
                        rec = alert_notify_log[-1]
                        self.assertFalse(rec["transient"], f"{rf_st} must remain standalone non-transient alert")
                        self.assertEqual(rec["replaces_id"], 0)
                        self.assertEqual(
                            rec["urgency"],
                            2 if rf_st in CENTER_HUD_STATES else 1,
                            f"{rf_st} urgency mismatch during initial_silence",
                        )
                    # Non-terminal centered alert ('queue_full') IS still protected by initial_silence on toast slot
                    before_q_count = len(alert_notify_log)
                    daemon._hud("queue_full", clear_main=False)
                    with daemon._hud_lock:
                        self.assertEqual(daemon._initial_silence_toast_seq, 42)
                    with lplat._hud_cv:
                        self.assertEqual(lplat._hud_toast_id, sil_toast_id)
                        self.assertEqual(lplat._hud_toast_gen, sil_toast_gen)
                    self.assertEqual(len(alert_notify_log), before_q_count)
                    self.assertNotIn(sil_toast_id, alert_close_log)
                    # Non-standalone terminal failure ('error') DOES preempt initial_silence on toast slot
                    ev_n.clear()
                    daemon._hud("error", clear_main=False)
                    self.assertTrue(ev_n.wait(timeout=3.0), "terminal 'error' must preempt initial_silence")
                    self.assertEqual(alert_notify_log[-1]["urgency"], 2)
                    self.assertEqual(alert_notify_log[-1]["expire_ms"], 15000)
                    with daemon._hud_lock:
                        self.assertIsNone(daemon._initial_silence_toast_seq)
                    daemon._dismiss_initial_silence_toast(42, clear_timed=True)

                    # Idle cancel (P0-1 + P1-3) closes active Linux standalone alert slot immediately
                    ev_n.clear()
                    daemon._hud("error_retry", clear_main=True)
                    self.assertTrue(ev_n.wait(timeout=3.0), "idle error_retry did not notify")
                    idle_alert_id = int(alert_notify_log[-1]["nid"])
                    dl_a = time.monotonic() + 3.0
                    while time.monotonic() < dl_a:
                        with lplat._hud_cv:
                            if idle_alert_id in lplat._hud_alert_ids:
                                break
                        time.sleep(0.005)
                    with lplat._hud_cv:
                        self.assertIn(idle_alert_id, lplat._hud_alert_ids)
                    idle_c_res = daemon.handle_cancel()
                    self.assertTrue(idle_c_res["ok"])
                    self.assertTrue(idle_c_res.get("dismissed_toast"))
                    dl_c = time.monotonic() + 3.0
                    while time.monotonic() < dl_c and idle_alert_id not in alert_close_log:
                        time.sleep(0.005)
                    self.assertIn(idle_alert_id, alert_close_log)

                    # Also verify a real pending (not-yet-sent) centered toast enqueued via hud()
                    # is preserved intact when a standalone failure alert arrives with clear_toast=False.
                    in_notify_ev.clear()
                    release_notify_ev.clear()
                    gate_armed[0] = True
                    try:
                        # Park the worker deterministically inside _notify_2 while we enqueue both items.
                        lplat.hud("recognizing", clear_main=False, clear_toast=False)
                        self.assertTrue(in_notify_ev.wait(timeout=3.0), "worker did not enter gated notify")
                        base_count = len(alert_notify_log)

                        lplat.hud("initial_silence", clear_main=False)
                        with lplat._hud_cv:
                            pending_before = lplat._hud_pending_toast
                            gen_before_pending = lplat._hud_toast_gen
                            self.assertIsNotNone(pending_before)
                            assert pending_before is not None
                            self.assertEqual(pending_before["slot"], "toast")
                            self.assertEqual(pending_before["state"], "initial_silence")
                            self.assertEqual(pending_before["gen"], gen_before_pending)

                        lplat.hud("error_retry", clear_main=False, clear_toast=False)
                        with lplat._hud_cv:
                            self.assertEqual(lplat._hud_toast_gen, gen_before_pending)
                            self.assertIs(lplat._hud_pending_toast, pending_before)
                            self.assertTrue(
                                any(item["state"] == "error_retry" for item in lplat._hud_pending_alerts)
                            )
                    finally:
                        release_notify_ev.set()

                    # Wait for gated main + standalone alert + pending centered toast to drain cleanly.
                    dl_drain = time.monotonic() + 3.0
                    while time.monotonic() < dl_drain:
                        if len(alert_notify_log) >= base_count + 3:
                            break
                        time.sleep(0.005)
                    self.assertGreaterEqual(len(alert_notify_log), base_count + 3)
                    drained = alert_notify_log[base_count:]
                    self.assertTrue(any(r["transient"] is False and r["replaces_id"] == 0 for r in drained))
                    self.assertTrue(
                        any(r["transient"] is True and r["urgency"] == 2 and r["expire_ms"] == 0 for r in drained)
                    )
                finally:
                    daemon.close()

    def test_max_duration_warn_replace_failure_and_backoff_do_not_linger_forever(self) -> None:
        """P2-3 regression: Linux max_duration_warn uses finite expire_ms (15000ms), and if the final
        max_duration replacement Notify fails or is skipped during D-Bus backoff, a bounded post-backoff
        auto-close timer closes the stale countdown notification instead of leaving it pinned forever."""
        notify_calls: list[dict[str, Any]] = []
        close_calls: list[int] = []
        notify_ev = threading.Event()
        close_ev = threading.Event()
        fail_next_notify = [False]
        next_nid = [77]

        def _fake_notify(
            *,
            replaces_id: int,
            summary: str,
            expire_ms: int,
            transient: bool = True,
            urgency: int = 1,
        ) -> tuple[bool, int | None]:
            notify_calls.append(
                {
                    "replaces_id": replaces_id,
                    "summary": summary,
                    "expire_ms": expire_ms,
                    "transient": transient,
                    "urgency": urgency,
                }
            )
            notify_ev.set()
            if fail_next_notify[0]:
                fail_next_notify[0] = False
                return False, None
            nid = next_nid[0]
            next_nid[0] += 1
            return True, nid

        def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            close_calls.append(notify_id)
            close_ev.set()
            return True

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        with (
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
            mock.patch("agent_voice_input.platform_linux.HUD_BACKOFF_INITIAL_SEC", 0.05),
        ):
            try:
                # 1) Emit max_duration_warn -> nid=77 with finite 15000ms expire_ms and active auto-close timer
                notify_ev.clear()
                plat.hud("max_duration_warn", duration_ms=15000, layer="toast", clear_main=False)
                self.assertTrue(notify_ev.wait(timeout=3.0))
                self.assertEqual(notify_calls[-1]["expire_ms"], 15000)
                self.assertEqual(notify_calls[-1]["urgency"], 2)
                dl = time.monotonic() + 2.0
                while time.monotonic() < dl:
                    with plat._hud_cv:
                        if plat._hud_toast_id == 77 and "toast" in plat._hud_timers:
                            break
                    time.sleep(0.005)
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 77)
                    self.assertIn("toast", plat._hud_timers)

                # 2) Final max_duration replacement Notify FAILS -> enters backoff AND schedules bounded
                #    post-backoff close of stale nid=77 so it never lingers forever!
                fail_next_notify[0] = True
                notify_ev.clear()
                close_ev.clear()
                plat.hud("max_duration", clear_main=False)
                self.assertTrue(notify_ev.wait(timeout=3.0))
                self.assertEqual(notify_calls[-1]["replaces_id"], 77)
                self.assertTrue(
                    close_ev.wait(timeout=3.0),
                    "stale max_duration_warn nid=77 was never closed after failed replacement Notify",
                )
                self.assertIn(77, close_calls)
                dl2 = time.monotonic() + 2.0
                while time.monotonic() < dl2:
                    with plat._hud_cv:
                        if plat._hud_toast_id == 0:
                            break
                    time.sleep(0.005)
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 0)

                # 3) Replacement arriving while ALREADY in backoff also schedules post-backoff cleanup of stale nid=78
                notify_ev.clear()
                plat.hud("max_duration_warn", duration_ms=15000, layer="toast", clear_main=False)
                self.assertTrue(notify_ev.wait(timeout=3.0))
                dl3 = time.monotonic() + 2.0
                while time.monotonic() < dl3:
                    with plat._hud_cv:
                        if plat._hud_toast_id == 78:
                            break
                    time.sleep(0.005)
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 78)
                plat._record_hud_failure()
                close_ev.clear()
                plat.hud("max_duration", clear_main=False)
                self.assertTrue(
                    close_ev.wait(timeout=3.0),
                    "stale max_duration_warn nid=78 was never closed after backoff-skipped replacement",
                )
                self.assertIn(78, close_calls)
            finally:
                plat.close()

    def test_hud_pending_close_retained_across_backoff_and_closed_on_recovery(self) -> None:
        """D-03: explicit hide during D-Bus backoff is retained (no drop, no busy-wait) and closed on recovery."""
        clock = [2000.0]
        notify_ev = threading.Event()
        close_ev = threading.Event()
        waited_backoff = threading.Event()
        closed_ids: list[int] = []

        def _fake_notify(*, replaces_id: int, summary: str, expire_ms: int, urgency: int = 1) -> tuple[bool, int | None]:
            del replaces_id, summary, expire_ms, urgency
            notify_ev.set()
            return True, 601

        def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            closed_ids.append(notify_id)
            close_ev.set()
            return True

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        orig_wait = plat._hud_cv.wait

        def _tracking_wait(timeout: float | None = None) -> bool:
            if timeout is not None and timeout > 0.0 and plat._hud_pending_closes and clock[0] < plat._hud_backoff_until:
                waited_backoff.set()
            return orig_wait(timeout=timeout)

        with (
            mock.patch("agent_voice_input.platform_linux.time.monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
            mock.patch.object(plat._hud_cv, "wait", side_effect=_tracking_wait),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                plat.hud("initial_silence", text="! No mic", layer="toast", clear_main=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                # Wait until worker records toast id
                with plat._hud_cv:
                    plat._hud_cv.wait_for(lambda: plat._hud_toast_id == 601, timeout=2.0)
                self.assertEqual(plat._hud_toast_id, 601)

                # Arm backoff window, then issue explicit hide_toast during backoff
                plat._record_hud_failure()
                backoff_until = plat._hud_backoff_until
                plat.hud("hide_toast")
                self.assertTrue(waited_backoff.wait(timeout=2.0))
                self.assertEqual(closed_ids, [])
                with plat._hud_cv:
                    self.assertEqual(len(plat._hud_pending_closes), 1)
                    self.assertEqual(plat._hud_pending_closes[0][2], 601)

                # Advance clock past backoff and wake worker -> old id 601 is closed cleanly
                clock[0] = backoff_until + 0.1
                with plat._hud_cv:
                    plat._hud_cv.notify_all()
                self.assertTrue(close_ev.wait(timeout=2.0))
                self.assertEqual(closed_ids, [601])
                with plat._hud_cv:
                    plat._hud_cv.wait_for(lambda: plat._hud_toast_id == 0 and not plat._hud_pending_closes, timeout=2.0)
                    self.assertEqual(plat._hud_toast_id, 0)
                    self.assertEqual(plat._hud_pending_closes, [])
            finally:
                plat.close()

    def test_hud_final_main_notify_failure_and_backoff_closes_stale_persistent_id(self) -> None:
        """Finite final main HUD (done/copied) failing or hitting backoff schedules close for stale persistent main ID."""
        for mode in ("transient_failure", "during_backoff", "persistent_update_ignored", "superseded_by_new_recording"):
            with self.subTest(mode=mode):
                clock = [2500.0]
                notify_calls: list[tuple[int, str, int]] = []
                closed_ids: list[int] = []
                close_ev = threading.Event()
                cleanup_done_ev = threading.Event()
                next_id = [801]
                fail_next = [False]
                timers: list[object] = []

                class _FakeTimer:
                    def __init__(self, interval: float, fn: object) -> None:
                        self.interval = float(interval)
                        self.fn = fn
                        self.daemon = False
                        self.started = False
                        self.cancelled = False
                        timers.append(self)

                    def start(self) -> None:
                        self.started = True

                    def cancel(self) -> None:
                        self.cancelled = True

                    def fire(self) -> None:
                        self.fn()  # type: ignore[operator]

                def _fake_notify(
                    *, replaces_id: int, summary: str, expire_ms: int, urgency: int = 1
                ) -> tuple[bool, int | None]:
                    del urgency
                    notify_calls.append((replaces_id, summary, expire_ms))
                    if fail_next[0]:
                        fail_next[0] = False
                        return False, None
                    nid = replaces_id if replaces_id > 0 else next_id[0]
                    return True, nid

                def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
                    del timeout_sec
                    closed_ids.append(notify_id)
                    close_ev.set()
                    return True

                plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
                orig_cleanup = plat._schedule_stale_hud_cleanup_on_replace_fail

                def _spy_cleanup(notify_item: dict[str, object], replaces_id: int) -> None:
                    try:
                        orig_cleanup(notify_item, replaces_id)
                    finally:
                        cleanup_done_ev.set()

                with (
                    mock.patch("agent_voice_input.platform_linux.time.monotonic", side_effect=lambda: clock[0]),
                    mock.patch("agent_voice_input.platform_linux.threading.Timer", _FakeTimer),
                    mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
                    mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
                    mock.patch.object(
                        plat, "_schedule_stale_hud_cleanup_on_replace_fail", side_effect=_spy_cleanup
                    ),
                    mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
                    mock.patch("agent_voice_input.platform_linux.HUD_BACKOFF_INITIAL_SEC", 0.05),
                ):
                    try:
                        # Step 1: Persistent recording main notification succeeds with id=801
                        plat.hud("recording", text="Recording...", layer="main")
                        with plat._hud_cv:
                            self.assertTrue(
                                plat._hud_cv.wait_for(lambda: plat._hud_main_id == 801, timeout=2.0)
                            )
                        self.assertEqual(notify_calls, [(0, "Recording...", 0)])
                        self.assertEqual(timers, [])

                        if mode == "transient_failure":
                            fail_next[0] = True
                            plat.hud("done", text="Done", duration_ms=1200, layer="main")
                            self.assertTrue(cleanup_done_ev.wait(timeout=2.0))
                            self.assertEqual(
                                notify_calls, [(0, "Recording...", 0), (801, "Done", 1200)]
                            )
                            self.assertEqual(len(timers), 1)
                            tmr = timers[0]
                            self.assertTrue(tmr.started)  # type: ignore[attr-defined]
                            self.assertLess(tmr.interval, 0.5)  # type: ignore[attr-defined]
                            # Advance virtual clock past backoff, then deterministically fire cleanup timer
                            clock[0] = plat._hud_backoff_until + 0.1
                            tmr.fire()  # type: ignore[attr-defined]
                            self.assertTrue(close_ev.wait(timeout=2.0))
                            self.assertEqual(closed_ids, [801])
                            with plat._hud_cv:
                                self.assertTrue(
                                    plat._hud_cv.wait_for(lambda: plat._hud_main_id == 0, timeout=2.0)
                                )
                        elif mode == "during_backoff":
                            plat._record_hud_failure()
                            plat.hud("copied", text="Copied", duration_ms=1500, layer="main")
                            self.assertTrue(cleanup_done_ev.wait(timeout=2.0))
                            # Must NOT invoke Notify during backoff; only the initial recording call occurred
                            self.assertEqual(notify_calls, [(0, "Recording...", 0)])
                            self.assertEqual(len(timers), 1)
                            tmr = timers[0]
                            self.assertTrue(tmr.started)  # type: ignore[attr-defined]
                            self.assertLess(tmr.interval, 0.5)  # type: ignore[attr-defined]
                            clock[0] = plat._hud_backoff_until + 0.1
                            tmr.fire()  # type: ignore[attr-defined]
                            self.assertTrue(close_ev.wait(timeout=2.0))
                            self.assertEqual(closed_ids, [801])
                            with plat._hud_cv:
                                self.assertTrue(
                                    plat._hud_cv.wait_for(lambda: plat._hud_main_id == 0, timeout=2.0)
                                )
                        elif mode == "persistent_update_ignored":
                            # Persistent refining update (expire_ms=0) failing must NOT schedule auto-close
                            fail_next[0] = True
                            plat.hud("refining", text="Refining...", duration_ms=0, layer="main")
                            # Deterministic sync AFTER cleanup decision completes
                            self.assertTrue(cleanup_done_ev.wait(timeout=2.0))
                            self.assertEqual(
                                notify_calls, [(0, "Recording...", 0), (801, "Refining...", 0)]
                            )
                            self.assertEqual(timers, [])
                            with plat._hud_cv:
                                self.assertNotIn("main", plat._hud_timers)
                                self.assertEqual(plat._hud_pending_closes, [])
                                self.assertEqual(plat._hud_main_id, 801)
                            self.assertEqual(closed_ids, [])
                        else:
                            # superseded_by_new_recording: done fails -> new recording starts -> firing
                            # the stale old-gen timer callback MUST NOT close the new recording HUD
                            fail_next[0] = True
                            plat.hud("done", text="Done", duration_ms=1200, layer="main")
                            self.assertTrue(cleanup_done_ev.wait(timeout=2.0))
                            self.assertEqual(len(timers), 1)
                            stale_tmr = timers[0]
                            self.assertTrue(stale_tmr.started)  # type: ignore[attr-defined]

                            clock[0] = plat._hud_backoff_until + 0.1
                            plat.hud("recording", text="Recording again...", layer="main")
                            with plat._hud_cv:
                                self.assertTrue(
                                    plat._hud_cv.wait_for(
                                        lambda: plat._hud_pending_main is None
                                        and plat._hud_main_id_gen == plat._hud_main_gen,
                                        timeout=2.0,
                                    )
                                )
                            self.assertTrue(stale_tmr.cancelled)  # type: ignore[attr-defined]
                            # Actively invoke the old-gen callback to prove gen guard blocks late timer race
                            stale_tmr.fire()  # type: ignore[attr-defined]
                            with plat._hud_cv:
                                self.assertEqual(plat._hud_main_id, 801)
                                self.assertEqual(plat._hud_main_id_gen, plat._hud_main_gen)
                                self.assertEqual(plat._hud_pending_closes, [])
                            self.assertEqual(closed_ids, [])
                            self.assertEqual(
                                notify_calls,
                                [
                                    (0, "Recording...", 0),
                                    (801, "Done", 1200),
                                    (801, "Recording again...", 0),
                                ],
                            )
                    finally:
                        plat.close()

    def test_hud_close_transient_failure_retries_and_bounded_max_retries_drops(self) -> None:
        """D-03 / R2-02 / R3-01: failed CloseNotification retries with per-entry backoff without global backoff, and preserves slot ID with exhausted marker on exhaustion."""
        clock = [3000.0]
        notify_ev = threading.Event()
        retry_wait_ev = threading.Event()
        idle_wait_ev = threading.Event()
        close_outcomes: list[bool] = [False, True]
        close_calls: list[int] = []
        next_nid = [701]

        def _fake_notify(*, replaces_id: int, summary: str, expire_ms: int, urgency: int = 1) -> tuple[bool, int | None]:
            del replaces_id, summary, expire_ms, urgency
            nid = next_nid[0]
            next_nid[0] += 1
            notify_ev.set()
            return True, nid

        def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            close_calls.append(notify_id)
            return close_outcomes.pop(0) if close_outcomes else False

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        orig_wait = plat._hud_cv.wait

        def _tracking_wait(timeout: float | None = None) -> bool:
            if timeout is not None and timeout > 0.0 and plat._hud_pending_closes:
                retry_wait_ev.set()
            elif timeout is None and not plat._hud_pending_closes:
                idle_wait_ev.set()
            return orig_wait(timeout=timeout)

        with (
            mock.patch("agent_voice_input.platform_linux.time.monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
            mock.patch.object(plat._hud_cv, "wait", side_effect=_tracking_wait),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) Transient failure -> requeued with per-entry retry (no global backoff) -> succeeds on retry
                plat.hud("recording", text="Rec", layer="main")
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(plat._hud_cv.wait_for(lambda: plat._hud_main_id == 701, timeout=2.0))

                retry_wait_ev.clear()
                plat.hud("hide")
                self.assertTrue(retry_wait_ev.wait(timeout=2.0))
                self.assertEqual(close_calls, [701])
                with plat._hud_cv:
                    self.assertEqual(len(plat._hud_pending_closes), 1)
                    self.assertEqual(plat._hud_pending_closes[0][3], 1)
                    self.assertEqual(plat._hud_backoff_until, 0.0)
                    next_due = plat._hud_pending_closes[0][4]
                    self.assertGreater(next_due, clock[0])

                idle_wait_ev.clear()
                clock[0] = next_due + 0.1
                with plat._hud_cv:
                    plat._hud_cv.notify_all()
                self.assertTrue(idle_wait_ev.wait(timeout=2.0))
                self.assertEqual(close_calls, [701, 701])
                with plat._hud_cv:
                    self.assertEqual(plat._hud_main_id, 0)
                    self.assertEqual(plat._hud_main_id_gen, 0)
                    self.assertEqual(plat._hud_pending_closes, [])

                # 2) Persistent failure -> stops after HUD_CLOSE_MAX_RETRIES retries, never sets global backoff,
                #    retains _hud_main_id for later replace/shutdown, and marks (main, 702) exhausted
                close_calls.clear()
                close_outcomes.clear()
                notify_ev.clear()
                plat.hud("recording", text="Rec 2", layer="main")
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(plat._hud_cv.wait_for(lambda: plat._hud_main_id == 702, timeout=2.0))
                    main_id_gen_702 = plat._hud_main_id_gen

                retry_wait_ev.clear()
                plat.hud("hide")
                for attempt in range(platform_linux.HUD_CLOSE_MAX_RETRIES):
                    self.assertTrue(retry_wait_ev.wait(timeout=2.0))
                    self.assertEqual(len(close_calls), attempt + 1)
                    retry_wait_ev.clear()
                    with plat._hud_cv:
                        # CloseNotification failures MUST NEVER trigger or extend global HUD backoff
                        self.assertEqual(plat._hud_backoff_sec, 0.0)
                        self.assertEqual(plat._hud_backoff_until, 0.0)
                        self.assertEqual(plat._hud_pending_closes[0][3], attempt + 1)
                        next_due = plat._hud_pending_closes[0][4]
                        self.assertGreater(next_due, clock[0])
                        if attempt == platform_linux.HUD_CLOSE_MAX_RETRIES - 1:
                            idle_wait_ev.clear()
                        clock[0] = next_due + 0.1
                        plat._hud_cv.notify_all()
                # Final (HUD_CLOSE_MAX_RETRIES-th) retry fails, stops automatic retries, retains slot ID & gen, and marks exhausted
                self.assertTrue(idle_wait_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertEqual(plat._hud_pending_closes, [])
                    self.assertEqual(plat._hud_main_id, 702)
                    self.assertEqual(plat._hud_main_id_gen, main_id_gen_702)
                    self.assertEqual(plat._hud_close_exhausted_ids.get("main"), 702)
                    self.assertEqual(plat._hud_backoff_sec, 0.0)
                    self.assertEqual(plat._hud_backoff_until, 0.0)
                self.assertEqual(close_calls, [702] * (platform_linux.HUD_CLOSE_MAX_RETRIES + 1))
            finally:
                plat.close()

    def test_hud_recovery_with_new_notification_never_closes_new_id(self) -> None:
        """D-03: when recovery replaces old_id with a different new_id, pending close closes ONLY old_id."""
        clock = [4000.0]
        notify_ev = threading.Event()
        close_ev = threading.Event()
        backoff_wait_ev = threading.Event()
        notify_return_ids = [801, 802]
        closed_ids: list[int] = []

        def _fake_notify(*, replaces_id: int, summary: str, expire_ms: int, urgency: int = 1) -> tuple[bool, int | None]:
            del replaces_id, summary, expire_ms, urgency
            nid = notify_return_ids.pop(0)
            notify_ev.set()
            return True, nid

        def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            closed_ids.append(notify_id)
            close_ev.set()
            return True

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        orig_wait = plat._hud_cv.wait

        def _tracking_wait(timeout: float | None = None) -> bool:
            if timeout is not None and timeout > 0.0 and plat._hud_pending_closes:
                backoff_wait_ev.set()
            return orig_wait(timeout=timeout)

        with (
            mock.patch("agent_voice_input.platform_linux.time.monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
            mock.patch.object(plat._hud_cv, "wait", side_effect=_tracking_wait),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) Show old toast 801
                plat.hud("initial_silence", text="! No mic", layer="toast", clear_main=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    plat._hud_cv.wait_for(lambda: plat._hud_toast_id == 801, timeout=2.0)

                # 2) Enter backoff and queue explicit hide_toast for 801
                plat._record_hud_failure()
                backoff_until = plat._hud_backoff_until
                plat.hud("hide_toast")
                self.assertTrue(backoff_wait_ev.wait(timeout=2.0))

                # 3) Backoff expires and a new toast arrives, server returns DIFFERENT id 802
                notify_ev.clear()
                close_ev.clear()
                clock[0] = backoff_until + 0.1
                plat.hud("mic_no_stream", clear_main=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                self.assertTrue(close_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    plat._hud_cv.wait_for(lambda: not plat._hud_pending_closes, timeout=2.0)
                    # Old 801 was closed, new 802 remains intact!
                    self.assertEqual(plat._hud_toast_id, 802)
                self.assertEqual(closed_ids, [801])
            finally:
                plat.close()

    def test_hud_reused_id_across_slots_and_standalone_alert_never_closed_by_stale_retry(self) -> None:
        """MF-03: server restart reusing an old notification ID for a standalone alert or other slot must purge stale closes."""
        clock = [5000.0]
        notify_ev = threading.Event()
        close_ev = threading.Event()
        wait_ev = threading.Event()
        notify_gate = threading.Event()
        notify_gate.set()
        notify_entered = threading.Event()
        notify_returns: list[int] = [31, 31, 41, 41, 41]
        close_should_ok = [False]
        closed_ids: list[int] = []

        def _fake_notify(
            *,
            replaces_id: int,
            summary: str,
            expire_ms: int,
            transient: bool = True,
            urgency: int = 1,
        ) -> tuple[bool, int | None]:
            del replaces_id, summary, expire_ms, transient, urgency
            notify_entered.set()
            notify_gate.wait(timeout=2.0)
            nid = notify_returns.pop(0)
            notify_ev.set()
            return True, nid

        def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            closed_ids.append(notify_id)
            close_ev.set()
            return close_should_ok[0]

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        orig_wait = plat._hud_cv.wait

        def _tracking_wait(timeout: float | None = None) -> bool:
            if timeout is not None and timeout > 0.0 and plat._hud_pending_closes:
                wait_ev.set()
            return orig_wait(timeout=timeout)

        with (
            mock.patch("agent_voice_input.platform_linux.time.monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
            mock.patch.object(plat._hud_cv, "wait", side_effect=_tracking_wait),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) Standalone failure alert reuses ID 31 from a failed toast close
                plat.hud("initial_silence", text="! No mic", layer="toast", clear_main=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(plat._hud_cv.wait_for(lambda: plat._hud_toast_id == 31, timeout=2.0))

                close_ev.clear()
                wait_ev.clear()
                plat.hud("hide_toast")
                self.assertTrue(close_ev.wait(timeout=2.0))
                self.assertTrue(wait_ev.wait(timeout=2.0))
                self.assertEqual(closed_ids, [31])

                # Service restarts; standalone alert dispatches ahead of close retry and receives reused ID 31
                close_should_ok[0] = True
                notify_ev.clear()
                close_ev.clear()
                with plat._hud_cv:
                    clock[0] = max(plat._hud_backoff_until, plat._hud_pending_closes[0][4]) + 0.1
                plat.hud("error_retry", text="Retry me", clear_main=False, clear_toast=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(
                        plat._hud_cv.wait_for(
                            lambda: not plat._hud_pending_closes and plat._hud_toast_id == 0,
                            timeout=2.0,
                        )
                    )
                # Stale toast close for 31 was purged; standalone alert 31 MUST NOT be closed
                clock[0] += 30.0
                with plat._hud_cv:
                    plat._hud_cv.notify_all()
                self.assertFalse(close_ev.wait(timeout=0.05))
                self.assertEqual(closed_ids, [31])

                # 2) Main slot reuses ID 41 from a failed toast close
                closed_ids.clear()
                close_should_ok[0] = False
                notify_ev.clear()
                plat.hud("initial_silence", text="! No mic 2", layer="toast", clear_main=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(plat._hud_cv.wait_for(lambda: plat._hud_toast_id == 41, timeout=2.0))

                close_ev.clear()
                wait_ev.clear()
                plat.hud("hide_toast")
                self.assertTrue(close_ev.wait(timeout=2.0))
                self.assertTrue(wait_ev.wait(timeout=2.0))
                self.assertEqual(closed_ids, [41])

                # Service restarts; main recording notification receives reused ID 41
                close_should_ok[0] = True
                notify_ev.clear()
                close_ev.clear()
                with plat._hud_cv:
                    clock[0] = max(plat._hud_backoff_until, plat._hud_pending_closes[0][4]) + 0.1
                plat.hud("recording", text="Rec", layer="main", clear_toast=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(
                        plat._hud_cv.wait_for(
                            lambda: plat._hud_main_id == 41 and plat._hud_toast_id == 0 and not plat._hud_pending_closes,
                            timeout=2.0,
                        )
                    )
                clock[0] += 30.0
                with plat._hud_cv:
                    plat._hud_cv.notify_all()
                self.assertFalse(close_ev.wait(timeout=0.05))
                self.assertEqual(closed_ids, [41])

                # 3) Same-slot hide arriving while Notify is in flight MUST still close the returned ID 41
                closed_ids.clear()
                notify_gate.clear()
                notify_entered.clear()
                notify_ev.clear()
                close_ev.clear()
                plat.hud("transcribing", text="Working", layer="main")
                self.assertTrue(notify_entered.wait(timeout=2.0))
                # Hide arrives while main Notify(replaces_id=41) is in flight
                plat.hud("hide")
                notify_gate.set()
                self.assertTrue(notify_ev.wait(timeout=2.0))
                self.assertTrue(close_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(
                        plat._hud_cv.wait_for(
                            lambda: plat._hud_main_id == 0 and not plat._hud_pending_closes,
                            timeout=2.0,
                        )
                    )
                self.assertEqual(closed_ids, [41])
            finally:
                notify_gate.set()
                plat.close()

    def test_r3_p2_1_linux_close_reused_id_for_unrevoked_alert_not_killed_by_stale_toast_close(
        self,
    ) -> None:
        """R3 P2-1 regression: While close() is waiting for the HUD worker (_hud_stop=True,
        _hud_closed_done=False), an in-flight unrevoked standalone alert returning a reused ID
        previously owned by a toast MUST still run _reclaim_reused_hud_id_locked() so close()
        does not kill the unrevoked alert via the stale toast ID / pending close.
        A revoked alert returning during close() MUST still be closed.
        """
        for revoked_before_close in (False, True):
            with self.subTest(revoked_before_close=revoked_before_close):
                notify_entered = threading.Event()
                notify_gate = threading.Event()
                notify_gate.set()
                notify_ev = threading.Event()
                notify_returns: list[int] = [31, 31]
                closed_ids: list[int] = []

                def _fake_notify(
                    *,
                    replaces_id: int,
                    summary: str,
                    expire_ms: int,
                    transient: bool = True,
                    urgency: int = 1,
                ) -> tuple[bool, int | None]:
                    del replaces_id, summary, expire_ms, transient, urgency
                    notify_entered.set()
                    notify_gate.wait(timeout=3.0)
                    nid = notify_returns.pop(0)
                    notify_ev.set()
                    return True, nid

                def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
                    del timeout_sec
                    closed_ids.append(notify_id)
                    return True

                plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
                with (
                    mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
                    mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
                    mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
                ):
                    try:
                        # 1) Toast notification receives ID 31
                        plat.hud("initial_silence", text="! No mic", layer="toast", clear_main=False)
                        self.assertTrue(notify_ev.wait(timeout=3.0))
                        with plat._hud_cv:
                            self.assertTrue(
                                plat._hud_cv.wait_for(lambda: plat._hud_toast_id == 31, timeout=3.0)
                            )

                        # 2) Standalone failure alert enters in-flight Notify (will receive reused ID 31)
                        notify_gate.clear()
                        notify_entered.clear()
                        notify_ev.clear()
                        plat.hud("error_retry", text="Retry me", clear_main=False, clear_toast=False)
                        self.assertTrue(notify_entered.wait(timeout=3.0))

                        if revoked_before_close:
                            plat.hud("hide_toast", clear_toast=True)

                        # 3) Concurrently call close() so _hud_stop=True while _hud_closed_done=False,
                        # then release the in-flight alert Notify returning reused ID 31.
                        close_done = threading.Event()

                        def _do_close() -> None:
                            plat.close()
                            close_done.set()

                        close_th = threading.Thread(target=_do_close, daemon=True)
                        close_th.start()
                        with plat._hud_cv:
                            self.assertTrue(
                                plat._hud_cv.wait_for(
                                    lambda: plat._hud_stop and not plat._hud_closed_done,
                                    timeout=3.0,
                                )
                            )
                        notify_gate.set()
                        self.assertTrue(close_done.wait(timeout=3.0))
                        close_th.join(timeout=1.0)

                        if revoked_before_close:
                            self.assertIn(31, closed_ids)
                        else:
                            self.assertEqual(closed_ids, [])
                    finally:
                        notify_gate.set()
                        plat.close()

    def test_hud_same_slot_reused_id_inflight_hide_resets_stale_retry_budget(self) -> None:
        """R2-01: same-slot hide during in-flight Notify reusing an ID with stale close retries runs immediately with fresh budget."""
        clock = [5500.0]
        notify_ev = threading.Event()
        notify_entered = threading.Event()
        notify_gate = threading.Event()
        notify_gate.set()
        retry_wait_ev = threading.Event()
        idle_wait_ev = threading.Event()
        close_calls: list[int] = []
        # 3 failures push old close to retries=3 (last retry waiting ~4s); then new hide fails once
        # transiently (proving retries was reset to 0, not 3) and succeeds on its own retry #1.
        close_outcomes: list[bool] = [False, False, False, False, True]

        def _fake_notify(
            *,
            replaces_id: int,
            summary: str,
            expire_ms: int,
            transient: bool = True,
            urgency: int = 1,
        ) -> tuple[bool, int | None]:
            del replaces_id, summary, expire_ms, transient, urgency
            notify_entered.set()
            notify_gate.wait(timeout=2.0)
            notify_ev.set()
            return True, 51

        def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            close_calls.append(notify_id)
            return close_outcomes.pop(0) if close_outcomes else True

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        orig_wait = plat._hud_cv.wait

        def _tracking_wait(timeout: float | None = None) -> bool:
            if timeout is not None and timeout > 0.0 and plat._hud_pending_closes:
                retry_wait_ev.set()
            elif timeout is None and not plat._hud_pending_closes:
                idle_wait_ev.set()
            return orig_wait(timeout=timeout)

        with (
            mock.patch("agent_voice_input.platform_linux.time.monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
            mock.patch.object(plat._hud_cv, "wait", side_effect=_tracking_wait),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) Create main notification 51 and fail hide 3 times so pending close sits at retries=3 (4s wait)
                plat.hud("recording", text="Rec old", layer="main", clear_toast=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(plat._hud_cv.wait_for(lambda: plat._hud_main_id == 51, timeout=2.0))

                retry_wait_ev.clear()
                plat.hud("hide")
                for expected_retries in (1, 2, platform_linux.HUD_CLOSE_MAX_RETRIES):
                    self.assertTrue(retry_wait_ev.wait(timeout=2.0))
                    retry_wait_ev.clear()
                    with plat._hud_cv:
                        self.assertEqual(plat._hud_pending_closes[0][3], expected_retries)
                        old_next_due = plat._hud_pending_closes[0][4]
                        self.assertGreater(old_next_due, clock[0])
                        if expected_retries < platform_linux.HUD_CLOSE_MAX_RETRIES:
                            clock[0] = old_next_due + 0.1
                            plat._hud_cv.notify_all()
                self.assertEqual(close_calls, [51, 51, 51])
                with plat._hud_cv:
                    stale_retry_due = plat._hud_pending_closes[0][4]
                    self.assertGreater(stale_retry_due - clock[0], 3.5)

                # 2) Without advancing clock, start new same-slot Notify (replaces_id=51) and hold it in flight;
                #    while in flight, issue a new hide.
                notify_gate.clear()
                notify_entered.clear()
                notify_ev.clear()
                plat.hud("recording", text="Rec new", layer="main", clear_toast=False)
                self.assertTrue(notify_entered.wait(timeout=2.0))
                plat.hud("hide")

                # 3) Release Notify returning reused ID 51 -> new hide MUST execute IMMEDIATELY (clock unchanged,
                #    still < stale_retry_due) with fresh retries=0 (so its transient failure requeues at retries=1
                #    instead of dropping as exhausted).
                retry_wait_ev.clear()
                notify_gate.set()
                self.assertTrue(notify_ev.wait(timeout=2.0))
                self.assertTrue(retry_wait_ev.wait(timeout=2.0))
                self.assertLess(clock[0], stale_retry_due)
                self.assertEqual(close_calls, [51, 51, 51, 51])
                with plat._hud_cv:
                    self.assertEqual(len(plat._hud_pending_closes), 1)
                    self.assertEqual(plat._hud_pending_closes[0][3], 1)
                    self.assertEqual(plat._hud_main_id, 51)
                    new_retry_due = plat._hud_pending_closes[0][4]

                # 4) Advance clock past the new 1s retry -> closes cleanly and clears _hud_main_id
                idle_wait_ev.clear()
                clock[0] = new_retry_due + 0.1
                with plat._hud_cv:
                    plat._hud_cv.notify_all()
                self.assertTrue(idle_wait_ev.wait(timeout=2.0))
                self.assertEqual(close_calls, [51, 51, 51, 51, 51])
                with plat._hud_cv:
                    self.assertEqual(plat._hud_main_id, 0)
                    self.assertEqual(plat._hud_main_id_gen, 0)
                    self.assertEqual(plat._hud_pending_closes, [])
            finally:
                notify_gate.set()
                plat.close()

    def test_hud_close_retries_isolated_from_global_backoff_and_never_block_normal_notify(self) -> None:
        """MF-04 / R2-02 / R3-01: dead CloseNotification ID never triggers global backoff, keeps backoff across clear_toast=True, and retains slot ID while suppressing re-enqueue after exhaustion."""
        clock = [6000.0]
        notify_ev = threading.Event()
        close_entered = threading.Event()
        close_gate = threading.Event()
        close_gate.set()
        retry_wait_ev = threading.Event()
        idle_wait_ev = threading.Event()
        sent_summaries: list[str] = []
        close_calls: list[int] = []
        next_nid = [901]

        def _fake_notify(
            *,
            replaces_id: int,
            summary: str,
            expire_ms: int,
            transient: bool = True,
            urgency: int = 1,
        ) -> tuple[bool, int | None]:
            del replaces_id, expire_ms, transient, urgency
            sent_summaries.append(summary)
            nid = next_nid[0]
            next_nid[0] += 1
            notify_ev.set()
            return True, nid

        def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            close_calls.append(notify_id)
            close_entered.set()
            close_gate.wait(timeout=2.0)
            return False

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        orig_wait = plat._hud_cv.wait

        def _tracking_wait(timeout: float | None = None) -> bool:
            if timeout is not None and timeout > 0.0 and plat._hud_pending_closes:
                retry_wait_ev.set()
            elif timeout is None and not plat._hud_pending_closes:
                idle_wait_ev.set()
            return orig_wait(timeout=timeout)

        with (
            mock.patch("agent_voice_input.platform_linux.time.monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
            mock.patch.object(plat._hud_cv, "wait", side_effect=_tracking_wait),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) Create dead toast 901 and fail initial CloseNotification (retries=0 -> 1) WITHOUT global backoff
                plat.hud("initial_silence", text="Old toast", layer="toast", clear_main=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(plat._hud_cv.wait_for(lambda: plat._hud_toast_id == 901, timeout=2.0))

                retry_wait_ev.clear()
                plat.hud("hide_toast")
                self.assertTrue(retry_wait_ev.wait(timeout=2.0))
                self.assertEqual(close_calls, [901])
                with plat._hud_cv:
                    self.assertEqual(plat._hud_backoff_sec, 0.0)
                    self.assertEqual(plat._hud_backoff_until, 0.0)
                    self.assertEqual(plat._hud_pending_closes[0][3], 1)
                    retry1_due = plat._hud_pending_closes[0][4]
                    self.assertGreater(retry1_due, clock[0])

                # 2) Normal recording start (default clear_toast=True) while retry #1 is waiting MUST dispatch
                #    immediately without re-triggering an immediate CloseNotification or resetting retries!
                notify_ev.clear()
                retry_wait_ev.clear()
                plat.hud("recording", text="Rec with clear_toast", layer="main")
                self.assertTrue(notify_ev.wait(timeout=2.0))
                self.assertTrue(retry_wait_ev.wait(timeout=2.0))
                self.assertIn("Rec with clear_toast", sent_summaries)
                self.assertEqual(close_calls, [901])
                with plat._hud_cv:
                    self.assertEqual(plat._hud_pending_closes[0][3], 1)
                    self.assertEqual(plat._hud_backoff_sec, 0.0)
                    self.assertEqual(plat._hud_backoff_until, 0.0)

                # 3) Normal recording start (default clear_toast=True) arriving WHILE retry #1 is IN FLIGHT
                #    must NOT leave a retries=0 close entry behind or delay the recording notification!
                close_gate.clear()
                close_entered.clear()
                notify_ev.clear()
                retry_wait_ev.clear()
                clock[0] = retry1_due + 0.1
                with plat._hud_cv:
                    plat._hud_cv.notify_all()
                self.assertTrue(close_entered.wait(timeout=2.0))
                plat.hud("recording", text="Rec during inflight close", layer="main")
                close_gate.set()
                self.assertTrue(notify_ev.wait(timeout=2.0))
                self.assertTrue(retry_wait_ev.wait(timeout=2.0))
                self.assertIn("Rec during inflight close", sent_summaries)
                self.assertEqual(close_calls, [901, 901])
                with plat._hud_cv:
                    self.assertEqual(len(plat._hud_pending_closes), 1)
                    self.assertEqual(plat._hud_pending_closes[0][3], 2)
                    retry2_due = plat._hud_pending_closes[0][4]
                    self.assertGreater(retry2_due, clock[0])
                    self.assertEqual(plat._hud_backoff_sec, 0.0)
                    self.assertEqual(plat._hud_backoff_until, 0.0)

                # 4) Advance through retry #2 -> fails with retries=3, normal notify still works
                retry_wait_ev.clear()
                clock[0] = retry2_due + 0.1
                with plat._hud_cv:
                    plat._hud_cv.notify_all()
                self.assertTrue(retry_wait_ev.wait(timeout=2.0))
                self.assertEqual(close_calls, [901, 901, 901])
                with plat._hud_cv:
                    self.assertEqual(plat._hud_pending_closes[0][3], 3)
                    retry3_due = plat._hud_pending_closes[0][4]
                    self.assertGreater(retry3_due, clock[0])
                    self.assertEqual(plat._hud_backoff_sec, 0.0)
                    self.assertEqual(plat._hud_backoff_until, 0.0)

                # 5) Advance to final retry #3 -> fails, stops automatic retries, retains _hud_toast_id, and marks exhausted
                idle_wait_ev.clear()
                clock[0] = retry3_due + 0.1
                with plat._hud_cv:
                    toast_id_gen_901 = plat._hud_toast_id_gen
                    plat._hud_cv.notify_all()
                self.assertTrue(idle_wait_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertEqual(plat._hud_pending_closes, [])
                    self.assertEqual(plat._hud_toast_id, 901)
                    self.assertEqual(plat._hud_toast_id_gen, toast_id_gen_901)
                    self.assertEqual(plat._hud_close_exhausted_ids.get("toast"), 901)
                    self.assertEqual(plat._hud_backoff_sec, 0.0)
                    self.assertEqual(plat._hud_backoff_until, 0.0)
                self.assertEqual(close_calls, [901] * (platform_linux.HUD_CLOSE_MAX_RETRIES + 1))

                # 6) Subsequent normal recording start (default clear_toast=True) after exhaustion MUST NOT
                #    re-enqueue exhausted 901 and MUST dispatch immediately with zero global backoff!
                notify_ev.clear()
                idle_wait_ev.clear()
                plat.hud("recording", text="Rec after exhaust", layer="main")
                self.assertTrue(notify_ev.wait(timeout=2.0))
                self.assertTrue(idle_wait_ev.wait(timeout=2.0))
                self.assertIn("Rec after exhaust", sent_summaries)
                self.assertEqual(close_calls, [901] * (platform_linux.HUD_CLOSE_MAX_RETRIES + 1))
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 901)
                    self.assertEqual(plat._hud_toast_id_gen, toast_id_gen_901)
                    self.assertEqual(plat._hud_close_exhausted_ids.get("toast"), 901)
                    self.assertEqual(plat._hud_pending_closes, [])
                    self.assertEqual(plat._hud_backoff_sec, 0.0)
                    self.assertEqual(plat._hud_backoff_until, 0.0)
            finally:
                close_gate.set()
                plat.close()

    def test_hud_exhausted_persistent_notification_retains_id_for_recovery_replace_and_shutdown(self) -> None:
        """R3-01: persistent notification exhausting close retries retains ID for in-place replace on recovery and best-effort shutdown close."""
        clock = [7000.0]
        notify_ev = threading.Event()
        retry_wait_ev = threading.Event()
        idle_wait_ev = threading.Event()
        notify_calls: list[tuple[int, str]] = []
        close_calls: list[int] = []
        close_should_ok = [False]
        notify_return_ids: list[int] = [951, 951, 952]

        def _fake_notify(
            *,
            replaces_id: int,
            summary: str,
            expire_ms: int,
            transient: bool = True,
            urgency: int = 1,
        ) -> tuple[bool, int | None]:
            del expire_ms, transient, urgency
            notify_calls.append((replaces_id, summary))
            nid = notify_return_ids.pop(0)
            notify_ev.set()
            return True, nid

        def _fake_close(notify_id: int, *, timeout_sec: float = 0.5) -> bool:
            del timeout_sec
            close_calls.append(notify_id)
            return close_should_ok[0]

        plat = platform_linux.LinuxPlatform(Config(), env=_WAYLAND_ENV)
        orig_wait = plat._hud_cv.wait

        def _tracking_wait(timeout: float | None = None) -> bool:
            if timeout is not None and timeout > 0.0 and plat._hud_pending_closes:
                retry_wait_ev.set()
            elif timeout is None and not plat._hud_pending_closes:
                idle_wait_ev.set()
            return orig_wait(timeout=timeout)

        def _exhaust_close_retries(expected_nid: int) -> None:
            for attempt in range(platform_linux.HUD_CLOSE_MAX_RETRIES):
                self.assertTrue(retry_wait_ev.wait(timeout=2.0))
                self.assertEqual(close_calls.count(expected_nid), attempt + 1)
                retry_wait_ev.clear()
                with plat._hud_cv:
                    self.assertEqual(plat._hud_pending_closes[0][2], expected_nid)
                    self.assertEqual(plat._hud_pending_closes[0][3], attempt + 1)
                    next_due = plat._hud_pending_closes[0][4]
                    if attempt == platform_linux.HUD_CLOSE_MAX_RETRIES - 1:
                        idle_wait_ev.clear()
                    clock[0] = next_due + 0.1
                    plat._hud_cv.notify_all()
            self.assertTrue(idle_wait_ev.wait(timeout=2.0))

        with (
            mock.patch("agent_voice_input.platform_linux.time.monotonic", side_effect=lambda: clock[0]),
            mock.patch.object(plat, "_run_gdbus_notify", side_effect=_fake_notify),
            mock.patch.object(plat, "_run_gdbus_close", side_effect=_fake_close),
            mock.patch.object(plat._hud_cv, "wait", side_effect=_tracking_wait),
            mock.patch("agent_voice_input.platform_linux.HUD_MIN_INTERVAL_SEC", 0.0),
        ):
            try:
                # 1) Persistent recording notification (main=951) exhausts close retries during transient D-Bus outage
                plat.hud("recording", text="Rec outage", layer="main", clear_toast=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(plat._hud_cv.wait_for(lambda: plat._hud_main_id == 951, timeout=2.0))
                    main_gen_before = plat._hud_main_id_gen

                retry_wait_ev.clear()
                plat.hud("hide")
                _exhaust_close_retries(951)
                with plat._hud_cv:
                    self.assertEqual(plat._hud_main_id, 951)
                    self.assertEqual(plat._hud_main_id_gen, main_gen_before)
                    self.assertEqual(plat._hud_close_exhausted_ids.get("main"), 951)
                    self.assertEqual(plat._hud_pending_closes, [])
                self.assertEqual(close_calls, [951] * (platform_linux.HUD_CLOSE_MAX_RETRIES + 1))

                # Repeated hide while exhausted does NOT re-trigger CloseNotification
                plat.hud("hide")
                with plat._hud_cv:
                    self.assertEqual(plat._hud_pending_closes, [])
                self.assertEqual(close_calls, [951] * (platform_linux.HUD_CLOSE_MAX_RETRIES + 1))

                # 2) D-Bus recovers: new same-slot notification replaces old_id=951 in place and restores auto-close
                close_should_ok[0] = True
                notify_ev.clear()
                idle_wait_ev.clear()
                plat.hud("recording", text="Rec recovered", layer="main", clear_toast=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                self.assertTrue(idle_wait_ev.wait(timeout=2.0))
                self.assertEqual(notify_calls[-1], (951, "Rec recovered"))
                with plat._hud_cv:
                    self.assertEqual(plat._hud_main_id, 951)
                    self.assertNotIn("main", plat._hud_close_exhausted_ids)

                # Subsequent hide now succeeds and clears _hud_main_id
                idle_wait_ev.clear()
                plat.hud("hide")
                self.assertTrue(idle_wait_ev.wait(timeout=2.0))
                self.assertEqual(close_calls, [951] * (platform_linux.HUD_CLOSE_MAX_RETRIES + 2))
                with plat._hud_cv:
                    self.assertEqual(plat._hud_main_id, 0)
                    self.assertEqual(plat._hud_main_id_gen, 0)
                    self.assertNotIn("main", plat._hud_close_exhausted_ids)

                # 3) Persistent initial_silence notification (toast=952) exhausts retries and is NOT replaced;
                #    once D-Bus recovers, shutdown/close() still performs best-effort CloseNotification(952).
                close_calls.clear()
                close_should_ok[0] = False
                notify_ev.clear()
                plat.hud("initial_silence", text="! Silence", layer="toast", clear_main=False)
                self.assertTrue(notify_ev.wait(timeout=2.0))
                with plat._hud_cv:
                    self.assertTrue(plat._hud_cv.wait_for(lambda: plat._hud_toast_id == 952, timeout=2.0))
                    toast_gen_before = plat._hud_toast_id_gen

                retry_wait_ev.clear()
                plat.hud("hide_toast")
                _exhaust_close_retries(952)
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 952)
                    self.assertEqual(plat._hud_toast_id_gen, toast_gen_before)
                    self.assertEqual(plat._hud_close_exhausted_ids.get("toast"), 952)
                    self.assertEqual(plat._hud_pending_closes, [])
                self.assertEqual(close_calls, [952] * (platform_linux.HUD_CLOSE_MAX_RETRIES + 1))

                # D-Bus recovers and daemon shuts down without replacing toast 952 -> close() still closes 952
                close_calls.clear()
                close_should_ok[0] = True
                plat.close()
                self.assertEqual(close_calls, [952])
                with plat._hud_cv:
                    self.assertEqual(plat._hud_toast_id, 0)
                    self.assertEqual(plat._hud_close_exhausted_ids, {})
            finally:
                plat.close()

    def test_xprop_and_pactl_decode_utf8_and_invalid_bytes_under_c_locale(self) -> None:
        """T1-2: _run_xprop and _probe_pulse_with_pactl pass encoding='utf-8', errors='replace' under LC_ALL=C."""
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "bin"
            fake_bin.mkdir()
            fake_xprop = fake_bin / "xprop"
            fake_xprop.write_bytes(
                b"#!/bin/sh\n"
                b"printf 'WM_NAME = \"claude [#a1b2c3d4] \xc2\xb7 \xe4\xb8\xad\xe6\x96\x87\xe6\xa0\x87\xe9\xa2\x98\"\\n\\377\\376\\n'\n"
            )
            os.chmod(fake_xprop, 0o755)
            fake_pactl = fake_bin / "pactl"
            fake_pactl.write_bytes(
                b"#!/bin/sh\n"
                b'if [ "$1" = "get-default-source" ]; then\n'
                b"  printf 'bluez_input.01\\n'\n"
                b'elif [ "$1" = "list" ]; then\n'
                b"  printf 'Source #1\\n\\tName: bluez_input.01\\n\\tDescription: \xe5\xbc\xa0\xe4\xb8\x89\xe7\x9a\x84 AirPods \xc2\xb7 \xe8\x93\x9d\xe7\x89\x99\\n\\tState: RUNNING\\n\\377\\n'\n"
                b"fi\n"
            )
            os.chmod(fake_pactl, 0o755)

            c_env = {**_X11_ENV, "PATH": f"{fake_bin}:/usr/bin:/bin", "LC_ALL": "C", "LANG": "C"}
            plat = platform_linux.LinuxPlatform(Config(), env=c_env)
            try:
                # Guard against 0.25s _probe_pulse_with_pactl step cap flaking under heavy CI CPU load.
                with mock.patch(
                    "agent_voice_input.platform_linux._step_timeout",
                    side_effect=lambda cap_sec, deadline, **kwargs: max(float(cap_sec), 5.0),
                ):
                    xprop_out = plat._run_xprop(["-id", "0x1", "_NET_WM_NAME"], deadline=None, cap_sec=2.0)
                    self.assertIn("· 中文标题", xprop_out)
                    self.assertIn("\ufffd", xprop_out)

                    ok, def_src, sources, err = platform_linux._probe_pulse_with_pactl(str(fake_pactl), env=c_env)
                    self.assertTrue(ok, err)
                    self.assertEqual(def_src, "bluez_input.01")
                    self.assertEqual(len(sources), 1)
                    self.assertIn("AirPods · 蓝牙", sources[0].description)
            finally:
                plat.close()


if __name__ == "__main__":
    unittest.main()
