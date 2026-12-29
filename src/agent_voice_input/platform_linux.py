"""Native Linux desktop platform adapter (Ubuntu 22.04/24.04 GNOME Wayland & X11).

Tier 3 platform implementation: pure Python 3.10+ stdlib only (no third-party packages).
Handles PulseAudio/PipeWire-Pulse capture via FfmpegWavRecorder, Wayland fail-closed /
X11 xprop+/proc / explicit tmux foreground resolution, monotonic-deadline safe delivery
(tmux paste-buffer, X11 xclip+xdotool with bounded backup/restore, Wayland wl-copy),
gdbus dual-slot HUD notifications, pacat/pw-cat PCM beep, and read-only host diagnostics.
"""
from __future__ import annotations

import array
import contextlib
import ctypes
from dataclasses import replace
import logging
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence

from ._tmux import (
    TMUX_PROBE_SOCKET_TIMEOUT_SEC,
    TMUX_PROBE_TOTAL_TIMEOUT_SEC,
    TmuxClientInfo,
    TmuxPaneInfo,
    TmuxServerSnapshot,
    _is_live_owned_socket,
    _same_tmux_server,
    deliver_via_tmux_buffer,
    preferred_tmux_socket_arg,
    probe_tmux_snapshot,
    resolve_tmux_bin,
)
from .app_scope import (
    LINUX_TERMINALS,
    LINUX_TERMINAL_CLASS_IDS,
    is_dedicated_ssh_client_window,
    is_linux_no_ctrl_shift_v_terminal,
    is_linux_terminal_window,
)
from .audio_proc import pack_pcm16_mono_wav, resolve_ffmpeg_bin
from .cancel import CancelToken, OperationCancelled, sleep_cooperative
from .config import Config, is_hermetic_env, redact_secrets
from .hud import (
    RETRYABLE_FAILURE_HUD_STATES,
    default_hud_duration_ms,
    format_hud_text,
    hud_layer_for_state,
    is_center_hud_state,
    resolve_ui_language,
)
from .linux_env import (
    LinuxSession,
    PulseSourceInfo,
    detect_linux_session,
    escape_gvariant_string,
    filter_non_monitor_sources,
    format_gnome_accel_for_display,
    format_gvariant_hints_dict,
    format_kde_accel_for_display,
    is_bluetooth_source,
    is_kde_notification_throttled_error,
    is_monitor_source_name,
    is_x11_modifier_held,
    parse_gdbus_notify_id,
    parse_pactl_default_source,
    parse_pactl_short_sources,
    parse_pactl_sources,
    parse_xprop_active_window,
    parse_xprop_window_props,
    resolve_x11_socket_path,
    select_pulse_input_source,
)
from .linux_hotkeys_gnome import get_gnome_hotkey_status
from .linux_hotkeys_kde import get_kde_hotkey_status
from .ffmpeg_recorder import FfmpegWavRecorder, classify_ffmpeg_startup_error
from .platform_common import (
    ForegroundWindow,
    MicrophoneUnavailableError,
    NoMicrophoneError,
    _TITLE_ASCII_WS,
    PasteOutcome,
    invoke_recorder_lost_callback,
    invoke_same_window_verifier,
    invoke_silence_alert_callback,
    is_terminal_title_drifted,
    make_once_commit_guard,
)
from .session_model import parse_window_title_hint

LINUX_FG_PROBE_BUDGET_SEC: float = 1.0
LINUX_DELIVER_BUDGET_SEC: float = 5.0
LINUX_PROBE_HOST_BUDGET_SEC: float = 2.5
LINUX_FFMPEG_STARTUP_TIMEOUT_SEC: float = 6.0
LINUX_BT_FFMPEG_STARTUP_TIMEOUT_SEC: float = 8.0
LINUX_FFMPEG_STALL_TIMEOUT_SEC: float = 1.8
LINUX_SOURCE_CACHE_TTL_SEC: float = 30.0
LINUX_SOURCE_ERROR_CACHE_TTL_SEC: float = 2.0
LINUX_HOTKEY_LABEL_CACHE_TTL_SEC: float = 60.0
LINUX_EXPLICIT_TMUX_PROBE_CAP_SEC: float = 0.3

X11_CLIPBOARD_MAX_PNG_BYTES: int = 16 * 1024 * 1024
X11_CLIPBOARD_MAX_TEXT_BYTES: int = 1 * 1024 * 1024
# Unified 1.2s async clipboard restore window (matches macOS/WSL2 native shims).
X11_CLIP_RESTORE_DELAY_SEC: float = 1.2
X11_PASTE_SETTLE_SEC: float = X11_CLIP_RESTORE_DELAY_SEC

logger = logging.getLogger(__name__)

HUD_GDBUS_TIMEOUT_SEC: float = 0.8
HUD_CLOSE_TIMEOUT_SEC: float = 0.5
HUD_MIN_INTERVAL_SEC: float = 0.25
HUD_BACKOFF_INITIAL_SEC: float = 5.0
HUD_BACKOFF_MAX_SEC: float = 60.0
HUD_CLOSE_MAX_RETRIES: int = 3
HUD_CLOSE_RETRY_INITIAL_SEC: float = 1.0
HUD_PENDING_CLOSES_MAX: int = 16

BEEP_TIMEOUT_SEC: float = 0.5
BEEP_DURATION_MS: int = 80
BEEP_SAMPLE_RATE: int = 16000
_BEEP_FREQS_HZ: dict[str, float] = {
    "start": 880.0,
    "stop": 660.0,
    "focus": 520.0,
    "error": 330.0,
}

_TMUX_PANE_RE = re.compile(r"^%\d+$")
_LINUX_TTY_PTS_MAJORS = range(136, 144)


def _step_timeout(
    cap_sec: float,
    deadline: float | None,
    *,
    reserve_sec: float = 0.0,
    min_sec: float = 0.02,
) -> float | None:
    if deadline is None:
        return max(min_sec, float(cap_sec))
    rem = deadline - time.monotonic() - max(0.0, float(reserve_sec))
    if rem < min_sec:
        return None
    return min(float(cap_sec), rem)


def _norm_tty(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("/dev/"):
        return s
    if s.startswith(("pts/", "tty")):
        return f"/dev/{s}"
    return s


def _tty_eq(a: str, b: str) -> bool:
    na, nb = _norm_tty(a), _norm_tty(b)
    return bool(na and nb and na == nb)


def _is_pulse_connection_error(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(
        tok in low
        for tok in (
            "connection failure",
            "connection refused",
            "pa_context_connect",
            "no pulseaudio daemon running",
            "connection terminated",
            "failed to connect",
            "server not running",
            "no such file or directory",
        )
    )


def _is_pulse_permission_error(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(
        tok in low
        for tok in ("access denied", "permission denied", "operation not permitted")
    )


def _is_local_x11_socket_reachable(sock_path: str) -> bool:
    """Verify a local X11 Unix socket (or Linux abstract socket) is actually listening (<200ms)."""
    if not sock_path:
        return False
    try:
        st = os.stat(sock_path)
    except OSError:
        st = None
    if st is not None:
        if not stat.S_ISSOCK(st.st_mode):
            return False
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(0.2)
            s.connect(sock_path)
            return True
        except OSError:
            return False
        finally:
            try:
                s.close()
            except OSError:
                pass
    if sys.platform == "linux":
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(0.1)
            s.connect("\x00" + sock_path)
            return True
        except OSError:
            return False
        finally:
            try:
                s.close()
            except OSError:
                pass
    return False


def _probe_x11_display_auth(
    env: Mapping[str, str], *, timeout_sec: float = 0.3
) -> tuple[str, str]:
    """Verify local X11 display authorization (e.g. XAUTHORITY) via short-timeout ``xprop``.

    Returns ``(status, detail)`` with explicit 3-state semantics:
    - ``("ok", "")``: bounded X11 root property request succeeded (exit 0).
    - ``("auth_failed", detail)``: timed out or failed with a recognized X11 auth/display error.
    - ``("unverifiable", detail)``: ``xprop`` missing, exec ``OSError``, or non-zero exit whose
      stderr did not match known English auth/display error keywords (e.g. localized message).
    """
    xprop_bin = shutil.which("xprop", path=(env.get("PATH") or os.environ.get("PATH")))
    if not xprop_bin:
        return "unverifiable", "xprop_missing"
    try:
        proc = subprocess.run(
            [xprop_bin, "-root", "-notype", "_NET_ACTIVE_WINDOW"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            close_fds=True,
            env=dict(env),
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "auth_failed", "x11_auth_timeout"
    except OSError as exc:
        detail = str(exc).strip()[:200] or "xprop_exec_error"
        return "unverifiable", detail
    if proc.returncode == 0:
        return "ok", ""
    err_txt = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
    low = err_txt.lower()
    if any(
        tok in low
        for tok in (
            "authorization",
            "invalid mit-magic-cookie",
            "no protocol specified",
            "not authorized",
            "unable to open display",
            "cannot open display",
            "can't open display",
            "couldn't open display",
        )
    ):
        return "auth_failed", (err_txt[:200] if err_txt else "x11_auth_failed")
    return "unverifiable", (err_txt[:200] if err_txt else f"xprop_rc_{proc.returncode}")


def validate_linux_desktop_session(
    env: Mapping[str, str] | None = None,
    *,
    path_exists: Callable[[str], bool] | None = None,
    x11_auth_probe: Callable[[Mapping[str, str]], tuple[str, str]] | None = None,
    require_verified_x11: bool = False,
) -> LinuxSession:
    """Validate that the native Linux environment is a supported local graphical desktop session."""
    eff_env = os.environ if env is None else env
    if path_exists is None:
        def _default_path_exists(p: str) -> bool:
            if p.startswith("/tmp/.X11-unix/X"):
                return _is_local_x11_socket_reachable(p)
            return os.path.exists(p)

        eff_exists: Callable[[str], bool] = _default_path_exists
    else:
        eff_exists = path_exists

    sess = detect_linux_session(eff_env, path_exists=eff_exists, check_x11_socket=True)
    if sess.kind == "wayland":
        return sess
    if sess.kind == "x11":
        if path_exists is None or x11_auth_probe is not None or require_verified_x11:
            auth_fn = _probe_x11_display_auth if x11_auth_probe is None else x11_auth_probe
            auth_status, auth_err = auth_fn(eff_env)
            if auth_status == "auth_failed":
                detail = f": {auth_err}" if auth_err else ""
                raise RuntimeError(
                    f"Cannot authorize against local X11 display {sess.x11_display!r} "
                    f"(x11_auth_failed{detail}). Check DISPLAY and XAUTHORITY, or run "
                    "'agent-voice-input start' in your current local graphical terminal."
                )
            if require_verified_x11 and auth_status != "ok":
                detail = f": {auth_err}" if auth_err else ""
                raise RuntimeError(
                    f"Cannot verify local X11 display authorization for {sess.x11_display!r} "
                    f"(x11_auth_unverifiable{detail}). Refusing to stop the running daemon without "
                    "a verified X11 session; ensure 'xprop' is installed and on PATH "
                    "(sudo apt install -y x11-utils) and run 'agent-voice-input restart' "
                    "in your current local graphical terminal."
                )
        return sess
    if sess.kind == "ssh":
        raise RuntimeError(
            "Cannot start Linux desktop daemon inside an SSH session (SSH_CONNECTION/SSH_TTY set). "
            "Run 'agent-voice-input start' in a local Ubuntu/Linux graphical terminal, "
            "or use [remote] from your local host (for offline files use 'once --file <wav> --dry-run')."
        )
    if sess.kind == "headless":
        raise RuntimeError(
            "No Linux graphical desktop session detected (WAYLAND_DISPLAY and DISPLAY are unset). "
            "Run 'agent-voice-input start' in a local graphical terminal, or use 'once --file <wav> --dry-run'."
        )
    raise RuntimeError(
        f"Inconsistent Linux desktop session ({sess.reason}; "
        f"WAYLAND_DISPLAY={sess.wayland_display!r}, DISPLAY={sess.x11_display!r}). "
        "Refusing to fall back to X11 auto-paste; run 'agent-voice-input start' in a local graphical terminal."
    )


def _build_linux_pulse_env(env: Mapping[str, str]) -> dict[str, str]:
    """Prepare child env for PulseAudio/PipeWire tools without ever touching WSLg paths."""
    out = dict(env)
    if not (out.get("XDG_RUNTIME_DIR") or "").strip():
        uid = os.getuid()
        cand = f"/run/user/{uid}"
        try:
            st = os.lstat(cand)
            if (
                stat.S_ISDIR(st.st_mode)
                and not stat.S_ISLNK(st.st_mode)
                and st.st_uid == uid
                and (st.st_mode & 0o777) == 0o700
            ):
                out["XDG_RUNTIME_DIR"] = cand
        except OSError:
            pass
    return out


def _generate_sine_pcm16(
    freq_hz: float,
    *,
    duration_ms: int = BEEP_DURATION_MS,
    sample_rate: int = BEEP_SAMPLE_RATE,
    amplitude: float = 0.22,
) -> bytes:
    """Generate 16-bit signed LE mono PCM sine wave with short fade-in/out envelope."""
    n_samples = max(1, int(sample_rate * max(1, duration_ms) / 1000.0))
    fade = max(1, min(n_samples // 4, int(sample_rate * 0.005)))
    samples = array.array("h")
    two_pi_f = 2.0 * math.pi * float(freq_hz) / float(sample_rate)
    scale = 32767.0 * max(0.0, min(1.0, float(amplitude)))
    for i in range(n_samples):
        env_gain = 1.0
        if i < fade:
            env_gain = i / float(fade)
        elif i >= n_samples - fade:
            env_gain = max(0.0, (n_samples - 1 - i) / float(fade))
        val = int(round(math.sin(two_pi_f * i) * scale * env_gain))
        samples.append(max(-32768, min(32767, val)))
    return samples.tobytes()


def _write_clipboard_fork_safe(
    cmd: Sequence[str],
    payload: bytes,
    *,
    env: Mapping[str, str],
    timeout_sec: float,
) -> bool:
    """Write ``payload`` to ``wl-copy`` / ``xclip -i`` without hanging on inherited stdio fds.

    ``wl-copy`` and ``xclip`` fork a resident child to serve clipboard selections. We redirect
    stdout/stderr to DEVNULL, close_fds=True, start_new_session=True, use bounded
    ``communicate(input=payload, timeout=...)`` so stdin writes cannot block indefinitely,
    wait ONLY for the short-lived parent process, and NEVER kill the process group on success.
    """
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=dict(env),
        )
    except OSError:
        return False

    try:
        proc.communicate(input=payload, timeout=max(0.02, float(timeout_sec)))
        return proc.returncode == 0
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            proc.communicate(timeout=0.2)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.wait(timeout=0.2)
            except (OSError, subprocess.SubprocessError):
                pass
        finally:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        return False
    except OSError:
        try:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=0.2)
        except (OSError, subprocess.SubprocessError):
            pass
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        return False


_X11_CLIPBOARD_TOO_LARGE: object = object()


def _read_x11_clipboard_bytes(
    xclip_bin: str,
    target: str,
    *,
    env: Mapping[str, str],
    timeout_sec: float,
    max_bytes: int,
    oversized_sentinel: object | None = None,
) -> bytes | object | None:
    """Read X11 clipboard target streaming up to ``max_bytes + 1`` and aborting immediately if oversized."""
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            [xclip_bin, "-selection", "clipboard", "-o", "-t", target],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env=dict(env),
        )
    except OSError:
        return None

    def _kill_and_reap() -> None:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
        try:
            proc.wait(timeout=0.2)
        except (OSError, subprocess.SubprocessError):
            pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass

    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    buf = bytearray()
    limit = max(0, int(max_bytes))
    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    try:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                _kill_and_reap()
                return None
            r, _, _ = select.select([fd], [], [], min(0.05, rem))
            if not r:
                continue
            chunk_sz = min(65536, (limit + 1) - len(buf))
            chunk = os.read(fd, max(1, chunk_sz))
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > limit:
                _kill_and_reap()
                return oversized_sentinel
        try:
            proc.stdout.close()
        except OSError:
            pass
        wait_rem = max(0.05, deadline - time.monotonic())
        rc = proc.wait(timeout=wait_rem)
        if rc != 0:
            return None
        return bytes(buf)
    except (OSError, ValueError, subprocess.SubprocessError):
        _kill_and_reap()
        return None


def _probe_pulse_with_pactl(
    pactl_bin: str,
    *,
    env: Mapping[str, str],
    deadline: float | None = None,
) -> tuple[bool, str, tuple[PulseSourceInfo, ...], str]:
    """Run ``LC_ALL=C pactl`` within ``deadline`` and return ``(ok, default_src, sources, error)``."""
    pactl_env = {**_build_linux_pulse_env(env), "LC_ALL": "C", "LANG": "C"}

    default_src = ""
    t_def = _step_timeout(0.25, deadline)
    if t_def is None:
        return False, "", (), "pactl_timeout"
    try:
        p_def = subprocess.run(
            [pactl_bin, "get-default-source"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=pactl_env,
            timeout=t_def,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", (), str(exc)

    err_def = (p_def.stderr or "").strip()
    if p_def.returncode != 0 and (_is_pulse_connection_error(err_def) or _is_pulse_permission_error(err_def)):
        return False, "", (), err_def
    if p_def.returncode == 0:
        default_src = parse_pactl_default_source(p_def.stdout or "")

    if not default_src:
        t_info = _step_timeout(0.25, deadline)
        if t_info is not None:
            try:
                p_info = subprocess.run(
                    [pactl_bin, "info"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=pactl_env,
                    timeout=t_info,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return False, "", (), str(exc)
            err_info = (p_info.stderr or "").strip()
            if p_info.returncode != 0 and (
                _is_pulse_connection_error(err_info) or _is_pulse_permission_error(err_info)
            ):
                return False, "", (), err_info
            if p_info.returncode == 0:
                default_src = parse_pactl_default_source(p_info.stdout or "")

    sources: tuple[PulseSourceInfo, ...] = ()
    t_list = _step_timeout(0.4, deadline)
    if t_list is None:
        return False, default_src, (), "pactl_timeout"
    try:
        p_list = subprocess.run(
            [pactl_bin, "list", "sources"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=pactl_env,
            timeout=t_list,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, default_src, (), str(exc)

    err_list = (p_list.stderr or "").strip()
    if p_list.returncode != 0:
        if _is_pulse_connection_error(err_list) or _is_pulse_permission_error(err_list):
            return False, default_src, (), err_list
        t_short = _step_timeout(0.25, deadline)
        if t_short is not None:
            try:
                p_short = subprocess.run(
                    [pactl_bin, "list", "short", "sources"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=pactl_env,
                    timeout=t_short,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return False, default_src, (), str(exc)
            if p_short.returncode == 0:
                sources = parse_pactl_short_sources(p_short.stdout or "")
                return True, default_src, sources, ""
            return False, default_src, (), (p_short.stderr or err_list or f"rc={p_short.returncode}").strip()
        return False, default_src, (), err_list or f"rc={p_list.returncode}"

    sources = parse_pactl_sources(p_list.stdout or "")
    return True, default_src, sources, ""


def _read_same_uid_proc_name(proc_root: Path, pid: int, *, uid: int | None = None) -> str:
    """Read Linux process executable basename from ``/proc/<pid>/exe`` or ``cmdline[0]`` (NEVER ``comm``)."""
    if pid <= 1:
        return ""
    eff_uid = os.getuid() if uid is None else uid
    pdir = proc_root / str(pid)
    try:
        st = os.stat(pdir)
        if st.st_uid != eff_uid:
            return ""
    except OSError:
        return ""

    try:
        exe_target = os.readlink(pdir / "exe")
        if exe_target.endswith(" (deleted)"):
            exe_target = exe_target[: -len(" (deleted)")]
        base = os.path.basename(exe_target.strip())
        if base:
            return base
    except OSError:
        pass

    try:
        raw_cmd = (pdir / "cmdline").read_bytes()
        if raw_cmd:
            argv0 = raw_cmd.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            base = os.path.basename(argv0)
            if base:
                return base
    except OSError:
        pass
    return ""


def _decode_linux_pts_from_tty_nr(tty_nr: int) -> str:
    if tty_nr <= 0:
        return ""
    major = (tty_nr >> 8) & 0xFF
    if major not in _LINUX_TTY_PTS_MAJORS:
        return ""
    minor = (tty_nr & 0xFF) | ((tty_nr >> 12) & 0xFFF00)
    return f"/dev/pts/{minor}"


def _collect_linux_proc_tty_tree(
    proc_root: Path,
    root_pid: int,
    *,
    uid: int | None = None,
    deadline: float | None = None,
) -> tuple[set[str], set[int], bool]:
    """Collect descendant ``/dev/pts/*`` TTYs and PIDs under ``root_pid`` (same-UID only, bounded).

    Returns ``(desc_ttys, desc_pids, truncated)``. When ``truncated`` is True (deadline exceeded
    or ``/proc`` unreadable), callers MUST NOT treat a partial single-TTY result as unique.
    """
    if root_pid <= 1 or not proc_root.is_dir():
        return set(), set(), True
    eff_uid = os.getuid() if uid is None else uid
    children_by_ppid: dict[int, list[int]] = {}
    tty_by_pid: dict[int, str] = {}
    truncated = False

    try:
        with os.scandir(proc_root) as it:
            for entry in it:
                if deadline is not None and time.monotonic() >= deadline:
                    truncated = True
                    break
                if not entry.name.isdigit():
                    continue
                pid_val = int(entry.name)
                try:
                    st = os.stat(entry.path)
                    if st.st_uid != eff_uid:
                        continue
                    stat_txt = Path(entry.path, "stat").read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                rparen = stat_txt.rfind(")")
                if rparen < 0:
                    continue
                fields = stat_txt[rparen + 1 :].split()
                if len(fields) < 5:
                    continue
                try:
                    ppid_val = int(fields[1])
                    tty_nr = int(fields[4])
                except ValueError:
                    continue
                children_by_ppid.setdefault(ppid_val, []).append(pid_val)
                tty_path = _decode_linux_pts_from_tty_nr(tty_nr)
                if not tty_path:
                    try:
                        fd0 = os.readlink(os.path.join(entry.path, "fd", "0"))
                        if fd0.startswith("/dev/pts/"):
                            tty_path = fd0
                    except OSError:
                        pass
                if tty_path:
                    tty_by_pid[pid_val] = tty_path
    except OSError:
        return set(), set(), True

    desc_pids: set[int] = set()
    desc_ttys: set[str] = set()
    stack: list[int] = list(children_by_ppid.get(root_pid, ()))
    while stack:
        cur = stack.pop()
        if cur in desc_pids:
            continue
        desc_pids.add(cur)
        if t := tty_by_pid.get(cur):
            desc_ttys.add(t)
        stack.extend(children_by_ppid.get(cur, ()))
    return desc_ttys, desc_pids, truncated


def _x11_terminal_title_drifted(orig_title: str, cur_title: str) -> bool:
    """Return True when terminal title identity drifted beyond spinner animation (fail-closed on empty)."""
    orig_hint = parse_window_title_hint(orig_title)
    cur_hint = parse_window_title_hint(cur_title)
    return is_terminal_title_drifted(
        orig_title,
        cur_title,
        origin_token=orig_hint.session_token if orig_hint is not None else "",
        current_token=cur_hint.session_token if cur_hint is not None else "",
    )


def _normalize_x11_wm_class(wm_class: str, wm_class_instance: str) -> str:
    cls_low = (wm_class or "").strip().lower()
    inst_low = (wm_class_instance or "").strip().lower()
    if cls_low and (cls_low in LINUX_TERMINALS or cls_low in LINUX_TERMINAL_CLASS_IDS):
        return cls_low
    if inst_low and (inst_low in LINUX_TERMINALS or inst_low in LINUX_TERMINAL_CLASS_IDS):
        return inst_low
    return cls_low or inst_low


def _query_x11_modifier_mask_ctypes(display_name: str) -> int | None:
    """One-shot X11 modifier state query via ``libX11.so.6`` ``XQueryPointer`` (no resident helper)."""
    try:
        x11 = ctypes.CDLL("libX11.so.6")
    except OSError:
        return None
    try:
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XQueryPointer.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint),
        ]
        x11.XQueryPointer.restype = ctypes.c_int
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.restype = ctypes.c_int

        dpy_arg = display_name.encode("utf-8") if display_name else None
        dpy = x11.XOpenDisplay(dpy_arg)
        if not dpy:
            return None
        try:
            root = x11.XDefaultRootWindow(dpy)
            root_ret = ctypes.c_ulong(0)
            child_ret = ctypes.c_ulong(0)
            rx = ctypes.c_int(0)
            ry = ctypes.c_int(0)
            wx = ctypes.c_int(0)
            wy = ctypes.c_int(0)
            mask = ctypes.c_uint(0)
            ok = x11.XQueryPointer(
                dpy,
                root,
                ctypes.byref(root_ret),
                ctypes.byref(child_ret),
                ctypes.byref(rx),
                ctypes.byref(ry),
                ctypes.byref(wx),
                ctypes.byref(wy),
                ctypes.byref(mask),
            )
            return int(mask.value) if ok else None
        finally:
            x11.XCloseDisplay(dpy)
    except Exception:
        return None


class LinuxPlatform:
    """Native Linux desktop host adapter (GNOME Wayland / X11 + PulseAudio/PipeWire-Pulse)."""

    _concurrent_origin_resolve: bool = False
    _hud_has_standalone_failure_slot: bool = True

    def __init__(
        self,
        cfg: Config,
        *,
        env: Mapping[str, str] | None = None,
        session: LinuxSession | None = None,
        proc_root: str | Path = "/proc",
        tmux_probe_fn: Callable[..., TmuxServerSnapshot] | None = None,
    ) -> None:
        self.cfg = cfg
        self._hermetic_env = is_hermetic_env(env)
        self.env = dict(os.environ if env is None else env)
        self.session = session if session is not None else detect_linux_session(self.env)
        self.proc_root = Path(proc_root)
        self._tmux_probe_fn = tmux_probe_fn

        self._closed = False
        self._on_event: Callable[[dict[str, Any]], None] | None = None
        self._recorder_lost_cb: Callable[..., Any] | None = None
        self._recorder_recovered_cb: Callable[..., Any] | None = None
        self._silence_alert_cb: Callable[..., Any] | None = None
        self.last_shim_error: str = ""
        self.last_audio_error: str = ""
        self._last_stop_recorder_lost: bool = False

        # Audio recorder state
        self._ff_rec = FfmpegWavRecorder()
        self._rec_state_lock = threading.Lock()
        self._rec_gen: int = 0
        self._active_rec: Any = None
        self._spawning_rec: Any = None
        self._active_seq_id: int | None = None
        self._is_recording: bool = False
        self._pending_early_exit_gen: int = 0
        self._pending_early_exit_seq: int | None = None
        self._last_startup_stats: dict[str, Any] = {}

        # PulseAudio/PipeWire source cache (30s healthy TTL, 2s error/empty cooldown)
        self._source_cache_lock = threading.Lock()
        self._source_cache_ts: float = 0.0
        self._source_cache_pactl_ok: bool | None = None
        self._source_cache_default: str = ""
        self._source_cache_sources: tuple[PulseSourceInfo, ...] = ()
        self._source_cache_error: str = ""
        self._source_refresh_inflight: bool = False

        # Cached GNOME toggle shortcut label for non-blocking recording HUD (60s TTL, GNOME only)
        self._hotkey_label_lock = threading.Lock()
        self._hotkey_label_ts: float = 0.0
        self._hotkey_label: str = ""
        self._hotkey_label_refresh_inflight: bool = False

        # Single-worker gdbus dual-slot HUD state
        self._hud_cv = threading.Condition()
        self._hud_worker: threading.Thread | None = None
        self._hud_stop = False
        self._hud_closed_done = False
        self._hud_pending_main: dict[str, Any] | None = None
        self._hud_pending_toast: dict[str, Any] | None = None
        self._hud_pending_alerts: list[dict[str, Any]] = []
        self._hud_alert_gen: int = 0
        self._hud_alert_inflight: int = 0
        self._hud_alert_ids: dict[int, float] = {}
        self._hud_pending_closes: list[tuple[str, int, int, int, float]] = []
        self._hud_main_id: int = 0
        self._hud_toast_id: int = 0
        self._hud_main_id_gen: int = 0
        self._hud_toast_id_gen: int = 0
        self._hud_main_gen: int = 0
        self._hud_toast_gen: int = 0
        self._hud_close_exhausted_ids: dict[str, int] = {}
        self._hud_timers: dict[str, threading.Timer] = {}
        self._hud_last_send_ts: float = 0.0
        self._hud_backoff_sec: float = 0.0
        self._hud_backoff_until: float = 0.0

        # Delivery & X11 async clipboard restore state (never hold _clip_restore_cv across xclip I/O)
        self.clipboard_paste_settle_sec: float = (
            X11_CLIP_RESTORE_DELAY_SEC if self.session.kind == "x11" else 0.0
        )
        self.async_clipboard_restore_sec: float = 0.0
        self._last_clipboard_paste_mono: float = 0.0
        self._clip_restore_cv = threading.Condition()
        self._clip_restore_gen: int = 0
        self._clip_restore_timer: threading.Timer | None = None
        self._clip_restore_retired_timers: set[threading.Timer] = set()
        self._clip_restore_pending: bool = False
        self._clip_restore_inflight: bool = False
        self._clip_restore_xclip_bin: str = ""
        self._clip_restore_text_bytes: bytes = b""
        self._clip_restore_backup: tuple[str, bytes] | None = None

        # Beep single-slot non-blocking guard
        self._beep_lock = threading.Lock()
        self._bg_threads: set[threading.Thread] = set()

    # ------------------------------------------------------------------
    # Lifecycle & health
    # ------------------------------------------------------------------

    def start(self) -> None:
        self._closed = False
        self._schedule_source_cache_refresh()
        self._schedule_hotkey_label_refresh()

    def start_event_listener(
        self,
        on_hotkey_event: Callable[[dict[str, Any]], None],
        *,
        stop_evt: threading.Event | None = None,
    ) -> None:
        del stop_evt
        self._closed = False
        self._on_event = on_hotkey_event
        self._schedule_source_cache_refresh()
        self._schedule_hotkey_label_refresh()

    def is_shim_ok(self) -> bool:
        return not self._closed

    def is_healthy(self) -> bool:
        return not self._closed and self.session.kind in ("wayland", "x11")

    def status_info(self) -> dict[str, Any]:
        with self._source_cache_lock:
            cache_ok = self._source_cache_pactl_ok
            cache_def = self._source_cache_default
            cache_cnt = len(filter_non_monitor_sources(self._source_cache_sources))
        return {
            "platform": "linux",
            "session_kind": self.session.kind,
            "desktop": self.session.desktop,
            "healthy": self.is_healthy(),
            "pulse_ok": cache_ok,
            "default_source": cache_def,
            "non_monitor_sources": cache_cnt,
            "hud_backoff_sec": self._hud_backoff_sec,
        }

    def set_recorder_lost_callback(self, cb: Callable[..., Any] | None) -> None:
        self._recorder_lost_cb = cb

    def set_recorder_recovered_callback(self, cb: Callable[..., Any] | None) -> None:
        self._recorder_recovered_cb = cb

    def set_silence_alert_callback(self, cb: Callable[..., Any] | None) -> None:
        self._silence_alert_cb = cb

    def _on_recorder_silence_state(self, gen: int, seq_id: int | None, state: str) -> None:
        with self._rec_state_lock:
            if (
                self._closed
                or self._rec_gen != gen
                or (not self._is_recording and self._spawning_rec is None)
            ):
                return
        invoke_silence_alert_callback(self._silence_alert_cb, seq_id, state)

    @property
    def is_recording(self) -> bool:
        with self._rec_state_lock:
            return self._is_recording

    def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
        if window.tmux_pane and window.tmux_socket:
            return True
        return is_linux_terminal_window(window)

    def switch_to_fallback_audio(self) -> bool:
        return False

    def _which(self, name: str) -> str | None:
        if "PATH" in self.env:
            return shutil.which(name, path=self.env.get("PATH"))
        return shutil.which(name)

    def _resolve_tmux_exe(self) -> str:
        if found := self._which("tmux"):
            return found
        return resolve_tmux_bin(self.env) if ("PATH" in self.env or not self._hermetic_env) else ""

    def _new_recorder(self) -> Any:
        tmpl = self._ff_rec
        if type(tmpl) is FfmpegWavRecorder:
            return FfmpegWavRecorder(cmd_factory=tmpl._cmd_factory)
        return tmpl

    def _register_bg_thread(self, th: threading.Thread) -> None:
        self._bg_threads = {t for t in self._bg_threads if t.is_alive()}
        self._bg_threads.add(th)

    # ------------------------------------------------------------------
    # Audio source probing & caching (TTL 30s)
    # ------------------------------------------------------------------

    def _probe_pulse_sources_sync(
        self, *, timeout_sec: float = 0.5
    ) -> tuple[bool | None, str, tuple[PulseSourceInfo, ...], str]:
        pactl_bin = self._which("pactl")
        if not pactl_bin:
            with self._source_cache_lock:
                self._source_cache_ts = time.monotonic()
                self._source_cache_pactl_ok = None
                self._source_cache_default = ""
                self._source_cache_sources = ()
                self._source_cache_error = "pactl_not_found"
            return None, "", (), "pactl_not_found"

        deadline = time.monotonic() + max(0.05, float(timeout_sec))
        ok, def_src, sources, err = _probe_pulse_with_pactl(
            pactl_bin, env=self.env, deadline=deadline
        )
        with self._source_cache_lock:
            self._source_cache_ts = time.monotonic()
            self._source_cache_pactl_ok = ok
            self._source_cache_default = def_src
            self._source_cache_sources = sources
            self._source_cache_error = err
        return ok, def_src, sources, err

    def _schedule_source_cache_refresh(self) -> None:
        with self._source_cache_lock:
            if self._closed or self._source_refresh_inflight:
                return
            self._source_refresh_inflight = True

        def _refresh() -> None:
            try:
                if not self._closed:
                    self._probe_pulse_sources_sync(timeout_sec=0.8)
            except Exception:
                pass
            finally:
                with self._source_cache_lock:
                    self._source_refresh_inflight = False

        th = threading.Thread(target=_refresh, name="avi-linux-pulse-cache", daemon=True)
        self._register_bg_thread(th)
        try:
            th.start()
        except Exception:
            with self._source_cache_lock:
                self._source_refresh_inflight = False

    # ------------------------------------------------------------------
    # Desktop shortcut label cache (60s TTL, GNOME & KDE Plasma, non-blocking for HUD hot path)
    # ------------------------------------------------------------------

    def _probe_hotkey_label_sync(self, *, timeout_sec: float = 0.6) -> str:
        if self.session.kind not in ("wayland", "x11") or self.session.desktop not in (
            "gnome",
            "kde",
        ):
            with self._hotkey_label_lock:
                self._hotkey_label_ts = time.monotonic()
                self._hotkey_label = ""
            return ""
        deadline = time.monotonic() + max(0.05, float(timeout_sec))
        is_kde = self.session.desktop == "kde"
        try:
            st = (
                get_kde_hotkey_status(env=self.env, deadline=deadline)
                if is_kde
                else get_gnome_hotkey_status(env=self.env, deadline=deadline)
            )
        except Exception:
            st = {"ok": False}
        now = time.monotonic()
        with self._hotkey_label_lock:
            self._hotkey_label_ts = now
            if st.get("ok"):
                if st.get("configured"):
                    raw_b = str((st.get("toggle") or {}).get("binding") or "")
                    self._hotkey_label = (
                        (format_kde_accel_for_display(raw_b) or raw_b)
                        if is_kde
                        else format_gnome_accel_for_display(raw_b)
                    )
                else:
                    self._hotkey_label = ""
            return self._hotkey_label

    _probe_gnome_hotkey_label_sync = _probe_hotkey_label_sync

    def _schedule_hotkey_label_refresh(self) -> None:
        if (
            self._closed
            or self.session.kind not in ("wayland", "x11")
            or self.session.desktop not in ("gnome", "kde")
        ):
            return
        with self._hotkey_label_lock:
            if self._closed or self._hotkey_label_refresh_inflight:
                return
            self._hotkey_label_refresh_inflight = True

        def _refresh() -> None:
            try:
                if not self._closed:
                    self._probe_hotkey_label_sync(timeout_sec=0.6)
            except Exception:
                pass
            finally:
                with self._hotkey_label_lock:
                    self._hotkey_label_refresh_inflight = False

        th = threading.Thread(target=_refresh, name="avi-linux-hotkey-cache", daemon=True)
        self._register_bg_thread(th)
        try:
            th.start()
        except Exception:
            with self._hotkey_label_lock:
                self._hotkey_label_refresh_inflight = False

    def _get_cached_hotkey_label(self) -> str:
        if self.session.kind not in ("wayland", "x11") or self.session.desktop not in (
            "gnome",
            "kde",
        ):
            return ""
        now = time.monotonic()
        with self._hotkey_label_lock:
            label = self._hotkey_label
            stale = (
                self._hotkey_label_ts <= 0.0
                or (now - self._hotkey_label_ts) >= LINUX_HOTKEY_LABEL_CACHE_TTL_SEC
            )
        if stale:
            self._schedule_hotkey_label_refresh()
        return label

    def _get_cached_or_probe_sources(
        self, *, force_sync: bool = False, timeout_sec: float = 0.5
    ) -> tuple[bool | None, str, tuple[PulseSourceInfo, ...], str]:
        if not force_sync:
            with self._source_cache_lock:
                has_cache = self._source_cache_ts > 0.0
                age = (time.monotonic() - self._source_cache_ts) if has_cache else 0.0
                cached = (
                    self._source_cache_pactl_ok,
                    self._source_cache_default,
                    self._source_cache_sources,
                    self._source_cache_error,
                )
            if has_cache:
                pactl_ok, _def_s, srcs, _err_s = cached
                is_healthy_cache = (
                    pactl_ok is True and bool(filter_non_monitor_sources(srcs))
                ) or pactl_ok is None
                if not is_healthy_cache:
                    # Failed or empty/monitor-only probe uses a short cooldown and re-probes
                    # synchronously once expired so newly plugged mics recover promptly.
                    if age > LINUX_SOURCE_ERROR_CACHE_TTL_SEC:
                        return self._probe_pulse_sources_sync(timeout_sec=timeout_sec)
                    return cached
                if age > LINUX_SOURCE_CACHE_TTL_SEC:
                    self._schedule_source_cache_refresh()
                return cached
        return self._probe_pulse_sources_sync(timeout_sec=timeout_sec)

    def _classify_pulse_probe_error(
        self,
        *,
        pactl_ok: bool | None,
        default_src: str,
        sources: Sequence[PulseSourceInfo],
        probe_err: str,
        configured_source: str,
        allow_monitor: bool,
    ) -> NoMicrophoneError | MicrophoneUnavailableError | None:
        if pactl_ok is False:
            if _is_pulse_permission_error(probe_err):
                return MicrophoneUnavailableError(
                    f"Linux audio server access denied ({redact_secrets(probe_err, self.env, cfg=self.cfg)})",
                    reason_code="mic_permission",
                    hud_state="mic_permission",
                )
            return MicrophoneUnavailableError(
                f"PulseAudio/PipeWire audio server unreachable ({redact_secrets(probe_err, self.env, cfg=self.cfg)})",
                reason_code="mic_unavailable",
                hud_state="mic_unavailable",
            )
        if pactl_ok is True:
            selected, reason = select_pulse_input_source(
                sources,
                default_source=default_src,
                configured_source=configured_source,
                allow_monitor=allow_monitor,
            )
            if selected is None:
                if reason == "configured_not_found":
                    return NoMicrophoneError(
                        f"configured Linux audio source not found: {configured_source}"
                    )
                if reason == "default_is_monitor":
                    return NoMicrophoneError(
                        "default Linux audio source is a monitor loopback (no physical microphone available)"
                    )
                return NoMicrophoneError(
                    "no non-monitor Linux microphone input source available"
                )
        return None

    def _resolve_effective_audio_source(
        self, *, loopback: bool, force_sync: bool = False
    ) -> tuple[str, bool, bool | None]:
        cfg_src = (self.cfg.audio.linux_source or "default").strip()
        env_src = (self.env.get("PULSE_SOURCE") or "").strip()
        eff_cfg = cfg_src if (cfg_src and cfg_src.lower() != "default") else (env_src or "default")

        with self._source_cache_lock:
            prev_ts = self._source_cache_ts
        pactl_ok, def_src, sources, probe_err = self._get_cached_or_probe_sources(
            force_sync=force_sync, timeout_sec=0.5
        )
        err = self._classify_pulse_probe_error(
            pactl_ok=pactl_ok,
            default_src=def_src,
            sources=sources,
            probe_err=probe_err,
            configured_source=eff_cfg,
            allow_monitor=loopback,
        )
        if err is not None and not force_sync and prev_ts > 0.0:
            # When another mic (e.g. built-in laptop mic) kept the source cache healthy,
            # a missing configured USB mic or selection failure still gets the short 2s
            # cooldown synchronous re-probe instead of waiting out the full 30s TTL.
            with self._source_cache_lock:
                cache_age = (
                    (time.monotonic() - self._source_cache_ts)
                    if self._source_cache_ts > 0.0
                    else 0.0
                )
            if cache_age > LINUX_SOURCE_ERROR_CACHE_TTL_SEC:
                pactl_ok, def_src, sources, probe_err = self._probe_pulse_sources_sync(
                    timeout_sec=0.5
                )
                err = self._classify_pulse_probe_error(
                    pactl_ok=pactl_ok,
                    default_src=def_src,
                    sources=sources,
                    probe_err=probe_err,
                    configured_source=eff_cfg,
                    allow_monitor=loopback,
                )
        if err is not None:
            self.last_audio_error = redact_secrets(str(err), self.env, cfg=self.cfg)
            raise err

        if pactl_ok is True:
            selected, _reason = select_pulse_input_source(
                sources,
                default_source=def_src,
                configured_source=eff_cfg,
                allow_monitor=loopback,
            )
            assert selected is not None
            return selected.name, (selected.is_bluetooth or is_bluetooth_source(selected.name)), True

        # pactl absent: respect explicit source or pass "default", reject obvious .monitor if not loopback
        if not loopback and is_monitor_source_name(eff_cfg):
            raise NoMicrophoneError(f"refusing monitor loopback source: {eff_cfg}")
        return eff_cfg or "default", is_bluetooth_source(eff_cfg), None

    # ------------------------------------------------------------------
    # Recording lifecycle
    # ------------------------------------------------------------------

    def _on_recorder_unexpected_exit(self, expected_gen: int, seq_id: int | None) -> None:
        with self._rec_state_lock:
            if self._closed or self._rec_gen != expected_gen:
                return
            if not self._is_recording:
                # Recorder exited immediately after first frames before start_recording() published
                # active state; record it for this generation so start_recording() delivers the event.
                if self._spawning_rec is not None:
                    self._pending_early_exit_gen = expected_gen
                    self._pending_early_exit_seq = seq_id
                return
            rec = self._active_rec
            self._is_recording = False
            self._last_stop_recorder_lost = True
        if rec is not None:
            self.last_audio_error = rec.diagnostic_summary() or "ffmpeg_unexpected_exit"
        if (cb := self._recorder_lost_cb) is not None:
            try:
                invoke_recorder_lost_callback(cb, seq_id)
            except Exception:
                pass

    @staticmethod
    def _read_recorder_startup_stats(rec: Any) -> dict[str, Any]:
        fn = getattr(rec, "startup_stats", None)
        if callable(fn):
            raw = fn()
            if isinstance(raw, Mapping):
                return dict(raw)
        return {}

    def startup_stats(self) -> dict[str, Any]:
        """Return a read-only startup timing/deadzone snapshot for the active or latest capture."""
        with self._rec_state_lock:
            rec = self._active_rec
            cached = dict(self._last_startup_stats)
        if rec is not None:
            live = self._read_recorder_startup_stats(rec)
            if live:
                return live
        return cached

    def start_recording(
        self,
        runtime_dir: Path,
        *,
        loopback: bool = False,
        seq_id: int | None = None,
        cancel_token: CancelToken | None = None,
    ) -> None:
        if cancel_token is not None:
            cancel_token.checkpoint()
        self.last_audio_error = ""
        self._last_stop_recorder_lost = False
        old_rec: Any = None
        with self._rec_state_lock:
            self._rec_gen += 1
            my_gen = self._rec_gen
            self._pending_early_exit_gen = 0
            self._pending_early_exit_seq = None
            old_rec = self._active_rec
            self._active_rec = None
            self._is_recording = False
            self._active_seq_id = seq_id
        if old_rec is not None:
            try:
                old_rec.stop(drain_sec=0.0)
            except Exception:
                pass

        rec: Any = None
        try:
            if cancel_token is not None:
                cancel_token.checkpoint()
            if self._closed:
                raise MicrophoneUnavailableError(
                    "recording startup cancelled",
                    reason_code="cancelled",
                    hud_state="cancelled",
                )
            try:
                source_name, is_bt, has_known_input = self._resolve_effective_audio_source(
                    loopback=loopback, force_sync=False
                )
            except BaseException:
                if cancel_token is not None and cancel_token.is_cancelled():
                    cancel_token.checkpoint()
                if self._closed:
                    raise MicrophoneUnavailableError(
                        "recording startup cancelled",
                        reason_code="cancelled",
                        hud_state="cancelled",
                    ) from None
                raise
            if cancel_token is not None:
                cancel_token.checkpoint()
            if self._closed:
                raise MicrophoneUnavailableError(
                    "recording startup cancelled",
                    reason_code="cancelled",
                    hud_state="cancelled",
                )

            rec = self._new_recorder()
            reset_fn = getattr(rec, "reset_abort", None)
            if callable(reset_fn):
                reset_fn()

            with self._rec_state_lock:
                if cancel_token is not None and cancel_token.is_cancelled():
                    cancel_token.checkpoint()
                if self._closed or self._rec_gen != my_gen:
                    raise MicrophoneUnavailableError(
                        "recording startup cancelled",
                        reason_code="cancelled",
                        hud_state="cancelled",
                    )
                self._spawning_rec = rec

            startup_to = (
                LINUX_BT_FFMPEG_STARTUP_TIMEOUT_SEC
                if is_bt
                else LINUX_FFMPEG_STARTUP_TIMEOUT_SEC
            )
            pulse_env = _build_linux_pulse_env(self.env)

            def _abort_on_cancel(r: Any = rec) -> None:
                abort_fn = getattr(r, "abort", None)
                if callable(abort_fn):
                    try:
                        abort_fn()
                    except Exception:
                        pass

            cancel_ctx = (
                cancel_token.on_cancel(_abort_on_cancel)
                if cancel_token is not None
                else contextlib.nullcontext()
            )
            try:
                with cancel_ctx:
                    if cancel_token is not None:
                        cancel_token.checkpoint()
                    start_kw: dict[str, Any] = {
                        "verify_startup": True,
                        "startup_timeout_sec": startup_to,
                        "stall_timeout_sec": LINUX_FFMPEG_STALL_TIMEOUT_SEC,
                        "has_known_input": has_known_input,
                        "on_unexpected_exit": lambda g=my_gen, s=seq_id: self._on_recorder_unexpected_exit(
                            g, s
                        ),
                    }
                    is_monitor_src = (source_name or "").strip().lower().endswith(".monitor")
                    if isinstance(rec, FfmpegWavRecorder) and not loopback and not is_monitor_src:
                        start_kw["on_silence_state"] = (
                            lambda st, g=my_gen, s=seq_id: self._on_recorder_silence_state(g, s, st)
                        )
                        start_kw["silence_floor_dbfs"] = float(self.cfg.audio.floor_dbfs)
                    rec.start(
                        "pulse",
                        source_name,
                        runtime_dir,
                        pulse_env,
                        **start_kw,
                    )
            except BaseException as exc:
                if isinstance(exc, OperationCancelled):
                    try:
                        rec.stop(drain_sec=0.0)
                    except Exception:
                        pass
                    raise
                if cancel_token is not None and cancel_token.is_cancelled():
                    try:
                        rec.stop(drain_sec=0.0)
                    except Exception:
                        pass
                    cancel_token.checkpoint()
                if self._closed:
                    raise MicrophoneUnavailableError(
                        "recording startup cancelled",
                        reason_code="cancelled",
                        hud_state="cancelled",
                    ) from None
                # Re-probe PulseAudio synchronously on startup failure for accurate classification.
                cfg_src = (self.cfg.audio.linux_source or "default").strip()
                env_src = (self.env.get("PULSE_SOURCE") or "").strip()
                eff_cfg = (
                    cfg_src
                    if (cfg_src and cfg_src.lower() != "default")
                    else (env_src or "default")
                )
                p_ok, d_src, srcs, p_err = self._probe_pulse_sources_sync(timeout_sec=0.5)
                if reprobe_err := self._classify_pulse_probe_error(
                    pactl_ok=p_ok,
                    default_src=d_src,
                    sources=srcs,
                    probe_err=p_err,
                    configured_source=eff_cfg,
                    allow_monitor=loopback,
                ):
                    self.last_audio_error = redact_secrets(str(reprobe_err), self.env, cfg=self.cfg)
                    raise reprobe_err from exc
                self.last_audio_error = rec.diagnostic_summary() or str(exc)
                if isinstance(exc, (NoMicrophoneError, MicrophoneUnavailableError)):
                    raise
                raise classify_ffmpeg_startup_error(
                    rec.last_stderr or str(exc),
                    rec.last_returncode,
                    diagnostic=rec.diagnostic_summary(),
                    has_known_input=has_known_input,
                ) from exc

            early_exit = False
            early_seq: int | None = seq_id
            cancelled_post = False
            init_stats = self._read_recorder_startup_stats(rec)
            with self._rec_state_lock:
                cancelled_post = cancel_token is not None and cancel_token.is_cancelled()
                if cancelled_post or self._closed or self._rec_gen != my_gen:
                    stale = True
                elif self._pending_early_exit_gen == my_gen:
                    stale = False
                    early_exit = True
                    early_seq = self._pending_early_exit_seq
                    self._pending_early_exit_gen = 0
                    self._pending_early_exit_seq = None
                    self._active_rec = rec
                    self._last_startup_stats = init_stats
                    self._is_recording = False
                    self._last_stop_recorder_lost = True
                else:
                    stale = False
                    self._active_rec = rec
                    self._last_startup_stats = init_stats
                    self._is_recording = True
                if self._spawning_rec is rec:
                    self._spawning_rec = None
            if stale:
                try:
                    rec.stop(drain_sec=0.0)
                except Exception:
                    pass
                if cancelled_post and cancel_token is not None:
                    cancel_token.checkpoint()
                raise MicrophoneUnavailableError(
                    "recording startup cancelled",
                    reason_code="cancelled",
                    hud_state="cancelled",
                )
            if early_exit:
                self.last_audio_error = rec.diagnostic_summary() or "ffmpeg_unexpected_exit"
                if (cb := self._recorder_lost_cb) is not None:
                    try:
                        invoke_recorder_lost_callback(cb, early_seq)
                    except Exception:
                        pass
        finally:
            with self._rec_state_lock:
                if rec is not None and self._spawning_rec is rec:
                    self._spawning_rec = None

    def stop_recording(self, *, drain: bool = True) -> tuple[bytes, str]:
        with self._rec_state_lock:
            self._rec_gen += 1
            stop_gen = self._rec_gen
            rec = self._active_rec
            was_recording = self._is_recording
            self._active_rec = None
            self._is_recording = False
        if rec is None:
            return b"", "pulse"
        drain_sec = (
            self.cfg.audio.effective_tail_drain_sec(platform="linux")
            if (drain and was_recording)
            else 0.0
        )
        wav = rec.stop(drain_sec=drain_sec)
        final_stats = self._read_recorder_startup_stats(rec)
        if final_stats:
            with self._rec_state_lock:
                if self._rec_gen == stop_gen:
                    self._last_startup_stats = final_stats
        if not self.last_audio_error:
            self.last_audio_error = "" if wav else rec.diagnostic_summary()
        return wav, "pulse"

    def cancel_recording(self, *, deadline: float | None = None) -> None:
        _ = deadline
        with self._rec_state_lock:
            self._rec_gen += 1
            rec = self._active_rec
            spawning = self._spawning_rec
            self._active_rec = None
            self._is_recording = False
        if spawning is not None:
            abort_fn = getattr(spawning, "abort", None)
            if callable(abort_fn):
                try:
                    abort_fn()
                except Exception:
                    pass
        for r in (spawning, rec):
            if r is not None:
                try:
                    r.stop(drain_sec=0.0)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Foreground window & explicit tmux trigger resolution (1.0s budget)
    # ------------------------------------------------------------------

    def _probe_tmux(
        self,
        *,
        tmux_socket: str = "",
        deadline: float | None = None,
        cap_sec: float = 0.4,
    ) -> TmuxServerSnapshot:
        to = _step_timeout(cap_sec, deadline)
        if to is None:
            return TmuxServerSnapshot()
        if self._tmux_probe_fn is not None:
            try:
                return self._tmux_probe_fn(tmux_socket=tmux_socket, timeout_sec=to)
            except Exception:
                return TmuxServerSnapshot()
        return probe_tmux_snapshot(
            env=self.env,
            tmux_socket=tmux_socket or None,
            timeout_sec=min(TMUX_PROBE_SOCKET_TIMEOUT_SEC, to),
            total_timeout_sec=min(TMUX_PROBE_TOTAL_TIMEOUT_SEC, to),
        )

    def _validate_owned_tmux_socket(self, sock_path: str) -> bool:
        s = (sock_path or "").strip()
        if not s:
            return False
        return _is_live_owned_socket(s)

    def resolve_tmux_trigger(
        self,
        *,
        tmux_socket: str = "",
        tmux_pane: str = "",
        tmux_client_tty: str = "",
        deadline: float | None = None,
    ) -> ForegroundWindow:
        """Verify an explicit ``tmux`` keybinding trigger against same-UID socket and live pane."""
        eff_deadline = (
            deadline
            if deadline is not None
            else (time.monotonic() + LINUX_EXPLICIT_TMUX_PROBE_CAP_SEC)
        )
        sock = (tmux_socket or "").strip()
        pane_id = (tmux_pane or "").strip()
        client_tty = _norm_tty(tmux_client_tty)
        if not pane_id or not _TMUX_PANE_RE.match(pane_id):
            return ForegroundWindow(origin_drifted=True)
        if not sock or not self._validate_owned_tmux_socket(sock):
            return ForegroundWindow(origin_drifted=True)

        snap = self._probe_tmux(
            tmux_socket=sock,
            deadline=eff_deadline,
            cap_sec=LINUX_EXPLICIT_TMUX_PROBE_CAP_SEC,
        )
        matched_pane: TmuxPaneInfo | None = None
        for p in snap.panes:
            if p.pane_id == pane_id and (not p.socket_path or _same_tmux_server(sock, p.socket_path)):
                matched_pane = p
                break
        if matched_pane is None:
            return ForegroundWindow(origin_drifted=True)

        eff_tty = client_tty
        if client_tty:
            tty_clients = [c for c in snap.clients if _tty_eq(c.client_tty, client_tty)]
            if not tty_clients or not any(c.pane_id == pane_id for c in tty_clients):
                return ForegroundWindow(origin_drifted=True)
        elif not eff_tty and snap.clients:
            pane_clients = [c for c in snap.clients if c.pane_id == pane_id and c.client_tty]
            if len(pane_clients) == 1:
                eff_tty = _norm_tty(pane_clients[0].client_tty)

        return ForegroundWindow(
            hwnd=0,
            process="tmux",
            title=matched_pane.pane_title,
            bundle_id="",
            tty=eff_tty,
            cwd=matched_pane.current_path,
            pid=matched_pane.pane_pid,
            tmux_socket=matched_pane.socket_path or sock,
            tmux_pane=matched_pane.pane_id,
        )

    def _run_xprop(
        self,
        args: Sequence[str],
        *,
        deadline: float | None,
        cap_sec: float,
    ) -> str:
        xprop_bin = self._which("xprop")
        if not xprop_bin:
            return ""
        to = _step_timeout(cap_sec, deadline)
        if to is None:
            return ""
        try:
            proc = subprocess.run(
                [xprop_bin, *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self.env,
                timeout=to,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return (proc.stdout or "") if proc.returncode == 0 else ""

    def _query_x11_active_xid(
        self, *, deadline: float | None, cap_sec: float = 0.08
    ) -> int:
        out = self._run_xprop(["-root", "_NET_ACTIVE_WINDOW"], deadline=deadline, cap_sec=cap_sec)
        return parse_xprop_active_window(out)

    def _query_x11_window_title(
        self, xid: int, *, deadline: float | None, cap_sec: float = 0.08
    ) -> str:
        if xid <= 0:
            return ""
        out = self._run_xprop(
            ["-id", f"0x{xid:x}", "_NET_WM_NAME", "WM_NAME"],
            deadline=deadline,
            cap_sec=cap_sec,
        )
        if not out:
            return ""
        return parse_xprop_window_props(out, xid=xid).title

    def _get_x11_foreground_window(
        self, *, deadline: float, probe_tmux: bool = True
    ) -> ForegroundWindow:
        xid1 = self._query_x11_active_xid(deadline=deadline, cap_sec=0.08)
        if xid1 <= 0:
            return ForegroundWindow()

        prop_out = self._run_xprop(
            ["-id", f"0x{xid1:x}", "_NET_WM_PID", "WM_CLASS", "_NET_WM_NAME", "WM_NAME"],
            deadline=deadline,
            cap_sec=0.12,
        )
        props = parse_xprop_window_props(prop_out, xid=xid1)
        proc_name = _read_same_uid_proc_name(self.proc_root, props.pid)
        bundle_id = _normalize_x11_wm_class(props.wm_class, props.wm_class_instance)
        if not proc_name:
            proc_name = (props.wm_class_instance or props.wm_class or "").strip()

        base_win = ForegroundWindow(
            hwnd=xid1,
            process=proc_name,
            title=props.title,
            bundle_id=bundle_id,
            pid=props.pid,
        )

        win = base_win
        if probe_tmux and is_linux_terminal_window(base_win):
            if props.pid <= 1:
                win = replace(base_win, tty="", tty_ambiguous=True)
            else:
                proc_cap = _step_timeout(0.25, deadline, reserve_sec=0.08)
                if proc_cap is None:
                    win = replace(base_win, tty="", tty_ambiguous=True)
                else:
                    ttys, desc_pids, truncated = _collect_linux_proc_tty_tree(
                        self.proc_root,
                        props.pid,
                        deadline=time.monotonic() + proc_cap,
                    )
                    # Shared-process terminals (e.g. gnome-terminal-server with multiple tabs)
                    # or a truncated /proc scan cannot uniquely converge TTY: mark tty_ambiguous
                    # and clear tty so downstream never binds an unrelated background tmux client.
                    if truncated or len(ttys) != 1:
                        win = replace(base_win, tty="", tty_ambiguous=True)
                    else:
                        only_tty = next(iter(ttys))
                        tmux_sock, tmux_pane, pane_cwd, pane_title = "", "", "", ""
                        tmux_cap = _step_timeout(0.4, deadline, reserve_sec=0.08)
                        if tmux_cap is not None and (
                            self._tmux_probe_fn is not None or self._resolve_tmux_exe()
                        ):
                            snap = self._probe_tmux(
                                deadline=min(deadline - 0.08, time.monotonic() + tmux_cap),
                                cap_sec=tmux_cap,
                            )
                            hits = [
                                c
                                for c in snap.clients
                                if _tty_eq(c.client_tty, only_tty)
                                or (c.client_pid > 1 and c.client_pid in desc_pids)
                            ]
                            if len(hits) == 1:
                                cli = hits[0]
                                for p in snap.panes:
                                    if (
                                        p.pane_id == cli.pane_id
                                        and _same_tmux_server(cli.socket_path, p.socket_path)
                                    ):
                                        tmux_sock = p.socket_path or cli.socket_path
                                        tmux_pane = p.pane_id
                                        pane_cwd = p.current_path
                                        pane_title = p.pane_title
                                        break
                        win = replace(
                            base_win,
                            tty=only_tty,
                            cwd=pane_cwd,
                            tmux_socket=tmux_sock,
                            tmux_pane=tmux_pane,
                            title=(base_win.title or pane_title),
                        )

        # Final re-read of _NET_ACTIVE_WINDOW to detect mid-probe focus drift.
        xid2 = self._query_x11_active_xid(deadline=deadline, cap_sec=0.08)
        if xid2 > 0 and xid2 != xid1:
            return replace(win, origin_drifted=True)
        return win

    def get_foreground_window(
        self,
        *,
        hint: ForegroundWindow | None = None,
        tmux_trigger: Mapping[str, str] | None = None,
        deadline: float | None = None,
    ) -> ForegroundWindow:
        eff_deadline = (
            deadline if deadline is not None else (time.monotonic() + LINUX_FG_PROBE_BUDGET_SEC)
        )
        if tmux_trigger is not None:
            return self.resolve_tmux_trigger(
                tmux_socket=str(tmux_trigger.get("tmux_socket") or ""),
                tmux_pane=str(tmux_trigger.get("tmux_pane") or ""),
                tmux_client_tty=str(tmux_trigger.get("tmux_client_tty") or ""),
                deadline=eff_deadline,
            )
        if hint is not None and hint.tmux_pane and hint.tmux_socket:
            return self.resolve_tmux_trigger(
                tmux_socket=hint.tmux_socket,
                tmux_pane=hint.tmux_pane,
                tmux_client_tty=hint.tty,
                deadline=eff_deadline,
            )

        # Wayland without explicit tmux_trigger: strictly fail-closed, never scan background tmux.
        if self.session.kind == "wayland":
            return ForegroundWindow()

        if self.session.kind == "x11":
            return self._get_x11_foreground_window(deadline=eff_deadline, probe_tmux=True)

        return ForegroundWindow()

    def resolve_foreground_window(self, window: ForegroundWindow | None = None) -> ForegroundWindow:
        if window is not None and window.origin_drifted:
            return window
        if window is not None and window.tmux_pane and window.tmux_socket:
            verified = self.resolve_tmux_trigger(
                tmux_socket=window.tmux_socket,
                tmux_pane=window.tmux_pane,
                tmux_client_tty=window.tty,
            )
            if not verified.tmux_pane:
                return replace(window, origin_drifted=True)
            if window.hwnd > 0 and self.session.kind == "x11":
                return replace(
                    verified,
                    hwnd=window.hwnd,
                    process=window.process or verified.process,
                    bundle_id=window.bundle_id,
                    title=window.title or verified.title,
                )
            return verified
        if window is not None and (window.hwnd > 0 or window.process or window.bundle_id):
            return window
        return self.get_foreground_window()

    def origin_resolution_conflicted(
        self, trigger_win: ForegroundWindow | None, resolved: ForegroundWindow
    ) -> bool:
        if trigger_win is None:
            return False
        if trigger_win.origin_drifted or resolved.origin_drifted:
            return True
        if trigger_win.hwnd > 0 and resolved.hwnd > 0 and trigger_win.hwnd != resolved.hwnd:
            return True
        if trigger_win.tmux_pane:
            if not resolved.tmux_pane or trigger_win.tmux_pane != resolved.tmux_pane:
                return True
            if (
                trigger_win.tmux_socket
                and resolved.tmux_socket
                and not _same_tmux_server(trigger_win.tmux_socket, resolved.tmux_socket)
            ):
                return True
        return False

    # ------------------------------------------------------------------
    # Safe delivery (5.0s single monotonic deadline across all 5 branches)
    # ------------------------------------------------------------------

    def _is_x11_modifier_held(self) -> bool | None:
        mask = _query_x11_modifier_mask_ctypes(self.session.x11_display or self.env.get("DISPLAY", ""))
        if mask is None:
            return None
        return is_x11_modifier_held(mask)

    def _write_x11_clipboard_bytes(
        self,
        payload: bytes,
        *,
        target: str = "UTF8_STRING",
        deadline: float | None = None,
        cap_sec: float = 0.4,
    ) -> bool:
        xclip_bin = self._which("xclip")
        if not xclip_bin:
            return False
        to = _step_timeout(cap_sec, deadline)
        if to is None:
            return False
        cmd = [xclip_bin, "-selection", "clipboard", "-i"]
        if target and target != "UTF8_STRING":
            cmd.extend(["-t", target])
        return _write_clipboard_fork_safe(cmd, payload, env=self.env, timeout_sec=to)

    def _write_wayland_clipboard_text(
        self,
        text: str,
        *,
        deadline: float | None = None,
        cap_sec: float = 1.2,
    ) -> bool:
        payload = text.encode("utf-8")
        wl_copy = self._which("wl-copy")
        if wl_copy:
            to = _step_timeout(cap_sec, deadline)
            if to is None:
                return False
            # Never pass --paste-once so user can paste reliably into multiple apps or retries.
            if _write_clipboard_fork_safe(
                [wl_copy, "--type", "text/plain;charset=utf-8"],
                payload,
                env=self.env,
                timeout_sec=to,
            ):
                return True
            return False

        # Secondary fallback when wl-copy is absent and XWayland DISPLAY is present.
        if (self.env.get("DISPLAY") or "").strip():
            return self._write_x11_clipboard_bytes(
                payload, target="UTF8_STRING", deadline=deadline, cap_sec=cap_sec
            )
        return False

    def _wait_x11_restore_inflight_locked(
        self,
        eff_dl: float,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        while self._clip_restore_inflight:
            if is_cancelled is not None and is_cancelled():
                return False
            rem = eff_dl - time.monotonic()
            if rem <= 0.0:
                return False
            wait_to = min(rem, 0.02) if is_cancelled is not None else rem
            self._clip_restore_cv.wait(timeout=wait_to)
        return True

    def _wait_x11_restore_inflight(
        self,
        *,
        deadline: float | None = None,
        cap_sec: float = 0.8,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """Wait for any in-flight async X11 clipboard restore to finish (bounded by deadline/cap)."""
        eff_dl = time.monotonic() + max(0.05, float(cap_sec))
        if deadline is not None:
            eff_dl = min(eff_dl, deadline)
        with self._clip_restore_cv:
            return self._wait_x11_restore_inflight_locked(eff_dl, is_cancelled=is_cancelled)

    def _snapshot_pending_x11_restore(
        self, *, deadline: float | None = None, cap_sec: float = 0.8
    ) -> tuple[int, bytes, tuple[str, bytes]] | None:
        """Wait for in-flight restore, then return pending (gen, speech_bytes, backup) if still armed."""
        eff_dl = time.monotonic() + max(0.05, float(cap_sec))
        if deadline is not None:
            eff_dl = min(eff_dl, deadline)
        with self._clip_restore_cv:
            if not self._wait_x11_restore_inflight_locked(eff_dl):
                return None
            if self._clip_restore_pending and self._clip_restore_backup is not None:
                return (
                    self._clip_restore_gen,
                    self._clip_restore_text_bytes,
                    self._clip_restore_backup,
                )
            return None

    def _cancel_pending_x11_restore(
        self,
        *,
        wait_inflight: bool = True,
        deadline: float | None = None,
        cap_sec: float = 0.8,
        expected_reuse_gen: int | None = None,
    ) -> tuple[bool, bool]:
        """Cancel any armed X11 restore timer, clear pending state, and wait for in-flight restore.

        Returns ``(settled, reuse_valid)`` where ``settled`` is True when no in-flight restore
        remains active and ``reuse_valid`` is True when ``expected_reuse_gen`` matched the still-
        pending generation at cancellation time.
        """
        with self._clip_restore_cv:
            reuse_valid = (
                expected_reuse_gen is not None
                and self._clip_restore_pending
                and self._clip_restore_gen == expected_reuse_gen
            )
            self._clip_restore_gen += 1
            timer = self._clip_restore_timer
            self._clip_restore_timer = None
            self._clip_restore_retired_timers = {
                t for t in self._clip_restore_retired_timers if t.is_alive()
            }
            if timer is not None:
                self._clip_restore_retired_timers.add(timer)
            self._clip_restore_pending = False
            self._clip_restore_xclip_bin = ""
            self._clip_restore_text_bytes = b""
            self._clip_restore_backup = None
            self._last_clipboard_paste_mono = 0.0
            self.async_clipboard_restore_sec = 0.0
        if timer is not None:
            timer.cancel()
        settled = True
        if wait_inflight:
            settled = self._wait_x11_restore_inflight(deadline=deadline, cap_sec=cap_sec)
        return settled, reuse_valid

    def _execute_x11_restore_snapshot(
        self,
        xclip_bin: str,
        text_bytes: bytes,
        backup: tuple[str, bytes],
        *,
        deadline: float | None = None,
        expected_gen: int | None = None,
    ) -> None:
        """Restore X11 clipboard backup only when current UTF8_STRING still matches speech bytes."""
        read_to = _step_timeout(0.25, deadline)
        if read_to is None:
            return
        cur_bytes = _read_x11_clipboard_bytes(
            xclip_bin,
            "UTF8_STRING",
            env=self.env,
            timeout_sec=read_to,
            max_bytes=max(len(text_bytes) + 64, 4096),
        )
        if cur_bytes != text_bytes:
            return
        if expected_gen is not None:
            with self._clip_restore_cv:
                if self._clip_restore_gen != expected_gen:
                    return
        bk_target, bk_bytes = backup
        write_dl = time.monotonic() + 0.35
        if deadline is not None:
            write_dl = min(write_dl, deadline)
        self._write_x11_clipboard_bytes(
            bk_bytes,
            target=bk_target,
            deadline=write_dl,
            cap_sec=0.35,
        )

    def _run_x11_restore_timer(self, my_gen: int) -> None:
        snap: tuple[str, bytes, tuple[str, bytes]] | None = None
        with self._clip_restore_cv:
            if (
                self._closed
                or not self._clip_restore_pending
                or self._clip_restore_gen != my_gen
                or self._clip_restore_backup is None
            ):
                return
            snap = (
                self._clip_restore_xclip_bin,
                self._clip_restore_text_bytes,
                self._clip_restore_backup,
            )
            self._clip_restore_pending = False
            self._clip_restore_inflight = True
            self._clip_restore_xclip_bin = ""
            self._clip_restore_text_bytes = b""
            self._clip_restore_backup = None

        try:
            self._execute_x11_restore_snapshot(*snap, expected_gen=my_gen)
        except Exception as exc:
            logger.debug("X11 async clipboard restore failed: %s", exc)
        finally:
            with self._clip_restore_cv:
                self._clip_restore_inflight = False
                self._clip_restore_cv.notify_all()

    def _arm_x11_clipboard_restore(
        self,
        *,
        xclip_bin: str,
        text_bytes: bytes,
        backup: tuple[str, bytes],
    ) -> None:
        delay_sec = max(0.0, float(X11_CLIP_RESTORE_DELAY_SEC))
        old_timer: threading.Timer | None = None
        with self._clip_restore_cv:
            if self._closed:
                self._last_clipboard_paste_mono = 0.0
                self.async_clipboard_restore_sec = 0.0
                return
            self._clip_restore_gen += 1
            my_gen = self._clip_restore_gen
            old_timer = self._clip_restore_timer
            self._clip_restore_retired_timers = {
                t for t in self._clip_restore_retired_timers if t.is_alive()
            }
            if old_timer is not None:
                self._clip_restore_retired_timers.add(old_timer)
            tmr = threading.Timer(delay_sec, self._run_x11_restore_timer, args=(my_gen,))
            tmr.daemon = True
            tmr.name = "avi-linux-x11-clip-restore"
            self._clip_restore_timer = tmr
            self._clip_restore_pending = True
            self._clip_restore_xclip_bin = xclip_bin
            self._clip_restore_text_bytes = text_bytes
            self._clip_restore_backup = backup
            self._last_clipboard_paste_mono = time.monotonic()
            self.async_clipboard_restore_sec = delay_sec
            try:
                tmr.start()
            except Exception as exc:
                logger.debug("Failed to start X11 clipboard restore timer: %s", exc)
                self._clip_restore_timer = None
                self._clip_restore_pending = False
                self._clip_restore_xclip_bin = ""
                self._clip_restore_text_bytes = b""
                self._clip_restore_backup = None
                self._last_clipboard_paste_mono = 0.0
                self.async_clipboard_restore_sec = 0.0
        if old_timer is not None:
            old_timer.cancel()

    def _close_x11_clipboard_restore(self, *, deadline: float | None = None) -> None:
        flush_snap: tuple[str, bytes, tuple[str, bytes]] | None = None
        timers_to_join: list[threading.Timer] = []
        with self._clip_restore_cv:
            self._closed = True
            self._last_clipboard_paste_mono = 0.0
            self.async_clipboard_restore_sec = 0.0
            active_timer = self._clip_restore_timer
            self._clip_restore_timer = None
            if active_timer is not None:
                timers_to_join.append(active_timer)
            if self._clip_restore_retired_timers:
                timers_to_join.extend(self._clip_restore_retired_timers)
                self._clip_restore_retired_timers.clear()

            if self._clip_restore_inflight:
                # Branch A: allow an already in-flight restore to finish within budget
                # without bumping _clip_restore_gen prematurely; bump after wait settles
                # or times out (revoking late-write eligibility on timeout).
                eff_wait_dl = time.monotonic() + 0.8
                if deadline is not None:
                    eff_wait_dl = min(eff_wait_dl, deadline)
                self._wait_x11_restore_inflight_locked(eff_wait_dl)
                self._clip_restore_gen += 1
                self._clip_restore_pending = False
                self._clip_restore_xclip_bin = ""
                self._clip_restore_text_bytes = b""
                self._clip_restore_backup = None
            else:
                self._clip_restore_gen += 1
                pending_snap: tuple[str, bytes, tuple[str, bytes]] | None = None
                if self._clip_restore_pending and self._clip_restore_backup is not None:
                    pending_snap = (
                        self._clip_restore_xclip_bin,
                        self._clip_restore_text_bytes,
                        self._clip_restore_backup,
                    )
                self._clip_restore_pending = False
                self._clip_restore_xclip_bin = ""
                self._clip_restore_text_bytes = b""
                self._clip_restore_backup = None
                if pending_snap is not None and (
                    deadline is None or time.monotonic() < deadline
                ):
                    # Branch B: reserve inflight atomically in the same critical section
                    # so no transient (pending=False, inflight=False) gap is exposed.
                    self._clip_restore_inflight = True
                    flush_snap = pending_snap

        for tmr in timers_to_join:
            tmr.cancel()

        if flush_snap is not None:
            try:
                self._execute_x11_restore_snapshot(
                    *flush_snap, deadline=deadline, expected_gen=None
                )
            except Exception as exc:
                logger.debug("X11 close clipboard restore flush failed: %s", exc)
            finally:
                with self._clip_restore_cv:
                    self._clip_restore_inflight = False
                    self._clip_restore_cv.notify_all()

        cur = threading.current_thread()
        for tmr in timers_to_join:
            if tmr is not cur and tmr.is_alive():
                join_to = 0.5
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    join_to = min(join_to, rem)
                tmr.join(timeout=join_to)

    def _write_persistent_clipboard(
        self,
        text: str,
        *,
        deadline: float | None = None,
        cap_sec: float = 1.2,
        cancel_restore: bool = True,
    ) -> bool:
        if cancel_restore:
            settled, _ = self._cancel_pending_x11_restore(deadline=deadline)
            if not settled:
                return False
        if self.session.kind == "wayland":
            return self._write_wayland_clipboard_text(text, deadline=deadline, cap_sec=cap_sec)
        return self._write_x11_clipboard_bytes(
            text.encode("utf-8"), target="UTF8_STRING", deadline=deadline, cap_sec=cap_sec
        )

    def _backup_x11_clipboard(
        self, xclip_bin: str, *, deadline: float
    ) -> tuple[str, bytes] | None:
        if not self._wait_x11_restore_inflight(deadline=deadline):
            return None
        t_targets = _step_timeout(0.2, deadline, reserve_sec=1.0)
        if t_targets is None:
            return None
        raw_targets = _read_x11_clipboard_bytes(
            xclip_bin, "TARGETS", env=self.env, timeout_sec=t_targets, max_bytes=65536
        )
        if not raw_targets:
            return None
        targets = {
            ln.strip()
            for ln in raw_targets.decode("utf-8", errors="ignore").splitlines()
            if ln.strip()
        }
        if not targets:
            return None

        if "image/png" in targets:
            t_png = _step_timeout(0.4, deadline, reserve_sec=1.0)
            if t_png is None:
                return None
            data = _read_x11_clipboard_bytes(
                xclip_bin,
                "image/png",
                env=self.env,
                timeout_sec=t_png,
                max_bytes=X11_CLIPBOARD_MAX_PNG_BYTES,
            )
            return ("image/png", data) if data else None

        # Skip restoring rich/complex MIME payloads to avoid degrading formatted clipboard objects.
        for tgt in targets:
            low = tgt.lower()
            if low.startswith(("text/html", "text/rtf", "application/")):
                return None

        chosen_target = ""
        if "UTF8_STRING" in targets:
            chosen_target = "UTF8_STRING"
        elif "text/plain;charset=utf-8" in targets:
            chosen_target = "text/plain;charset=utf-8"
        if not chosen_target:
            return None

        t_txt = _step_timeout(0.4, deadline, reserve_sec=1.0)
        if t_txt is None:
            return None
        data = _read_x11_clipboard_bytes(
            xclip_bin,
            chosen_target,
            env=self.env,
            timeout_sec=t_txt,
            max_bytes=X11_CLIPBOARD_MAX_TEXT_BYTES,
        )
        if data is None:
            return None
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return (chosen_target, data)

    def _verify_live_tmux_pane(
        self,
        origin_window: ForegroundWindow,
        *,
        deadline: float,
    ) -> tuple[bool, TmuxPaneInfo | None]:
        sock = (origin_window.tmux_socket or "").strip()
        pane_id = (origin_window.tmux_pane or "").strip()
        if not pane_id or not _TMUX_PANE_RE.match(pane_id):
            return False, None
        if sock and not self._validate_owned_tmux_socket(sock):
            return False, None

        snap = self._probe_tmux(tmux_socket=sock, deadline=deadline, cap_sec=0.3)
        pane: TmuxPaneInfo | None = None
        for p in snap.panes:
            if p.pane_id == pane_id and (not sock or not p.socket_path or _same_tmux_server(sock, p.socket_path)):
                pane = p
                break
        if pane is None:
            return False, None

        client_tty = _norm_tty(origin_window.tty)
        if client_tty:
            matching = [c for c in snap.clients if _tty_eq(c.client_tty, client_tty)]
            if not matching or not any(c.pane_id == pane_id for c in matching):
                return False, None
        else:
            if snap.clients and not any(c.pane_id == pane_id for c in snap.clients):
                return False, None
            if not pane.pane_active or not pane.window_active:
                return False, None

        if self.session.kind == "x11" and origin_window.hwnd > 0:
            cur_xid = self._query_x11_active_xid(deadline=deadline, cap_sec=0.15)
            if cur_xid != origin_window.hwnd:
                return False, None
        return True, pane

    def deliver_text(
        self,
        text: str,
        seq_id: int,
        target_hwnd: int = 0,
        *,
        origin_window: ForegroundWindow | None = None,
        suppress_beep: bool | Callable[[], bool] = False,
        is_cancelled: Callable[[], bool] | None = None,
        before_clipboard_write: Callable[[], Any] | None = None,
        before_commit: Callable[[], bool] | None = None,
        same_window_verifier: Callable[[ForegroundWindow], bool] | None = None,
        deadline: float | None = None,
        clipboard_only: bool = False,
    ) -> PasteOutcome:
        eff_deadline = (
            deadline if deadline is not None else (time.monotonic() + LINUX_DELIVER_BUDGET_SEC)
        )
        cancelled_fn = lambda: bool(is_cancelled is not None and is_cancelled())
        if cancelled_fn():
            return PasteOutcome(False, False, "cancelled", "")
        committed = False
        raw_confirm_commit = make_once_commit_guard(cancelled_fn, before_commit)

        def _confirm_commit() -> bool:
            nonlocal committed
            ok = raw_confirm_commit()
            if ok:
                committed = True
            return ok

        settled = False

        def _ensure_settled() -> bool:
            nonlocal settled
            if settled or before_clipboard_write is None:
                return False
            settled = True
            t0 = time.monotonic()
            ret = before_clipboard_write()
            return bool(ret) or (time.monotonic() - t0) >= 0.001

        def _is_beep_suppressed() -> bool:
            return bool(suppress_beep() if callable(suppress_beep) else suppress_beep)

        def _verify_same(cur_win: ForegroundWindow) -> bool:
            return invoke_same_window_verifier(same_window_verifier, cur_win, deadline=eff_deadline)

        def _fallback_clipboard(
            reason_if_ok: str, fg_proc: str, *, silent_focus_beep: bool = False
        ) -> PasteOutcome:
            if not committed and not cancelled_fn() and time.monotonic() >= eff_deadline:
                return PasteOutcome(
                    False, False, "paste_deadline_exceeded", fg_proc, used_clipboard_paste=False
                )
            _ensure_settled()
            if not committed:
                if cancelled_fn():
                    return PasteOutcome(False, False, "cancelled", fg_proc)
                if time.monotonic() >= eff_deadline:
                    return PasteOutcome(
                        False, False, "paste_deadline_exceeded", fg_proc, used_clipboard_paste=False
                    )
            settled_x11 = self._wait_x11_restore_inflight(
                deadline=eff_deadline,
                is_cancelled=(None if committed else cancelled_fn),
            )
            if not settled_x11:
                if (not committed) and cancelled_fn():
                    return PasteOutcome(False, False, "cancelled", fg_proc)
                return PasteOutcome(
                    False,
                    False,
                    "paste_deadline_exceeded" if time.monotonic() >= eff_deadline else "clipboard_failed",
                    fg_proc,
                    used_clipboard_paste=False,
                )
            if not committed:
                if cancelled_fn():
                    return PasteOutcome(False, False, "cancelled", fg_proc)
                if time.monotonic() >= eff_deadline:
                    return PasteOutcome(
                        False, False, "paste_deadline_exceeded", fg_proc, used_clipboard_paste=False
                    )
            if not _confirm_commit():
                return PasteOutcome(False, False, "cancelled", fg_proc)
            clip_ok = self._write_persistent_clipboard(
                text, deadline=eff_deadline, cap_sec=1.2, cancel_restore=True
            )
            if clip_ok:
                if not silent_focus_beep and not _is_beep_suppressed():
                    self.beep("focus")
                return PasteOutcome(
                    False, True, reason_if_ok, fg_proc, used_clipboard_paste=False
                )
            fail_reason = (
                "paste_deadline_exceeded" if time.monotonic() >= eff_deadline else "clipboard_failed"
            )
            return PasteOutcome(
                False, False, fail_reason, fg_proc, used_clipboard_paste=False
            )

        orig_proc = origin_window.process if origin_window is not None else ""

        if clipboard_only:
            return _fallback_clipboard("clipboard_only", orig_proc, silent_focus_beep=True)

        # Branch 2: Explicit origin_drifted -> persistent clipboard only.
        if origin_window is not None and origin_window.origin_drifted:
            return _fallback_clipboard("focus_changed", orig_proc)

        # Branch 3: Verified tmux targeted buffer delivery (Wayland/X11 unified).
        if origin_window is not None and origin_window.tmux_pane:
            tmux_bin = self._resolve_tmux_exe()
            if not tmux_bin:
                return _fallback_clipboard("tmux_paste_failed", orig_proc)
            alive_ok, live_pane = self._verify_live_tmux_pane(
                origin_window, deadline=eff_deadline
            )
            if not alive_ok or live_pane is None:
                return _fallback_clipboard("focus_changed", orig_proc)
            cur_tmux_win = replace(
                origin_window,
                title=live_pane.pane_title or origin_window.title,
                cwd=live_pane.current_path or origin_window.cwd,
            )
            if not _verify_same(cur_tmux_win):
                return _fallback_clipboard("focus_changed", orig_proc)
            if not _confirm_commit():
                return PasteOutcome(False, False, "cancelled", orig_proc)

            sock = live_pane.socket_path or origin_window.tmux_socket
            cmd_prefix = [tmux_bin]
            if sock:
                cmd_prefix.extend(["-S", preferred_tmux_socket_arg(sock)])
            tmux_env = {k: v for k, v in self.env.items() if k not in ("TMUX", "TMUX_PANE")}
            res = deliver_via_tmux_buffer(
                cmd_prefix,
                text,
                seq_id=seq_id,
                target_pane=origin_window.tmux_pane,
                env=tmux_env,
                deadline=eff_deadline,
                load_timeout_sec=1.0,
                paste_timeout_sec=1.0,
                cleanup_timeout_sec=0.3,
                run_fn=subprocess.run,
            )
            if res.ok:
                return PasteOutcome(True, False, "tmux", orig_proc, used_clipboard_paste=False)
            if res.outcome_unknown:
                # Never retry or double-paste when paste-buffer timed out with unknown pane side effect.
                return PasteOutcome(
                    False, False, "tmux_paste_unconfirmed", orig_proc, used_clipboard_paste=False
                )
            return _fallback_clipboard("tmux_paste_failed", orig_proc)

        # Branch 4: X11 non-tmux auto-paste (with bounded modifier wait, backup, verify, restore).
        expected_xid = (
            origin_window.hwnd
            if (origin_window is not None and origin_window.hwnd > 0)
            else int(target_hwnd or 0)
        )
        if self.session.kind == "x11" and expected_xid > 0:
            if origin_window is not None and is_linux_no_ctrl_shift_v_terminal(origin_window):
                return _fallback_clipboard("manual_paste", orig_proc)
            xclip_bin = self._which("xclip")
            xdotool_bin = self._which("xdotool")
            if not xclip_bin or not xdotool_bin:
                return _fallback_clipboard("manual_paste", orig_proc)

            is_term = origin_window is not None and self.is_allowed_terminal(origin_window)
            is_title_guarded_term = is_term or (
                origin_window is not None
                and is_dedicated_ssh_client_window(origin_window, is_windows=False)
            )
            orig_term_title = (
                (origin_window.title or "").strip(_TITLE_ASCII_WS)
                if (is_title_guarded_term and origin_window is not None)
                else ""
            )
            verified_desktop_title: str | None = None

            def _x11_tab_title_drifted() -> bool:
                if not orig_term_title and verified_desktop_title is None:
                    return False
                cur_t = self._query_x11_window_title(expected_xid, deadline=eff_deadline, cap_sec=0.08)
                if orig_term_title and _x11_terminal_title_drifted(orig_term_title, cur_t):
                    return True
                if verified_desktop_title is not None and cur_t != verified_desktop_title:
                    return True
                return False

            cur_xid = self._query_x11_active_xid(deadline=eff_deadline, cap_sec=0.15)
            if cur_xid != expected_xid:
                return _fallback_clipboard("focus_changed", orig_proc)
            if same_window_verifier is not None:
                cur_fg = self._get_x11_foreground_window(deadline=eff_deadline, probe_tmux=False)
                if cur_fg.hwnd != expected_xid or not _verify_same(cur_fg):
                    return _fallback_clipboard("focus_changed", cur_fg.process or orig_proc)
                if orig_term_title and _x11_terminal_title_drifted(orig_term_title, cur_fg.title):
                    return _fallback_clipboard("focus_changed", cur_fg.process or orig_proc)
                if not is_title_guarded_term:
                    verified_desktop_title = cur_fg.title
            elif _x11_tab_title_drifted():
                return _fallback_clipboard("focus_changed", orig_proc)

            # Wait for rapid-fire settle pacing BEFORE checking modifiers (aligned with macOS/WSL2)
            # so any modifier pressed during settle wait is caught before touching clipboard/xdotool.
            waited_settle = _ensure_settled()
            if cancelled_fn():
                return PasteOutcome(False, False, "cancelled", orig_proc)

            # Bounded wait for held modifiers (reserving >=2.5s for commit/paste; never --clearmodifiers).
            mod_budget = min(1.5, max(0.0, eff_deadline - time.monotonic() - 2.5))
            mod_deadline = time.monotonic() + mod_budget
            waited_mod = False
            while True:
                if cancelled_fn():
                    return PasteOutcome(False, False, "cancelled", orig_proc)
                held = self._is_x11_modifier_held()
                if held is False:
                    break
                if held is None:
                    # Unknown X11 modifier state -> conservatively downgrade to persistent clipboard.
                    return _fallback_clipboard("hotkey_held", orig_proc)
                rem_mod = mod_deadline - time.monotonic()
                if rem_mod <= 0.0:
                    return _fallback_clipboard("hotkey_held", orig_proc)
                waited_mod = True
                sleep_cooperative(
                    min(0.03, rem_mod), sleep_fn=time.sleep, is_cancelled=cancelled_fn
                )

            if cancelled_fn():
                return PasteOutcome(False, False, "cancelled", orig_proc)

            # Bounded clipboard backup (image/png <= 16MiB or UTF-8 <= 1MiB) after settle wait
            # so any user copy during settle is preserved instead of overwritten by a stale snapshot.
            # On rapid-fire bursts while a previous async restore is still pending and clipboard
            # still holds the previous speech bytes, atomically bind reuse to pending_gen without
            # cancelling the old timer prior to _confirm_commit().
            backup: tuple[str, bytes] | None = None
            reused_gen: int | None = None
            pending_snap = self._snapshot_pending_x11_restore(deadline=eff_deadline)
            if pending_snap is not None:
                pending_gen, pending_text_bytes, pending_backup = pending_snap
                cur_utf8: bytes | object | None = None
                t_chk = _step_timeout(0.25, eff_deadline, reserve_sec=0.5)
                if t_chk is not None:
                    cur_utf8 = _read_x11_clipboard_bytes(
                        xclip_bin,
                        "UTF8_STRING",
                        env=self.env,
                        timeout_sec=t_chk,
                        max_bytes=max(len(pending_text_bytes) + 64, 4096),
                        oversized_sentinel=_X11_CLIPBOARD_TOO_LARGE,
                    )
                if cur_utf8 == pending_text_bytes:
                    backup = pending_backup
                    reused_gen = pending_gen
                elif cur_utf8 is None:
                    # Unreadable/timed-out readback while prior restore is pending: skip backup
                    # rather than calling _backup_x11_clipboard() and risking capturing prior speech.
                    backup = None
                else:
                    if self._wait_x11_restore_inflight(deadline=eff_deadline):
                        backup = self._backup_x11_clipboard(xclip_bin, deadline=eff_deadline)
            else:
                if self._wait_x11_restore_inflight(deadline=eff_deadline):
                    backup = self._backup_x11_clipboard(xclip_bin, deadline=eff_deadline)

            # Re-verify terminal/desktop title FIRST, then active XID, and pass single-shot commit gate
            # BEFORE touching the clipboard so a winning cancel leaves the original clipboard untouched.
            if waited_mod or waited_settle or verified_desktop_title is not None:
                if _x11_tab_title_drifted() or (
                    self._query_x11_active_xid(deadline=eff_deadline, cap_sec=0.15) != expected_xid
                ):
                    return _fallback_clipboard("focus_changed", orig_proc)
            if not _confirm_commit():
                return PasteOutcome(False, False, "cancelled", orig_proc)

            # Cancel any previous pending async restore (and wait for any in-flight restore)
            # strictly AFTER _confirm_commit() and BEFORE writing the new speech bytes.
            restore_settled, reuse_valid = self._cancel_pending_x11_restore(
                deadline=eff_deadline,
                expected_reuse_gen=reused_gen,
            )
            if not restore_settled:
                return PasteOutcome(
                    False, False, "clipboard_failed", orig_proc, used_clipboard_paste=False
                )
            if reused_gen is not None and not reuse_valid:
                backup = None

            text_bytes = text.encode("utf-8")

            def _read_current_x11_text() -> bytes | object | None:
                t_chk = _step_timeout(0.25, eff_deadline, reserve_sec=0.1)
                if t_chk is None:
                    return None
                return _read_x11_clipboard_bytes(
                    xclip_bin,
                    "UTF8_STRING",
                    env=self.env,
                    timeout_sec=t_chk,
                    max_bytes=max(len(text_bytes) + 64, 4096),
                    oversized_sentinel=_X11_CLIPBOARD_TOO_LARGE,
                )

            def _finish_post_write_fallback(reason_if_ok: str) -> PasteOutcome:
                fb_settled, _ = self._cancel_pending_x11_restore(deadline=eff_deadline)
                if not fb_settled:
                    return PasteOutcome(
                        False, False, "clipboard_failed", orig_proc, used_clipboard_paste=False
                    )
                cur_clip = _read_current_x11_text()
                if cur_clip is not None and cur_clip != text_bytes:
                    return PasteOutcome(
                        False, False, "clipboard_changed", orig_proc, used_clipboard_paste=False
                    )
                if not _is_beep_suppressed():
                    self.beep("focus")
                return PasteOutcome(
                    False, True, reason_if_ok, orig_proc, used_clipboard_paste=False
                )

            if not self._write_x11_clipboard_bytes(
                text_bytes,
                target="UTF8_STRING",
                deadline=eff_deadline,
                cap_sec=0.4,
            ):
                return PasteOutcome(
                    False, False, "clipboard_failed", orig_proc, used_clipboard_paste=False
                )

            # Deliberate design exception: X11 has no atomic selection+focus+keystroke primitive; readback stays before focus/modifier rechecks so a 250ms read cannot widen the focus-drift window, leaving a brief, non-atomic X11 platform race window (see ROADMAP.md).
            cur_clip = _read_current_x11_text()
            if cur_clip != text_bytes:
                return PasteOutcome(
                    False, False, "clipboard_changed", orig_proc, used_clipboard_paste=False
                )

            # Post-write focus & modifier recheck immediately before sending synthetic paste chord:
            # check terminal/SSH tab title FIRST, then active XID, then modifier state.
            if _x11_tab_title_drifted() or (
                self._query_x11_active_xid(deadline=eff_deadline, cap_sec=0.15) != expected_xid
            ):
                return _finish_post_write_fallback("focus_changed")
            if self._is_x11_modifier_held() is not False:
                return _finish_post_write_fallback("hotkey_held")

            chord = "ctrl+shift+v" if is_term else "ctrl+v"
            key_to = _step_timeout(0.3, eff_deadline)
            posted_ok = False
            if key_to is not None:
                try:
                    kp = subprocess.run(
                        [xdotool_bin, "key", chord],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        close_fds=True,
                        env=self.env,
                        timeout=key_to,
                        check=False,
                    )
                    posted_ok = kp.returncode == 0
                except (OSError, subprocess.SubprocessError):
                    posted_ok = False

            if not posted_ok:
                return _finish_post_write_fallback("send_input_failed")

            if backup is not None:
                self._arm_x11_clipboard_restore(
                    xclip_bin=xclip_bin,
                    text_bytes=text_bytes,
                    backup=backup,
                )

            return PasteOutcome(True, True, "ok", orig_proc, used_clipboard_paste=True)

        # Branch 5: Wayland non-tmux / X11 without valid focus -> persistent clipboard fallback.
        reason = "manual_paste" if self.session.kind == "wayland" else "focus_changed"
        return _fallback_clipboard(reason, orig_proc)

    deliver_text._accepts_deadline = True  # type: ignore[attr-defined]

    # ------------------------------------------------------------------
    # Lightweight dual-slot gdbus HUD (zero hot-path blocking)
    # ------------------------------------------------------------------

    def hud_level(self, level: float) -> None:
        """Intentionally ignored on Linux (D-Bus notifications do not render audio waveforms)."""
        del level
        return None

    def _ensure_hud_worker_locked(self) -> None:
        if self._hud_stop or self._closed:
            return
        if self._hud_worker is not None and self._hud_worker.is_alive():
            return
        th = threading.Thread(target=self._hud_worker_loop, name="avi-linux-hud", daemon=True)
        self._hud_worker = th
        th.start()

    def _cancel_hud_timer_locked(self, slot: str) -> None:
        t = self._hud_timers.pop(slot, None)
        if t is not None:
            t.cancel()

    def _enqueue_hud_close_locked(
        self,
        slot: str,
        gen: int,
        notify_id: int,
        *,
        retries: int = 0,
        next_try_at: float = 0.0,
    ) -> None:
        if notify_id <= 0:
            return
        if retries == 0 and self._hud_close_exhausted_ids.get(slot) == notify_id:
            return
        for idx, (ex_slot, ex_gen, ex_id, ex_retries, ex_next_try) in enumerate(self._hud_pending_closes):
            if ex_id == notify_id:
                if ex_slot == slot:
                    new_gen = max(ex_gen, gen)
                    new_retries = max(ex_retries, retries)
                    new_next_try = max(ex_next_try, next_try_at)
                    if (new_gen, new_retries, new_next_try) != (ex_gen, ex_retries, ex_next_try):
                        self._hud_pending_closes[idx] = (
                            slot,
                            new_gen,
                            notify_id,
                            new_retries,
                            new_next_try,
                        )
                return
        if len(self._hud_pending_closes) >= HUD_PENDING_CLOSES_MAX:
            self._hud_pending_closes.pop(0)
        self._hud_pending_closes.append((slot, gen, notify_id, retries, next_try_at))

    def _reclaim_reused_hud_id_locked(
        self, *, owner_slot: str, owner_gen: int, notify_id: int
    ) -> None:
        """Clear stale cross-slot ownership and obsolete pending closes when a server reuses ``notify_id``."""
        if notify_id <= 0:
            return
        if owner_slot in ("main", "toast"):
            self._hud_close_exhausted_ids.pop(owner_slot, None)
        if owner_slot != "main" and self._hud_main_id == notify_id:
            self._hud_main_id = 0
            self._hud_main_id_gen = 0
            self._hud_close_exhausted_ids.pop("main", None)
            self._cancel_hud_timer_locked("main")
        if owner_slot != "toast" and self._hud_toast_id == notify_id:
            self._hud_toast_id = 0
            self._hud_toast_id_gen = 0
            self._hud_close_exhausted_ids.pop("toast", None)
            self._cancel_hud_timer_locked("toast")
        if owner_slot != "alert" and notify_id in self._hud_alert_ids:
            self._hud_alert_ids.pop(notify_id, None)
        if self._hud_pending_closes:
            reclaimed: list[tuple[str, int, int, int, float]] = []
            for item in self._hud_pending_closes:
                if item[2] != notify_id:
                    reclaimed.append(item)
                elif owner_slot in ("main", "toast") and item[0] == owner_slot and item[1] > owner_gen:
                    # Hide arrived while the new same-slot Notify was in flight: preserve the close
                    # intent for the new notification, but reset any stale retry/backoff budget
                    # inherited from an older notification that previously held notify_id.
                    reclaimed.append((item[0], item[1], item[2], 0, 0.0))
            self._hud_pending_closes = reclaimed

    def _dismiss_active_alerts_locked(self) -> None:
        """Invalidate unsent standalone failure alerts and close active ones (new recording / cancel)."""
        self._hud_alert_gen += 1
        self._hud_pending_alerts.clear()
        now = time.monotonic()
        for nid, exp_at in list(self._hud_alert_ids.items()):
            if nid > 0 and (exp_at <= 0.0 or now < exp_at):
                self._enqueue_hud_close_locked("alert", self._hud_alert_gen, nid)
        self._hud_alert_ids.clear()

    def has_pending_or_active_alerts(self) -> bool:
        """Return True when any standalone failure alert is queued, in-flight, or still unexpired."""
        with self._hud_cv:
            if self._hud_stop or self._closed:
                return False
            if self._hud_pending_alerts or self._hud_alert_inflight > 0:
                return True
            now = time.monotonic()
            return any(
                nid > 0 and (exp_at <= 0.0 or now < exp_at)
                for nid, exp_at in self._hud_alert_ids.items()
            )

    def _is_hud_close_superseded_locked(self, slot: str, gen: int, nid: int) -> bool:
        if slot == "alert":
            return False
        cur_id = self._hud_main_id if slot == "main" else self._hud_toast_id
        cur_id_gen = self._hud_main_id_gen if slot == "main" else self._hud_toast_id_gen
        return cur_id == nid and cur_id_gen > gen

    def _has_superseding_pending_notify_locked(self, slot: str, gen: int, nid: int) -> bool:
        if slot == "alert":
            return False
        cur_id = self._hud_main_id if slot == "main" else self._hud_toast_id
        if cur_id != nid:
            return False
        pending = self._hud_pending_main if slot == "main" else self._hud_pending_toast
        return pending is not None and int(pending.get("gen") or 0) > gen

    def _schedule_hud_auto_close_locked(self, slot: str, gen: int, duration_ms: int) -> None:
        self._cancel_hud_timer_locked(slot)
        if duration_ms <= 0 or self._hud_stop or self._closed:
            return

        def _on_expire() -> None:
            with self._hud_cv:
                if self._hud_stop or self._closed:
                    return
                cur_gen = self._hud_main_gen if slot == "main" else self._hud_toast_gen
                cur_id = self._hud_main_id if slot == "main" else self._hud_toast_id
                if cur_gen == gen and cur_id > 0:
                    self._enqueue_hud_close_locked(slot, gen, cur_id)
                    self._ensure_hud_worker_locked()
                    self._hud_cv.notify_all()

        tmr = threading.Timer(duration_ms / 1000.0, _on_expire)
        tmr.daemon = True
        self._hud_timers[slot] = tmr
        tmr.start()

    def hud(
        self,
        state: str,
        text: str = "",
        duration_ms: int = 0,
        *,
        layer: str | None = None,
        clear_main: bool | None = None,
        clear_toast: bool | None = None,
        bg_count: int = 0,
    ) -> None:
        if self._closed:
            return
        st = (state or "").strip().lower()
        base_layer = hud_layer_for_state(st)
        rec_hotkey_label = (
            self._get_cached_hotkey_label() if (st == "recording" and not text) else ""
        )

        with self._hud_cv:
            if self._hud_stop or self._closed:
                return
            if base_layer == "control":
                close_main = st in ("", "idle", "hide", "hide_all") or clear_main is True
                close_toast = st in ("hide_toast", "hide_all") or clear_toast is True
                close_alerts = st == "hide_all" or clear_toast is True
                if close_main:
                    self._hud_main_gen += 1
                    self._hud_pending_main = None
                    self._cancel_hud_timer_locked("main")
                    if self._hud_main_id > 0:
                        self._enqueue_hud_close_locked("main", self._hud_main_gen, self._hud_main_id)
                if close_toast:
                    self._hud_toast_gen += 1
                    self._hud_pending_toast = None
                    self._cancel_hud_timer_locked("toast")
                    if self._hud_toast_id > 0:
                        self._enqueue_hud_close_locked("toast", self._hud_toast_gen, self._hud_toast_id)
                if close_alerts:
                    self._dismiss_active_alerts_locked()
                if self._hud_pending_closes:
                    self._ensure_hud_worker_locked()
                    self._hud_cv.notify_all()
                return

            exp_layer = (layer or "").strip().lower()
            eff_layer = exp_layer if exp_layer in ("main", "toast") else base_layer
            eff_text = text
            if not eff_text:
                lang = resolve_ui_language(self.cfg.ui.language, env=self.env)
                eff_text = format_hud_text(
                    st,
                    lang,
                    hotkey=rec_hotkey_label,
                    trigger_mode="tap_toggle",
                )
                if st == "recording" and eff_text.startswith("● "):
                    # Native Linux desktop notifications lack macOS/WSL2 colored capsules; use 🔴 for visibility.
                    eff_text = "🔴 " + eff_text[2:]
            if bg_count > 0 and st == "recording" and eff_layer == "main":
                eff_text = f"{eff_text} (+{int(bg_count)})"

            eff_dur = duration_ms if duration_ms > 0 else default_hud_duration_ms(st)
            if st == "recording" and eff_layer == "main":
                eff_dur = 0
                if clear_toast is None:
                    clear_toast = True

            if clear_main is True and eff_layer != "main":
                self._hud_main_gen += 1
                self._hud_pending_main = None
                self._cancel_hud_timer_locked("main")
                if self._hud_main_id > 0:
                    self._enqueue_hud_close_locked("main", self._hud_main_gen, self._hud_main_id)
            if clear_toast is True and eff_layer != "toast":
                self._hud_toast_gen += 1
                self._hud_pending_toast = None
                self._cancel_hud_timer_locked("toast")
                if self._hud_toast_id > 0:
                    self._enqueue_hud_close_locked("toast", self._hud_toast_gen, self._hud_toast_id)
                self._dismiss_active_alerts_locked()

            is_standalone_failure = (
                eff_layer == "toast" and st in RETRYABLE_FAILURE_HUD_STATES
            )
            if is_standalone_failure:
                safe_summary = redact_secrets(eff_text, self.env, cfg=self.cfg)
                if clear_toast is not False:
                    # Close any active transient toast before emitting the independent persistent failure alert.
                    self._hud_toast_gen += 1
                    self._hud_pending_toast = None
                    self._cancel_hud_timer_locked("toast")
                    if self._hud_toast_id > 0:
                        self._enqueue_hud_close_locked("toast", self._hud_toast_gen, self._hud_toast_id)
                if len(self._hud_pending_alerts) >= 8:
                    self._hud_pending_alerts.pop(0)
                self._hud_pending_alerts.append(
                    {
                        "slot": "alert",
                        "state": st,
                        "summary": safe_summary,
                        "expire_ms": int(eff_dur),
                        "urgency": 2 if is_center_hud_state(st) else 1,
                        "gen": self._hud_alert_gen,
                        "enqueued_ts": time.monotonic(),
                    }
                )
            else:
                item = {
                    "slot": eff_layer,
                    "state": st,
                    "summary": eff_text,
                    "expire_ms": int(eff_dur),
                    "urgency": 2 if (eff_layer == "toast" and is_center_hud_state(st)) else 1,
                    "enqueued_ts": time.monotonic(),
                }
                if eff_layer == "main":
                    self._hud_main_gen += 1
                    item["gen"] = self._hud_main_gen
                    self._hud_pending_main = item
                    self._cancel_hud_timer_locked("main")
                else:
                    self._hud_toast_gen += 1
                    item["gen"] = self._hud_toast_gen
                    self._hud_pending_toast = item
                    self._cancel_hud_timer_locked("toast")

            self._ensure_hud_worker_locked()
            self._hud_cv.notify_all()

    def _run_gdbus_notify(
        self,
        *,
        replaces_id: int,
        summary: str,
        expire_ms: int,
        transient: bool = True,
        urgency: int = 1,
    ) -> tuple[bool, int | None]:
        gdbus_bin = self._which("gdbus")
        if not gdbus_bin:
            return False, None
        eff_urgency = max(0, min(2, int(urgency)))
        hints = format_gvariant_hints_dict(
            {"transient": bool(transient), "urgency": ("byte", eff_urgency), "category": "device"}
        )
        cmd = [
            gdbus_bin,
            "call",
            "--session",
            "--dest",
            "org.freedesktop.Notifications",
            "--object-path",
            "/org/freedesktop/Notifications",
            "--method",
            "org.freedesktop.Notifications.Notify",
            escape_gvariant_string("agent-voice-input"),
            str(max(0, int(replaces_id))),
            escape_gvariant_string("audio-input-microphone"),
            escape_gvariant_string(summary),
            "''",
            "[]",
            hints,
            str(int(expire_ms)),
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self.env,
                timeout=HUD_GDBUS_TIMEOUT_SEC,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False, None
        if proc.returncode != 0:
            if is_kde_notification_throttled_error(proc.stderr or ""):
                # Plasma libnotificationmanager rejects identical notifications within 1s;
                # treat as a no-op success preserving replaces_id without entering backoff.
                return True, (replaces_id if replaces_id > 0 else None)
            return False, None
        return True, parse_gdbus_notify_id(proc.stdout or "")

    def _run_gdbus_close(self, notify_id: int, *, timeout_sec: float = HUD_CLOSE_TIMEOUT_SEC) -> bool:
        if notify_id <= 0:
            return True
        gdbus_bin = self._which("gdbus")
        if not gdbus_bin:
            return False
        cmd = [
            gdbus_bin,
            "call",
            "--session",
            "--dest",
            "org.freedesktop.Notifications",
            "--object-path",
            "/org/freedesktop/Notifications",
            "--method",
            "org.freedesktop.Notifications.CloseNotification",
            str(int(notify_id)),
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self.env,
                timeout=timeout_sec,
                check=False,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _record_hud_failure(self) -> None:
        now = time.monotonic()
        if self._hud_backoff_sec <= 0.0:
            self._hud_backoff_sec = HUD_BACKOFF_INITIAL_SEC
        else:
            self._hud_backoff_sec = min(HUD_BACKOFF_MAX_SEC, self._hud_backoff_sec * 2.0)
        self._hud_backoff_until = now + self._hud_backoff_sec

    def _record_hud_success(self) -> None:
        self._hud_backoff_sec = 0.0
        self._hud_backoff_until = 0.0

    def _schedule_stale_hud_cleanup_on_replace_fail(
        self, notify_item: dict[str, Any], replaces_id: int
    ) -> None:
        """Keep a bounded post-backoff close timer when replacing a toast or finite main HUD fails/backs off."""
        slot = str(notify_item.get("slot") or "")
        if replaces_id <= 0:
            return
        if slot == "main":
            if int(notify_item.get("expire_ms") or 0) <= 0:
                return
        elif slot != "toast":
            return
        gen = int(notify_item.get("gen") or 0)
        with self._hud_cv:
            cur_id = self._hud_main_id if slot == "main" else self._hud_toast_id
            cur_gen = self._hud_main_gen if slot == "main" else self._hud_toast_gen
            pending = self._hud_pending_main if slot == "main" else self._hud_pending_toast
            if (
                self._hud_stop
                or self._closed
                or cur_id != replaces_id
                or cur_gen != gen
                or pending is not None
                or slot in self._hud_timers
            ):
                return
            backoff_rem_ms = int(
                math.ceil(max(0.0, self._hud_backoff_until - time.monotonic()) * 1000.0)
            )
            self._schedule_hud_auto_close_locked(slot, gen, max(50, backoff_rem_ms + 50))

    def _hud_worker_loop(self) -> None:
        while True:
            close_item: tuple[str, int, int, int, float] | None = None
            notify_item: dict[str, Any] | None = None
            replaces_id = 0

            with self._hud_cv:
                if self._hud_pending_closes:
                    self._hud_pending_closes = [
                        item
                        for item in self._hud_pending_closes
                        if not self._is_hud_close_superseded_locked(item[0], item[1], item[2])
                    ]
                while (
                    not self._hud_stop
                    and not self._hud_pending_closes
                    and self._hud_pending_main is None
                    and not self._hud_pending_alerts
                    and self._hud_pending_toast is None
                ):
                    self._hud_cv.wait()

                if self._hud_stop:
                    return

                now = time.monotonic()
                backoff_wait = self._hud_backoff_until - now
                if backoff_wait > 0.0:
                    # During D-Bus backoff, drain stale transient main/toast updates (keeping stale
                    # toast / finite main cleanup armed) while preserving explicit pending closes and standalone alerts.
                    if self._hud_pending_main is not None:
                        notify_item = self._hud_pending_main
                        self._hud_pending_main = None
                        replaces_id = self._hud_main_id
                    elif self._hud_pending_toast is not None:
                        notify_item = self._hud_pending_toast
                        self._hud_pending_toast = None
                        replaces_id = self._hud_toast_id
                    else:
                        self._hud_cv.wait(timeout=backoff_wait)
                        continue
                else:
                    close_idx: int | None = None
                    retry_close_idx: int | None = None
                    earliest_retry_wait: float | None = None
                    for idx, (c_slot, c_gen, c_nid, c_retries, c_next_try) in enumerate(self._hud_pending_closes):
                        if self._has_superseding_pending_notify_locked(c_slot, c_gen, c_nid):
                            continue
                        if c_retries == 0:
                            close_idx = idx
                            break
                        retry_wait = c_next_try - now
                        if retry_wait <= 0.0:
                            if retry_close_idx is None:
                                retry_close_idx = idx
                        elif earliest_retry_wait is None or retry_wait < earliest_retry_wait:
                            earliest_retry_wait = retry_wait
                    if close_idx is not None:
                        close_item = self._hud_pending_closes.pop(close_idx)
                    elif self._hud_pending_main is not None:
                        cand = self._hud_pending_main
                        if cand["state"] != "recording":
                            wait_s = (self._hud_last_send_ts + HUD_MIN_INTERVAL_SEC) - now
                            if wait_s > 0.0:
                                self._hud_cv.wait(timeout=wait_s)
                                continue
                        notify_item = self._hud_pending_main
                        self._hud_pending_main = None
                        replaces_id = self._hud_main_id
                    elif self._hud_pending_alerts:
                        wait_s = (self._hud_last_send_ts + HUD_MIN_INTERVAL_SEC) - now
                        if wait_s > 0.0:
                            self._hud_cv.wait(timeout=wait_s)
                            continue
                        notify_item = self._hud_pending_alerts.pop(0)
                        self._hud_alert_inflight += 1
                        replaces_id = 0
                    elif self._hud_pending_toast is not None:
                        wait_s = (self._hud_last_send_ts + HUD_MIN_INTERVAL_SEC) - now
                        if wait_s > 0.0:
                            self._hud_cv.wait(timeout=wait_s)
                            continue
                        notify_item = self._hud_pending_toast
                        self._hud_pending_toast = None
                        replaces_id = self._hud_toast_id
                    elif retry_close_idx is not None:
                        close_item = self._hud_pending_closes.pop(retry_close_idx)
                    elif earliest_retry_wait is not None:
                        self._hud_cv.wait(timeout=earliest_retry_wait)
                        continue

            if close_item is not None:
                slot, gen, nid, retries, _next_try_at = close_item
                if self._run_gdbus_close(nid):
                    self._record_hud_success()
                    with self._hud_cv:
                        self._hud_pending_closes = [
                            item for item in self._hud_pending_closes if item[2] != nid
                        ]
                        if slot == "main" and self._hud_main_id == nid:
                            self._hud_main_id = 0
                            self._hud_main_id_gen = 0
                            self._hud_close_exhausted_ids.pop("main", None)
                        elif slot == "toast" and self._hud_toast_id == nid:
                            self._hud_toast_id = 0
                            self._hud_toast_id_gen = 0
                            self._hud_close_exhausted_ids.pop("toast", None)
                        self._hud_cv.notify_all()
                else:
                    # CloseNotification failures use strictly per-entry retry backoff and NEVER
                    # pollute global _hud_backoff_until so normal Notify calls are never suppressed.
                    with self._hud_cv:
                        if (
                            not self._hud_stop
                            and not self._closed
                            and not self._is_hud_close_superseded_locked(slot, gen, nid)
                        ):
                            if retries < HUD_CLOSE_MAX_RETRIES:
                                next_try = time.monotonic() + HUD_CLOSE_RETRY_INITIAL_SEC * (2.0 ** retries)
                                self._enqueue_hud_close_locked(
                                    slot, gen, nid, retries=retries + 1, next_try_at=next_try
                                )
                            else:
                                # Retries exhausted: keep _hud_main_id / _hud_toast_id intact so a
                                # later Notify(replaces_id=nid) after D-Bus recovery can replace
                                # the persistent notification in place and close() can still try
                                # a final CloseNotification. Mark (slot, nid) exhausted so repeated
                                # hides (e.g. recording with clear_toast=True) do not restart retries.
                                if slot in ("main", "toast"):
                                    cur_id = self._hud_main_id if slot == "main" else self._hud_toast_id
                                    if cur_id == nid:
                                        self._hud_close_exhausted_ids[slot] = nid
                                self._hud_pending_closes = [
                                    item
                                    for item in self._hud_pending_closes
                                    if not (item[0] == slot and item[2] == nid)
                                ]
                        self._hud_cv.notify_all()
                continue

            if notify_item is None:
                continue

            now = time.monotonic()
            slot = str(notify_item["slot"])
            if now < self._hud_backoff_until:
                if slot == "alert":
                    with self._hud_cv:
                        self._hud_alert_inflight = max(0, self._hud_alert_inflight - 1)
                        self._hud_cv.notify_all()
                self._schedule_stale_hud_cleanup_on_replace_fail(notify_item, replaces_id)
                continue

            if slot == "alert":
                urg = int(notify_item.get("urgency", 1))
                if urg != 1:
                    ok, new_id = self._run_gdbus_notify(
                        replaces_id=0,
                        summary=str(notify_item["summary"]),
                        expire_ms=int(notify_item["expire_ms"]),
                        transient=False,
                        urgency=urg,
                    )
                else:
                    ok, new_id = self._run_gdbus_notify(
                        replaces_id=0,
                        summary=str(notify_item["summary"]),
                        expire_ms=int(notify_item["expire_ms"]),
                        transient=False,
                    )
            else:
                urg = int(notify_item.get("urgency", 1))
                if urg != 1:
                    ok, new_id = self._run_gdbus_notify(
                        replaces_id=replaces_id,
                        summary=str(notify_item["summary"]),
                        expire_ms=int(notify_item["expire_ms"]),
                        urgency=urg,
                    )
                else:
                    ok, new_id = self._run_gdbus_notify(
                        replaces_id=replaces_id,
                        summary=str(notify_item["summary"]),
                        expire_ms=int(notify_item["expire_ms"]),
                    )
            self._hud_last_send_ts = time.monotonic()
            if not ok:
                if slot == "alert":
                    with self._hud_cv:
                        self._hud_alert_inflight = max(0, self._hud_alert_inflight - 1)
                        self._hud_cv.notify_all()
                self._record_hud_failure()
                self._schedule_stale_hud_cleanup_on_replace_fail(notify_item, replaces_id)
                continue
            self._record_hud_success()

            if slot == "alert":
                # Detached non-transient notification: stays outside _hud_toast_id / ordinary
                # toast replacement and direct close() teardown, while tracking active IDs so fresh
                # recording (clear_toast=True) or explicit cancel (hide_toast clear_toast=True / hide_all)
                # closes it promptly—including revoked in-flight IDs returning during/after close().
                alert_gen = int(notify_item.get("gen") or 0)
                alert_exp_ms = int(notify_item.get("expire_ms") or 0)
                late_close_id = 0
                with self._hud_cv:
                    self._hud_alert_inflight = max(0, self._hud_alert_inflight - 1)
                    if new_id is not None and new_id > 0:
                        revoked = alert_gen < self._hud_alert_gen
                        if not self._hud_closed_done:
                            self._reclaim_reused_hud_id_locked(
                                owner_slot="alert", owner_gen=alert_gen, notify_id=new_id
                            )
                        if self._hud_stop or self._closed:
                            if revoked:
                                if self._hud_closed_done:
                                    late_close_id = new_id
                                else:
                                    self._enqueue_hud_close_locked(
                                        "alert", self._hud_alert_gen, new_id
                                    )
                        elif revoked:
                            self._enqueue_hud_close_locked(
                                "alert", self._hud_alert_gen, new_id
                            )
                        else:
                            now_a = time.monotonic()
                            self._hud_alert_ids = {
                                k: v
                                for k, v in self._hud_alert_ids.items()
                                if v <= 0.0 or now_a < v
                            }
                            if len(self._hud_alert_ids) >= 16:
                                self._hud_alert_ids.pop(next(iter(self._hud_alert_ids)))
                            exp_at = (
                                (now_a + alert_exp_ms / 1000.0)
                                if alert_exp_ms > 0
                                else 0.0
                            )
                            self._hud_alert_ids[new_id] = exp_at
                    self._hud_cv.notify_all()
                if late_close_id > 0 and time.monotonic() >= self._hud_backoff_until:
                    self._run_gdbus_close(late_close_id, timeout_sec=min(HUD_CLOSE_TIMEOUT_SEC, 0.3))
                continue

            gen = int(notify_item["gen"])
            exp_ms = int(notify_item["expire_ms"])
            late_close_id = 0
            with self._hud_cv:
                eff_id = new_id if (new_id is not None and new_id > 0) else replaces_id
                if self._hud_stop or self._closed:
                    if self._hud_closed_done:
                        late_close_id = eff_id
                    elif eff_id > 0:
                        self._enqueue_hud_close_locked(slot, gen, eff_id)
                else:
                    if eff_id > 0:
                        self._reclaim_reused_hud_id_locked(
                            owner_slot=slot, owner_gen=gen, notify_id=eff_id
                        )
                    if slot == "main":
                        if self._hud_main_gen == gen:
                            self._hud_main_id = eff_id
                            self._hud_main_id_gen = gen if eff_id > 0 else 0
                            if exp_ms > 0:
                                self._schedule_hud_auto_close_locked("main", gen, exp_ms)
                        elif self._hud_pending_main is not None:
                            if eff_id > 0:
                                self._hud_main_id = eff_id
                                self._hud_main_id_gen = gen
                        elif eff_id > 0:
                            self._hud_main_id = eff_id
                            self._hud_main_id_gen = gen
                            self._enqueue_hud_close_locked("main", self._hud_main_gen, eff_id)
                    else:
                        if self._hud_toast_gen == gen:
                            self._hud_toast_id = eff_id
                            self._hud_toast_id_gen = gen if eff_id > 0 else 0
                            if exp_ms > 0:
                                self._schedule_hud_auto_close_locked("toast", gen, exp_ms)
                        elif self._hud_pending_toast is not None:
                            if eff_id > 0:
                                self._hud_toast_id = eff_id
                                self._hud_toast_id_gen = gen
                        elif eff_id > 0:
                            self._hud_toast_id = eff_id
                            self._hud_toast_id_gen = gen
                            self._enqueue_hud_close_locked("toast", self._hud_toast_gen, eff_id)
                self._hud_cv.notify_all()
            if late_close_id > 0 and time.monotonic() >= self._hud_backoff_until:
                self._run_gdbus_close(late_close_id, timeout_sec=min(HUD_CLOSE_TIMEOUT_SEC, 0.3))

    # ------------------------------------------------------------------
    # Lightweight PCM sine beep (pacat / pw-cat)
    # ------------------------------------------------------------------

    def beep(self, kind: str) -> None:
        if not self.cfg.audio.beep or self._closed:
            return
        pacat = self._which("pacat")
        pw_cat = None if pacat else self._which("pw-cat")
        if not pacat and not pw_cat:
            return
        if not self._beep_lock.acquire(blocking=False):
            return

        freq = _BEEP_FREQS_HZ.get((kind or "").strip().lower(), 440.0)
        pcm = _generate_sine_pcm16(freq)
        if pacat:
            cmd = [pacat, "--playback", "--format=s16le", f"--rate={BEEP_SAMPLE_RATE}", "--channels=1", "--raw"]
            payload = pcm
        else:
            assert pw_cat is not None
            # Wrap with a standard 44-byte RIFF WAV header so pw-cat auto-detects PCM format
            # across PipeWire 0.3 / 1.0 / 1.6 without relying on version-specific raw flags.
            cmd = [pw_cat, "--playback", "-"]
            payload = pack_pcm16_mono_wav(pcm, sample_rate=BEEP_SAMPLE_RATE)
        pulse_env = _build_linux_pulse_env(self.env)

        def _play() -> None:
            try:
                subprocess.run(
                    cmd,
                    input=payload,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    env=pulse_env,
                    timeout=BEEP_TIMEOUT_SEC,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            finally:
                self._beep_lock.release()

        th = threading.Thread(target=_play, name="avi-linux-beep", daemon=True)
        self._register_bg_thread(th)
        try:
            th.start()
        except Exception:
            self._beep_lock.release()

    # ------------------------------------------------------------------
    # Teardown
    # ------------------------------------------------------------------

    def close(self, *, deadline: float | None = None) -> None:
        self._close_x11_clipboard_restore(deadline=deadline)
        self._on_event = None
        self.cancel_recording()

        with self._hud_cv:
            self._hud_stop = True
            for slot in list(self._hud_timers.keys()):
                self._cancel_hud_timer_locked(slot)
            self._hud_pending_main = None
            self._hud_pending_toast = None
            self._hud_pending_alerts.clear()
            hud_worker = self._hud_worker
            self._hud_worker = None
            self._hud_cv.notify_all()

        if hud_worker is not None and hud_worker.is_alive() and hud_worker is not threading.current_thread():
            hud_to = (
                max(0.05, min(1.0, deadline - time.monotonic()))
                if deadline is not None
                else 1.0
            )
            hud_worker.join(timeout=hud_to)

        with self._hud_cv:
            close_ids: list[int] = []
            for cand_id in (self._hud_main_id, self._hud_toast_id):
                if cand_id > 0 and cand_id not in close_ids:
                    close_ids.append(cand_id)
            for _slot, _gen, cand_id, _retries, _next_try in self._hud_pending_closes:
                if cand_id > 0 and cand_id not in close_ids:
                    close_ids.append(cand_id)
            self._hud_main_id = 0
            self._hud_toast_id = 0
            self._hud_main_id_gen = 0
            self._hud_toast_id_gen = 0
            self._hud_alert_ids.clear()
            self._hud_close_exhausted_ids.clear()
            self._hud_pending_closes.clear()
            self._hud_closed_done = True

        for nid in close_ids:
            if deadline is not None and time.monotonic() >= deadline:
                break
            close_to = min(HUD_CLOSE_TIMEOUT_SEC, 0.3)
            if deadline is not None:
                close_to = min(close_to, max(0.05, deadline - time.monotonic()))
            self._run_gdbus_close(nid, timeout_sec=close_to)

        cur = threading.current_thread()
        for th in list(self._bg_threads):
            if th is not cur and th.is_alive():
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    th.join(timeout=min(0.5, rem))
                else:
                    th.join(timeout=0.5)
        self._bg_threads.clear()

    stop = close


# ---------------------------------------------------------------------------
# Read-only Linux host diagnostics (2.5s single monotonic deadline)
# ---------------------------------------------------------------------------


def probe_linux_host(
    cfg: Config | None = None,
    env: Mapping[str, str] | None = None,
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Read-only Linux host diagnostic probe (shared 2.5s monotonic deadline, never touches clipboard/mic)."""
    eff_cfg = cfg if cfg is not None else Config()
    eff_env = dict(os.environ if env is None else env)
    eff_deadline = (
        deadline if deadline is not None else (time.monotonic() + LINUX_PROBE_HOST_BUDGET_SEC)
    )
    sess = detect_linux_session(eff_env)

    def _find_tool(name: str) -> str:
        return shutil.which(name, path=eff_env.get("PATH")) or ""

    ffmpeg_bin = ""
    try:
        ffmpeg_bin = _find_tool("ffmpeg") or resolve_ffmpeg_bin()
    except Exception:
        ffmpeg_bin = ""

    tools = {
        "ffmpeg": ffmpeg_bin,
        "pactl": _find_tool("pactl"),
        "wl_copy": _find_tool("wl-copy"),
        "xclip": _find_tool("xclip"),
        "xdotool": _find_tool("xdotool"),
        "xprop": _find_tool("xprop"),
        "gdbus": _find_tool("gdbus"),
        "gsettings": _find_tool("gsettings"),
        "tmux": resolve_tmux_bin(eff_env),
        "pacat": _find_tool("pacat"),
        "pw_cat": _find_tool("pw-cat"),
    }

    if sess.kind == "wayland":
        delivery_mode = "wayland_clipboard_only"
    elif sess.kind == "x11":
        delivery_mode = "x11_unverifiable"
    else:
        delivery_mode = "non_desktop"

    info: dict[str, Any] = {
        "session_kind": sess.kind,
        "desktop": sess.desktop,
        "session_reason": sess.reason,
        "wayland_display": sess.wayland_display,
        "x11_display": sess.x11_display,
        "is_desktop": sess.kind in ("wayland", "x11"),
        "delivery_mode": delivery_mode,
        "tools": tools,
        "ui_lang": resolve_ui_language(eff_cfg.ui.language, env=eff_env),
        # X11 display authorization defaults (tri-state: ok / auth_failed / unverifiable)
        "x11_auth_status": "",
        "x11_auth_error": "",
        # Audio defaults
        "pulse_ok": False,
        "pulse_error": "",
        "configured_source": (eff_cfg.audio.linux_source or "default").strip(),
        "default_source": "",
        "default_is_monitor": False,
        "selected_source": "",
        "selected_reason": "",
        "non_monitor_source_count": 0,
        "audio_sources": [],
        "has_physical_mic": False,
        # Hotkey defaults
        "hotkey_status": {"skipped": True, "reason": sess.kind},
        # Tmux defaults
        "tmux_active": bool((eff_env.get("TMUX") or "").strip()),
        "tmux_clients": 0,
        "tmux_panes": 0,
        # Notification defaults
        "notify_ok": False,
        "notify_skipped": sess.kind not in ("wayland", "x11"),
        "notify_server": "",
        "notify_error": "",
    }

    # 0. X11 display authorization probe (cap 300ms within shared 2.5s deadline, X11 only)
    if sess.kind == "x11":
        x11_cap = _step_timeout(0.3, eff_deadline)
        if x11_cap is not None:
            auth_st, auth_err = _probe_x11_display_auth(eff_env, timeout_sec=x11_cap)
            info["x11_auth_status"] = auth_st
            info["x11_auth_error"] = redact_secrets(auth_err, eff_env, cfg=eff_cfg) if auth_err else ""
        else:
            info["x11_auth_status"] = "unverifiable"
            info["x11_auth_error"] = "deadline_exceeded"
        has_xclip = bool(tools["xclip"])
        has_x11_auto_tools = bool(tools["xprop"] and has_xclip and tools["xdotool"])
        if info["x11_auth_status"] == "auth_failed":
            info["delivery_mode"] = "x11_auth_failed"
        elif not has_xclip:
            info["delivery_mode"] = "x11_clipboard_missing"
        elif not has_x11_auto_tools:
            info["delivery_mode"] = "x11_clipboard_only"
        elif info["x11_auth_status"] == "ok":
            info["delivery_mode"] = "x11_auto_paste"
        else:
            info["delivery_mode"] = "x11_unverifiable"

    # 1. Audio probe via pactl (cap 800ms within shared deadline)
    if tools["pactl"]:
        audio_cap = _step_timeout(0.8, eff_deadline)
        if audio_cap is not None:
            p_ok, def_src, sources, p_err = _probe_pulse_with_pactl(
                tools["pactl"],
                env=eff_env,
                deadline=min(eff_deadline, time.monotonic() + audio_cap),
            )
            info["pulse_ok"] = p_ok
            info["pulse_error"] = redact_secrets(p_err, eff_env, cfg=eff_cfg) if p_err else ""
            info["default_source"] = def_src
            non_mon = filter_non_monitor_sources(sources)
            info["non_monitor_source_count"] = len(non_mon)
            info["audio_sources"] = [s.name for s in sources]
            info["has_physical_mic"] = len(non_mon) > 0
            def_obj = next((s for s in sources if s.name == def_src), None)
            info["default_is_monitor"] = (
                bool(def_obj.is_monitor) if def_obj is not None else is_monitor_source_name(def_src)
            )
            if p_ok:
                cfg_s = (eff_cfg.audio.linux_source or "default").strip()
                env_s = (eff_env.get("PULSE_SOURCE") or "").strip()
                eff_s = cfg_s if (cfg_s and cfg_s.lower() != "default") else (env_s or "default")
                sel, sel_reason = select_pulse_input_source(
                    sources, default_source=def_src, configured_source=eff_s, allow_monitor=False
                )
                info["selected_source"] = sel.name if sel is not None else ""
                info["selected_reason"] = sel_reason
    else:
        info["pulse_error"] = "pactl not found (install pulseaudio-utils)"

    # 2. Desktop hotkey status (cap 500ms, GNOME or KDE Plasma)
    if sess.kind in ("wayland", "x11"):
        if sess.desktop in ("gnome", "kde"):
            hk_cap = _step_timeout(0.5, eff_deadline)
            if hk_cap is not None:
                hk_fn = (
                    get_gnome_hotkey_status
                    if sess.desktop == "gnome"
                    else get_kde_hotkey_status
                )
                info["hotkey_status"] = hk_fn(
                    env=eff_env, deadline=min(eff_deadline, time.monotonic() + hk_cap)
                )
            else:
                info["hotkey_status"] = {"ok": False, "error": "deadline_exceeded"}
        else:
            info["hotkey_status"] = {"skipped": True, "reason": f"desktop:{sess.desktop}"}

    # 3. tmux snapshot (cap 400ms, read-only)
    if tools["tmux"]:
        tmux_cap = _step_timeout(0.4, eff_deadline)
        if tmux_cap is not None:
            snap = probe_tmux_snapshot(
                env=eff_env,
                timeout_sec=min(0.3, tmux_cap),
                total_timeout_sec=tmux_cap,
            )
            info["tmux_clients"] = len(snap.clients)
            info["tmux_panes"] = len(snap.panes)

    # 4. D-Bus Notifications online check (read-only GetServerInformation, cap 400ms, desktop only)
    if sess.kind in ("wayland", "x11"):
        if tools["gdbus"]:
            not_cap = _step_timeout(0.4, eff_deadline)
            if not_cap is not None:
                try:
                    np = subprocess.run(
                        [
                            tools["gdbus"],
                            "call",
                            "--session",
                            "--dest",
                            "org.freedesktop.Notifications",
                            "--object-path",
                            "/org/freedesktop/Notifications",
                            "--method",
                            "org.freedesktop.Notifications.GetServerInformation",
                        ],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=eff_env,
                        timeout=not_cap,
                        check=False,
                    )
                    if np.returncode == 0:
                        info["notify_ok"] = True
                        info["notify_server"] = (np.stdout or "").strip()
                    else:
                        info["notify_error"] = redact_secrets(
                            (np.stderr or np.stdout or f"rc={np.returncode}").strip(),
                            eff_env,
                            cfg=eff_cfg,
                        )
                except (OSError, subprocess.SubprocessError) as exc:
                    info["notify_error"] = redact_secrets(str(exc), eff_env, cfg=eff_cfg)
            else:
                info["notify_error"] = "deadline_exceeded"
        else:
            info["notify_error"] = "gdbus not found (install libglib2.0-bin)"

    return info


__all__ = [
    "BEEP_DURATION_MS",
    "BEEP_SAMPLE_RATE",
    "BEEP_TIMEOUT_SEC",
    "HUD_BACKOFF_INITIAL_SEC",
    "HUD_BACKOFF_MAX_SEC",
    "HUD_CLOSE_TIMEOUT_SEC",
    "HUD_GDBUS_TIMEOUT_SEC",
    "HUD_MIN_INTERVAL_SEC",
    "LINUX_BT_FFMPEG_STARTUP_TIMEOUT_SEC",
    "LINUX_DELIVER_BUDGET_SEC",
    "LINUX_EXPLICIT_TMUX_PROBE_CAP_SEC",
    "LINUX_FFMPEG_STALL_TIMEOUT_SEC",
    "LINUX_FFMPEG_STARTUP_TIMEOUT_SEC",
    "LINUX_FG_PROBE_BUDGET_SEC",
    "LINUX_HOTKEY_LABEL_CACHE_TTL_SEC",
    "LINUX_PROBE_HOST_BUDGET_SEC",
    "LINUX_SOURCE_CACHE_TTL_SEC",
    "LinuxPlatform",
    "X11_CLIPBOARD_MAX_PNG_BYTES",
    "X11_CLIPBOARD_MAX_TEXT_BYTES",
    "X11_CLIP_RESTORE_DELAY_SEC",
    "X11_PASTE_SETTLE_SEC",
    "get_gnome_hotkey_status",
    "get_kde_hotkey_status",
    "probe_linux_host",
    "validate_linux_desktop_session",
]
