"""Real headless Linux desktop end-to-end integration test suite (Ubuntu 22.04 / 24.04).

Gated behind ``AVI_LINUX_DESKTOP_ITEST=1`` so routine offline ``scripts/check_coverage.py``
runs stay fast and hermetic. When enabled, exercises 6 real desktop scenarios in fully
isolated temporary directories (``HOME``, ``AGENT_VOICE_INPUT_HOME``, ``XDG_CONFIG_HOME``,
``XDG_CACHE_HOME``, ``XDG_STATE_HOME``, ``XDG_RUNTIME_DIR``, ``tmux -S``,
``pulseaudio -n`` or ``pipewire`` + ``wireplumber`` + ``pipewire-pulse``, ``Xvfb``,
``openbox``, ``weston``, ``dbus-run-session``, and ``kglobalaccel5``):

1. Real PulseAudio / PipeWire-Pulse virtual soundcard: ``.monitor``-only rejection
   (``NoMicrophoneError``) and ``module-remap-source`` virtual mic capture via
   ``LinuxPlatform`` + ``FfmpegWavRecorder``.
2. Real X11 desktop (``Xvfb`` + ``openbox`` + Tkinter windows + ``xterm``):
   foreground window inspection (XID, ``_NET_WM_PID``, ``WM_CLASS``, title, ``/proc/<pid>/exe``),
   same-window auto-paste + clipboard restore, focus-drift interception, and ``xterm`` fallback.
3. Real Wayland compositor (``Xvfb`` + ``weston --backend=x11-backend.so --use-pixman``):
   fork-safe ``wl-copy`` non-blocking return, ``manual_paste`` outcome, repeated ``wl-paste`` reads.
4. Real ``VoiceInputDaemon`` + ``_entry.py`` fast CLI + isolated ``tmux -S``:
   precise ``repo-a`` pane binding + single ``paste-buffer`` (zero residual buffers),
   mid-recording pane-switch clipboard fallback, and Wayland anti-cross-talk redline
   (0 ``sync_session``, 0 ``tmux paste-buffer``, generic refiner + ``wl-copy`` even when a
   background ``focused`` ``tmux`` client exists).
5. Real ``dbus-run-session`` + isolated dconf:
   GNOME ``hotkey setup`` idempotency + ``status`` + ``remove`` preserving pre-existing ``custom0``,
   real ``gdbus`` ``LinuxPlatform.hud()`` against a live Gio ``org.freedesktop.Notifications``
   service, and real CLI SSH preflight (``restart`` refuses without killing local daemon;
   ``doctor --json`` marks desktop checks skipped without failing).
6. Real KDE Plasma ``kglobalaccel5`` + ``gdbus`` + ``Xvfb`` + ``dbus-run-session``:
   KDE ``hotkey setup`` / ``status`` / restart persistence / external-conflict ``--force``
   refusal + free-key suggestion / ``Exec=`` reload waiting ``NoSuchComponent`` / ``🔴`` HUD
   with ``ExcessNotificationGeneration`` throttle resilience / clean ``hotkey remove``.
"""
from __future__ import annotations

import array
from email.parser import BytesParser
from email.policy import default as email_policy_default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import threading
import time
from typing import Any, Callable
import unittest
import wave

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
BIN_CLI = REPO_ROOT / "bin" / "agent-voice-input"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from agent_voice_input.app_scope import is_linux_no_ctrl_shift_v_terminal  # noqa: E402
from agent_voice_input.config import (  # noqa: E402
    AsrConfig,
    AudioConfig,
    Config,
    HotkeyConfig,
    RefinerConfig,
    UiConfig,
)
from agent_voice_input.control_ipc import send_control_command  # noqa: E402
from agent_voice_input.daemon import VoiceInputDaemon  # noqa: E402
from agent_voice_input.linux_env import (  # noqa: E402
    AVI_GNOME_CANCEL_PATH,
    AVI_GNOME_TOGGLE_PATH,
    GNOME_CUSTOM_KEYBINDING_SCHEMA,
    GNOME_MEDIA_KEYS_SCHEMA,
    KDE_CANCEL_COMPONENT,
    KDE_TOGGLE_COMPONENT,
    parse_gdbus_notify_id,
    parse_gsettings_str_list,
    parse_kde_action_list,
    parse_xprop_active_window,
)
from agent_voice_input.linux_hotkeys_kde import setup_kde_hotkeys  # noqa: E402
from agent_voice_input.platform_common import (  # noqa: E402
    ForegroundWindow,
    NoMicrophoneError,
)
from agent_voice_input.platform_linux import LinuxPlatform  # noqa: E402
from agent_voice_input._remote_probe import encode_claude_project_dir  # noqa: E402
from agent_voice_input.session_registry import write_session_registry_entry  # noqa: E402

_ITEST_ENABLED = (
    sys.platform == "linux"
    and os.environ.get("AVI_LINUX_DESKTOP_ITEST", "").strip() == "1"
)

_ENV_KEYS_TO_STRIP: tuple[str, ...] = (
    "SSH_CONNECTION",
    "SSH_TTY",
    "SSH_CLIENT",
    "TMUX",
    "TMUX_PANE",
    "WAYLAND_DISPLAY",
    "DISPLAY",
    "PULSE_SERVER",
    "PULSE_SOURCE",
    "PULSE_SINK",
    "PULSE_COOKIE",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
    "DESKTOP_SESSION",
    "WSL_DISTRO_NAME",
    "WSL_INTEROP",
    "DCONF_PROFILE",
    "GSETTINGS_BACKEND",
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


def _terminate_proc(
    proc: subprocess.Popen[Any],
    *,
    timeout: float = 3.0,
    kill_pg: bool = False,
) -> None:
    if proc.poll() is None:
        if kill_pg:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
        else:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if kill_pg:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
    elif kill_pg:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass


def _make_base_env(tmp_dir: Path) -> dict[str, str]:
    home = tmp_dir / "home"
    avi_home = tmp_dir / "avi_home"
    xdg_cfg = tmp_dir / "xdg_config"
    xdg_data = tmp_dir / "xdg_data"
    xdg_cache = tmp_dir / "xdg_cache"
    xdg_state = tmp_dir / "xdg_state"
    xdg_rt = tmp_dir / "run"
    for d in (home, avi_home, xdg_cfg, xdg_data, xdg_cache, xdg_state):
        d.mkdir(parents=True, exist_ok=True)
    xdg_rt.mkdir(parents=True, exist_ok=True)
    os.chmod(xdg_rt, 0o700)

    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in _ENV_KEYS_TO_STRIP or k.startswith("AGENT_VOICE_INPUT_"):
            continue
        env[k] = v
    env.update(
        {
            "PATH": os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(home),
            "AGENT_VOICE_INPUT_HOME": str(avi_home),
            "XDG_CONFIG_HOME": str(xdg_cfg),
            "XDG_DATA_HOME": str(xdg_data),
            "XDG_CACHE_HOME": str(xdg_cache),
            "XDG_STATE_HOME": str(xdg_state),
            "XDG_RUNTIME_DIR": str(xdg_rt),
            "LC_ALL": "C.UTF-8",
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(SRC_ROOT),
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "no_proxy": "127.0.0.1,localhost,::1",
        }
    )
    return env


def _make_sine_wav_bytes(
    *,
    duration_sec: float = 1.5,
    freq_hz: float = 440.0,
    sample_rate: int = 16000,
    amplitude: float = 0.5,
) -> bytes:
    n_frames = max(1, int(round(sample_rate * duration_sec)))
    scale = 32767.0 * amplitude
    samples = array.array(
        "h",
        (
            int(round(scale * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)))
            for i in range(n_frames)
        ),
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def _wav_stats(wav_bytes: bytes) -> dict[str, Any]:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        nf = wf.getnframes()
        raw = wf.readframes(nf)
    samples = array.array("h")
    samples.frombytes(raw)
    if not samples:
        rms = 0.0
        peak = 0
    else:
        sum_sq = sum(float(s) * float(s) for s in samples)
        rms = math.sqrt(sum_sq / len(samples))
        peak = max(abs(s) for s in samples)
    return {
        "channels": ch,
        "sampwidth": sw,
        "framerate": sr,
        "nframes": nf,
        "duration_sec": nf / float(sr) if sr > 0 else 0.0,
        "rms": rms,
        "peak": peak,
    }


def _wait_until(
    pred: Callable[[], Any],
    *,
    timeout: float = 8.0,
    interval: float = 0.05,
    desc: str = "condition",
) -> Any:
    deadline = time.monotonic() + timeout
    last_val: Any = None
    while time.monotonic() < deadline:
        last_val = pred()
        if last_val:
            return last_val
        time.sleep(interval)
    raise AssertionError(f"Timed out after {timeout:.1f}s waiting for {desc} (last={last_val!r})")


def _start_isolated_pipewire_pulse(
    tmp_dir: Path,
    base_env: dict[str, str],
    add_cleanup: Callable[..., None],
    *,
    pactl_bin: str,
) -> dict[str, str]:
    """Start isolated ``pipewire`` + ``wireplumber`` + ``pipewire-pulse`` under ``dbus-run-session``."""
    pw_bin = shutil.which("pipewire", path=base_env["PATH"])
    wp_bin = shutil.which("wireplumber", path=base_env["PATH"])
    pwp_bin = shutil.which("pipewire-pulse", path=base_env["PATH"])
    dbus_run = shutil.which("dbus-run-session", path=base_env["PATH"])
    assert pw_bin and wp_bin and pwp_bin and dbus_run, (
        "neither pulseaudio nor pipewire+wireplumber+pipewire-pulse+dbus-run-session found in PATH"
    )

    rt_dir = Path(base_env["XDG_RUNTIME_DIR"])
    pa_dir = rt_dir / "pulse"
    pa_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(pa_dir, 0o700)
    sock_path = pa_dir / "native"

    # Disable WirePlumber ALSA/Bluetooth hardware discovery inside the isolated XDG_CONFIG_HOME
    # (WirePlumber 0.4 Lua runs 90-enable-all.lua which reads *.enabled when calling enable(),
    # so disable fragments MUST sort after 50-* and before 90-enable-all.lua; 0.5 uses SPA-JSON).
    xdg_cfg = Path(base_env["XDG_CONFIG_HOME"])
    wp_lua_main = xdg_cfg / "wireplumber" / "main.lua.d"
    wp_lua_main.mkdir(parents=True, exist_ok=True)
    (wp_lua_main / "80-disable-alsa.lua").write_text(
        "alsa_monitor.enabled = false\n",
        encoding="utf-8",
    )
    wp_lua_bt = xdg_cfg / "wireplumber" / "bluetooth.lua.d"
    wp_lua_bt.mkdir(parents=True, exist_ok=True)
    (wp_lua_bt / "80-disable-bluez.lua").write_text(
        "bluez_monitor.enabled = false\n",
        encoding="utf-8",
    )
    wp_conf_d = xdg_cfg / "wireplumber" / "wireplumber.conf.d"
    wp_conf_d.mkdir(parents=True, exist_ok=True)
    (wp_conf_d / "99-disable-alsa.conf").write_text(
        "wireplumber.profiles = {\n"
        "  main = {\n"
        "    monitor.alsa = disabled\n"
        "    monitor.alsa-midi = disabled\n"
        "    monitor.bluez = disabled\n"
        "    monitor.bluez-midi = disabled\n"
        "    monitor.v4l2 = disabled\n"
        "    monitor.libcamera = disabled\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    pw_runner = tmp_dir / "run_pipewire_pulse.sh"
    pw_runner.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'PIDS=""\n'
        'cleanup() { [ -n "$PIDS" ] && kill $PIDS 2>/dev/null || true; wait 2>/dev/null || true; }\n'
        "trap cleanup TERM INT EXIT\n"
        f'"{pw_bin}" &\n'
        'PW_PID=$!; PIDS="$PW_PID"\n'
        'i=0\n'
        'while [ "$i" -lt 80 ] && [ ! -S "$XDG_RUNTIME_DIR/pipewire-0" ]; do\n'
        "  sleep 0.05\n"
        "  i=$((i + 1))\n"
        "done\n"
        f'"{wp_bin}" &\n'
        'WP_PID=$!; PIDS="$PIDS $WP_PID"\n'
        f'"{pwp_bin}" &\n'
        'PWP_PID=$!; PIDS="$PIDS $PWP_PID"\n'
        "wait\n",
        encoding="utf-8",
    )
    os.chmod(pw_runner, 0o700)

    stack_env = dict(base_env)
    stack_env["PIPEWIRE_RUNTIME_DIR"] = str(rt_dir)

    proc = subprocess.Popen(
        [dbus_run, "--", "/bin/sh", str(pw_runner)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=stack_env,
        start_new_session=True,
        close_fds=True,
    )
    add_cleanup(_terminate_proc, proc, kill_pg=True)

    pa_env = dict(base_env)
    pa_env["PULSE_SERVER"] = f"unix:{sock_path}"

    def _ready() -> bool:
        if proc.poll() is not None:
            err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
            raise AssertionError(
                f"isolated pipewire-pulse stack exited prematurely rc={proc.returncode}: {err}"
            )
        r = subprocess.run(
            [pactl_bin, "info"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=pa_env,
            timeout=2.0,
            check=False,
        )
        return r.returncode == 0

    _wait_until(_ready, timeout=12.0, interval=0.1, desc="isolated pipewire-pulse pactl info")
    return pa_env


def _start_isolated_pulseaudio(
    tmp_dir: Path,
    base_env: dict[str, str],
    add_cleanup: Callable[..., None],
) -> dict[str, str]:
    pa_bin = shutil.which("pulseaudio", path=base_env["PATH"])
    pactl_bin = shutil.which("pactl", path=base_env["PATH"])
    assert pactl_bin, "pactl binary not found in PATH"
    if not pa_bin:
        return _start_isolated_pipewire_pulse(
            tmp_dir, base_env, add_cleanup, pactl_bin=pactl_bin
        )

    pa_dir = Path(base_env["XDG_RUNTIME_DIR"]) / "pulse"
    pa_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(pa_dir, 0o700)
    sock_path = pa_dir / "native"
    cookie_path = pa_dir / "cookie"

    pa_env = dict(base_env)
    pa_env["PULSE_SERVER"] = f"unix:{sock_path}"
    pa_env["PULSE_COOKIE"] = str(cookie_path)

    proc = subprocess.Popen(
        [
            pa_bin,
            "-n",
            "--daemonize=no",
            "--exit-idle-time=-1",
            "--disallow-exit",
            "--no-cpu-limit",
            f"--load=module-native-protocol-unix socket={sock_path} auth-anonymous=1",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=pa_env,
        close_fds=True,
    )
    add_cleanup(_terminate_proc, proc)

    def _ready() -> bool:
        if proc.poll() is not None:
            err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
            raise AssertionError(f"pulseaudio exited prematurely rc={proc.returncode}: {err}")
        r = subprocess.run(
            [pactl_bin, "info"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=pa_env,
            timeout=2.0,
            check=False,
        )
        return r.returncode == 0

    _wait_until(_ready, timeout=8.0, interval=0.05, desc="isolated pulseaudio pactl info")
    return pa_env


def _wait_pulse_source_ready(
    pactl_bin: str,
    source_name: str,
    pa_env: dict[str, str],
) -> None:
    """Wait until ``source_name`` appears in ``pactl list short sources`` (needed on PipeWire-Pulse)."""

    def _present() -> bool:
        r = subprocess.run(
            [pactl_bin, "list", "short", "sources"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=pa_env,
            timeout=2.0,
            check=False,
        )
        if r.returncode != 0:
            return False
        for ln in (r.stdout or "").splitlines():
            parts = ln.split("\t")
            if len(parts) >= 2 and parts[1].strip() == source_name:
                return True
        return False

    _wait_until(_present, timeout=8.0, interval=0.05, desc=f"pulse source {source_name}")


def _start_null_sink_carrier(
    sink_name: str,
    pa_env: dict[str, str],
    add_cleanup: Callable[..., None],
) -> subprocess.Popen[bytes]:
    """Feed a continuous silent PCM carrier into ``module-null-sink``.

    PulseAudio's ``module-null-sink`` does not advance its monitor clock while completely
    idle; a silent stream keeps ``<sink>.monitor`` and ``module-remap-source`` continuously
    clocked like a real physical microphone while allowing ``paplay`` tones to mix cleanly.
    """
    pacat_bin = shutil.which("pacat", path=pa_env["PATH"])
    assert pacat_bin, "pacat binary not found in PATH"
    zero_fh = open("/dev/zero", "rb")
    try:
        proc = subprocess.Popen(
            [
                pacat_bin,
                "--playback",
                "-d",
                sink_name,
                "--raw",
                "--format=s16le",
                "--rate=16000",
                "--channels=1",
                "--latency-msec=20",
            ],
            stdin=zero_fh,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=pa_env,
            close_fds=True,
        )
    finally:
        zero_fh.close()
    add_cleanup(_terminate_proc, proc)
    pactl_bin = shutil.which("pactl", path=pa_env["PATH"])
    if pactl_bin:
        def _carrier_ready() -> bool:
            if proc.poll() is not None:
                raise AssertionError(f"pacat null-sink carrier exited prematurely rc={proc.returncode}")
            r = subprocess.run(
                [pactl_bin, "list", "short", "sink-inputs"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=pa_env,
                timeout=2.0,
                check=False,
            )
            return r.returncode == 0 and bool((r.stdout or "").strip())

        _wait_until(_carrier_ready, timeout=5.0, interval=0.05, desc=f"pacat carrier on {sink_name}")
    else:
        time.sleep(0.1)
    return proc


def _start_xvfb(
    base_env: dict[str, str],
    add_cleanup: Callable[..., None],
) -> str:
    xvfb_bin = shutil.which("Xvfb", path=base_env["PATH"])
    assert xvfb_bin, "Xvfb binary not found in PATH"

    r_fd, w_fd = os.pipe()
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            [
                xvfb_bin,
                "-displayfd",
                str(w_fd),
                "-screen",
                "0",
                "1280x720x24",
                "-nolisten",
                "tcp",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=base_env,
            pass_fds=(w_fd,),
            close_fds=True,
        )
    finally:
        os.close(w_fd)
    add_cleanup(_terminate_proc, proc)

    buf = b""
    deadline = time.monotonic() + 20.0
    try:
        while time.monotonic() < deadline and b"\n" not in buf:
            rem = max(0.05, deadline - time.monotonic())
            ready, _, _ = select.select([r_fd], [], [], min(0.2, rem))
            if ready:
                chunk = os.read(r_fd, 64)
                if not chunk:
                    break
                buf += chunk
            elif proc.poll() is not None:
                break
    finally:
        os.close(r_fd)

    disp_num = buf.decode("ascii", errors="replace").strip()
    if not disp_num.isdigit():
        err = ""
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.SubprocessError):
                pass
        if proc.stderr is not None:
            try:
                err = proc.stderr.read().decode("utf-8", errors="replace")
            except OSError:
                err = ""
        raise AssertionError(
            f"Xvfb failed to report display number: rc={proc.poll()!r} got={buf!r} err={err!r}"
        )
    return f":{disp_num}"


def _start_openbox(
    display: str,
    base_env: dict[str, str],
    add_cleanup: Callable[..., None],
) -> dict[str, str]:
    ob_bin = shutil.which("openbox", path=base_env["PATH"])
    xprop_bin = shutil.which("xprop", path=base_env["PATH"])
    assert ob_bin, "openbox binary not found in PATH"
    assert xprop_bin, "xprop binary not found in PATH"

    x11_env = dict(base_env)
    x11_env["DISPLAY"] = display
    x11_env["XDG_SESSION_TYPE"] = "x11"
    x11_env["XDG_CURRENT_DESKTOP"] = "ubuntu:GNOME"

    proc = subprocess.Popen(
        [ob_bin],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=x11_env,
        close_fds=True,
    )
    add_cleanup(_terminate_proc, proc)

    def _wm_ready() -> bool:
        if proc.poll() is not None:
            raise AssertionError(f"openbox exited prematurely rc={proc.returncode}")
        r = subprocess.run(
            [xprop_bin, "-root", "_NET_SUPPORTING_WM_CHECK"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=x11_env,
            timeout=2.0,
            check=False,
        )
        return r.returncode == 0 and "window id #" in (r.stdout or "")

    _wait_until(_wm_ready, timeout=8.0, interval=0.05, desc="openbox EWMH _NET_SUPPORTING_WM_CHECK")
    return x11_env


def _start_weston_x11(
    base_env: dict[str, str],
    add_cleanup: Callable[..., None],
    *,
    socket_name: str = "wayland-avi-itest",
) -> dict[str, str]:
    weston_bin = shutil.which("weston", path=base_env["PATH"])
    assert weston_bin, "weston binary not found in PATH"

    x11_dpy = _start_xvfb(base_env, add_cleanup)
    wl_env = dict(base_env)
    wl_env["DISPLAY"] = x11_dpy
    wl_env["XDG_SESSION_TYPE"] = "wayland"
    wl_env["XDG_CURRENT_DESKTOP"] = "ubuntu:GNOME"

    # Support both Weston 9 (Ubuntu 22.04: x11-backend.so / --use-pixman)
    # and Weston 13+ (Ubuntu 24.04: x11 / --renderer=pixman).
    help_r = subprocess.run(
        [weston_bin, "--help"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=wl_env,
        timeout=5.0,
        check=False,
    )
    help_txt = (help_r.stdout or "") + "\n" + (help_r.stderr or "")
    backend_arg = "--backend=x11-backend.so" if "x11-backend.so" in help_txt else "--backend=x11"
    renderer_arg = "--renderer=pixman" if "--renderer=" in help_txt else "--use-pixman"

    proc = subprocess.Popen(
        [
            weston_bin,
            backend_arg,
            renderer_arg,
            "--no-config",
            f"--socket={socket_name}",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=wl_env,
        close_fds=True,
    )
    add_cleanup(_terminate_proc, proc)

    sock_path = Path(base_env["XDG_RUNTIME_DIR"]) / socket_name

    def _sock_ready() -> bool:
        if proc.poll() is not None:
            err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
            raise AssertionError(f"weston exited prematurely rc={proc.returncode}: {err}")
        if not sock_path.exists():
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.5)
                probe.connect(str(sock_path))
            return True
        except OSError:
            return False

    _wait_until(_sock_ready, timeout=10.0, interval=0.05, desc=f"weston socket {sock_path}")
    # Brief settle for weston x11-backend seat initialization.
    time.sleep(0.5)

    wl_env["WAYLAND_DISPLAY"] = socket_name
    return wl_env


_TK_ENTRY_HELPER_CODE = r"""
import os
import sys
import tkinter as tk

title = sys.argv[1]
out_path = sys.argv[2]
ready_path = sys.argv[3]
win_class = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] else "Tk"
clear_path = sys.argv[5] if len(sys.argv) > 5 else ""

root = tk.Tk(className=win_class)
root.title(title)
root.geometry("420x120+40+40")
var = tk.StringVar()
entry = tk.Entry(root, textvariable=var, width=48)
entry.pack(padx=12, pady=24)
entry.focus_set()

last_written = None

def _flush_state(_evt=None):
    global last_written
    val = var.get()
    if val != last_written:
        tmp = out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(val)
        os.replace(tmp, out_path)
        last_written = val

if win_class.lower() != "tk":
    def _paste_from_clipboard(_evt=None):
        try:
            txt = root.clipboard_get()
        except tk.TclError:
            return "break"
        entry.insert(tk.INSERT, txt)
        _flush_state()
        return "break"

    entry.bind("<Control-Shift-V>", _paste_from_clipboard)
    entry.bind("<Control-Shift-v>", _paste_from_clipboard)
    entry.bind("<Control-V>", _paste_from_clipboard)

var.trace_add("write", lambda *_: _flush_state())
_flush_state()

def _poll():
    if clear_path and os.path.exists(clear_path):
        try:
            os.unlink(clear_path)
        except OSError:
            pass
        var.set("")
    _flush_state()
    root.after(25, _poll)

ready_written = [False]

def _mark_ready(_evt=None):
    if ready_written[0]:
        return
    if not root.winfo_viewable():
        try:
            root.deiconify()
            root.lift()
            root.update_idletasks()
        except tk.TclError:
            pass
        root.after(50, _mark_ready)
        return
    ready_written[0] = True
    root.title(title)
    root.update_idletasks()
    entry.focus_force()
    tmp = ready_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    os.replace(tmp, ready_path)

def _on_map(evt=None):
    if evt is not None and evt.widget is root:
        root.after(20, _mark_ready)

root.bind("<Map>", _on_map)
root.after(60, _mark_ready)
root.after(30, _poll)
root.mainloop()
"""


def _launch_tk_entry_window(
    tmp_dir: Path,
    x11_env: dict[str, str],
    add_cleanup: Callable[..., None],
    *,
    tag: str,
    title: str,
    win_class: str = "Tk",
    clear_path: Path | None = None,
) -> tuple[subprocess.Popen[bytes], int, Path]:
    script_path = tmp_dir / f"tk_win_{tag}.py"
    script_path.write_text(_TK_ENTRY_HELPER_CODE, encoding="utf-8")
    out_path = tmp_dir / f"tk_win_{tag}.txt"
    ready_path = tmp_dir / f"tk_win_{tag}.ready"

    argv = [sys.executable, str(script_path), title, str(out_path), str(ready_path), win_class]
    if clear_path is not None:
        argv.append(str(clear_path))

    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=x11_env,
        close_fds=True,
    )
    add_cleanup(_terminate_proc, proc)

    def _ready() -> bool:
        if proc.poll() is not None:
            err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
            raise AssertionError(f"Tk window {tag} exited prematurely rc={proc.returncode}: {err}")
        return ready_path.is_file()

    _wait_until(_ready, timeout=20.0, interval=0.05, desc=f"Tk window {tag} ready")

    xdotool_bin = shutil.which("xdotool", path=x11_env["PATH"])
    assert xdotool_bin, "xdotool binary not found"

    def _find_xid() -> int:
        if proc.poll() is not None:
            err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
            raise AssertionError(f"Tk window {tag} exited while searching XID rc={proc.returncode}: {err}")
        for args in (
            [xdotool_bin, "search", "--onlyvisible", "--name", f"^{re.escape(title)}$"],
            [xdotool_bin, "search", "--onlyvisible", "--pid", str(proc.pid)],
        ):
            r = subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=x11_env,
                timeout=2.0,
                check=False,
            )
            if r.returncode != 0:
                continue
            ids = [int(ln.strip()) for ln in (r.stdout or "").splitlines() if ln.strip().isdigit()]
            if ids:
                return ids[-1]
        return 0

    xid = _wait_until(_find_xid, timeout=20.0, interval=0.05, desc=f"Tk window {tag} XID")
    return proc, int(xid), out_path


def _activate_x11_window(xid: int, x11_env: dict[str, str]) -> None:
    xdotool_bin = shutil.which("xdotool", path=x11_env["PATH"])
    xprop_bin = shutil.which("xprop", path=x11_env["PATH"])
    assert xdotool_bin and xprop_bin
    subprocess.run(
        [xdotool_bin, "windowactivate", "--sync", str(xid)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=x11_env,
        timeout=5.0,
        check=True,
    )

    def _is_active() -> bool:
        r = subprocess.run(
            [xprop_bin, "-root", "_NET_ACTIVE_WINDOW"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=x11_env,
            timeout=2.0,
            check=False,
        )
        return parse_xprop_active_window(r.stdout or "") == xid

    _wait_until(_is_active, timeout=5.0, interval=0.05, desc=f"_NET_ACTIVE_WINDOW == 0x{xid:x}")


def _parse_multipart_fields(content_type: str, body: bytes) -> dict[str, tuple[bytes, str]]:
    msg = BytesParser(policy=email_policy_default).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + body
    )
    out: dict[str, tuple[bytes, str]] = {}
    if msg.is_multipart():
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if isinstance(name, str) and name:
                fn = part.get_filename() or ""
                payload = part.get_payload(decode=True) or b""
                out[name] = (payload, fn)
    return out


class _LoopbackAsrRefinerServer:
    """Minimal loopback HTTP server for Stage 1 ASR + Stage 2 SSE Refiner."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.asr_requests: list[dict[str, Any]] = []
        self.refiner_requests: list[dict[str, Any]] = []
        self.asr_text: str = "帮我看下 repo a 的 kv cache 配置"
        self.refined_text: str = "帮我看下 repo-a 的 KVCache 配置"

        owner = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                ctype = str(self.headers.get("Content-Type") or "")

                if self.path.endswith("/audio/transcriptions"):
                    fields = _parse_multipart_fields(ctype, raw)
                    wav_bytes = fields.get("file", (b"", ""))[0]
                    with owner._lock:
                        owner.asr_requests.append(
                            {
                                "path": self.path,
                                "wav_len": len(wav_bytes),
                            }
                        )
                        out_text = owner.asr_text
                    body = json.dumps({"text": out_text}, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path.endswith("/responses"):
                    req_obj = json.loads(raw.decode("utf-8"))
                    with owner._lock:
                        owner.refiner_requests.append(req_obj)
                        ref_text = owner.refined_text
                    delta_ev = json.dumps(
                        {"type": "response.output_text.delta", "delta": ref_text},
                        ensure_ascii=False,
                    )
                    done_ev = json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "status": "completed",
                                "usage": {
                                    "input_tokens": 200,
                                    "input_tokens_details": {"cached_tokens": 0},
                                    "output_tokens": 20,
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        ensure_ascii=False,
                    )
                    sse_body = (
                        f"event: response.output_text.delta\ndata: {delta_ev}\n\n"
                        f"event: response.completed\ndata: {done_ev}\n\n"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Content-Length", str(len(sse_body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(sse_body)
                    return

                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3.0)


_PANE_READER_SCRIPT = r"""#!/usr/bin/env python3
import os
import select
import sys
import termios
import tty

log_path = sys.argv[1]
ready_path = sys.argv[2]

fd = sys.stdin.fileno()
old_attrs = termios.tcgetattr(fd)
try:
    tty.setraw(fd)
    with open(ready_path, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    while True:
        r, _, _ = select.select([fd], [], [], 0.2)
        if not r:
            continue
        data = os.read(fd, 4096)
        if not data:
            break
        with open(log_path, "ab") as fh:
            fh.write(data)
            fh.flush()
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
"""


_MOCK_NOTIFICATIONS_DBUS_SCRIPT = r"""
import json
import os
import signal
import sys
from gi.repository import Gio, GLib

log_path = sys.argv[1]

IFACE_XML = '''
<node>
  <interface name="org.freedesktop.Notifications">
    <method name="GetServerInformation">
      <arg type="s" name="name" direction="out"/>
      <arg type="s" name="vendor" direction="out"/>
      <arg type="s" name="version" direction="out"/>
      <arg type="s" name="spec_version" direction="out"/>
    </method>
    <method name="Notify">
      <arg type="s" name="app_name" direction="in"/>
      <arg type="u" name="replaces_id" direction="in"/>
      <arg type="s" name="app_icon" direction="in"/>
      <arg type="s" name="summary" direction="in"/>
      <arg type="s" name="body" direction="in"/>
      <arg type="as" name="actions" direction="in"/>
      <arg type="a{sv}" name="hints" direction="in"/>
      <arg type="i" name="expire_timeout" direction="in"/>
      <arg type="u" name="id" direction="out"/>
    </method>
    <method name="CloseNotification">
      <arg type="u" name="id" direction="in"/>
    </method>
  </interface>
</node>
'''

next_id = [100]
last_notify = [None, 0.0]
throttle_dups = os.environ.get("AVI_MOCK_NOTIFY_THROTTLE_DUPS", "") == "1"
loop = GLib.MainLoop()

def _append_log(rec):
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        fh.flush()

def _handle_method(conn, sender, obj_path, iface_name, method_name, params, invocation):
    if method_name == "GetServerInformation":
        _append_log({"method": "GetServerInformation"})
        invocation.return_value(
            GLib.Variant("(ssss)", ("avi-mock-notify", "agent-voice-input", "1.0", "1.2"))
        )
        return
    if method_name == "Notify":
        app_name, replaces_id, app_icon, summary, body, actions, hints, expire_timeout = params.unpack()
        now_t = __import__("time").monotonic()
        if throttle_dups and last_notify[0] == summary and (now_t - last_notify[1]) < 1.5:
            _append_log(
                {
                    "method": "NotifyThrottled",
                    "replaces_id": int(replaces_id),
                    "summary": summary,
                }
            )
            invocation.return_dbus_error(
                "org.freedesktop.Notifications.Error.ExcessNotificationGeneration",
                "Duplicate notification within throttle window",
            )
            return
        last_notify[0] = summary
        last_notify[1] = now_t
        if int(replaces_id) > 0:
            nid = int(replaces_id)
        else:
            next_id[0] += 1
            nid = next_id[0]
        _append_log(
            {
                "method": "Notify",
                "app_name": app_name,
                "replaces_id": int(replaces_id),
                "app_icon": app_icon,
                "summary": summary,
                "body": body,
                "hints": {str(k): v for k, v in hints.items()},
                "expire_timeout": int(expire_timeout),
                "returned_id": nid,
            }
        )
        invocation.return_value(GLib.Variant("(u)", (nid,)))
        return
    if method_name == "CloseNotification":
        (nid,) = params.unpack()
        _append_log({"method": "CloseNotification", "id": int(nid)})
        invocation.return_value(None)
        return
    invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method_name)

node_info = Gio.DBusNodeInfo.new_for_xml(IFACE_XML)

def _on_bus_acquired(conn, _name):
    conn.register_object(
        "/org/freedesktop/Notifications",
        node_info.interfaces[0],
        _handle_method,
        None,
        None,
    )

def _on_name_acquired(_conn, _name):
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    sys.stdout.write(f"READY:{addr}\n")
    sys.stdout.flush()

def _on_name_lost(_conn, _name):
    loop.quit()

owner_id = Gio.bus_own_name(
    Gio.BusType.SESSION,
    "org.freedesktop.Notifications",
    Gio.BusNameOwnerFlags.NONE,
    _on_bus_acquired,
    _on_name_acquired,
    _on_name_lost,
)

def _sig_handler(_signum, _frame):
    GLib.idle_add(loop.quit)

signal.signal(signal.SIGTERM, _sig_handler)
signal.signal(signal.SIGINT, _sig_handler)

try:
    loop.run()
finally:
    Gio.bus_unown_name(owner_id)
"""


def _start_dbus_with_mock_notifications(
    tmp_dir: Path,
    base_env: dict[str, str],
    add_cleanup: Callable[..., None],
) -> tuple[str, Path]:
    dbus_run = shutil.which("dbus-run-session", path=base_env["PATH"])
    assert dbus_run, "dbus-run-session binary not found in PATH"

    script_path = tmp_dir / "mock_notifications_dbus.py"
    script_path.write_text(_MOCK_NOTIFICATIONS_DBUS_SCRIPT, encoding="utf-8")
    log_path = tmp_dir / "notifications.jsonl"

    # Use system python3 (/usr/bin/python3) if current interpreter lacks PyGObject (e.g. setup-python in CI).
    gi_python = sys.executable
    chk = subprocess.run(
        [gi_python, "-c", "from gi.repository import Gio, GLib"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if chk.returncode != 0 and os.path.isfile("/usr/bin/python3"):
        gi_python = "/usr/bin/python3"

    proc = subprocess.Popen(
        [dbus_run, "--", gi_python, str(script_path), str(log_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=base_env,
        start_new_session=True,
        close_fds=True,
    )
    add_cleanup(_terminate_proc, proc, kill_pg=True)

    assert proc.stdout is not None
    bus_addr = ""
    deadline = time.monotonic() + 10.0
    fd = proc.stdout.fileno()
    buf = ""
    while time.monotonic() < deadline:
        rem = max(0.05, deadline - time.monotonic())
        r, _, _ = select.select([fd], [], [], min(0.2, rem))
        if r:
            chunk = os.read(fd, 1024).decode("utf-8", errors="replace")
            if not chunk:
                break
            buf += chunk
            for ln in buf.splitlines():
                if ln.startswith("READY:"):
                    bus_addr = ln.split("READY:", 1)[1].strip()
                    break
            if bus_addr:
                break
        elif proc.poll() is not None:
            break

    if not bus_addr:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
        err = ""
        try:
            _, err_out = proc.communicate(timeout=5.0)
            err = err_out or ""
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                _, err_out = proc.communicate(timeout=5.0)
                err = err_out or ""
            except (OSError, subprocess.SubprocessError):
                err = ""
        except (OSError, subprocess.SubprocessError):
            err = ""
        _terminate_proc(proc, kill_pg=True)
        raise AssertionError(f"dbus-run-session mock server failed to start; stdout={buf!r} stderr={err!r}")
    return bus_addr, log_path


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        if s:
            out.append(json.loads(s))
    return out


def _read_jsonl_polling(path: Path) -> list[dict[str, Any]]:
    """Read complete newline-terminated JSONL records while a live subprocess may still append."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for ln in raw.splitlines(keepends=True):
        if not ln.endswith("\n"):
            continue
        s = ln.strip()
        if not s:
            continue
        try:
            out.append(json.loads(s))
        except json.JSONDecodeError:
            continue
    return out


def _write_claude_session_jsonl(home_dir: Path, sid: str, cwd: str, marker: str) -> Path:
    encs = encode_claude_project_dir(cwd)
    pdir = home_dir / ".claude" / "projects" / (encs[0] if encs else "-proj")
    pdir.mkdir(parents=True, exist_ok=True)
    jf = pdir / f"{sid}.jsonl"
    lines = [
        json.dumps(
            {
                "sessionId": sid,
                "cwd": cwd,
                "isSidechain": False,
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": f"Investigate {marker} in repo-a"}],
                },
            },
            ensure_ascii=False,
        ),
        json.dumps(
            {
                "sessionId": sid,
                "cwd": cwd,
                "isSidechain": False,
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": f"Confirmed {marker} configuration."}],
                },
            },
            ensure_ascii=False,
        ),
    ]
    jf.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return jf


@unittest.skipUnless(
    _ITEST_ENABLED,
    "Native Linux headless desktop E2E tests require Linux with AVI_LINUX_DESKTOP_ITEST=1",
)
class TestLinuxDesktopE2E(unittest.TestCase):
    """5 real headless Ubuntu/Linux desktop end-to-end integration scenarios."""

    def _new_isolated_dir(self, prefix: str) -> tuple[Path, dict[str, str]]:
        td = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(td.cleanup)
        tmp_path = Path(td.name)
        env = _make_base_env(tmp_path)
        return tmp_path, env

    # ------------------------------------------------------------------
    # Scenario 1: Real PulseAudio virtual soundcard (.monitor reject + mic capture)
    # ------------------------------------------------------------------

    def test_01_pulseaudio_monitor_rejection_and_virtual_mic_capture(self) -> None:
        tmp_dir, base_env = self._new_isolated_dir("avi-itest-s1-")
        pa_env = _start_isolated_pulseaudio(tmp_dir, base_env, self.addCleanup)
        pa_env["DISPLAY"] = ":99"
        pa_env["XDG_SESSION_TYPE"] = "x11"
        pa_env["XDG_CURRENT_DESKTOP"] = "ubuntu:GNOME"

        pactl_bin = shutil.which("pactl", path=pa_env["PATH"])
        paplay_bin = shutil.which("paplay", path=pa_env["PATH"])
        assert pactl_bin and paplay_bin

        # 1. Load only a null-sink (creates ONLY avi_test_sink.monitor).
        r_sink = subprocess.run(
            [pactl_bin, "load-module", "module-null-sink", "sink_name=avi_test_sink"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=pa_env,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(r_sink.returncode, 0, f"load-module null-sink failed: {r_sink.stderr!r}")

        rt_dir = Path(pa_env["XDG_RUNTIME_DIR"]) / "agent-voice-input"
        rt_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(rt_dir, 0o700)

        cfg = Config(audio=AudioConfig(tail_drain_sec=0.05))
        plat_mon = LinuxPlatform(cfg, env=pa_env)
        self.addCleanup(plat_mon.close)
        with self.assertRaises(NoMicrophoneError):
            plat_mon.start_recording(rt_dir)

        # 2. Load module-remap-source as a real non-monitor virtual microphone and set default source.
        r_remap = subprocess.run(
            [
                pactl_bin,
                "load-module",
                "module-remap-source",
                "master=avi_test_sink.monitor",
                "source_name=avi_test_mic",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=pa_env,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(r_remap.returncode, 0, f"load-module remap-source failed: {r_remap.stderr!r}")
        _wait_pulse_source_ready(pactl_bin, "avi_test_mic", pa_env)

        r_def = subprocess.run(
            [pactl_bin, "set-default-source", "avi_test_mic"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=pa_env,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(r_def.returncode, 0, f"set-default-source failed: {r_def.stderr!r}")

        _start_null_sink_carrier("avi_test_sink", pa_env, self.addCleanup)

        tone_wav = tmp_dir / "tone_440hz.wav"
        tone_wav.write_bytes(_make_sine_wav_bytes(duration_sec=1.5, freq_hz=440.0, amplitude=0.5))

        plat = LinuxPlatform(cfg, env=pa_env)
        self.addCleanup(plat.close)
        plat.start_recording(rt_dir)
        self.assertTrue(plat.is_recording)

        r_play = subprocess.run(
            [paplay_bin, "--latency-msec=50", "-d", "avi_test_sink", str(tone_wav)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=pa_env,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(r_play.returncode, 0, f"paplay failed: {r_play.stderr!r}")

        wav_bytes, src = plat.stop_recording()
        self.assertEqual(src, "pulse")
        self.assertGreater(len(wav_bytes), 4096)

        stats = _wav_stats(wav_bytes)
        self.assertEqual(stats["channels"], 1)
        self.assertEqual(stats["sampwidth"], 2)
        self.assertEqual(stats["framerate"], 16000)
        self.assertGreaterEqual(stats["duration_sec"], 0.8, f"too short: {stats}")
        self.assertGreater(stats["rms"], 500.0, f"recorded audio appears silent: {stats}")
        self.assertGreater(stats["peak"], 2000, f"peak amplitude too low: {stats}")

    # ------------------------------------------------------------------
    # Scenario 2: Real X11 desktop focus, auto-paste, drift, restore & xterm fallback
    # ------------------------------------------------------------------

    def test_02_x11_focus_autopaste_drift_restore_and_xterm_fallback(self) -> None:
        tmp_dir, base_env = self._new_isolated_dir("avi-itest-s2-")
        display = _start_xvfb(base_env, self.addCleanup)
        x11_env = _start_openbox(display, base_env, self.addCleanup)

        xclip_bin = shutil.which("xclip", path=x11_env["PATH"])
        xdotool_bin = shutil.which("xdotool", path=x11_env["PATH"])
        xterm_bin = shutil.which("xterm", path=x11_env["PATH"])
        assert xclip_bin and xdotool_bin and xterm_bin

        proc_a, xid_a, out_a_path = _launch_tk_entry_window(
            tmp_dir, x11_env, self.addCleanup, tag="a", title="AVI-Entry-Window-A"
        )
        _proc_b, xid_b, out_b_path = _launch_tk_entry_window(
            tmp_dir, x11_env, self.addCleanup, tag="b", title="AVI-Entry-Window-B"
        )

        plat = LinuxPlatform(Config(), env=x11_env)
        self.addCleanup(plat.close)
        self.assertEqual(plat.session.kind, "x11")

        # 1. Focus Window A and verify get_foreground_window() reads real XID, WM_CLASS & title.
        _activate_x11_window(xid_a, x11_env)
        win_a = plat.get_foreground_window()
        self.assertEqual(win_a.hwnd, xid_a)
        self.assertEqual(win_a.title, "AVI-Entry-Window-A")
        self.assertEqual(win_a.bundle_id.lower(), "tk")
        self.assertTrue(bool(win_a.process), f"expected non-empty process name: {win_a}")

        # 2. Pre-seed clipboard, deliver to Window A -> pasted into Entry A & original clipboard restored.
        orig_clip = "Original Clipboard 原剪贴板 999"
        p_seed = subprocess.Popen(
            [xclip_bin, "-selection", "clipboard", "-i"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=x11_env,
        )
        assert p_seed.stdin is not None
        p_seed.stdin.write(orig_clip.encode("utf-8"))
        p_seed.stdin.close()
        self.assertEqual(p_seed.wait(timeout=3.0), 0)

        speech_a = "你好 X11 自动粘贴测试 Mixed-ASCII-123"
        res_a = plat.deliver_text(speech_a, seq_id=1, origin_window=win_a)
        self.assertTrue(res_a.pasted, f"expected X11 auto-paste success, got {res_a}")
        self.assertEqual(res_a.reason, "ok")
        self.assertTrue(res_a.used_clipboard_paste)

        _wait_until(
            lambda: out_a_path.is_file() and out_a_path.read_text(encoding="utf-8") == speech_a,
            timeout=4.0,
            interval=0.05,
            desc="Window A Entry receiving pasted speech",
        )

        # Verify original clipboard is restored asynchronously after the 1.2s restore window.
        def _clipboard_restored_to_orig() -> bool:
            r_clip = subprocess.run(
                [xclip_bin, "-selection", "clipboard", "-o", "-t", "UTF8_STRING"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=x11_env,
                timeout=3.0,
                check=False,
            )
            return r_clip.returncode == 0 and r_clip.stdout.decode("utf-8", errors="replace") == orig_clip

        _wait_until(
            _clipboard_restored_to_orig,
            timeout=3.0,
            interval=0.05,
            desc="X11 async restore of original clipboard",
        )

        # 3. Switch focus to Window B, deliver with origin=Window A -> drift intercepted, B stays empty, clipboard keeps speech.
        _activate_x11_window(xid_b, x11_env)
        speech_drift = "切窗漂移语音不应误贴"
        res_drift = plat.deliver_text(speech_drift, seq_id=2, origin_window=win_a)
        self.assertFalse(res_drift.pasted)
        self.assertTrue(res_drift.clipboard)
        self.assertEqual(res_drift.reason, "focus_changed")

        time.sleep(0.25)
        self.assertEqual(
            out_b_path.read_text(encoding="utf-8") if out_b_path.is_file() else "",
            "",
            "Window B must NOT receive pasted text on focus drift",
        )
        r_clip2 = subprocess.run(
            [xclip_bin, "-selection", "clipboard", "-o", "-t", "UTF8_STRING"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=x11_env,
            timeout=3.0,
            check=False,
        )
        self.assertEqual(r_clip2.returncode, 0)
        self.assertEqual(r_clip2.stdout.decode("utf-8"), speech_drift)

        # 4. Launch xterm and verify LINUX_NO_CTRL_SHIFT_V_TERMINALS falls back to persistent clipboard without blind Ctrl+Shift+V.
        xterm_proc = subprocess.Popen(
            [
                xterm_bin,
                "-u8",
                "-xrm",
                "XTerm*utf8Title: true",
                "-T",
                "AVI-XTerm-Fallback",
                "-e",
                "sleep",
                "30",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=x11_env,
            close_fds=True,
        )
        self.addCleanup(_terminate_proc, xterm_proc)

        def _find_xterm_xid() -> int:
            r = subprocess.run(
                [xdotool_bin, "search", "--onlyvisible", "--pid", str(xterm_proc.pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=x11_env,
                timeout=2.0,
                check=False,
            )
            ids = [int(ln.strip()) for ln in (r.stdout or "").splitlines() if ln.strip().isdigit()]
            return ids[-1] if ids else 0

        xid_xt = _wait_until(_find_xterm_xid, timeout=8.0, interval=0.05, desc="xterm XID")
        _activate_x11_window(xid_xt, x11_env)
        win_xt = plat.get_foreground_window()
        self.assertEqual(win_xt.hwnd, xid_xt)
        self.assertEqual(win_xt.pid, xterm_proc.pid)
        self.assertEqual(win_xt.process, "xterm")
        self.assertEqual(win_xt.bundle_id, "xterm")
        self.assertEqual(win_xt.title, "AVI-XTerm-Fallback")
        self.assertTrue(
            is_linux_no_ctrl_shift_v_terminal(win_xt),
            f"expected xterm to match LINUX_NO_CTRL_SHIFT_V_TERMINALS, got {win_xt}",
        )

        speech_xt = "xterm 仅写剪贴板不发 Ctrl+Shift+V"
        res_xt = plat.deliver_text(speech_xt, seq_id=3, origin_window=win_xt)
        self.assertFalse(res_xt.pasted)
        self.assertTrue(res_xt.clipboard)
        self.assertEqual(res_xt.reason, "manual_paste")
        r_clip3 = subprocess.run(
            [xclip_bin, "-selection", "clipboard", "-o", "-t", "UTF8_STRING"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=x11_env,
            timeout=3.0,
            check=False,
        )
        self.assertEqual(r_clip3.returncode, 0)
        self.assertEqual(r_clip3.stdout.decode("utf-8"), speech_xt)

    def test_02b_x11_terminal_same_xid_title_drift_and_empty_fail_closed(self) -> None:
        tmp_dir, base_env = self._new_isolated_dir("avi-itest-s2b-")
        display = _start_xvfb(base_env, self.addCleanup)
        x11_env = _start_openbox(display, base_env, self.addCleanup)

        xclip_bin = shutil.which("xclip", path=x11_env["PATH"])
        xprop_bin = shutil.which("xprop", path=x11_env["PATH"])
        assert xclip_bin and xprop_bin

        clear_path = tmp_dir / "tk_term_clear.flag"
        _proc_t, xid_t, out_t_path = _launch_tk_entry_window(
            tmp_dir,
            x11_env,
            self.addCleanup,
            tag="alacritty_term",
            title="AVI-Alacritty-Init",
            win_class="Alacritty",
            clear_path=clear_path,
        )

        plat = LinuxPlatform(Config(), env=x11_env)
        self.addCleanup(plat.close)
        self.assertEqual(plat.session.kind, "x11")

        _activate_x11_window(xid_t, x11_env)
        init_win = plat.get_foreground_window()
        self.assertEqual(init_win.hwnd, xid_t)
        self.assertTrue(
            plat.is_allowed_terminal(init_win),
            f"expected Alacritty Tk window to satisfy is_allowed_terminal, got {init_win}",
        )

        def _set_title(new_title: str) -> ForegroundWindow:
            if new_title:
                subprocess.run(
                    [xprop_bin, "-id", str(xid_t), "-f", "_NET_WM_NAME", "8u", "-set", "_NET_WM_NAME", new_title],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=x11_env,
                    timeout=3.0,
                    check=True,
                )
                subprocess.run(
                    [xprop_bin, "-id", str(xid_t), "-f", "WM_NAME", "8u", "-set", "WM_NAME", new_title],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=x11_env,
                    timeout=3.0,
                    check=True,
                )
            else:
                subprocess.run(
                    [xprop_bin, "-id", str(xid_t), "-remove", "_NET_WM_NAME"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=x11_env,
                    timeout=3.0,
                    check=False,
                )
                subprocess.run(
                    [xprop_bin, "-id", str(xid_t), "-remove", "WM_NAME"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=x11_env,
                    timeout=3.0,
                    check=False,
                )

            def _title_ready() -> ForegroundWindow | None:
                fg = plat.get_foreground_window()
                if fg.hwnd == xid_t and fg.title == new_title:
                    return fg
                return None

            return _wait_until(
                _title_ready,
                timeout=3.0,
                interval=0.05,
                desc=f"X11 hwnd=0x{xid_t:x} title updated to {new_title!r}",
            )

        def _clear_entry() -> None:
            clear_path.write_text("1", encoding="ascii")
            _wait_until(
                lambda: (not clear_path.exists()) and out_t_path.is_file() and out_t_path.read_text(encoding="utf-8") == "",
                timeout=3.0,
                interval=0.05,
                desc="Alacritty Tk entry cleared",
            )

        def _read_clip() -> str:
            r = subprocess.run(
                [xclip_bin, "-selection", "clipboard", "-o", "-t", "UTF8_STRING"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=x11_env,
                timeout=3.0,
                check=False,
            )
            self.assertEqual(r.returncode, 0, f"xclip read failed: {r.stderr!r}")
            return r.stdout.decode("utf-8")

        # 1. Same XID tab switch ([1/2] bash -> [2/2] bash) -> focus_changed, zero paste into Entry
        _clear_entry()
        _set_title("[1/2] bash")
        win_tab1 = plat.get_foreground_window()
        self.assertEqual(win_tab1.hwnd, xid_t)
        self.assertEqual(win_tab1.title, "[1/2] bash")
        _set_title("[2/2] bash")
        res_tab = plat.deliver_text("tab_switch_refused_1", seq_id=101, origin_window=win_tab1)
        self.assertFalse(res_tab.pasted)
        self.assertTrue(res_tab.clipboard)
        self.assertEqual(res_tab.reason, "focus_changed")
        self.assertEqual(_read_clip(), "tab_switch_refused_1")
        self.assertEqual(out_t_path.read_text(encoding="utf-8"), "")

        # 2. Same XID spinner-only change ([1/2] ⠋ bash -> [1/2] ⠙ bash) -> allowed & pasted via Ctrl+Shift+V
        _clear_entry()
        win_spin = _set_title("[1/2] \u280b bash")
        self.assertTrue(plat.is_allowed_terminal(win_spin))
        _set_title("[1/2] \u2819 bash")
        res_spin = plat.deliver_text("spinner_allowed_2", seq_id=102, origin_window=win_spin)
        self.assertTrue(res_spin.pasted, f"expected spinner-only change to paste, got {res_spin}")
        self.assertEqual(res_spin.reason, "ok")
        _wait_until(
            lambda: out_t_path.read_text(encoding="utf-8") == "spinner_allowed_2",
            timeout=4.0,
            interval=0.05,
            desc="Alacritty Tk entry receiving spinner_allowed_2",
        )

        # 3. Same XID same [#token] with dynamic status suffix -> allowed & pasted via Ctrl+Shift+V
        _clear_entry()
        win_tok = _set_title("claude \u00b7 repo [#a1b2c3d4] thinking")
        self.assertTrue(plat.is_allowed_terminal(win_tok))
        _set_title("claude \u00b7 repo [#a1b2c3d4] done")
        res_tok = plat.deliver_text("token_allowed_3", seq_id=103, origin_window=win_tok)
        self.assertTrue(res_tok.pasted, f"expected same-token suffix change to paste, got {res_tok}")
        self.assertEqual(res_tok.reason, "ok")
        _wait_until(
            lambda: out_t_path.read_text(encoding="utf-8") == "token_allowed_3",
            timeout=4.0,
            interval=0.05,
            desc="Alacritty Tk entry receiving token_allowed_3",
        )

        # 4. Same XID title cleared (_NET_WM_NAME & WM_NAME removed) -> fail-closed focus_changed, zero paste
        _clear_entry()
        win_nonempty = _set_title("[1/2] bash")
        self.assertEqual(win_nonempty.hwnd, xid_t)
        self.assertEqual(win_nonempty.title, "[1/2] bash")
        self.assertTrue(plat.is_allowed_terminal(win_nonempty))
        cur_empty = _set_title("")
        self.assertEqual(cur_empty.hwnd, xid_t)
        self.assertEqual(cur_empty.title, "")
        self.assertTrue(plat.is_allowed_terminal(cur_empty))
        observed_title_queries: list[tuple[int, str]] = []
        orig_query_title = plat._query_x11_window_title

        def _spy_query_title(xid: int, **kw: Any) -> str:
            val = orig_query_title(xid, **kw)
            observed_title_queries.append((xid, val))
            return val

        plat._query_x11_window_title = _spy_query_title  # type: ignore[method-assign]
        try:
            res_empty = plat.deliver_text("empty_title_refused_4", seq_id=104, origin_window=win_nonempty)
        finally:
            plat._query_x11_window_title = orig_query_title  # type: ignore[method-assign]
        self.assertFalse(res_empty.pasted)
        self.assertTrue(res_empty.clipboard)
        self.assertEqual(res_empty.reason, "focus_changed")
        self.assertIn(
            (xid_t, ""),
            observed_title_queries,
            "deliver_text must reach X11 title-drift check with empty title on same XID",
        )
        self.assertEqual(_read_clip(), "empty_title_refused_4")
        self.assertEqual(out_t_path.read_text(encoding="utf-8"), "")

        # 5. Same XID dedicated SSH client tab switch (prod -> dev) -> focus_changed, zero paste
        _clear_entry()
        _set_title("prod")
        ssh_origin = ForegroundWindow(hwnd=xid_t, process="termius", bundle_id="termius", title="prod")
        self.assertFalse(plat.is_allowed_terminal(ssh_origin))
        _set_title("dev")
        res_ssh = plat.deliver_text("ssh_tab_refused_5", seq_id=105, origin_window=ssh_origin)
        self.assertFalse(res_ssh.pasted)
        self.assertTrue(res_ssh.clipboard)
        self.assertEqual(res_ssh.reason, "focus_changed")
        self.assertEqual(_read_clip(), "ssh_tab_refused_5")
        self.assertEqual(out_t_path.read_text(encoding="utf-8"), "")

    # ------------------------------------------------------------------
    # Scenario 3: Real Wayland wl-copy / wl-paste no-hang + manual_paste
    # ------------------------------------------------------------------

    def test_03_wayland_wl_copy_no_hang_and_manual_paste(self) -> None:
        tmp_dir, base_env = self._new_isolated_dir("avi-itest-s3-")
        wl_env = _start_weston_x11(base_env, self.addCleanup, socket_name="wayland-avi-s3")
        wl_paste = shutil.which("wl-paste", path=wl_env["PATH"])
        assert wl_paste, "wl-paste binary not found in PATH"

        plat = LinuxPlatform(Config(), env=wl_env)
        self.addCleanup(plat.close)
        # Must classify as wayland even though DISPLAY is also set (XWayland coexistence).
        self.assertEqual(plat.session.kind, "wayland")
        self.assertEqual(plat.get_foreground_window(), ForegroundWindow())

        payload = "Wayland 剪贴板实测：无 fork fd 挂起 + 中文 UTF-8 456"
        t0 = time.monotonic()
        res = plat.deliver_text(payload, seq_id=1)
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 3.0, f"wl-copy parent took too long ({elapsed:.2f}s) — possible fd hang")
        self.assertFalse(res.pasted)
        self.assertTrue(res.clipboard)
        self.assertEqual(res.reason, "manual_paste")

        # Repeated wl-paste reads must all return identical UTF-8 text (no --paste-once).
        for idx in range(3):
            r = subprocess.run(
                [wl_paste, "--no-newline"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=wl_env,
                timeout=3.0,
                check=False,
            )
            self.assertEqual(r.returncode, 0, f"wl-paste #{idx + 1} failed: {r.stderr!r}")
            self.assertEqual(r.stdout.decode("utf-8"), payload)

    # ------------------------------------------------------------------
    # Scenario 4: Real VoiceInputDaemon + _entry.py + tmux binding & Wayland anti-cross-talk
    # ------------------------------------------------------------------

    def test_04_daemon_fast_entry_tmux_binding_drift_and_wayland_anti_crosstalk(self) -> None:
        tmp_dir, base_env = self._new_isolated_dir("avi-itest-s4-")
        pa_env = _start_isolated_pulseaudio(tmp_dir, base_env, self.addCleanup)
        wl_env = _start_weston_x11(pa_env, self.addCleanup, socket_name="wayland-avi-s4")

        pactl_bin = shutil.which("pactl", path=wl_env["PATH"])
        paplay_bin = shutil.which("paplay", path=wl_env["PATH"])
        tmux_bin = shutil.which("tmux", path=wl_env["PATH"])
        wl_paste = shutil.which("wl-paste", path=wl_env["PATH"])
        assert pactl_bin and paplay_bin and tmux_bin and wl_paste

        # Configure virtual sink + non-monitor virtual mic.
        subprocess.run(
            [pactl_bin, "load-module", "module-null-sink", "sink_name=avi_test_sink"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=wl_env,
            timeout=5.0,
            check=True,
        )
        subprocess.run(
            [
                pactl_bin,
                "load-module",
                "module-remap-source",
                "master=avi_test_sink.monitor",
                "source_name=avi_test_mic",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=wl_env,
            timeout=5.0,
            check=True,
        )
        _wait_pulse_source_ready(pactl_bin, "avi_test_mic", wl_env)
        subprocess.run(
            [pactl_bin, "set-default-source", "avi_test_mic"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=wl_env,
            timeout=5.0,
            check=True,
        )
        _start_null_sink_carrier("avi_test_sink", wl_env, self.addCleanup)

        # Create repo-a & repo-b and a real Claude session JSONL for repo-a.
        repo_a = tmp_dir / "repo-a"
        repo_b = tmp_dir / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()
        repo_a_marker = "REPO_A_UNIQUE_CONTEXT_TOKEN_98765"
        repo_a_sid = "11111111-2222-3333-4444-555555555555"
        repo_a_jsonl = _write_claude_session_jsonl(
            Path(wl_env["HOME"]),
            repo_a_sid,
            str(repo_a.resolve()),
            repo_a_marker,
        )

        # Start isolated tmux server with 2 panes running raw stdin readers in repo-a and repo-b.
        # Naming pane_a's helper 'claude' lets SessionTracker's real /proc live-CLI check corroborate repo-a's Claude JSONL.
        tmux_sock = tmp_dir / "tmux.sock"
        claude_reader = tmp_dir / "claude"
        claude_reader.write_text(_PANE_READER_SCRIPT, encoding="utf-8")
        os.chmod(claude_reader, 0o755)
        pane_b_reader = tmp_dir / "pane_b_reader.py"
        pane_b_reader.write_text(_PANE_READER_SCRIPT, encoding="utf-8")
        os.chmod(pane_b_reader, 0o755)
        pane_a_log = tmp_dir / "pane_a.log"
        pane_b_log = tmp_dir / "pane_b.log"
        pane_a_ready = tmp_dir / "pane_a.ready"
        pane_b_ready = tmp_dir / "pane_b.ready"

        def _cleanup_tmux() -> None:
            subprocess.run(
                [tmux_bin, "-S", str(tmux_sock), "kill-server"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=wl_env,
                timeout=3.0,
                check=False,
            )

        self.addCleanup(_cleanup_tmux)

        r_new = subprocess.run(
            [
                tmux_bin,
                "-S",
                str(tmux_sock),
                "new-session",
                "-d",
                "-s",
                "avi_e2e",
                "-c",
                str(repo_a),
                "-P",
                "-F",
                "#{pane_id}",
                str(claude_reader),
                str(pane_a_log),
                str(pane_a_ready),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=wl_env,
            timeout=5.0,
            check=True,
        )
        pane_a = r_new.stdout.strip()
        self.assertTrue(pane_a.startswith("%"), f"unexpected pane_a={pane_a!r}")

        r_split = subprocess.run(
            [
                tmux_bin,
                "-S",
                str(tmux_sock),
                "split-window",
                "-t",
                pane_a,
                "-c",
                str(repo_b),
                "-P",
                "-F",
                "#{pane_id}",
                sys.executable,
                str(pane_b_reader),
                str(pane_b_log),
                str(pane_b_ready),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=wl_env,
            timeout=5.0,
            check=True,
        )
        pane_b = r_split.stdout.strip()
        self.assertTrue(pane_b.startswith("%") and pane_b != pane_a)

        # Focus pane_a as the active pane and set its title to match our Claude session.
        subprocess.run(
            [tmux_bin, "-S", str(tmux_sock), "select-pane", "-t", pane_a],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=wl_env,
            timeout=5.0,
            check=True,
        )
        subprocess.run(
            [tmux_bin, "-S", str(tmux_sock), "select-pane", "-t", pane_a, "-T", "claude · repo-a [#11111111]"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=wl_env,
            timeout=5.0,
            check=True,
        )
        _wait_until(
            lambda: pane_a_ready.is_file() and pane_b_ready.is_file(),
            timeout=6.0,
            interval=0.05,
            desc="tmux pane readers ready",
        )

        # Attach a real tmux client via PTY so a live 'focused' tmux client exists on the server.
        master_fd, slave_fd = pty.openpty()
        drain_stop = threading.Event()

        def _drain_pty() -> None:
            while not drain_stop.is_set():
                try:
                    r, _, _ = select.select([master_fd], [], [], 0.1)
                    if r:
                        data = os.read(master_fd, 4096)
                        if not data:
                            break
                except OSError:
                    break

        def _setup_ctty() -> None:
            import fcntl

            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        client_env = dict(wl_env, TERM="xterm-256color")
        client_proc = subprocess.Popen(
            [tmux_bin, "-S", str(tmux_sock), "attach-session", "-t", "avi_e2e"],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=client_env,
            preexec_fn=_setup_ctty,
            close_fds=True,
        )
        os.close(slave_fd)
        drain_th = threading.Thread(target=_drain_pty, daemon=True)
        drain_th.start()

        def _cleanup_client() -> None:
            drain_stop.set()
            _terminate_proc(client_proc)
            drain_th.join(timeout=2.0)
            try:
                os.close(master_fd)
            except OSError:
                pass

        self.addCleanup(_cleanup_client)

        def _client_focused() -> str:
            r = subprocess.run(
                [tmux_bin, "-S", str(tmux_sock), "list-clients", "-F", "#{client_tty}|#{client_flags}|#{pane_id}"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=wl_env,
                timeout=3.0,
                check=False,
            )
            for ln in (r.stdout or "").splitlines():
                parts = ln.strip().split("|")
                if len(parts) == 3 and "focused" in parts[1] and parts[2] == pane_a:
                    return parts[0]
            return ""

        client_tty = _wait_until(_client_focused, timeout=6.0, interval=0.05, desc="focused tmux client")
        self.assertTrue(client_tty.startswith("/dev/pts/"), f"unexpected client_tty={client_tty!r}")

        # Start loopback ASR + Refiner HTTP server.
        server = _LoopbackAsrRefinerServer()
        self.addCleanup(server.close)

        # Write config.toml under AGENT_VOICE_INPUT_HOME (do NOT set AGENT_VOICE_INPUT_CONFIG so _entry.py fast path runs).
        avi_home = Path(wl_env["AGENT_VOICE_INPUT_HOME"])
        rt_dir = Path(wl_env["XDG_RUNTIME_DIR"]) / "agent-voice-input"
        rt_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(rt_dir, 0o700)

        # Register the repo-a Claude session into runtime_dir/sessions (just like Claude Code hooks).
        pane_a_pid = int(pane_a_ready.read_text(encoding="utf-8").strip())
        write_session_registry_entry(
            rt_dir,
            cli="claude",
            session_id=repo_a_sid,
            jsonl_path=str(repo_a_jsonl),
            cwd=str(repo_a.resolve()),
            tmux_pane=pane_a,
            tmux_socket=str(tmux_sock),
            agent_pid=pane_a_pid,
        )

        daemon_env = dict(wl_env)
        daemon_env["OPENAI_API_KEY"] = "sk-local-loopback-test-key"
        daemon_env["ASR_API_KEY"] = "sk-local-loopback-test-key"
        daemon_env["REFINER_API_KEY"] = "sk-local-loopback-test-key"

        cfg = Config(
            asr=AsrConfig(
                provider="openai-compatible",
                api="audio-transcriptions",
                base_url=server.base_url,
                model="whisper-loopback",
                max_retries=0,
            ),
            refiner=RefinerConfig(
                provider="openai-compatible",
                api="responses",
                base_url=server.base_url,
                model="refiner-loopback-sse",
                max_retries=0,
            ),
            audio=AudioConfig(
                linux_source="avi_test_mic",
                tail_drain_sec=0.05,
            ),
            hotkey=HotkeyConfig(debounce_ms=50),
        )

        daemon = VoiceInputDaemon(cfg, env=daemon_env, runtime_dir=rt_dir)
        sync_calls: list[dict[str, Any]] = []
        orig_sync = daemon.tracker.sync_session

        def _spy_sync_session(*args: Any, **kwargs: Any) -> Any:
            sync_calls.append({"args": args, "kwargs": kwargs})
            return orig_sync(*args, **kwargs)

        daemon.tracker.sync_session = _spy_sync_session  # type: ignore[method-assign]

        daemon_th = threading.Thread(target=daemon.serve_forever, name="avi-itest-daemon", daemon=True)
        daemon_th.start()

        def _stop_daemon() -> None:
            try:
                send_control_command(rt_dir, {"cmd": "stop"}, timeout_sec=3.0)
            except Exception:
                pass
            daemon_th.join(timeout=8.0)

        self.addCleanup(_stop_daemon)

        def _daemon_ready() -> bool:
            try:
                resp = send_control_command(rt_dir, {"cmd": "status"}, timeout_sec=1.0)
                return bool(resp.get("ok"))
            except Exception:
                return False

        _wait_until(_daemon_ready, timeout=8.0, interval=0.05, desc="VoiceInputDaemon control.sock ready")

        tone_wav = tmp_dir / "speech.wav"
        tone_wav.write_bytes(_make_sine_wav_bytes(duration_sec=1.1, freq_hz=440.0, amplitude=0.5))

        def _make_fast_cli_env() -> dict[str, str]:
            cli_env = dict(daemon_env)
            cli_env.pop("AGENT_VOICE_INPUT_CONFIG", None)
            cli_env.pop("AGENT_VOICE_INPUT_HOME", None)
            cli_env.pop("AGENT_VOICE_INPUT_RUNTIME_DIR", None)
            return cli_env

        def _run_fast_toggle(*extra_args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, str(BIN_CLI), "toggle", *extra_args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=_make_fast_cli_env(),
                timeout=15.0,
                check=False,
            )

        # [P2-R2-4] Verify the real _entry.py fast path is genuinely traversed (without importing
        # agent_voice_input.cli) when only HOME and XDG_RUNTIME_DIR are isolated.
        fast_probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; from agent_voice_input._entry import main; "
                    "rc = main(['cancel']); "
                    "assert 'agent_voice_input.cli' not in sys.modules, 'fast path unexpectedly imported cli.py'; "
                    "raise SystemExit(rc)"
                ),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=_make_fast_cli_env(),
            timeout=10.0,
            check=False,
        )
        self.assertEqual(
            fast_probe.returncode,
            0,
            f"_entry.py fast path failed or imported cli.py: stdout={fast_probe.stdout!r} stderr={fast_probe.stderr!r}",
        )
        self.assertIn("not cancelled", fast_probe.stdout.lower())

        def _wait_utterance_done(prev_seq: int) -> dict[str, Any]:
            def _check() -> dict[str, Any] | None:
                st = send_control_command(rt_dir, {"cmd": "status"}, timeout_sec=2.0)
                lr = st.get("last_result") if isinstance(st.get("last_result"), dict) else {}
                if st.get("state") == "idle" and int(lr.get("seq_id") or 0) > prev_seq:
                    return st
                return None

            return _wait_until(_check, timeout=15.0, interval=0.05, desc=f"utterance > seq {prev_seq} complete")

        def _play_speech() -> None:
            r = subprocess.run(
                [paplay_bin, "--latency-msec=50", "-d", "avi_test_sink", str(tone_wav)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=wl_env,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(r.returncode, 0, f"paplay failed: {r.stderr!r}")

        def _format_4a_diag(st_snap: dict[str, Any]) -> str:
            diag_file = rt_dir / "diag.jsonl"
            diag_tail = ""
            if diag_file.is_file():
                diag_tail = "\n".join(
                    diag_file.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
                )
            pa_txt = pane_a_log.read_text(encoding="utf-8", errors="replace") if pane_a_log.is_file() else "<missing>"
            return (
                f"\nst_4a={st_snap!r}"
                f"\nasr_requests={len(server.asr_requests)} refiner_requests={len(server.refiner_requests)}"
                f"\npane_a_log={pa_txt!r}"
                f"\ndiag_jsonl_tail={diag_tail!r}"
            )

        # --- Sub-case 4A: Explicit tmux binding -> single paste-buffer into repo-a, zero residual buffers ---
        text_4a = "精确绑定 repo-a 窗格单次落字测试"
        server.refined_text = text_4a
        p1 = _run_fast_toggle("--tmux-socket", str(tmux_sock), "--tmux-pane", pane_a)
        self.assertEqual(p1.returncode, 0, f"toggle start failed: stdout={p1.stdout!r} stderr={p1.stderr!r}")
        self.assertIn("recording", p1.stdout.lower())

        _play_speech()

        p2 = _run_fast_toggle("--tmux-socket", str(tmux_sock), "--tmux-pane", pane_a)
        self.assertEqual(p2.returncode, 0, f"toggle stop failed: stdout={p2.stdout!r} stderr={p2.stderr!r}")

        st_4a = _wait_utterance_done(0)
        lr_4a = st_4a.get("last_result") if isinstance(st_4a.get("last_result"), dict) else {}
        self.assertTrue(
            lr_4a.get("ok") and lr_4a.get("pasted") and lr_4a.get("paste_reason") == "tmux",
            f"Sub-case 4A utterance did not paste via tmux:{_format_4a_diag(st_4a)}",
        )
        seq_4a = int(lr_4a["seq_id"])

        try:
            _wait_until(
                lambda: pane_a_log.is_file() and text_4a in pane_a_log.read_text(encoding="utf-8", errors="replace"),
                timeout=4.0,
                interval=0.05,
                desc="pane_a receiving tmux paste-buffer text",
            )
        except AssertionError as exc:
            raise AssertionError(f"{exc}{_format_4a_diag(st_4a)}") from exc
        got_a = pane_a_log.read_text(encoding="utf-8", errors="replace")
        self.assertEqual(got_a.count(text_4a), 1, f"expected single paste in repo-a, got: {got_a!r}")
        self.assertEqual(
            pane_b_log.read_text(encoding="utf-8", errors="replace") if pane_b_log.is_file() else "",
            "",
            "repo-b pane must receive zero bytes",
        )
        # Zero residual tmux buffers
        r_bufs = subprocess.run(
            [tmux_bin, "-S", str(tmux_sock), "list-buffers"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=wl_env,
            timeout=3.0,
            check=False,
        )
        self.assertEqual((r_bufs.stdout or "").strip(), "", f"residual tmux buffers found: {r_bufs.stdout!r}")
        # Confirm repo-a session context reached refiner
        self.assertGreaterEqual(len(sync_calls), 1, "expected sync_session for repo-a tmux binding")
        self.assertGreaterEqual(len(server.refiner_requests), 1)
        ref_4a_dump = json.dumps(server.refiner_requests[-1], ensure_ascii=False)
        self.assertIn(repo_a_marker, ref_4a_dump, "expected repo-a Claude session context in refiner request")

        def _wait_toggle_debounce_clear(min_gap_sec: float = 0.42) -> None:
            def _ready() -> bool:
                with daemon._lock:
                    return (daemon.clock_fn() - daemon._last_trigger_ts) >= min_gap_sec

            _wait_until(_ready, timeout=5.0, interval=0.02, desc=f"daemon toggle debounce >={min_gap_sec}s")

        # --- Sub-case 4B: Switch pane mid-recording -> NO mis-paste, fallback to persistent clipboard ---
        pane_a_log.write_bytes(b"")
        pane_b_log.write_bytes(b"")
        text_4b = "切窗格后防误贴降级剪贴板"
        server.refined_text = text_4b
        _wait_toggle_debounce_clear()

        p3 = _run_fast_toggle("--tmux-socket", str(tmux_sock), "--tmux-pane", pane_a)
        self.assertEqual(p3.returncode, 0, f"4B start failed: {p3.stdout!r} {p3.stderr!r}")

        _play_speech()

        # Switch active pane from pane_a to pane_b before stopping!
        subprocess.run(
            [tmux_bin, "-S", str(tmux_sock), "select-pane", "-t", pane_b],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=wl_env,
            timeout=5.0,
            check=True,
        )

        p4 = _run_fast_toggle("--tmux-socket", str(tmux_sock), "--tmux-pane", pane_a)
        self.assertEqual(p4.returncode, 0, f"4B stop failed: {p4.stdout!r} {p4.stderr!r}")

        st_4b = _wait_utterance_done(seq_4a)
        seq_4b = int(st_4b["last_result"]["seq_id"])

        time.sleep(0.2)
        self.assertEqual(pane_a_log.read_bytes(), b"", "pane_a must not be pasted after pane switch")
        self.assertEqual(pane_b_log.read_bytes(), b"", "pane_b must not be mis-pasted after pane switch")
        r_wp_4b = subprocess.run(
            [wl_paste, "--no-newline"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=wl_env,
            timeout=3.0,
            check=False,
        )
        self.assertEqual(r_wp_4b.returncode, 0, f"wl-paste 4B failed: {r_wp_4b.stderr!r}")
        self.assertEqual(r_wp_4b.stdout.decode("utf-8"), text_4b)

        # --- Sub-case 4C: Wayland anti-cross-talk redline (background focused tmux client + --desktop-hotkey) ---
        subprocess.run(
            [tmux_bin, "-S", str(tmux_sock), "select-pane", "-t", pane_a],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=wl_env,
            timeout=5.0,
            check=True,
        )
        _wait_until(_client_focused, timeout=5.0, interval=0.05, desc="focused tmux client back on pane_a")

        sync_calls.clear()
        pane_a_log.write_bytes(b"")
        pane_b_log.write_bytes(b"")
        ref_count_before_4c = len(server.refiner_requests)
        text_4c = "Wayland全局快捷键纯通用润色绝不串台"
        server.refined_text = text_4c
        _wait_toggle_debounce_clear()

        p5 = _run_fast_toggle("--desktop-hotkey")
        self.assertEqual(p5.returncode, 0, f"4C start failed: {p5.stdout!r} {p5.stderr!r}")

        _play_speech()

        p6 = _run_fast_toggle("--desktop-hotkey")
        self.assertEqual(p6.returncode, 0, f"4C stop failed: {p6.stdout!r} {p6.stderr!r}")

        _wait_utterance_done(seq_4b)
        time.sleep(0.2)

        # REDLINE ASSERTIONS:
        # 1. Zero sync_session calls (never probed/bound background focused tmux client)
        self.assertEqual(len(sync_calls), 0, f"Wayland --desktop-hotkey MUST NOT call sync_session: {sync_calls!r}")
        # 2. Zero tmux paste-buffer into either pane
        self.assertEqual(pane_a_log.read_bytes(), b"", "Wayland --desktop-hotkey MUST NOT paste into pane_a")
        self.assertEqual(pane_b_log.read_bytes(), b"", "Wayland --desktop-hotkey MUST NOT paste into pane_b")
        # 3. Refiner ran strictly in generic mode without repo-a session context
        self.assertGreater(len(server.refiner_requests), ref_count_before_4c)
        ref_4c_dump = json.dumps(server.refiner_requests[-1], ensure_ascii=False)
        self.assertNotIn(repo_a_marker, ref_4c_dump, "Wayland --desktop-hotkey leaked repo-a session context!")
        # 4. Text persisted in Wayland clipboard via wl-copy
        r_wp_4c = subprocess.run(
            [wl_paste, "--no-newline"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=wl_env,
            timeout=3.0,
            check=False,
        )
        self.assertEqual(r_wp_4c.returncode, 0, f"wl-paste 4C failed: {r_wp_4c.stderr!r}")
        self.assertEqual(r_wp_4c.stdout.decode("utf-8"), text_4c)

    # ------------------------------------------------------------------
    # Scenario 5: Real dbus-run-session GNOME gsettings, gdbus HUD & SSH CLI preflight
    # ------------------------------------------------------------------

    def test_05_dbus_gnome_hotkeys_hud_and_ssh_cli_preflight(self) -> None:
        tmp_dir, base_env = self._new_isolated_dir("avi-itest-s5-")
        bus_addr, notify_log = _start_dbus_with_mock_notifications(tmp_dir, base_env, self.addCleanup)

        gsettings_bin = shutil.which("gsettings", path=base_env["PATH"])
        assert gsettings_bin, "gsettings binary not found in PATH"

        real_x11_display = _start_xvfb(base_env, self.addCleanup)
        gnome_env = dict(base_env)
        gnome_env["DBUS_SESSION_BUS_ADDRESS"] = bus_addr
        gnome_env["XDG_CURRENT_DESKTOP"] = "ubuntu:GNOME"
        gnome_env["XDG_SESSION_TYPE"] = "x11"
        gnome_env["DISPLAY"] = real_x11_display

        # 1. Pre-seed user's custom0 slot in isolated dconf via gsettings.
        custom0 = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
        c0_schema = f"{GNOME_CUSTOM_KEYBINDING_SCHEMA}:{custom0}"
        for key, gval in (
            ("name", "'User Custom Zero'"),
            ("command", "'/bin/true'"),
            ("binding", "'<Ctrl><Alt>9'"),
        ):
            r = subprocess.run(
                [gsettings_bin, "set", c0_schema, key, gval],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=gnome_env,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(r.returncode, 0, f"gsettings pre-seed {key} failed: {r.stderr!r}")
        r_arr = subprocess.run(
            [gsettings_bin, "set", GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings", f"['{custom0}']"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=gnome_env,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(r_arr.returncode, 0, f"gsettings pre-seed array failed: {r_arr.stderr!r}")

        # 2. Run `hotkey setup --json` twice -> verify idempotency & preservation of custom0.
        for run_idx in range(2):
            p_set = subprocess.run(
                [sys.executable, str(BIN_CLI), "hotkey", "setup", "--json"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=gnome_env,
                timeout=10.0,
                check=False,
            )
            self.assertEqual(
                p_set.returncode,
                0,
                f"hotkey setup #{run_idx + 1} failed: stdout={p_set.stdout!r} stderr={p_set.stderr!r}",
            )
            data_set = json.loads(p_set.stdout)
            self.assertTrue(data_set.get("ok"), data_set)
            paths = data_set.get("paths") or []
            self.assertEqual(
                paths,
                [custom0, AVI_GNOME_TOGGLE_PATH, AVI_GNOME_CANCEL_PATH],
                f"unexpected paths on setup #{run_idx + 1}: {paths!r}",
            )

        # 3. Run `hotkey status --json`.
        p_st = subprocess.run(
            [sys.executable, str(BIN_CLI), "hotkey", "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=gnome_env,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(p_st.returncode, 0, f"hotkey status failed: {p_st.stdout!r} {p_st.stderr!r}")
        data_st = json.loads(p_st.stdout)
        self.assertTrue(data_st.get("ok"), data_st)
        self.assertTrue(data_st.get("configured"), data_st)
        self.assertTrue(data_st["toggle"]["registered"])
        self.assertTrue(data_st["cancel"]["registered"])
        self.assertEqual(data_st.get("conflicts"), [])

        # 4. Run `hotkey remove --json` -> owned paths removed, custom0 completely untouched.
        p_rm = subprocess.run(
            [sys.executable, str(BIN_CLI), "hotkey", "remove", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=gnome_env,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(p_rm.returncode, 0, f"hotkey remove failed: {p_rm.stdout!r} {p_rm.stderr!r}")
        data_rm = json.loads(p_rm.stdout)
        self.assertTrue(data_rm.get("ok"), data_rm)
        self.assertEqual(data_rm.get("remaining_paths"), [custom0])

        r_after = subprocess.run(
            [gsettings_bin, "get", GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=gnome_env,
            timeout=5.0,
            check=True,
        )
        self.assertEqual(parse_gsettings_str_list(r_after.stdout), [custom0])
        for key, want in (
            ("name", "'User Custom Zero'"),
            ("command", "'/bin/true'"),
            ("binding", "'<Ctrl><Alt>9'"),
        ):
            rk = subprocess.run(
                [gsettings_bin, "get", c0_schema, key],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=gnome_env,
                timeout=5.0,
                check=True,
            )
            self.assertEqual(rk.stdout.strip(), want, f"custom0 {key} was modified!")

        # 5. Verify LinuxPlatform.hud() real gdbus calls: replaces_id, transient, CloseNotification.
        plat = LinuxPlatform(Config(), env=gnome_env)
        self.addCleanup(plat.close)
        plat.hud("recording", "正在录音测试")

        def _got_first_notify() -> dict[str, Any] | None:
            for rec in _read_jsonl_polling(notify_log):
                if rec.get("method") == "Notify" and rec.get("summary") == "正在录音测试":
                    return rec
            return None

        n1 = _wait_until(_got_first_notify, timeout=6.0, interval=0.05, desc="gdbus Notify (recording)")
        self.assertEqual(n1["replaces_id"], 0)
        self.assertEqual(n1["expire_timeout"], 0)
        self.assertIs(n1["hints"].get("transient"), True)
        nid1 = int(n1["returned_id"])
        self.assertGreater(nid1, 0)

        # Wait past HUD_MIN_INTERVAL_SEC (0.25s) and transition to recognizing -> must replace nid1.
        time.sleep(0.45)
        plat.hud("recognizing", "识别中测试")

        def _got_second_notify() -> dict[str, Any] | None:
            for rec in _read_jsonl_polling(notify_log):
                if rec.get("method") == "Notify" and rec.get("summary") == "识别中测试":
                    return rec
            return None

        n2 = _wait_until(_got_second_notify, timeout=6.0, interval=0.05, desc="gdbus Notify (recognizing)")
        self.assertEqual(n2["replaces_id"], nid1)
        self.assertIs(n2["hints"].get("transient"), True)

        # Hide HUD -> must send CloseNotification(nid1).
        plat.hud("hide")

        def _got_close() -> dict[str, Any] | None:
            for rec in _read_jsonl_polling(notify_log):
                if rec.get("method") == "CloseNotification" and rec.get("id") == nid1:
                    return rec
            return None

        c1 = _wait_until(_got_close, timeout=6.0, interval=0.05, desc="gdbus CloseNotification")
        self.assertEqual(c1["id"], nid1)

        # 6. SSH CLI preflight: `restart` must exit 1 and MUST NOT kill a live local daemon.
        rt_dir = Path(gnome_env["XDG_RUNTIME_DIR"]) / "agent-voice-input"
        rt_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(rt_dir, 0o700)

        # Launch a real local daemon process so we verify its PID stays alive across SSH restart refusal.
        daemon_proc = subprocess.Popen(
            [sys.executable, str(BIN_CLI), "daemon"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=gnome_env,
            close_fds=True,
        )
        self.addCleanup(_terminate_proc, daemon_proc)

        def _local_daemon_up() -> bool:
            if daemon_proc.poll() is not None:
                err = (daemon_proc.stderr.read() if daemon_proc.stderr else b"").decode("utf-8", errors="replace")
                raise AssertionError(f"local daemon exited prematurely rc={daemon_proc.returncode}: {err}")
            try:
                resp = send_control_command(rt_dir, {"cmd": "status"}, timeout_sec=1.0)
                return bool(resp.get("ok"))
            except Exception:
                return False

        _wait_until(_local_daemon_up, timeout=8.0, interval=0.05, desc="local daemon ready before SSH restart")

        ssh_env = dict(gnome_env)
        ssh_env["SSH_CONNECTION"] = "1.2.3.4 22 5.6.7.8 54321"
        p_rst = subprocess.run(
            [sys.executable, str(BIN_CLI), "restart"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=ssh_env,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(p_rst.returncode, 1, f"expected SSH restart exit 1, got {p_rst.returncode}")
        self.assertIn("ssh", (p_rst.stderr or "").lower())
        # Confirm local daemon is STILL running and responsive!
        self.assertIsNone(daemon_proc.poll(), "SSH restart MUST NOT kill running local daemon!")
        st_alive = send_control_command(rt_dir, {"cmd": "status"}, timeout_sec=2.0)
        self.assertTrue(st_alive.get("ok"), f"local daemon unresponsive after SSH restart refusal: {st_alive}")

        # 6b. Dead local X11 DISPLAY (e.g. stale :199) -> `restart` MUST exit 1 and keep healthy daemon alive!
        dead_dpy = ":199"
        if Path("/tmp/.X11-unix/X199").exists():
            dead_dpy = ":247"
        stale_x11_env = dict(gnome_env)
        stale_x11_env["DISPLAY"] = dead_dpy
        p_stale = subprocess.run(
            [sys.executable, str(BIN_CLI), "restart"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=stale_x11_env,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(
            p_stale.returncode,
            1,
            f"expected stale X11 DISPLAY restart exit 1, got {p_stale.returncode}: {p_stale.stderr!r}",
        )
        self.assertIn("x11_socket_missing", (p_stale.stderr or "").lower())
        self.assertIsNone(daemon_proc.poll(), "stale DISPLAY restart MUST NOT kill running local daemon!")
        st_alive2 = send_control_command(rt_dir, {"cmd": "status"}, timeout_sec=2.0)
        self.assertTrue(st_alive2.get("ok"), f"local daemon unresponsive after stale DISPLAY refusal: {st_alive2}")

        # 6c. [P1-R2-4 / P2-1] Live authenticated Xvfb socket with stale/wrong XAUTHORITY -> `restart`
        #     MUST exit 1 with x11_auth_failed and keep the healthy local daemon running (never skipped).
        xvfb_bin = shutil.which("Xvfb")
        xauth_bin = shutil.which("xauth")
        xprop_bin = shutil.which("xprop")
        self.assertIsNotNone(xvfb_bin, "Xvfb must be installed for authenticated X11 E2E")
        self.assertIsNotNone(xauth_bin, "xauth must be installed for authenticated X11 E2E")
        self.assertIsNotNone(xprop_bin, "xprop must be installed for authenticated X11 E2E")
        assert xvfb_bin is not None and xauth_bin is not None and xprop_bin is not None
        auth_dpy_num = next(
            (n for n in range(181, 230) if not Path(f"/tmp/.X11-unix/X{n}").exists()),
            None,
        )
        self.assertIsNotNone(auth_dpy_num, "no free X11 display number for authenticated Xvfb test")
        auth_dpy = f":{auth_dpy_num}"
        good_auth = tmp_dir / "good.Xauthority"
        bad_auth = tmp_dir / "bad.Xauthority"
        r_g = subprocess.run(
            [xauth_bin, "-f", str(good_auth), "add", auth_dpy, ".", "11223344556677889900aabbccddeeff"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(r_g.returncode, 0, f"xauth good failed: {r_g.stderr!r}")
        r_b = subprocess.run(
            [xauth_bin, "-f", str(bad_auth), "add", auth_dpy, ".", "00000000000000000000000000000000"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(r_b.returncode, 0, f"xauth bad failed: {r_b.stderr!r}")
        auth_xvfb = subprocess.Popen(
            [xvfb_bin, auth_dpy, "-auth", str(good_auth), "-screen", "0", "800x600x24"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(_terminate_proc, auth_xvfb)
        _wait_until(
            lambda: Path(f"/tmp/.X11-unix/X{auth_dpy_num}").exists(),
            timeout=5.0,
            interval=0.05,
            desc=f"authenticated Xvfb {auth_dpy} socket",
        )
        bad_auth_env = dict(gnome_env)
        bad_auth_env["DISPLAY"] = auth_dpy
        bad_auth_env["XAUTHORITY"] = str(bad_auth)
        p_bad_auth = subprocess.run(
            [sys.executable, str(BIN_CLI), "restart"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=bad_auth_env,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(
            p_bad_auth.returncode,
            1,
            f"expected bad XAUTHORITY restart exit 1, got {p_bad_auth.returncode}: {p_bad_auth.stderr!r}",
        )
        self.assertIn("x11_auth_failed", (p_bad_auth.stderr or "").lower())
        self.assertIsNone(daemon_proc.poll(), "bad XAUTHORITY restart MUST NOT kill running local daemon!")
        st_alive3 = send_control_command(rt_dir, {"cmd": "status"}, timeout_sec=2.0)
        self.assertTrue(st_alive3.get("ok"), f"local daemon unresponsive after bad XAUTHORITY refusal: {st_alive3}")

        # 7. SSH `doctor --json` marks desktop checks SKIP without failing host checks.
        p_doc = subprocess.run(
            [sys.executable, str(BIN_CLI), "doctor", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=ssh_env,
            timeout=15.0,
            check=False,
        )
        self.assertTrue(p_doc.stdout.strip(), f"doctor --json produced empty stdout; stderr={p_doc.stderr!r}")
        doc = json.loads(p_doc.stdout)
        linux_info = doc.get("linux") or {}
        self.assertEqual(linux_info.get("session_kind"), "ssh")
        self.assertFalse(linux_info.get("is_desktop"))
        lines = doc.get("lines") or []
        for tag in ("[platform]", "[hotkey]", "[clipboard]", "[hud]"):
            matched = [ln for ln in lines if ln.startswith(tag)]
            self.assertTrue(matched, f"missing {tag} line in doctor output: {lines!r}")
            self.assertIn("SKIP", matched[0], f"expected {tag} to be marked SKIP under SSH: {matched[0]!r}")
        failed_sections = doc.get("failed_sections") or []
        self.assertNotIn("host", failed_sections, f"SSH doctor must not fail host section: {doc!r}")

    # ------------------------------------------------------------------
    # Scenario 6: Real KDE Plasma kglobalacceld / kglobalaccel5 hotkeys, persistence, conflict & 🔴 HUD
    # ------------------------------------------------------------------

    @staticmethod
    def _find_kglobalaccel_bin(path_env: str) -> str | None:
        found = shutil.which("kglobalacceld", path=path_env)
        if found:
            return found
        candidates: list[Path] = [
            Path("/usr/libexec/kglobalacceld"),
            Path("/usr/lib/libexec/kglobalacceld"),
        ]
        usr_lib = Path("/usr/lib")
        if usr_lib.is_dir():
            candidates.extend(sorted(usr_lib.glob("*/libexec/kglobalacceld")))
        for cand in candidates:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        return shutil.which("kglobalaccel5", path=path_env)

    def test_06_kde_kglobalaccel_hotkeys_and_hud(self) -> None:
        tmp_dir, base_env = self._new_isolated_dir("avi-itest-s6-")
        kga_bin = self._find_kglobalaccel_bin(base_env["PATH"])
        gdbus_bin = shutil.which("gdbus", path=base_env["PATH"])
        self.assertIsNotNone(
            kga_bin,
            "neither kglobalacceld nor kglobalaccel5 binary found (install kglobalacceld or libkf5globalaccel-bin)",
        )
        self.assertIsNotNone(gdbus_bin, "gdbus binary not found in PATH")
        assert kga_bin is not None and gdbus_bin is not None

        # Ordering redline (Spike P2): XDG_* and Xvfb DISPLAY MUST exist before dbus-run-session.
        real_x11_display = _start_xvfb(base_env, self.addCleanup)
        dbus_seed_env = dict(base_env)
        dbus_seed_env["DISPLAY"] = real_x11_display
        dbus_seed_env["XDG_CURRENT_DESKTOP"] = "KDE"
        dbus_seed_env["XDG_SESSION_TYPE"] = "x11"
        dbus_seed_env["AVI_MOCK_NOTIFY_THROTTLE_DUPS"] = "1"

        bus_addr, notify_log = _start_dbus_with_mock_notifications(
            tmp_dir, dbus_seed_env, self.addCleanup
        )
        kde_env = dict(dbus_seed_env)
        kde_env["DBUS_SESSION_BUS_ADDRESS"] = bus_addr

        kga_procs: list[subprocess.Popen[bytes]] = []

        def _dbus_kga_owner_pid() -> int:
            r = subprocess.run(
                [
                    gdbus_bin,
                    "call",
                    "--session",
                    "--dest",
                    "org.freedesktop.DBus",
                    "--object-path",
                    "/org/freedesktop/DBus",
                    "--method",
                    "org.freedesktop.DBus.GetConnectionUnixProcessID",
                    "org.kde.kglobalaccel",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=kde_env,
                timeout=2.0,
                check=False,
            )
            if r.returncode != 0:
                return 0
            return parse_gdbus_notify_id(r.stdout or "") or 0

        def _start_kglobalaccel() -> subprocess.Popen[bytes]:
            proc = subprocess.Popen(
                [kga_bin],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=kde_env,
                close_fds=True,
            )
            kga_procs.append(proc)
            self.addCleanup(_terminate_proc, proc)

            # Wait for NameHasOwner (does NOT trigger D-Bus auto-activation) before introspecting.
            def _owner_ready() -> bool:
                if proc.poll() is not None:
                    err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace")
                    raise AssertionError(f"kglobalaccel5 exited prematurely rc={proc.returncode}: {err}")
                return _dbus_kga_owner_pid() > 0

            _wait_until(_owner_ready, timeout=10.0, interval=0.05, desc="kglobalaccel5 D-Bus name owned")

            def _ready() -> bool:
                r = subprocess.run(
                    [
                        gdbus_bin,
                        "introspect",
                        "--session",
                        "--dest",
                        "org.kde.kglobalaccel",
                        "--object-path",
                        "/kglobalaccel",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=kde_env,
                    timeout=3.0,
                    check=False,
                )
                return r.returncode == 0 and "setForeignShortcutKeys" in (r.stdout or "")

            _wait_until(_ready, timeout=10.0, interval=0.05, desc="kglobalaccel5 D-Bus introspect ready")
            return proc

        def _stop_kglobalaccel(proc: subprocess.Popen[bytes]) -> None:
            owner_pid = _dbus_kga_owner_pid()
            _terminate_proc(proc, timeout=4.0)
            if owner_pid > 0 and owner_pid != proc.pid:
                try:
                    os.kill(owner_pid, signal.SIGTERM)
                except OSError:
                    pass

            _wait_until(
                lambda: _dbus_kga_owner_pid() == 0,
                timeout=5.0,
                interval=0.05,
                desc="org.kde.kglobalaccel owner released",
            )

        kga1 = _start_kglobalaccel()

        # 1. `hotkey setup --json` registers F9 / Shift+F9 against live kglobalaccel5
        p_set = subprocess.run(
            [sys.executable, str(BIN_CLI), "hotkey", "setup", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env,
            timeout=12.0,
            check=False,
        )
        self.assertEqual(
            p_set.returncode,
            0,
            f"KDE hotkey setup failed: stdout={p_set.stdout!r} stderr={p_set.stderr!r}",
        )
        data_set = json.loads(p_set.stdout)
        self.assertTrue(data_set.get("ok"), data_set)
        self.assertEqual(data_set.get("desktop"), "kde")
        self.assertEqual(data_set.get("toggle_binding"), "F9")
        self.assertEqual(data_set.get("cancel_binding"), "Shift+F9")

        kga_dir = Path(kde_env["XDG_DATA_HOME"]) / "kglobalaccel"
        t_desktop = kga_dir / KDE_TOGGLE_COMPONENT
        c_desktop = kga_dir / KDE_CANCEL_COMPONENT
        self.assertTrue(t_desktop.is_file())
        self.assertTrue(c_desktop.is_file())
        t_txt = t_desktop.read_text(encoding="utf-8")
        self.assertIn("X-AgentVoiceInput-Managed=1", t_txt)
        self.assertIn("StartupNotify=false", t_txt)
        self.assertNotIn("X-KDE-Shortcuts", t_txt)

        # 2. `hotkey status --json` readback
        p_st1 = subprocess.run(
            [sys.executable, str(BIN_CLI), "hotkey", "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(p_st1.returncode, 0, f"KDE hotkey status failed: {p_st1.stdout!r} {p_st1.stderr!r}")
        data_st1 = json.loads(p_st1.stdout)
        self.assertTrue(data_st1.get("ok"), data_st1)
        self.assertTrue(data_st1.get("configured"), data_st1)
        self.assertEqual(data_st1["toggle"]["binding"], "F9")
        self.assertEqual(data_st1["cancel"]["binding"], "Shift+F9")
        self.assertTrue(data_st1["toggle"]["command_valid"])

        # 3. Wait for kglobalaccel5 delayed flush (~500ms), restart daemon, verify persistence!
        cfg_rc = Path(kde_env["XDG_CONFIG_HOME"]) / "kglobalshortcutsrc"

        def _cfg_has_both_slots() -> bool:
            if not cfg_rc.is_file():
                return False
            txt = cfg_rc.read_text(encoding="utf-8", errors="replace")
            return (KDE_TOGGLE_COMPONENT in txt) and (KDE_CANCEL_COMPONENT in txt)

        _wait_until(
            _cfg_has_both_slots,
            timeout=5.0,
            interval=0.1,
            desc="kglobalshortcutsrc flushed both slots to disk",
        )
        _stop_kglobalaccel(kga1)
        kga2 = _start_kglobalaccel()

        p_st2 = subprocess.run(
            [sys.executable, str(BIN_CLI), "hotkey", "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(p_st2.returncode, 0, f"KDE status after restart failed: {p_st2.stdout!r} {p_st2.stderr!r}")
        data_st2 = json.loads(p_st2.stdout)
        self.assertTrue(data_st2.get("configured"), data_st2)
        self.assertEqual(data_st2["toggle"]["binding"], "F9")
        self.assertEqual(data_st2["cancel"]["binding"], "Shift+F9")

        # 4. External占键 F10: even with --force MUST refuse overwrite and return suggested free key
        ext_comp = "fake-external.desktop"
        ext_desktop = kga_dir / ext_comp
        ext_desktop.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Fake External App\n"
            "Exec=/bin/true\n"
            "NoDisplay=true\n"
            "StartupNotify=false\n",
            encoding="utf-8",
        )
        for method, m_args in (
            ("doRegister", [f"['{ext_comp}', '', 'Fake External App', '']"]),
            ("unregister", [f"'{ext_comp}'", "''"]),
            (
                "setForeignShortcutKeys",
                [f"['{ext_comp}', '_launch', 'Fake External App', 'Fake External App']", "[([16777273, 0, 0, 0],)]"],
            ),
        ):
            r_ext = subprocess.run(
                [
                    gdbus_bin,
                    "call",
                    "--session",
                    "--dest",
                    "org.kde.kglobalaccel",
                    "--object-path",
                    "/kglobalaccel",
                    "--method",
                    f"org.kde.KGlobalAccel.{method}",
                    *m_args,
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=kde_env,
                timeout=5.0,
                check=False,
            )
            self.assertEqual(r_ext.returncode, 0, f"seed external {method} failed: {r_ext.stderr!r}")

        p_conf = subprocess.run(
            [sys.executable, str(BIN_CLI), "hotkey", "setup", "--binding", "F10", "--force", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env,
            timeout=12.0,
            check=False,
        )
        self.assertEqual(p_conf.returncode, 1, f"expected conflict exit 1, got {p_conf.stdout!r}")
        data_conf = json.loads(p_conf.stdout)
        self.assertFalse(data_conf.get("ok"), data_conf)
        self.assertEqual(data_conf.get("error"), "hotkey_conflict")
        self.assertTrue(data_conf.get("force_rejected"), data_conf)
        self.assertEqual(data_conf["conflicts"][0]["component"], ext_comp)
        self.assertTrue(data_conf.get("suggested_binding"), f"missing suggested_binding: {data_conf!r}")

        # Verify external F10 and our own F9 / Shift+F9 are all intact
        for qt_code, expected_comp, label in (
            (16777273, ext_comp, "external F10"),
            (16777272, KDE_TOGGLE_COMPONENT, "owned F9"),
            (50331704, KDE_CANCEL_COMPONENT, "owned Shift+F9"),
        ):
            r_al_chk = subprocess.run(
                [
                    gdbus_bin,
                    "call",
                    "--session",
                    "--dest",
                    "org.kde.kglobalaccel",
                    "--object-path",
                    "/kglobalaccel",
                    "--method",
                    "org.kde.KGlobalAccel.actionList",
                    f"([{qt_code}, 0, 0, 0],)",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=kde_env,
                timeout=5.0,
                check=True,
            )
            self.assertEqual(
                (parse_kde_action_list(r_al_chk.stdout) or ("",))[0],
                expected_comp,
                f"{label} unexpectedly altered after conflict: {r_al_chk.stdout!r}",
            )

        # Clean up external test component
        subprocess.run(
            [
                gdbus_bin,
                "call",
                "--session",
                "--dest",
                "org.kde.kglobalaccel",
                "--object-path",
                "/kglobalaccel",
                "--method",
                "org.kde.KGlobalAccel.unregister",
                f"'{ext_comp}'",
                "'_launch'",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env,
            timeout=5.0,
            check=True,
        )
        ext_desktop.unlink(missing_ok=True)

        # 5. Modify Exec= (new AGENT_VOICE_INPUT_HOME with space & single quote) -> waits NoSuchComponent & refreshes!
        avi_home_v2 = tmp_dir / "avi home v2's"
        avi_home_v2.mkdir(parents=True, exist_ok=True)
        kde_env_v2 = dict(kde_env)
        kde_env_v2["AGENT_VOICE_INPUT_HOME"] = str(avi_home_v2)

        p_v2 = subprocess.run(
            [sys.executable, str(BIN_CLI), "hotkey", "setup", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env_v2,
            timeout=15.0,
            check=False,
        )
        self.assertEqual(
            p_v2.returncode,
            0,
            f"KDE Exec= refresh setup failed: stdout={p_v2.stdout!r} stderr={p_v2.stderr!r}",
        )
        data_v2 = json.loads(p_v2.stdout)
        self.assertTrue(data_v2.get("ok"), data_v2)
        self.assertIn("avi home v2's", data_v2["toggle_command"])
        self.assertIn("avi home v2's", t_desktop.read_text(encoding="utf-8"))

        p_st_v2 = subprocess.run(
            [sys.executable, str(BIN_CLI), "hotkey", "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env_v2,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(p_st_v2.returncode, 0, f"KDE status after Exec= refresh failed: {p_st_v2.stdout!r}")
        data_st_v2 = json.loads(p_st_v2.stdout)
        self.assertTrue(data_st_v2.get("configured"), data_st_v2)
        self.assertEqual(data_st_v2["toggle"]["binding"], "F9")
        self.assertEqual(data_st_v2["cancel"]["binding"], "Shift+F9")
        self.assertIn("avi home v2's", data_st_v2["toggle"]["command"])

        # 5b. Prove kglobalaccel5 actually reloaded & executes the NEW Exec= (not a stale cached command)
        #     by refreshing Exec= to a marker-writing probe and triggering _launch via invokeShortcut.
        exec_marker = tmp_dir / "exec_v2_marker.txt"
        probe_cli = tmp_dir / "probe_exec_v2.sh"
        probe_cli.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n%s\\n" "${{AGENT_VOICE_INPUT_HOME:-}}" "$*" > "{exec_marker}"\n',
            encoding="utf-8",
        )
        os.chmod(probe_cli, 0o755)
        res_probe = setup_kde_hotkeys(
            binding="F9",
            cancel_binding="Shift+F9",
            cli_path=probe_cli,
            env=kde_env_v2,
        )
        self.assertTrue(res_probe.get("ok"), f"KDE probe Exec= refresh failed: {res_probe!r}")
        r_comp = subprocess.run(
            [
                gdbus_bin,
                "call",
                "--session",
                "--dest",
                "org.kde.kglobalaccel",
                "--object-path",
                "/kglobalaccel",
                "--method",
                "org.kde.KGlobalAccel.getComponent",
                f"'{KDE_TOGGLE_COMPONENT}'",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env_v2,
            timeout=5.0,
            check=True,
        )
        m_path = re.search(r"'(/component/[^']+)'", r_comp.stdout or "")
        self.assertIsNotNone(m_path, f"unexpected getComponent reply: {r_comp.stdout!r}")
        assert m_path is not None
        comp_obj_path = m_path.group(1)
        r_inv = subprocess.run(
            [
                gdbus_bin,
                "call",
                "--session",
                "--dest",
                "org.kde.kglobalaccel",
                "--object-path",
                comp_obj_path,
                "--method",
                "org.kde.kglobalaccel.Component.invokeShortcut",
                "'_launch'",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env_v2,
            timeout=5.0,
            check=True,
        )
        self.assertEqual(r_inv.returncode, 0, f"invokeShortcut failed: {r_inv.stderr!r}")
        _wait_until(
            lambda: exec_marker.is_file() and exec_marker.stat().st_size > 0,
            timeout=6.0,
            interval=0.05,
            desc="refreshed KDE Exec= probe marker written by invokeShortcut",
        )
        marker_lines = exec_marker.read_text(encoding="utf-8").splitlines()
        self.assertGreaterEqual(len(marker_lines), 2, f"unexpected marker content: {marker_lines!r}")
        self.assertEqual(marker_lines[0], str(avi_home_v2))
        self.assertIn("toggle --desktop-hotkey", marker_lines[1])

        # 6. Live gdbus HUD captures 🔴 recording prefix with F9 & survives ExcessNotificationGeneration without backoff
        plat = LinuxPlatform(Config(ui=UiConfig(language="zh")), env=kde_env_v2)
        self.addCleanup(plat.close)
        plat.start()
        _wait_until(
            lambda: plat._hotkey_label == "F9",
            timeout=5.0,
            interval=0.05,
            desc="KDE hotkey label cache populated with F9",
        )
        plat.hud("recording")

        def _got_red_dot() -> dict[str, Any] | None:
            for rec in _read_jsonl_polling(notify_log):
                if rec.get("method") == "Notify" and rec.get("summary") == "🔴 录音中… (按 F9 结束)":
                    return rec
            return None

        n_rec = _wait_until(_got_red_dot, timeout=6.0, interval=0.05, desc="KDE 🔴 recording notification")
        nid_rec = int(n_rec["returned_id"])
        self.assertGreater(nid_rec, 0)
        _wait_until(
            lambda: plat._hud_main_id == nid_rec,
            timeout=5.0,
            interval=0.02,
            desc="HUD worker recorded initial recording notification id",
        )

        # Immediately send identical recording HUD -> mock returns real ExcessNotificationGeneration
        throttled_handled = threading.Event()
        orig_hud_ok = plat._record_hud_success
        orig_hud_fail = plat._record_hud_failure

        def _wrapped_hud_ok() -> None:
            orig_hud_ok()
            throttled_handled.set()

        def _wrapped_hud_fail() -> None:
            orig_hud_fail()
            throttled_handled.set()

        plat._record_hud_success = _wrapped_hud_ok  # type: ignore[method-assign]
        plat._record_hud_failure = _wrapped_hud_fail  # type: ignore[method-assign]
        try:
            plat.hud("recording")

            def _got_throttled() -> dict[str, Any] | None:
                for rec in _read_jsonl_polling(notify_log):
                    if rec.get("method") == "NotifyThrottled":
                        return rec
                return None

            _wait_until(_got_throttled, timeout=6.0, interval=0.05, desc="Plasma ExcessNotificationGeneration")
            self.assertTrue(
                throttled_handled.wait(timeout=5.0),
                "HUD worker did not finish processing ExcessNotificationGeneration reply",
            )
            self.assertEqual(plat._hud_backoff_sec, 0.0, "ExcessNotificationGeneration MUST NOT trigger HUD backoff")
        finally:
            plat._record_hud_success = orig_hud_ok  # type: ignore[method-assign]
            plat._record_hud_failure = orig_hud_fail  # type: ignore[method-assign]
        plat.hud("recognizing")

        def _got_recog() -> dict[str, Any] | None:
            for rec in _read_jsonl_polling(notify_log):
                if rec.get("method") == "Notify" and "语音识别" in str(rec.get("summary") or ""):
                    return rec
            return None

        n_recog = _wait_until(_got_recog, timeout=6.0, interval=0.05, desc="follow-up recognizing after throttle")
        self.assertEqual(n_recog["replaces_id"], nid_rec)
        plat.close()

        # 7. `hotkey remove --json` -> zero orphan .desktop or kglobalaccel5 keybindings after restart
        p_rm = subprocess.run(
            [sys.executable, str(BIN_CLI), "hotkey", "remove", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env_v2,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(p_rm.returncode, 0, f"KDE hotkey remove failed: {p_rm.stdout!r} {p_rm.stderr!r}")
        data_rm = json.loads(p_rm.stdout)
        self.assertTrue(data_rm.get("ok"), data_rm)
        self.assertFalse(t_desktop.exists(), "toggle .desktop still exists after remove")
        self.assertFalse(c_desktop.exists(), "cancel .desktop still exists after remove")

        # Wait for kglobalaccel5 delayed cleanup flush to persist removal into kglobalshortcutsrc
        def _cfg_removed_both_slots() -> bool:
            if not cfg_rc.is_file():
                return True
            txt = cfg_rc.read_text(encoding="utf-8", errors="replace")
            return (KDE_TOGGLE_COMPONENT not in txt) and (KDE_CANCEL_COMPONENT not in txt)

        _wait_until(
            _cfg_removed_both_slots,
            timeout=5.0,
            interval=0.1,
            desc="kglobalshortcutsrc flushed removal of both slots",
        )
        _stop_kglobalaccel(kga2)
        _start_kglobalaccel()

        p_st3 = subprocess.run(
            [sys.executable, str(BIN_CLI), "hotkey", "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env_v2,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(p_st3.returncode, 0, f"KDE status after remove failed: {p_st3.stdout!r} {p_st3.stderr!r}")
        data_st3 = json.loads(p_st3.stdout)
        self.assertFalse(data_st3.get("configured"), data_st3)
        self.assertFalse(data_st3["toggle"]["registered"])
        self.assertFalse(data_st3["cancel"]["registered"])

        r_al_after = subprocess.run(
            [
                gdbus_bin,
                "call",
                "--session",
                "--dest",
                "org.kde.kglobalaccel",
                "--object-path",
                "/kglobalaccel",
                "--method",
                "org.kde.KGlobalAccel.actionList",
                "([16777272, 0, 0, 0],)",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=kde_env_v2,
            timeout=5.0,
            check=True,
        )
        self.assertIsNone(parse_kde_action_list(r_al_after.stdout), f"orphan F9 remained: {r_al_after.stdout!r}")


if __name__ == "__main__":
    unittest.main()
