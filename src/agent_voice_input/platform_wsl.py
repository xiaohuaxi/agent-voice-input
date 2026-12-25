"""WSL2 host bridge: thin subclass of ``WinShimPlatformBase`` adding WSL2 PowerShell, ``wslpath``, and PulseAudio fallback."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Callable, Mapping

from .app_scope import (
    WINDOWS_TERMINALS,
    is_windows_terminal_process,
    normalize_app_token,
    resolve_windows_paste_chord,
)
from .audio_proc import pack_pcm16_mono_wav, resolve_ffmpeg_bin
from .cancel import CancelToken, OperationCancelled
from .config import Config
from .ffmpeg_recorder import FfmpegWavRecorder, stream_key_test_proc
from .platform_common import (
    ForegroundWindow,
    MicrophoneUnavailableError,
    NoMicrophoneError,
    PasteOutcome,
    invoke_recorder_lost_callback,
    invoke_silence_alert_callback,
)
from .platform_win_shim import (
    SHIM_SCRIPT,
    WIN_CLIP_RESTORE_DELAY_SEC,
    WIN_COLD_START_PROGRESS_MSG,
    WIN_DELIVER_FG_RECHECK_BUDGET_SEC,
    WIN_DELIVER_WORK_BUDGET_SEC,
    WIN_FG_PROBE_BUDGET_SEC,
    WIN_SHIM_COLD_TIMEOUT_SEC,
    WIN_SHIM_DIR,
    WIN_SLOW_START_NOTICE_SEC,
    WIN_STANDALONE_FG_PROBE_TIMEOUT_SEC,
    WIN_WASAPI_REC_START_TIMEOUT_SEC,
    WinShimPlatformBase,
    _RecordingSession,
    list_win_shim_sources,
    probe_win_shim_host,
    read_win_shim_source,
    run_win_shim_key_test,
    run_win_shim_self_check_cmd,
)

POWERSHELL_EXE = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
_POWERSHELL_EXE_ROOT_MOUNT = "/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
WSLG_PULSE_SOCK = "/mnt/wslg/PulseServer"
WSL_SHIM_COLD_TIMEOUT_SEC: float = WIN_SHIM_COLD_TIMEOUT_SEC
WSL_FG_PROBE_BUDGET_SEC: float = WIN_FG_PROBE_BUDGET_SEC
WSL_STANDALONE_FG_PROBE_TIMEOUT_SEC: float = WIN_STANDALONE_FG_PROBE_TIMEOUT_SEC
WSL_DELIVER_WORK_BUDGET_SEC: float = WIN_DELIVER_WORK_BUDGET_SEC
WSL_DELIVER_FG_RECHECK_BUDGET_SEC: float = WIN_DELIVER_FG_RECHECK_BUDGET_SEC
WSL_CLIP_RESTORE_DELAY_SEC: float = WIN_CLIP_RESTORE_DELAY_SEC
WSL_WASAPI_REC_START_TIMEOUT_SEC: float = WIN_WASAPI_REC_START_TIMEOUT_SEC
WSL_PULSE_FFMPEG_STARTUP_TIMEOUT_SEC: float = 6.0
_WSL_SLOW_START_NOTICE_SEC: float = WIN_SLOW_START_NOTICE_SEC
WSL_COLD_START_PROGRESS_MSG: str = WIN_COLD_START_PROGRESS_MSG


def resolve_powershell_exe(env: Mapping[str, str] | None = None) -> str | None:
    """Locate Windows ``powershell.exe`` across default mount, PATH, and custom ``automount.root = /``."""
    if os.path.isfile(POWERSHELL_EXE):
        return POWERSHELL_EXE
    raw_path = None if env is None else env.get("PATH")
    found = (
        shutil.which("powershell.exe", path=raw_path)
        if raw_path is not None
        else shutil.which("powershell.exe")
    )
    if found and os.path.isfile(found):
        return found
    if os.path.isfile(_POWERSHELL_EXE_ROOT_MOUNT):
        return _POWERSHELL_EXE_ROOT_MOUNT
    return None


def is_wsl(env: Mapping[str, str] | None = None) -> bool:
    src = os.environ if env is None else env
    if src.get("WSL_DISTRO_NAME") or src.get("WSL_INTEROP"):
        return True
    try:
        return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


def _pulse_env(env: Mapping[str, str]) -> dict[str, str]:
    if env.get("PULSE_SERVER"):
        return dict(env)
    if os.path.exists(WSLG_PULSE_SOCK):
        return {**env, "PULSE_SERVER": f"unix:{WSLG_PULSE_SOCK}"}
    xdg = env.get("XDG_RUNTIME_DIR") or f"/run/user/{getattr(os, 'getuid', lambda: 0)()}"
    native_sock = f"{xdg}/pulse/native"
    return {**env, "PULSE_SERVER": f"unix:{native_sock}"} if os.path.exists(native_sock) else dict(env)


def to_windows_path(path: str | Path, *, timeout: float = 5.0) -> str:
    dl = time.monotonic() + max(0.05, float(timeout))
    for wb in ("/usr/bin/wslpath", "/bin/wslpath", "wslpath"):
        if wb == "wslpath" or os.path.isfile(wb):
            rem = dl - time.monotonic()
            if rem <= 0.0:
                raise subprocess.TimeoutExpired([wb, "-w", str(path)], timeout)
            try:
                p = subprocess.run(
                    [wb, "-w", str(path)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=rem,
                    check=False,
                )
            except OSError:
                continue
            if p.returncode == 0:
                raw_out = (p.stdout or b"").rstrip(b"\r\n")
                if raw_out and raw_out.strip():
                    return os.fsdecode(raw_out)
    raise RuntimeError(f"wslpath failed for {path}")


def run_win_shim_self_check(
    mode: str = "self-check",
    *,
    env: Mapping[str, str] | None = None,
    cache_dir: Path | str | None = None,
    timeout: float = 60.0,
) -> tuple[bool, dict[str, Any], str]:
    """Run ``win_shim.ps1 -Mode self-check`` (or ``clip-self-check``) headlessly with closed stdin."""
    return run_win_shim_self_check_cmd(
        mode,
        resolve_ps_exe=resolve_powershell_exe,
        to_host_path=to_windows_path,
        missing_ps_error=f"PowerShell not found at {POWERSHELL_EXE}",
        env=env,
        cache_dir=cache_dir,
        timeout=timeout,
        script_path=SHIM_SCRIPT,
        subprocess_run=subprocess.run,
    )


def resolve_wsl_effective_audio_source(
    cfg: Config,
    env: Mapping[str, str] | None = None,
    *,
    pulse_source: str = "RDPSource",
    has_powershell: bool | None = None,
) -> tuple[str, str]:
    """Return ``(backend, effective_pulse_source)`` matching ``WslPlatform`` runtime capture selection."""
    raw_env = os.environ if env is None else env
    explicit_pulse = (raw_env.get("AGENT_VOICE_INPUT_PULSE_SOURCE") or "").strip()
    eff_pulse_src = explicit_pulse or pulse_source.strip() or "RDPSource"
    wsl_src = (cfg.audio.wsl_source or "auto").strip().lower()
    if wsl_src == "wasapi":
        return "wasapi", eff_pulse_src
    if wsl_src == "pulse":
        return "pulse", eff_pulse_src
    has_custom_pulse = bool(explicit_pulse or pulse_source.strip() not in ("", "RDPSource"))
    if has_custom_pulse:
        return "pulse", eff_pulse_src
    ps_avail = (
        resolve_powershell_exe(raw_env) is not None
        if has_powershell is None
        else bool(has_powershell)
    )
    return ("wasapi" if ps_avail else "pulse"), eff_pulse_src


def _extract_pulse_source_names(output: str) -> set[str]:
    """Extract exact PulseAudio source identifiers from ``ffmpeg -sources pulse`` output."""
    names: set[str] = set()
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("auto-detected sources"):
            continue
        if line.startswith("*"):
            line = line[1:].lstrip()
        if not line:
            continue
        tok = line.split(None, 1)[0]
        if tok:
            names.add(tok)
    return names


def probe_wsl_host(
    cfg: Config,
    env: Mapping[str, str] | None = None,
    *,
    announce_slow: bool = False,
) -> dict[str, Any]:
    raw_env = os.environ if env is None else env
    eff_env = _pulse_env(raw_env)
    _, eff_pulse_src = resolve_wsl_effective_audio_source(cfg, raw_env)
    info: dict[str, Any] = {
        "powershell_ok": False,
        "pulse_rdp_ok": False,
        "pulse_source": eff_pulse_src,
        "pulse_source_ok": False,
        "winmm_devs": 0,
        "fg_process": "",
        "fg_title": "",
    }
    try:
        p = subprocess.run(
            [resolve_ffmpeg_bin(), "-nostdin", "-hide_banner", "-sources", "pulse"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=eff_env,
            timeout=5,
            check=False,
        )
        if p.returncode == 0:
            pulse_names = _extract_pulse_source_names(p.stdout + "\n" + p.stderr)
            info["pulse_rdp_ok"] = "RDPSource" in pulse_names
            info["pulse_source_ok"] = eff_pulse_src in pulse_names
    except Exception as exc:
        info["pulse_error"] = str(exc)
    ps_info = probe_win_shim_host(
        cfg,
        resolve_ps_exe=resolve_powershell_exe,
        to_host_path=to_windows_path,
        env=raw_env,
        announce_slow=announce_slow,
        slow_notice_sec=_WSL_SLOW_START_NOTICE_SEC,
        slow_notice_msg=WSL_COLD_START_PROGRESS_MSG,
        timeout=WSL_SHIM_COLD_TIMEOUT_SEC,
        script_path=SHIM_SCRIPT,
        subprocess_run=subprocess.run,
    )
    info.update(ps_info)
    return info


def run_key_test(cfg: Config, seconds: int = 10) -> int:
    return run_win_shim_key_test(
        cfg,
        hotkey_platform="wsl",
        resolve_ps_exe=resolve_powershell_exe,
        to_host_path=to_windows_path,
        missing_ps_error=f"PowerShell not found at {POWERSHELL_EXE}",
        seconds=seconds,
        script_path=SHIM_SCRIPT,
        stream_fn=stream_key_test_proc,
    )


class WslPlatform(WinShimPlatformBase):
    """WSL2 host bridge: ``win_shim`` over stdio + optional WSLg PulseAudio fallback."""

    def __init__(
        self,
        cfg: Config,
        *,
        env: Mapping[str, str] | None = None,
        pulse_source: str = "RDPSource",
        shim_cmd_factory: Callable[[], list[str]] | None = None,
    ) -> None:
        raw_env = os.environ if env is None else env
        eff_env = _pulse_env(raw_env)
        eff_backend, self.pulse_source = resolve_wsl_effective_audio_source(
            cfg, raw_env, pulse_source=pulse_source
        )
        if cfg.audio.wsl_source == "wasapi":
            use_wasapi = True
        elif cfg.audio.wsl_source == "pulse":
            use_wasapi = False
        else:
            use_wasapi = bool(shim_cmd_factory is None and eff_backend == "wasapi")
        self._ff_rec = FfmpegWavRecorder()
        super().__init__(
            cfg,
            env=eff_env,
            shim_cmd_factory=shim_cmd_factory,
            use_wasapi=use_wasapi,
        )

    def _hotkey_platform_name(self) -> str:
        return "wsl"

    def _resolve_powershell_exe(self) -> str | None:
        return resolve_powershell_exe(self.env)

    def _missing_powershell_error(self) -> str:
        return f"PowerShell not found at {POWERSHELL_EXE}"

    def _to_host_path(self, path: str | Path, *, timeout: float = 5.0) -> str:
        return to_windows_path(path, timeout=timeout)

    def _standalone_subprocess_run(self) -> Callable[..., Any]:
        return subprocess.run

    def _standalone_clock(self) -> Callable[[], float]:
        return time.monotonic

    def _idle_audio_backend_name(self) -> str:
        return "winmm" if self._use_winmm else "pulse"

    def _is_fallback_capture_mode_locked(self) -> bool:
        return self._rec_session is not None and self._rec_session.mode == "pulse"

    def _can_fallback_from_wasapi_error(self, exc: Exception, *, loopback: bool) -> bool:
        return (
            not isinstance(exc, (NoMicrophoneError, MicrophoneUnavailableError))
            and self.cfg.audio.wsl_source == "auto"
            and not loopback
        )

    def _prepare_fallback_capture_locked(self, *, seq_id: int | None) -> int:
        self._winmm_gen += 1
        gen = self._winmm_gen
        self._rec_session = _RecordingSession(gen=gen, seq_id=seq_id, mode="pulse")
        if isinstance(self._ff_rec, FfmpegWavRecorder):
            self._ff_rec.reset_abort()
        return gen

    def _fire_pulse_silence_state(self, gen: int, seq_id: int | None, state: str) -> None:
        with self._winmm_state_lock:
            sess = self._rec_session
            if self._closed or sess is None or sess.gen != gen or sess.mode != "pulse":
                return
        invoke_silence_alert_callback(self._silence_alert_cb, seq_id, state)

    def _fire_pulse_lost(self, expected_gen: int, expected_seq: int | None) -> None:
        with self._winmm_state_lock:
            sess = self._rec_session
            if sess is None or sess.gen != expected_gen or sess.mode != "pulse":
                return
        invoke_recorder_lost_callback(self._recorder_lost_cb, expected_seq)

    def _start_pulse_recorder(
        self,
        src: str,
        p_gen: int,
        runtime_dir: Path,
        *,
        seq_id: int | None = None,
        cancel_token: CancelToken | None = None,
        fallback_error: str = "",
        loopback: bool = False,
    ) -> None:
        def _abort_ff() -> None:
            abort_fn = getattr(self._ff_rec, "abort", None)
            if callable(abort_fn):
                try:
                    abort_fn()
                except Exception:
                    pass

        cancel_ctx = (
            cancel_token.on_cancel(_abort_ff)
            if cancel_token is not None
            else contextlib.nullcontext()
        )
        try:
            with cancel_ctx:
                if cancel_token is not None:
                    cancel_token.checkpoint()
                start_kw: dict[str, Any] = {
                    "verify_startup": True,
                    "startup_timeout_sec": WSL_PULSE_FFMPEG_STARTUP_TIMEOUT_SEC,
                    "on_unexpected_exit": lambda g=p_gen, s=seq_id: self._fire_pulse_lost(g, s),
                    "on_level": self._on_recorder_level,
                }
                is_monitor_src = (src or "").strip().lower().endswith(".monitor")
                if isinstance(self._ff_rec, FfmpegWavRecorder) and not loopback and not is_monitor_src:
                    start_kw["on_silence_state"] = (
                        lambda st, g=p_gen, s=seq_id: self._fire_pulse_silence_state(g, s, st)
                    )
                    start_kw["silence_floor_dbfs"] = float(self.cfg.audio.floor_dbfs)
                self._ff_rec.start(
                    "pulse",
                    src,
                    runtime_dir,
                    self.env,
                    **start_kw,
                )
        except OperationCancelled:
            with self._winmm_state_lock:
                if self._rec_session is not None and self._rec_session.gen == p_gen:
                    self._rec_session = None
            self._ff_rec.stop(drain_sec=0.0)
            raise
        except Exception:
            cancelled_now = cancel_token is not None and cancel_token.is_cancelled()
            with self._winmm_state_lock:
                if self._rec_session is not None and self._rec_session.gen == p_gen:
                    self._rec_session = None
            if cancelled_now:
                self._ff_rec.stop(drain_sec=0.0)
                assert cancel_token is not None
                cancel_token.checkpoint()
            self.last_audio_error = self._ff_rec.diagnostic_summary() or fallback_error
            raise
        stale_pulse = False
        cancelled_post = False
        pulse_stats_fn = getattr(self._ff_rec, "startup_stats", None)
        pulse_stats = dict(pulse_stats_fn()) if callable(pulse_stats_fn) else {}
        with self._winmm_state_lock:
            cancelled_post = cancel_token is not None and cancel_token.is_cancelled()
            sess = self._rec_session
            if cancelled_post or self._closed or sess is None or sess.gen != p_gen:
                stale_pulse = True
                if sess is not None and sess.gen == p_gen:
                    self._rec_session = None
            else:
                self._last_startup_stats = pulse_stats
        if stale_pulse:
            self._ff_rec.stop(drain_sec=0.0)
            if cancelled_post and cancel_token is not None:
                cancel_token.checkpoint()
            raise self._classify_wasapi_start_error("mic_busy:wasapi_aborted")
        self._start_level_streamer(lambda: self._ff_rec.current_level)

    def _start_fallback_capture(
        self,
        gen: int,
        runtime_dir: Path,
        *,
        seq_id: int | None = None,
        cancel_token: CancelToken | None = None,
        fallback_error: str = "",
        loopback: bool = False,
    ) -> None:
        src = (
            "RDPSink.monitor"
            if (loopback and self.pulse_source == "RDPSource")
            else self.pulse_source
        )
        self._start_pulse_recorder(
            src,
            gen,
            runtime_dir,
            seq_id=seq_id,
            cancel_token=cancel_token,
            fallback_error=fallback_error,
            loopback=loopback,
        )

    def _stop_fallback_capture(self, *, drain_sec: float, next_gen: int) -> tuple[bytes, str]:
        wav = self._ff_rec.stop(drain_sec=drain_sec)
        fn = getattr(self._ff_rec, "startup_stats", None)
        if callable(fn):
            raw_st = fn()
            if isinstance(raw_st, Mapping):
                with self._winmm_state_lock:
                    if self._winmm_gen == next_gen:
                        self._last_startup_stats = dict(raw_st)
        self.last_audio_error = "" if wav else self._ff_rec.diagnostic_summary()
        return wav, "pulse"

    def startup_stats(self) -> dict[str, Any]:
        """Return read-only FFmpeg startup metrics for PulseAudio captures (empty for WASAPI)."""
        with self._winmm_state_lock:
            is_pulse = self._rec_session is not None and self._rec_session.mode == "pulse"
            cached = dict(self._last_startup_stats)
        if is_pulse:
            fn = getattr(self._ff_rec, "startup_stats", None)
            if callable(fn):
                raw_st = fn()
                if isinstance(raw_st, Mapping):
                    return dict(raw_st)
        return cached

    def switch_to_fallback_audio(self) -> bool:
        if self.cfg.audio.wsl_source != "auto":
            return False
        if not self._use_winmm:
            self._use_winmm = True
            return True
        if not self._primary_winmm:
            self._use_winmm = False
        return False


__all__ = [
    "ForegroundWindow",
    "MicrophoneUnavailableError",
    "NoMicrophoneError",
    "POWERSHELL_EXE",
    "PasteOutcome",
    "SHIM_SCRIPT",
    "WINDOWS_TERMINALS",
    "WIN_SHIM_DIR",
    "WSLG_PULSE_SOCK",
    "WSL_CLIP_RESTORE_DELAY_SEC",
    "WSL_COLD_START_PROGRESS_MSG",
    "WSL_DELIVER_FG_RECHECK_BUDGET_SEC",
    "WSL_DELIVER_WORK_BUDGET_SEC",
    "WSL_FG_PROBE_BUDGET_SEC",
    "WSL_PULSE_FFMPEG_STARTUP_TIMEOUT_SEC",
    "WSL_SHIM_COLD_TIMEOUT_SEC",
    "WSL_STANDALONE_FG_PROBE_TIMEOUT_SEC",
    "WSL_WASAPI_REC_START_TIMEOUT_SEC",
    "WinShimPlatformBase",
    "WslPlatform",
    "is_windows_terminal_process",
    "is_wsl",
    "list_win_shim_sources",
    "normalize_app_token",
    "pack_pcm16_mono_wav",
    "probe_wsl_host",
    "read_win_shim_source",
    "resolve_powershell_exe",
    "resolve_windows_paste_chord",
    "resolve_wsl_effective_audio_source",
    "run_key_test",
    "run_win_shim_self_check",
    "to_windows_path",
]
