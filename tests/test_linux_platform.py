"""Offline unit tests for native Linux desktop platform, GNOME hotkeys, and daemon seams."""

from __future__ import annotations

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
    linux_hotkeys,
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
from agent_voice_input.config import Config
from agent_voice_input.platform_common import (
    ForegroundWindow,
    MicrophoneUnavailableError,
    NoMicrophoneError,
    PasteOutcome,
)


from contextlib import contextmanager


def _cp(stdout: str | bytes = "", stderr: str | bytes = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["fake"], returncode=returncode, stdout=stdout, stderr=stderr)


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

        with mock.patch.object(daemon_mod.sys, "platform", "darwin"):
            plat_mac = daemon_mod.create_platform(cfg, env={})
            try:
                self.assertIsInstance(plat_mac, platform_macos.MacOSPlatform)
            finally:
                plat_mac.close()

        with (
            mock.patch.object(daemon_mod.sys, "platform", "linux"),
            mock.patch("agent_voice_input.daemon.is_wsl", return_value=True),
        ):
            plat_wsl = daemon_mod.create_platform(cfg, env={})
            try:
                self.assertIsInstance(plat_wsl, platform_wsl.WslPlatform)
            finally:
                plat_wsl.close()

        with (
            mock.patch.object(daemon_mod.sys, "platform", "linux"),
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

            plat_x = daemon_mod.create_platform(cfg, env=_X11_ENV)
            try:
                self.assertIsInstance(plat_x, platform_linux.LinuxPlatform)
                self.assertEqual(plat_x.session.kind, "x11")
            finally:
                plat_x.close()

            with self.assertRaisesRegex(RuntimeError, "inside an SSH session"):
                daemon_mod.create_platform(cfg, env={"SSH_CONNECTION": "1.2.3.4 22 5.6.7.8 54321"})

            with self.assertRaisesRegex(RuntimeError, "No Linux graphical desktop session detected"):
                daemon_mod.create_platform(cfg, env={})

            with self.assertRaisesRegex(RuntimeError, "Inconsistent"):
                daemon_mod.create_platform(cfg, env={"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"})

        with mock.patch.object(daemon_mod.sys, "platform", "freebsd14"):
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
                    self.assertEqual(rec.start_calls[0]["startup_timeout_sec"], 4.0)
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

        # Normal ALSA source uses 2.5s startup timeout (also tests list short sources fallback!).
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
                    self.assertEqual(rec2.start_calls[0]["startup_timeout_sec"], 2.5)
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
            from agent_voice_input.platform_common import FfmpegWavRecorder

            started_evt = threading.Event()

            class _ObservedRecorder(FfmpegWavRecorder):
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
                        started_evt.wait(timeout=2.0),
                        f"recorder start did not begin; trigger_result={trigger_result!r}",
                    )
                    # Brief yield so ffmpeg subprocess enters startup wait loop holding _trigger_lock.
                    time.sleep(0.05)

                    t0 = time.monotonic()
                    cancel_res = d.handle_cancel()
                    t.join(timeout=1.0)
                    elapsed = time.monotonic() - t0

                    self.assertFalse(t.is_alive(), "handle_trigger stayed blocked on startup!")
                    self.assertLess(
                        elapsed,
                        0.5,
                        f"handle_cancel took {elapsed:.3f}s (expected fast pre-lock abort << 2.5s)",
                    )
                    self.assertTrue(cancel_res.get("ok"))
                    self.assertFalse(plat.is_recording)
            finally:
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
                    timeout_sec=1.5,
                )
                elapsed = time.monotonic() - t0
                self.assertTrue(ok)
                self.assertLess(elapsed, 0.8, f"hung waiting on forked child ({elapsed:.2f}s)")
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
                    tty="/dev/pts/3",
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

                    # Mismatched client tty -> rejected (empty ForegroundWindow).
                    self.assertEqual(
                        plat.resolve_tmux_trigger(
                            tmux_socket=str(sock_path),
                            tmux_pane="%9",
                            tmux_client_tty="/dev/pts/99",
                        ),
                        ForegroundWindow(),
                    )
                    # Dead pane -> rejected.
                    self.assertEqual(
                        plat.resolve_tmux_trigger(
                            tmux_socket=str(sock_path),
                            tmux_pane="%404",
                            tmux_client_tty="/dev/pts/2",
                        ),
                        ForegroundWindow(),
                    )
                # Regular file (not a Unix socket) -> rejected.
                not_sock = Path(td) / "plain.txt"
                not_sock.write_text("hi", encoding="utf-8")
                self.assertEqual(
                    plat.resolve_tmux_trigger(tmux_socket=str(not_sock), tmux_pane="%9"),
                    ForegroundWindow(),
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

            # B) Terminal auto-paste with image/png backup -> ctrl+shift+v (no --clearmodifiers), restores png.
            writes: list[tuple[bytes, str]] = []
            xdotool_cmds: list[list[str]] = []
            png_bytes = b"\x89PNG\r\n\x1a\nfake-png"

            def fake_write(data: bytes, *, target: str, deadline: float, cap_sec: float = 0.4) -> bool:
                writes.append((data, target))
                return True

            def fake_run_xdotool(cmd, **kwargs):
                xdotool_cmds.append(list(cmd))
                return _cp("")

            with (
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
                mock.patch("agent_voice_input.platform_linux.sleep_cooperative"),
            ):
                out_t = plat.deliver_text("hello world", seq_id=2, origin_window=term_win)
                self.assertTrue(out_t.pasted)
                self.assertTrue(out_t.used_clipboard_paste)
                self.assertEqual(xdotool_cmds, [["/usr/bin/xdotool", "key", "ctrl+shift+v"]])
                for cmd in xdotool_cmds:
                    self.assertNotIn("--clearmodifiers", cmd)
                    self.assertNotIn("windowactivate", cmd)
                # Write 1 = speech UTF8_STRING, Write 2 = restored image/png.
                self.assertEqual(writes, [(b"hello world", "UTF8_STRING"), (png_bytes, "image/png")])

            # C) GUI window uses ctrl+v; if user copied new text during settle, MUST NOT overwrite!
            writes.clear()
            xdotool_cmds.clear()
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old")),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=fake_write),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run_xdotool),
                mock.patch(
                    "agent_voice_input.platform_linux._read_x11_clipboard_bytes",
                    return_value=b"user newly copied text",
                ),
                mock.patch("agent_voice_input.platform_linux.sleep_cooperative"),
            ):
                out_g = plat.deliver_text("speech", seq_id=3, origin_window=gui_win)
                self.assertTrue(out_g.pasted)
                self.assertEqual(xdotool_cmds, [["/usr/bin/xdotool", "key", "ctrl+v"]])
                # Only 1 write (speech), NO restore overwrite!
                self.assertEqual(writes, [(b"speech", "UTF8_STRING")])

            # D) Remaining budget < 500ms -> skip restore cleanly.
            writes.clear()
            with (
                mock.patch.object(plat, "_which", side_effect=lambda n: f"/usr/bin/{n}"),
                mock.patch.object(plat, "_query_x11_active_xid", return_value=0x222),
                mock.patch.object(plat, "_is_x11_modifier_held", return_value=False),
                mock.patch.object(plat, "_backup_x11_clipboard", return_value=("UTF8_STRING", b"old")),
                mock.patch.object(plat, "_write_x11_clipboard_bytes", side_effect=fake_write),
                mock.patch("agent_voice_input.platform_linux.subprocess.run", side_effect=fake_run_xdotool),
                mock.patch("agent_voice_input.platform_linux._read_x11_clipboard_bytes") as mock_r,
                mock.patch("agent_voice_input.platform_linux.sleep_cooperative"),
            ):
                tight_deadline = time.monotonic() + 0.35
                out_tight = plat.deliver_text(
                    "speech", seq_id=4, origin_window=gui_win, deadline=tight_deadline
                )
                self.assertTrue(out_tight.pasted)
                mock_r.assert_not_called()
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
                self.assertEqual(hud_calls[-1][0][0], "error")

                # Advance clock past 350ms debounce floor.
                clock_now[0] += 0.50

                # Wayland + scope="terminals" + verified tmux trigger -> allowed!
                verified_win = ForegroundWindow(
                    process="tmux",
                    tmux_socket="/tmp/tmux-1000/default",
                    tmux_pane="%2",
                    tty="/dev/pts/1",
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
                            "tmux_client_tty": "/dev/pts/1",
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

    def test_beep_uses_pacat_or_pw_cat_and_silently_skips_when_disabled_or_missing(self) -> None:
        cfg = Config()
        cfg.audio.beep = True
        plat = platform_linux.LinuxPlatform(cfg, env=_WAYLAND_ENV)
        seen: list[tuple[list[str], int]] = []
        done = threading.Event()

        def fake_run(cmd, **kwargs):
            seen.append((list(cmd), len(kwargs.get("input") or b"")))
            done.set()
            return _cp("")

        try:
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
                self.assertEqual(seen[0][0][:2], ["/usr/bin/pw-cat", "--playback"])
                # 80ms @ 16kHz * 2 bytes/sample = 2560 bytes.
                self.assertEqual(seen[0][1], 2560)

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
                (f"{linux_hotkeys.GNOME_CUSTOM_KEYBINDING_SCHEMA}:{c0}", "binding"): "'<Super>t'",
                (f"{linux_hotkeys.GNOME_CUSTOM_KEYBINDING_SCHEMA}:{c1}", "binding"): "'<Super>e'",
            },
        )
        env = {
            "PATH": "/usr/bin:/bin",
            "AGENT_VOICE_INPUT_HOME": "/home/u/.avi-custom",
            "AGENT_VOICE_INPUT_CONFIG": "/home/u/cfg.toml",
        }
        with mock.patch("agent_voice_input.linux_hotkeys._resolve_gsettings_bin", return_value="/usr/bin/gsettings"):
            res1 = linux_hotkeys.setup_gnome_hotkeys(
                binding="<Super><Alt>v",
                cancel_binding="<Super><Alt>x",
                cli_path="/opt/bin/agent-voice-input",
                env=env,
                run_fn=store.run,
            )
            self.assertTrue(res1["ok"], res1)
            self.assertEqual(res1["paths"][:2], [c0, c1])
            self.assertIn(linux_hotkeys.AVI_GNOME_TOGGLE_PATH, res1["paths"])
            self.assertIn(linux_hotkeys.AVI_GNOME_CANCEL_PATH, res1["paths"])
            self.assertIn("/usr/bin/env", res1["toggle_command"])
            self.assertIn("AGENT_VOICE_INPUT_HOME=/home/u/.avi-custom", res1["toggle_command"])
            self.assertIn("/opt/bin/agent-voice-input toggle --desktop-hotkey", res1["toggle_command"])

            # Child keys MUST be written BEFORE parent custom-keybindings array!
            parent_idx = next(
                i for i, w in enumerate(store.write_log) if w == ("set", linux_hotkeys.GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings")
            )
            self.assertGreater(parent_idx, 0)
            self.assertEqual(parent_idx, len(store.write_log) - 1)

            # Second call is 100% idempotent (no duplicate paths, no self-conflict).
            res2 = linux_hotkeys.setup_gnome_hotkeys(
                binding="<Super><Alt>v",
                cancel_binding="<Super><Alt>x",
                cli_path="/opt/bin/agent-voice-input",
                env=env,
                run_fn=store.run,
            )
            self.assertTrue(res2["ok"], res2)
            self.assertEqual(res2["paths"], res1["paths"])

            # Status reports configured=True, zero conflicts.
            st = linux_hotkeys.get_gnome_hotkey_status(env=env, run_fn=store.run)
            self.assertTrue(st["ok"])
            self.assertTrue(st["configured"])
            self.assertEqual(st["conflicts"], [])

            # Remove detaches parent array BEFORE resetting child keys and preserves custom0/custom1!
            store.write_log.clear()
            rem = linux_hotkeys.remove_gnome_hotkeys(env=env, run_fn=store.run)
            self.assertTrue(rem["ok"], rem)
            self.assertEqual(rem["remaining_paths"], [c0, c1])
            self.assertEqual(
                store.write_log[0],
                ("set", linux_hotkeys.GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings"),
            )
            self.assertTrue(all(w[0] == "reset" for w in store.write_log[1:]))

    def test_setup_handles_empty_as_list_and_detects_conflicts(self) -> None:
        store = _FakeGSettingsStore(
            initial_custom=None,  # @as []
            conflicts={
                ("org.gnome.desktop.wm.keybindings", "switch-windows"): "['<Alt><Super>v']",
            },
        )
        with mock.patch("agent_voice_input.linux_hotkeys._resolve_gsettings_bin", return_value="/usr/bin/gsettings"):
            # Normalized conflict (<Super><Alt>v == <Alt><Super>v) refuses write without force.
            res_conf = linux_hotkeys.setup_gnome_hotkeys(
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
            res_force = linux_hotkeys.setup_gnome_hotkeys(
                binding="<Super><Alt>v",
                cancel_binding="<Super><Alt>x",
                cli_path="/usr/bin/agent-voice-input",
                force=True,
                run_fn=store.run,
            )
            self.assertTrue(res_force["ok"])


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


if __name__ == "__main__":
    unittest.main()
