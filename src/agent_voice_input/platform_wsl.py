"""WSL2 host bridge: thin subclass of ``WinShimPlatformBase`` adding WSL2 PowerShell, ``wslpath``, and PulseAudio fallback."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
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
from .config import Config, redact_secrets, validate_hotkey_for_platform
from .ffmpeg_recorder import FfmpegWavRecorder, stream_key_test_proc
from .hud import resolve_ui_language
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
    WIN_STANDALONE_FG_PROBE_TIMEOUT_SEC,
    WIN_WASAPI_REC_START_TIMEOUT_SEC,
    WinShimPlatformBase,
    list_win_shim_sources,
    read_win_shim_source,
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
_WSL_SLOW_START_NOTICE_SEC: float = 2.0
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
    xdg = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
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
    if mode not in ("self-check", "clip-self-check"):
        raise ValueError(f"unsupported win_shim self-check mode: {mode!r}")
    ps_exe = resolve_powershell_exe(env)
    if not ps_exe:
        return False, {}, f"PowerShell not found at {POWERSHELL_EXE}"
    try:
        cmd = [
            ps_exe,
            "-NoProfile",
            "-NonInteractive",
            "-Sta",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            to_windows_path(SHIM_SCRIPT),
            "-Mode",
            mode,
        ]
        if cache_dir is not None and str(cache_dir).strip():
            raw_cache = str(cache_dir).strip()
            win_cache = (
                raw_cache
                if ((len(raw_cache) >= 2 and raw_cache[1] == ":") or raw_cache.startswith("\\\\"))
                else to_windows_path(raw_cache)
            )
            cmd.extend(["-CacheDir", win_cache])
        p = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=None if env is None else dict(env),
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        return False, {}, str(exc)
    if p.returncode != 0 or not p.stdout.strip():
        err_txt = (p.stderr or p.stdout or f"rc={p.returncode}").strip()
        return False, {}, err_txt
    try:
        parsed = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as exc:
        return False, {}, f"invalid self-check JSON: {exc}"
    if not isinstance(parsed, dict) or not parsed.get("ok") or parsed.get("mode") != mode:
        return False, {}, f"unexpected self-check payload: {parsed!r}"
    return True, parsed, ""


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
    ps_exe = resolve_powershell_exe(raw_env)
    if ps_exe:
        slow_timer: threading.Timer | None = None
        if announce_slow:
            def _emit_slow_notice() -> None:
                try:
                    print(WSL_COLD_START_PROGRESS_MSG, file=sys.stderr, flush=True)
                except Exception:
                    pass

            slow_timer = threading.Timer(_WSL_SLOW_START_NOTICE_SEC, _emit_slow_notice)
            slow_timer.daemon = True
            slow_timer.start()
        try:
            p = subprocess.run(
                [
                    ps_exe,
                    "-NoProfile",
                    "-NonInteractive",
                    "-Sta",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    to_windows_path(SHIM_SCRIPT),
                    "-Mode",
                    "probe",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=dict(raw_env),
                timeout=WSL_SHIM_COLD_TIMEOUT_SEC,
                check=False,
            )
            if p.returncode == 0 and p.stdout.strip():
                d = json.loads(p.stdout.strip().splitlines()[-1])
                ui_cult = str(d.get("ui_culture") or "").strip()
                info.update(
                    powershell_ok=bool(d.get("ok")),
                    ps_version=str(d.get("ps_version") or ""),
                    winmm_devs=int(d.get("wave_in_devs") or 0),
                    fg_process=str(d.get("process") or ""),
                    fg_title=str(d.get("title") or ""),
                    fg_hwnd=int(d.get("hwnd") or 0),
                    ui_culture=ui_cult,
                    ui_lang=resolve_ui_language(cfg.ui.language, env=raw_env, win_ui_culture=ui_cult),
                )
                if "wasapi_ok" in d:
                    info["wasapi_ok"] = bool(d.get("wasapi_ok"))
                if "wasapi_state" in d:
                    info["wasapi_state"] = str(d.get("wasapi_state") or "")
                if not d.get("ok") and d.get("error"):
                    info["ps_error"] = redact_secrets(str(d.get("error")), raw_env, cfg=cfg)[:240]
            else:
                raw_lines = [ln.strip() for ln in (p.stderr or p.stdout or "").splitlines() if ln.strip()]
                first_err = raw_lines[0] if raw_lines else f"exit code {p.returncode}"
                info["ps_error"] = redact_secrets(first_err, raw_env, cfg=cfg)[:240]
        except Exception as exc:
            info["ps_error"] = redact_secrets(str(exc), raw_env, cfg=cfg)[:240]
        finally:
            if slow_timer is not None:
                slow_timer.cancel()
                slow_timer.join(timeout=0.2)
    return info


def run_key_test(cfg: Config, seconds: int = 10) -> int:
    hk = validate_hotkey_for_platform(cfg.hotkey.key, "wsl")
    ps_exe = resolve_powershell_exe()
    if not ps_exe:
        raise RuntimeError(f"PowerShell not found at {POWERSHELL_EXE}")
    cmd = [
        ps_exe,
        "-NoProfile",
        "-Sta",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        to_windows_path(SHIM_SCRIPT),
        "-Mode",
        "key-test",
        "-Hotkey",
        hk,
        "-TriggerMode",
        cfg.hotkey.trigger_mode,
        "-TapMaxMs",
        str(cfg.hotkey.tap_max_ms),
        "-HoldCancelMs",
        str(cfg.hotkey.effective_hold_cancel_ms()),
        "-HoldHintMs",
        str(cfg.hotkey.effective_hold_hint_ms()),
        "-DebounceMs",
        str(cfg.hotkey.debounce_ms),
        "-Seconds",
        str(max(1, seconds)),
    ]
    return stream_key_test_proc(cmd)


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

    def _resolve_shim_launch_prefix(self) -> list[str]:
        ps_exe = resolve_powershell_exe(self.env)
        if not ps_exe:
            raise RuntimeError(f"PowerShell not found at {POWERSHELL_EXE}")
        return [
            ps_exe,
            "-NoProfile",
            "-NonInteractive",
            "-Sta",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            to_windows_path(SHIM_SCRIPT),
        ]

    def _probe_standalone_without_shim(self, *, probe_deadline: float) -> ForegroundWindow:
        ps_exe = resolve_powershell_exe(self.env)
        if not ps_exe:
            return ForegroundWindow(origin_drifted=True)
        try:
            rem_path = probe_deadline - time.monotonic()
            if rem_path <= 0.0:
                return ForegroundWindow(origin_drifted=True)
            win_shim_path = to_windows_path(SHIM_SCRIPT, timeout=rem_path)
            rem_ps = probe_deadline - time.monotonic()
            if rem_ps <= 0.0:
                return ForegroundWindow(origin_drifted=True)
            p = subprocess.run(
                [
                    ps_exe,
                    "-NoProfile",
                    "-NonInteractive",
                    "-Sta",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    win_shim_path,
                    "-Mode",
                    "probe",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=dict(self.env),
                timeout=rem_ps,
                check=False,
            )
        except Exception:
            return ForegroundWindow(origin_drifted=True)
        if p.returncode != 0 or not p.stdout.strip():
            return ForegroundWindow(origin_drifted=True)
        try:
            d = json.loads(p.stdout.strip().splitlines()[-1])
        except Exception:
            return ForegroundWindow(origin_drifted=True)
        if not isinstance(d, dict) or d.get("ok") is False or "error" in d:
            return ForegroundWindow(origin_drifted=True)
        hwnd = int(d.get("hwnd") or 0)
        proc = str(d.get("process") or "")
        title = str(d.get("title") or "")
        if hwnd <= 0 and not proc and not title:
            return ForegroundWindow(origin_drifted=True)
        return ForegroundWindow(hwnd, proc, title)

    def _idle_audio_backend_name(self) -> str:
        return "winmm" if self._use_winmm else "pulse"

    def _is_fallback_capture_mode_locked(self) -> bool:
        return self._rec_mode == "pulse"

    def _can_fallback_from_wasapi_error(self, exc: Exception, *, loopback: bool) -> bool:
        return (
            not isinstance(exc, (NoMicrophoneError, MicrophoneUnavailableError))
            and self.cfg.audio.wsl_source == "auto"
            and not loopback
        )

    def _prepare_fallback_capture_locked(self, *, seq_id: int | None) -> int:
        self._winmm_gen += 1
        self._active_seq_id = seq_id
        self._rec_mode = "pulse"
        if isinstance(self._ff_rec, FfmpegWavRecorder):
            self._ff_rec.reset_abort()
        return self._winmm_gen

    def _fire_pulse_silence_state(self, gen: int, seq_id: int | None, state: str) -> None:
        with self._winmm_state_lock:
            if self._closed or self._winmm_gen != gen or self._rec_mode != "pulse":
                return
        invoke_silence_alert_callback(self._silence_alert_cb, seq_id, state)

    def _fire_pulse_lost(self, expected_gen: int, expected_seq: int | None) -> None:
        with self._winmm_state_lock:
            if self._winmm_gen != expected_gen or self._rec_mode != "pulse":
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
                if self._winmm_gen == p_gen:
                    self._rec_mode = ""
                    self._active_seq_id = None
            self._ff_rec.stop(drain_sec=0.0)
            raise
        except Exception:
            cancelled_now = cancel_token is not None and cancel_token.is_cancelled()
            with self._winmm_state_lock:
                if self._winmm_gen == p_gen:
                    self._rec_mode = ""
                    self._active_seq_id = None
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
            if cancelled_post or self._closed or self._winmm_gen != p_gen:
                stale_pulse = True
                if self._winmm_gen == p_gen:
                    self._rec_mode = ""
                    self._active_seq_id = None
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
            is_pulse = self._rec_mode == "pulse"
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
