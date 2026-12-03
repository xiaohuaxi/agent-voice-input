"""WSL2 host bridge: WASAPI 16kHz capture via win_shim.ps1 stdio JSONL + PulseAudio RDPSource fallback."""
from __future__ import annotations

import base64
import contextlib
import json
import os
from pathlib import Path
import queue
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
from .cancel import CancelToken, OperationCancelled, deadline_after, sleep_cooperative, step_timeout
from .config import Config, ConfigError, redact_secrets, validate_hotkey_for_platform
from .ffmpeg_recorder import FfmpegWavRecorder, silence_peak_threshold, stream_key_test_proc
from .hud import resolve_ui_language
from .platform_common import (
    ForegroundWindow,
    JsonlShimMixin,
    MicrophoneUnavailableError,
    NoMicrophoneError,
    PasteHoldDeadlineTracker,
    PasteOutcome,
    _ShimWriteTimeout,
    effective_paste_hold_timeout_sec,
    foreground_identity_matches,
    idle_paste_hold_timeout_sec,
    invoke_recorder_lost_callback,
    invoke_recorder_recovered_callback,
    invoke_same_window_verifier,
    invoke_silence_alert_callback,
    make_once_commit_guard,
)
from .session_model import parse_window_title_hint

POWERSHELL_EXE = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
_POWERSHELL_EXE_ROOT_MOUNT = "/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
WSLG_PULSE_SOCK = "/mnt/wslg/PulseServer"
SHIM_SCRIPT = Path(__file__).resolve().with_name("win_shim.ps1")
WIN_SHIM_DIR = Path(__file__).resolve().with_name("win_shim")
WSL_SHIM_COLD_TIMEOUT_SEC: float = 180.0
WSL_FG_PROBE_BUDGET_SEC: float = 3.0
WSL_STANDALONE_FG_PROBE_TIMEOUT_SEC: float = 5.0
WSL_DELIVER_WORK_BUDGET_SEC: float = 8.0
WSL_DELIVER_FG_RECHECK_BUDGET_SEC: float = 3.0
WSL_WASAPI_REC_START_TIMEOUT_SEC: float = 8.0
WSL_PULSE_FFMPEG_STARTUP_TIMEOUT_SEC: float = 6.0
_WSL_SLOW_START_NOTICE_SEC: float = 2.0
WSL_COLD_START_PROGRESS_MSG: str = (
    "[agent-voice-input] Initializing Windows helper "
    "(first run may compile C# shim and trigger Windows Defender; Ctrl+C to cancel)..."
)


def list_win_shim_sources(
    ps_script: Path = SHIM_SCRIPT,
    cs_dir: Path | None = None,
) -> list[Path]:
    """Return ``win_shim.ps1`` followed by sorted ``win_shim/*.cs`` source files."""
    sources: list[Path] = []
    if ps_script.is_file():
        sources.append(ps_script)
    eff_cs_dir = cs_dir if cs_dir is not None else ps_script.resolve().with_name("win_shim")
    if eff_cs_dir.is_dir():
        sources.extend(sorted(p for p in eff_cs_dir.glob("*.cs") if p.is_file()))
    return sources


def read_win_shim_source(
    ps_script: Path = SHIM_SCRIPT,
    cs_dir: Path | None = None,
) -> str:
    """Read and join ``win_shim.ps1`` and all ``win_shim/*.cs`` sources."""
    sources = list_win_shim_sources(ps_script, cs_dir=cs_dir)
    if not sources:
        raise FileNotFoundError(f"win_shim sources not found at {ps_script}")
    return "\n".join(p.read_text(encoding="utf-8") for p in sources)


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
    try: return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError: return False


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
        p = subprocess.run([resolve_ffmpeg_bin(), "-nostdin", "-hide_banner", "-sources", "pulse"], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=eff_env, timeout=5, check=False)
        if p.returncode == 0:
            pulse_names = _extract_pulse_source_names(p.stdout + "\n" + p.stderr)
            info["pulse_rdp_ok"] = "RDPSource" in pulse_names
            info["pulse_source_ok"] = eff_pulse_src in pulse_names
    except Exception as exc: info["pulse_error"] = str(exc)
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
                [ps_exe, "-NoProfile", "-NonInteractive", "-Sta", "-ExecutionPolicy", "Bypass", "-File", to_windows_path(SHIM_SCRIPT), "-Mode", "probe"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", env=dict(raw_env), timeout=WSL_SHIM_COLD_TIMEOUT_SEC, check=False,
            )
            if p.returncode == 0 and p.stdout.strip():
                d = json.loads(p.stdout.strip().splitlines()[-1])
                ui_cult = str(d.get("ui_culture") or "").strip()
                info.update(powershell_ok=bool(d.get("ok")), ps_version=str(d.get("ps_version") or ""), winmm_devs=int(d.get("wave_in_devs") or 0), fg_process=str(d.get("process") or ""), fg_title=str(d.get("title") or ""), fg_hwnd=int(d.get("hwnd") or 0), ui_culture=ui_cult, ui_lang=resolve_ui_language(cfg.ui.language, env=raw_env, win_ui_culture=ui_cult))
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
        ps_exe, "-NoProfile", "-Sta", "-ExecutionPolicy", "Bypass",
        "-File", to_windows_path(SHIM_SCRIPT),
        "-Mode", "key-test",
        "-Hotkey", hk,
        "-TriggerMode", cfg.hotkey.trigger_mode,
        "-TapMaxMs", str(cfg.hotkey.tap_max_ms),
        "-HoldCancelMs", str(cfg.hotkey.effective_hold_cancel_ms()),
        "-HoldHintMs", str(cfg.hotkey.effective_hold_hint_ms()),
        "-DebounceMs", str(cfg.hotkey.debounce_ms),
        "-Seconds", str(max(1, seconds)),
    ]
    return stream_key_test_proc(cmd)


class WslPlatform(JsonlShimMixin):
    _shim_graceful = False
    _shim_ready_timeout = WSL_SHIM_COLD_TIMEOUT_SEC
    _shim_label = "win_shim"

    def _host_ui_culture(self) -> str | None:
        # Intentional on WSL2: always pass a string ("" when omitted) so HUD language never falls back to WSL Linux LANG.
        return self._win_ui_culture

    def __init__(self, cfg: Config, *, env: Mapping[str, str] | None = None, pulse_source: str = "RDPSource", shim_cmd_factory: Callable[[], list[str]] | None = None) -> None:
        raw_env = os.environ if env is None else env
        self.cfg, self.env = cfg, _pulse_env(raw_env)
        eff_backend, self.pulse_source = resolve_wsl_effective_audio_source(
            cfg, raw_env, pulse_source=pulse_source
        )
        self._shim_cmd_factory = shim_cmd_factory
        if cfg.audio.wsl_source == "wasapi":
            self._primary_winmm = True
        elif cfg.audio.wsl_source == "pulse":
            self._primary_winmm = False
        else:
            self._primary_winmm = bool(shim_cmd_factory is None and eff_backend == "wasapi")
        self._use_winmm = self._primary_winmm
        self.last_audio_error = ""
        self._ff_rec, self._rec_mode = FfmpegWavRecorder(), ""
        # Recording lifecycle invariants:
        # - Lock order: NEVER nest _winmm_state_lock with JsonlShimMixin._shim_lock (or run shim
        #   RPC / subprocess I/O under either lock).
        # - _winmm_gen is monotonic across both winmm and pulse captures; stop_recording() bumps it
        #   before releasing _winmm_state_lock to invalidate in-flight start_recording() and rolls
        #   back only on zero-byte write timeout ("not_sent") if no newer generation intervened.
        # - _winmm_starting buffers early rec_lost/rec_recovered events arriving before rec_start
        #   replies; _winmm_rpc_dispatched marks that rec_start is about to be / has been sent to
        #   _rec_writer so concurrent stop/cancel knows to target that writer with rec_stop.
        # - _rec_writer pins rec_stop/rec_release/reap operations to the shim instance that started
        #   the capture; _reap_unowned_writer() never poisons a writer owned by an active gen.
        self._winmm_state_lock = threading.Lock()
        self._winmm_gen = 0
        self._active_seq_id: int | None = None
        self._winmm_starting = False
        self._winmm_rpc_dispatched = False
        self._rec_writer: Any = None
        self._pending_winmm_lost_reason = ""
        self._pending_winmm_recovered_gaps: list[int] = []
        self._pending_winmm_silence_state = ""
        self._recorder_lost_cb: Callable[..., Any] | None = None
        self._recorder_recovered_cb: Callable[..., Any] | None = None
        self._silence_alert_cb: Callable[..., Any] | None = None
        self._paste_hold_timeout_sec: float | None = None
        self._rec_stop_timeout_sec: float = 15.0
        self._init_shim_bridge()

    @property
    def is_recording(self) -> bool:
        with self._winmm_state_lock:
            return bool(self._rec_mode) or self._winmm_starting

    def set_recorder_lost_callback(self, cb: Callable[..., Any] | None) -> None:
        self._recorder_lost_cb = cb

    def set_recorder_recovered_callback(self, cb: Callable[..., Any] | None) -> None:
        self._recorder_recovered_cb = cb

    def set_silence_alert_callback(self, cb: Callable[..., Any] | None) -> None:
        self._silence_alert_cb = cb

    def _fire_pulse_silence_state(self, gen: int, seq_id: int | None, state: str) -> None:
        with self._winmm_state_lock:
            if self._closed or self._winmm_gen != gen or self._rec_mode != "pulse":
                return
        invoke_silence_alert_callback(self._silence_alert_cb, seq_id, state)

    @staticmethod
    def _parse_event_rec_gen(msg: Mapping[str, Any]) -> int:
        raw = msg.get("rec_gen")
        if raw is None or isinstance(raw, bool):
            return 0
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return 0
        return val if val > 0 else 0

    def _on_shim_internal_event(self, msg: dict[str, Any]) -> None:
        ev = str(msg.get("event") or "")
        if ev == "rec_lost":
            ev_gen = self._parse_event_rec_gen(msg)
            if ev_gen <= 0:
                return
            reason = str(msg.get("reason") or "wasapi_device_lost").strip() or "wasapi_device_lost"
            should_fire = False
            ev_seq: int | None = None
            with self._winmm_state_lock:
                if ev_gen != self._winmm_gen:
                    return
                if self._rec_mode == "winmm":
                    self.last_audio_error = reason
                    should_fire = True
                    ev_seq = self._active_seq_id
                elif self._winmm_starting:
                    self._pending_winmm_lost_reason = reason
            if should_fire:
                invoke_recorder_lost_callback(self._recorder_lost_cb, ev_seq)
        elif ev == "rec_recovered":
            ev_gen = self._parse_event_rec_gen(msg)
            if ev_gen <= 0:
                return
            try:
                gap_ms = int(msg.get("gap_ms") or 0)
            except (TypeError, ValueError):
                gap_ms = 0
            should_fire_rec = False
            rec_seq: int | None = None
            with self._winmm_state_lock:
                if ev_gen != self._winmm_gen:
                    return
                if self._rec_mode == "winmm":
                    should_fire_rec = True
                    rec_seq = self._active_seq_id
                elif self._winmm_starting:
                    self._pending_winmm_recovered_gaps.append(gap_ms)
            if should_fire_rec:
                invoke_recorder_recovered_callback(self._recorder_recovered_cb, gap_ms, rec_seq)
        elif ev == "rec_silent":
            ev_gen = self._parse_event_rec_gen(msg)
            if ev_gen <= 0:
                return
            reason = str(msg.get("reason") or "").strip().lower()
            if reason not in ("all_zero", "low_level"):
                return
            should_fire_sil = False
            sil_seq: int | None = None
            with self._winmm_state_lock:
                if ev_gen != self._winmm_gen:
                    return
                if self._rec_mode == "winmm":
                    should_fire_sil = True
                    sil_seq = self._active_seq_id
                elif self._winmm_starting:
                    self._pending_winmm_silence_state = reason
            if should_fire_sil:
                invoke_silence_alert_callback(self._silence_alert_cb, sil_seq, reason)
        elif ev == "rec_audio_active":
            ev_gen = self._parse_event_rec_gen(msg)
            if ev_gen <= 0:
                return
            should_fire_act = False
            act_seq: int | None = None
            with self._winmm_state_lock:
                if ev_gen != self._winmm_gen:
                    return
                if self._rec_mode == "winmm":
                    should_fire_act = True
                    act_seq = self._active_seq_id
                elif self._winmm_starting:
                    self._pending_winmm_silence_state = ""
            if should_fire_act:
                invoke_silence_alert_callback(self._silence_alert_cb, act_seq, "active")

    def _build_shim_cmd(self) -> list[str]:
        if self._shim_cmd_factory is not None:
            return self._shim_cmd_factory()
        try:
            hk = validate_hotkey_for_platform(self.cfg.hotkey.key, "wsl")
        except ConfigError as exc:
            self.last_shim_error = redact_secrets(str(exc), self.env, cfg=self.cfg)
            raise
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
            "-Mode",
            "bridge",
            "-Hotkey",
            hk,
            "-TriggerMode",
            self.cfg.hotkey.trigger_mode,
            "-TapMaxMs",
            str(self.cfg.hotkey.tap_max_ms),
            "-HoldCancelMs",
            str(self.cfg.hotkey.effective_hold_cancel_ms()),
            "-HoldHintMs",
            str(self.cfg.hotkey.effective_hold_hint_ms()),
            "-DebounceMs",
            str(self.cfg.hotkey.debounce_ms),
            "-Beep",
            "1" if self.cfg.audio.beep else "0",
            "-AllowedTerminals",
            ",".join(sorted(WINDOWS_TERMINALS)),
        ]

    def is_allowed_terminal(self, window: ForegroundWindow) -> bool:
        return is_windows_terminal_process(window.process)

    def get_foreground_window(
        self,
        *,
        deadline: float | None = None,
        cancel_token: CancelToken | None = None,
    ) -> ForegroundWindow:
        if cancel_token is not None and cancel_token.is_cancelled():
            return ForegroundWindow(origin_drifted=True)
        if not self._has_managed_shim():
            # Never fall back to the 180s cold probe_wsl_host() on hot paths;
            # mark origin_drifted=True so win_shim.ps1 cannot match an arbitrary terminal.
            return ForegroundWindow(origin_drifted=True)
        rpc_to = step_timeout(WSL_FG_PROBE_BUDGET_SEC, deadline, min_sec=0.05, clock=time.monotonic)
        if rpc_to is None:
            return ForegroundWindow(origin_drifted=True)
        try:
            if (
                (deadline is not None or cancel_token is not None)
                and getattr(self._shim_rpc, "__func__", None) is JsonlShimMixin._shim_rpc
            ):
                r = self._shim_rpc(
                    {"cmd": "fg_window"},
                    timeout_sec=rpc_to,
                    allow_retry=False,
                    deadline=deadline,
                    cancel_token=cancel_token,
                )
            else:
                r = self._shim_rpc(
                    {"cmd": "fg_window"},
                    timeout_sec=rpc_to,
                    allow_retry=False,
                )
        except (Exception, OperationCancelled):
            return ForegroundWindow(origin_drifted=True)
        if not isinstance(r, dict) or r.get("ok") is False or "error" in r:
            return ForegroundWindow(origin_drifted=True)
        hwnd = int(r.get("hwnd") or 0)
        proc = str(r.get("process") or "")
        title = str(r.get("title") or "")
        if hwnd <= 0 and not proc and not title:
            return ForegroundWindow(origin_drifted=True)
        return ForegroundWindow(hwnd, proc, title)

    def probe_standalone_foreground_window(
        self, *, timeout_sec: float = WSL_STANDALONE_FG_PROBE_TIMEOUT_SEC
    ) -> ForegroundWindow:
        """Bounded one-shot foreground sample for standalone CLI commands (``once`` / ``retry``).

        Uses the active managed shim if already running; otherwise executes a bounded
        ``win_shim.ps1 -Mode probe`` call so standalone ``once`` / ``retry`` retain
        same-window auto-paste and session binding without risking 180s probes on daemon hot paths.
        """
        eff_to = max(0.1, float(timeout_sec))
        probe_deadline = deadline_after(eff_to, clock=time.monotonic)
        if self._has_managed_shim():
            return self.get_foreground_window(deadline=probe_deadline)
        ps_exe = resolve_powershell_exe(self.env)
        if not ps_exe:
            return ForegroundWindow(origin_drifted=True)
        try:
            rem_path = probe_deadline - time.monotonic()
            if rem_path <= 0.0:
                return ForegroundWindow(origin_drifted=True)
            try:
                win_shim_path = to_windows_path(SHIM_SCRIPT, timeout=rem_path)
            except TypeError:
                win_shim_path = to_windows_path(SHIM_SCRIPT)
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

    def beep(self, kind: str) -> None:
        if self.cfg.audio.beep and self._has_managed_shim():
            try:
                self._enqueue_shim_async(
                    {"cmd": "beep", "kind": kind, "seq_id": 0},
                    deadline_sec=0.5,
                )
            except Exception:
                pass

    @staticmethod
    def _classify_wasapi_start_error(err: str) -> NoMicrophoneError | MicrophoneUnavailableError:
        low = (err or "").strip().lower()
        if low.startswith("mic_permission") or "0x80070005" in low or "access_denied" in low:
            return MicrophoneUnavailableError(
                f"microphone access denied ({err})",
                reason_code="mic_permission",
                hud_state="mic_permission",
            )
        if low.startswith("no_mic") or "0x80070490" in low:
            return NoMicrophoneError(f"no microphone input device available ({err})")
        if "wasapi_startup_no_frames" in low:
            return MicrophoneUnavailableError(
                f"microphone produced no audio frames ({err})",
                reason_code="mic_no_stream",
                hud_state="mic_no_stream",
            )
        return MicrophoneUnavailableError(
            f"microphone temporarily unavailable ({err})",
            reason_code="mic_unavailable",
            hud_state="mic_unavailable",
        )

    def _fire_pulse_lost(self, expected_gen: int, expected_seq: int | None) -> None:
        with self._winmm_state_lock:
            if self._winmm_gen != expected_gen or self._rec_mode != "pulse":
                return
        invoke_recorder_lost_callback(self._recorder_lost_cb, expected_seq)

    def _enqueue_wasapi_discard(self, rec_gen: int, writer: Any) -> None:
        if self._closed or writer is None:
            return
        discard_req = {"cmd": "rec_stop", "rec_gen": rec_gen, "discard": True}
        status = self._write_shim_command(
            discard_req,
            writer=writer,
            timeout_sec=0.25,
        )
        if status != "sent" and not self._closed:
            self._reap_unowned_writer(writer)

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
        with self._winmm_state_lock:
            cancelled_post = cancel_token is not None and cancel_token.is_cancelled()
            if cancelled_post or self._closed or self._winmm_gen != p_gen:
                stale_pulse = True
                if self._winmm_gen == p_gen:
                    self._rec_mode = ""
                    self._active_seq_id = None
        if stale_pulse:
            self._ff_rec.stop(drain_sec=0.0)
            if cancelled_post and cancel_token is not None:
                cancel_token.checkpoint()
            raise self._classify_wasapi_start_error("mic_busy:wasapi_aborted")
        self._start_level_streamer(lambda: self._ff_rec.current_level)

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
        self._stop_level_streamer()
        self.last_audio_error = ""
        eff_loopback = bool(loopback or self.env.get("AGENT_VOICE_INPUT_WASAPI_LOOPBACK") == "1")
        if self._use_winmm:
            with self._winmm_state_lock:
                if self._closed:
                    raise RuntimeError(f"{type(self).__name__} is closed")
                if cancel_token is not None:
                    cancel_token.checkpoint()
                self._winmm_gen += 1
                my_gen = self._winmm_gen
                self._active_seq_id = seq_id
                self._rec_mode = ""
                self._winmm_starting = True
                self._winmm_rpc_dispatched = False
                self._rec_writer = None
                self._pending_winmm_lost_reason = ""
                self._pending_winmm_recovered_gaps.clear()
                self._pending_winmm_silence_state = ""
            floor_db = float(self.cfg.audio.floor_dbfs)
            req: dict[str, Any] = {
                "cmd": "rec_start",
                "rec_gen": my_gen,
                "floor_dbfs": floor_db,
                "silence_peak_threshold": silence_peak_threshold(floor_db),
            }
            if eff_loopback:
                req["loopback"] = True

            target_writer: Any = None
            sent_writer_ref: list[Any] = [None]

            def _on_rec_start_sent(w: Any) -> None:
                sent_writer_ref[0] = w

            try:
                if not self._call_ensure_shim(cancel_token=cancel_token):
                    if cancel_token is not None:
                        cancel_token.checkpoint()
                    raise RuntimeError(self.last_shim_error or f"{self._shim_label} unavailable")
                target_writer = self._current_shim_writer()
                if (
                    target_writer is None
                    and getattr(self._shim_rpc, "__func__", None) is JsonlShimMixin._shim_rpc
                ):
                    if not self._call_ensure_shim(cancel_token=cancel_token):
                        if cancel_token is not None:
                            cancel_token.checkpoint()
                        raise RuntimeError(self.last_shim_error or f"{self._shim_label} unavailable")
                    target_writer = self._current_shim_writer()
                    if target_writer is None:
                        raise BrokenPipeError("shim_not_running")
                with self._winmm_state_lock:
                    if cancel_token is not None and cancel_token.is_cancelled():
                        cancel_token.checkpoint()
                    if self._closed or self._winmm_gen != my_gen:
                        raise self._classify_wasapi_start_error("mic_busy:wasapi_aborted")
                    self._winmm_rpc_dispatched = True
                    self._rec_writer = target_writer
                if getattr(self._shim_rpc, "__func__", None) is JsonlShimMixin._shim_rpc:
                    res = (
                        self._shim_rpc(
                            req,
                            timeout_sec=WSL_WASAPI_REC_START_TIMEOUT_SEC,
                            allow_retry=False,
                            target_writer=target_writer,
                            cancel_token=cancel_token,
                            on_sent=_on_rec_start_sent,
                        )
                        or {}
                    )
                elif cancel_token is not None:
                    try:
                        res = (
                            self._shim_rpc(
                                req,
                                timeout_sec=WSL_WASAPI_REC_START_TIMEOUT_SEC,
                                allow_retry=False,
                                target_writer=target_writer,
                                cancel_token=cancel_token,
                            )
                            or {}
                        )
                    except TypeError:
                        res = (
                            self._shim_rpc(
                                req,
                                timeout_sec=WSL_WASAPI_REC_START_TIMEOUT_SEC,
                                allow_retry=False,
                                target_writer=target_writer,
                            )
                            or {}
                        )
                else:
                    res = (
                        self._shim_rpc(
                            req,
                            timeout_sec=WSL_WASAPI_REC_START_TIMEOUT_SEC,
                            allow_retry=False,
                            target_writer=target_writer,
                        )
                        or {}
                    )
            except OperationCancelled:
                discard_writer = sent_writer_ref[0]
                should_discard_cancel = False
                with self._winmm_state_lock:
                    if self._winmm_gen == my_gen:
                        should_discard_cancel = (discard_writer is not None) and not self._closed
                        self._winmm_starting = False
                        self._winmm_rpc_dispatched = False
                        self._rec_writer = None
                        self._active_seq_id = None
                        self._pending_winmm_lost_reason = ""
                        self._pending_winmm_recovered_gaps.clear()
                        self._pending_winmm_silence_state = ""
                if should_discard_cancel and discard_writer is not None:
                    self._enqueue_wasapi_discard(my_gen, discard_writer)
                raise
            except Exception as shim_exc:
                cancelled_err = cancel_token is not None and cancel_token.is_cancelled()
                fb_gen = 0
                should_discard_winmm = False
                discard_writer_err = sent_writer_ref[0] or target_writer
                with self._winmm_state_lock:
                    if self._winmm_gen == my_gen:
                        # Only send discard when rec_start was fully written and only the reply timed out
                        # (queue.Empty) or was cancelled after send. On write_status=="not_sent" (0 bytes)
                        # or "partial" (writer already closed stdin & reaped shim), never send discard.
                        should_discard_winmm = (
                            (
                                (sent_writer_ref[0] is not None)
                                or isinstance(shim_exc, queue.Empty)
                            )
                            and not self._closed
                        )
                        self._winmm_starting = False
                        self._winmm_rpc_dispatched = False
                        self._rec_writer = None
                        self._active_seq_id = None
                        self._pending_winmm_lost_reason = ""
                        self._pending_winmm_recovered_gaps.clear()
                        self._pending_winmm_silence_state = ""
                        if (
                            not cancelled_err
                            and not self._closed
                            and not isinstance(shim_exc, (NoMicrophoneError, MicrophoneUnavailableError))
                            and self.cfg.audio.wsl_source == "auto"
                            and not eff_loopback
                        ):
                            self._winmm_gen += 1
                            fb_gen = self._winmm_gen
                            self._active_seq_id = seq_id
                            self._rec_mode = "pulse"
                            if isinstance(self._ff_rec, FfmpegWavRecorder):
                                self._ff_rec.reset_abort()
                if should_discard_winmm and discard_writer_err is not None:
                    self._enqueue_wasapi_discard(my_gen, discard_writer_err)
                if cancelled_err and cancel_token is not None:
                    cancel_token.checkpoint()
                self.last_audio_error = str(shim_exc)
                if fb_gen:
                    self._start_pulse_recorder(
                        self.pulse_source,
                        fb_gen,
                        runtime_dir,
                        seq_id=seq_id,
                        cancel_token=cancel_token,
                        fallback_error=str(shim_exc),
                    )
                    return
                raise
            if res.get("ok"):
                early_lost = ""
                early_gaps: list[int] = []
                early_silence = ""
                stale_ok = False
                cancelled_ok = False
                with self._winmm_state_lock:
                    cancelled_ok = cancel_token is not None and cancel_token.is_cancelled()
                    if cancelled_ok or self._closed or self._winmm_gen != my_gen:
                        stale_ok = True
                        if self._winmm_gen == my_gen:
                            self._winmm_starting = False
                            self._winmm_rpc_dispatched = False
                            self._rec_writer = None
                            self._active_seq_id = None
                            self._pending_winmm_lost_reason = ""
                            self._pending_winmm_recovered_gaps.clear()
                            self._pending_winmm_silence_state = ""
                    else:
                        self._winmm_starting = False
                        self._winmm_rpc_dispatched = False
                        self._rec_mode = "winmm"
                        early_lost = self._pending_winmm_lost_reason
                        self._pending_winmm_lost_reason = ""
                        early_gaps = list(self._pending_winmm_recovered_gaps)
                        self._pending_winmm_recovered_gaps.clear()
                        early_silence = self._pending_winmm_silence_state
                        self._pending_winmm_silence_state = ""
                if stale_ok:
                    discard_ok_writer = sent_writer_ref[0] or target_writer
                    if not self._closed and discard_ok_writer is not None:
                        self._enqueue_wasapi_discard(my_gen, discard_ok_writer)
                    if cancelled_ok:
                        assert cancel_token is not None
                        cancel_token.checkpoint()
                    self.last_audio_error = "mic_busy:wasapi_aborted"
                    raise self._classify_wasapi_start_error("mic_busy:wasapi_aborted")
                if early_gaps:
                    for g in early_gaps:
                        invoke_recorder_recovered_callback(self._recorder_recovered_cb, g, seq_id)
                elif early_silence and not early_lost:
                    invoke_silence_alert_callback(self._silence_alert_cb, seq_id, early_silence)
                if early_lost:
                    self.last_audio_error = early_lost
                    if self._recorder_lost_cb is not None:
                        try:
                            invoke_recorder_lost_callback(self._recorder_lost_cb, seq_id)
                        except Exception:
                            pass
                return
            with self._winmm_state_lock:
                if self._winmm_gen == my_gen:
                    self._winmm_starting = False
                    self._winmm_rpc_dispatched = False
                    self._rec_writer = None
                    self._active_seq_id = None
                    self._pending_winmm_lost_reason = ""
                    self._pending_winmm_recovered_gaps.clear()
                    self._pending_winmm_silence_state = ""
            if cancel_token is not None and cancel_token.is_cancelled():
                cancel_token.checkpoint()
            err = str(res.get("rec_error") or "winmm rec_start failed")
            self.last_audio_error = err
            # Never fall back to WSLg's dummy RDPSource (which streams silent zeros) when Windows
            # itself confirmed the microphone is missing, denied, or temporarily busy.
            raise self._classify_wasapi_start_error(err)
        with self._winmm_state_lock:
            if self._closed:
                raise RuntimeError(f"{type(self).__name__} is closed")
            if cancel_token is not None:
                cancel_token.checkpoint()
            self._winmm_gen += 1
            p_gen = self._winmm_gen
            self._active_seq_id = seq_id
            self._rec_mode = "pulse"
            if isinstance(self._ff_rec, FfmpegWavRecorder):
                self._ff_rec.reset_abort()
        src = "RDPSink.monitor" if (eff_loopback and self.pulse_source == "RDPSource") else self.pulse_source
        self._start_pulse_recorder(
            src,
            p_gen,
            runtime_dir,
            seq_id=seq_id,
            cancel_token=cancel_token,
            loopback=eff_loopback,
        )

    def _reap_unowned_writer(self, writer: Any) -> None:
        if writer is None:
            return
        with self._winmm_state_lock:
            if self._closed or self._rec_writer is writer:
                return
        self._poison_and_reap_writer(writer)

    def stop_recording(
        self,
        *,
        drain: bool = True,
        _discard: bool = False,
        _expected_gen: int | None = None,
    ) -> tuple[bytes, str]:
        with self._winmm_state_lock:
            if _expected_gen is not None and self._winmm_gen != _expected_gen:
                return b"", ("winmm" if self._use_winmm else "pulse")
            stop_gen = self._winmm_gen
            self._winmm_gen += 1
            next_gen = self._winmm_gen
            prev_seq_id = self._active_seq_id
            self._active_seq_id = None
            was_starting = self._winmm_starting
            was_dispatched = self._winmm_rpc_dispatched
            rec_writer, self._rec_writer = self._rec_writer, None
            self._winmm_starting = False
            self._winmm_rpc_dispatched = False
            self._pending_winmm_lost_reason = ""
            self._pending_winmm_recovered_gaps.clear()
            self._pending_winmm_silence_state = ""
            mode, self._rec_mode = self._rec_mode, ""
        self._stop_level_streamer()
        drain_sec = self.cfg.audio.effective_tail_drain_sec(macos=False) if (drain and mode) else 0.0
        if mode == "winmm" or was_dispatched:
            if self._closed:
                return b"", "winmm"
            if drain_sec > 0.0:
                if self._close_evt.wait(drain_sec):
                    return b"", "winmm"
            stop_req: dict[str, Any] = {"cmd": "rec_stop", "rec_gen": stop_gen}
            if _discard:
                stop_req["discard"] = True
            should_release = False
            try:
                # Single generous wait on the serial JSONL pipe: avoids queuing a duplicate 25MB
                # rec_stop that would block the immediately following rec_start.
                res = (
                    self._shim_rpc(
                        stop_req,
                        timeout_sec=self._rec_stop_timeout_sec,
                        allow_retry=False,
                        target_writer=rec_writer,
                    )
                    or {}
                )
                b64 = str(res.get("wav_b64") or "")
                wav = base64.b64decode(b64) if b64 else b""
                if not _discard and stop_gen > 0 and (wav or res.get("rec_gen") == stop_gen or res.get("rec_error")):
                    should_release = True
                rec_err = str(res.get("rec_error") or "").strip()
                self.last_audio_error = rec_err if rec_err else ("" if wav else "wasapi_empty_audio")
                return wav, "winmm"
            except _ShimWriteTimeout as wto:
                # Zero bytes entered stdin -> healthy Windows shim never received rec_stop and is
                # still recording stop_gen. Restore session state so a subsequent cancel_recording()
                # or retry stop_recording() still targets the same writer and rec_gen.
                if wto.write_status == "not_sent":
                    with self._winmm_state_lock:
                        if not self._closed and self._winmm_gen == next_gen:
                            self._winmm_gen = stop_gen
                            self._rec_mode = mode
                            self._rec_writer = rec_writer
                            self._winmm_starting = was_starting
                            self._winmm_rpc_dispatched = was_dispatched
                            self._active_seq_id = prev_seq_id
                raise
            finally:
                # Only release the Windows single-slot StoppedRecSlot after receiving and decoding
                # an explicit rec_stop reply. On RPC/pipe timeout or error, never send rec_release
                # blindly (Windows may still be finalizing the WAV, and the single slot is bounded
                # and automatically cleared by the next rec_start / cancel_recording).
                if should_release:
                    self._enqueue_shim_async(
                        {"cmd": "rec_release", "rec_gen": stop_gen},
                        deadline_sec=0.25,
                        writer=rec_writer,
                    )
        wav = self._ff_rec.stop(drain_sec=drain_sec)
        self.last_audio_error = "" if wav else self._ff_rec.diagnostic_summary()
        return wav, "pulse"

    def cancel_recording(self) -> None:
        self._stop_level_streamer()
        with self._winmm_state_lock:
            is_winmm = self._rec_mode == "winmm" or self._winmm_rpc_dispatched
            orig_gen = self._winmm_gen if (is_winmm or self._winmm_starting) else 0
            orig_writer = self._rec_writer if is_winmm else None
            expected_gen = (
                self._winmm_gen
                if (is_winmm or self._winmm_starting or self._rec_mode == "pulse")
                else None
            )
        try:
            self.stop_recording(drain=False, _discard=True, _expected_gen=expected_gen)
        except _ShimWriteTimeout as wto:
            if wto.write_status != "not_sent":
                return
            reap_writer: Any = None
            with self._winmm_state_lock:
                if self._closed:
                    return
                if (
                    orig_gen > 0
                    and self._winmm_gen == orig_gen
                    and (orig_writer is None or self._rec_writer is orig_writer)
                ):
                    reap_writer = self._rec_writer if orig_writer is None else orig_writer
                    self._winmm_gen += 1
                    self._active_seq_id = None
                    self._rec_writer = None
                    self._winmm_starting = False
                    self._winmm_rpc_dispatched = False
                    self._pending_winmm_lost_reason = ""
                    self._pending_winmm_recovered_gaps.clear()
                    self._pending_winmm_silence_state = ""
                    self._rec_mode = ""
                elif orig_writer is not None and self._rec_writer is not orig_writer:
                    reap_writer = orig_writer
            if reap_writer is not None:
                self._reap_unowned_writer(reap_writer)
        except Exception:
            pass

    def switch_to_fallback_audio(self) -> bool:
        if self.cfg.audio.wsl_source != "auto":
            return False
        if not self._use_winmm:
            self._use_winmm = True
            return True
        if not self._primary_winmm:
            self._use_winmm = False
        return False

    def _idle_paste_hold_timeout_sec(self) -> float:
        return idle_paste_hold_timeout_sec(self.cfg)

    def _effective_paste_hold_timeout_sec(self) -> float:
        return effective_paste_hold_timeout_sec(self.cfg, self._paste_hold_timeout_sec)

    def _query_paste_foreground_window(self, *, deadline: float | None = None) -> ForegroundWindow:
        if getattr(self.get_foreground_window, "__func__", None) is WslPlatform.get_foreground_window:
            return self.get_foreground_window(deadline=deadline)
        try:
            return self.get_foreground_window(deadline=deadline)
        except TypeError:
            return self.get_foreground_window()

    def _dispatch_paste_rpc(
        self,
        req: dict[str, Any],
        timeout_sec: float = 5.0,
        *,
        deadline: float | None = None,
        raise_not_sent: bool = False,
    ) -> dict[str, Any]:
        if getattr(self._shim_rpc, "__func__", None) is JsonlShimMixin._shim_rpc:
            return (
                self._shim_rpc(
                    req,
                    timeout_sec=timeout_sec,
                    allow_retry=False,
                    deadline=deadline,
                    raise_not_sent=raise_not_sent,
                )
                or {}
            )
        return self._shim_rpc(req, timeout_sec=timeout_sec, allow_retry=False) or {}

    def _call_dispatch_paste_rpc(
        self,
        req: dict[str, Any],
        timeout_sec: float = 5.0,
        *,
        deadline: float | None = None,
        raise_not_sent: bool = False,
    ) -> dict[str, Any]:
        if getattr(self._dispatch_paste_rpc, "__func__", None) is WslPlatform._dispatch_paste_rpc:
            return self._dispatch_paste_rpc(
                req, timeout_sec=timeout_sec, deadline=deadline, raise_not_sent=raise_not_sent
            )
        if deadline is not None or raise_not_sent:
            try:
                return self._dispatch_paste_rpc(
                    req, timeout_sec=timeout_sec, deadline=deadline, raise_not_sent=raise_not_sent
                )
            except TypeError:
                if deadline is not None:
                    try:
                        return self._dispatch_paste_rpc(req, timeout_sec=timeout_sec, deadline=deadline)
                    except TypeError:
                        pass
        return self._dispatch_paste_rpc(req, timeout_sec=timeout_sec)

    def deliver_text(
        self,
        text: str,
        seq_id: int,
        target_hwnd: int = 0,
        *,
        origin_window: ForegroundWindow | None = None,
        fallback_clipboard_text: str | None = None,
        suppress_beep: bool | Callable[[], bool] = False,
        is_cancelled: Callable[[], bool] | None = None,
        before_clipboard_write: Callable[[], None] | None = None,
        before_commit: Callable[[], bool] | None = None,
        same_window_verifier: Callable[[ForegroundWindow], bool] | None = None,
    ) -> PasteOutcome:
        eff_hwnd = target_hwnd or (origin_window.hwnd if origin_window is not None else 0)
        origin_proc = normalize_app_token(origin_window.process) if origin_window is not None else ""
        known_origin = (eff_hwnd > 0) or bool(origin_proc)
        expect_terminal = not known_origin
        paste_chord = resolve_windows_paste_chord(origin_proc) if origin_proc else "ctrl_v"
        cancelled_fn = lambda: bool(is_cancelled is not None and is_cancelled())
        _confirm_commit = make_once_commit_guard(cancelled_fn, before_commit)

        def _fallback_clipboard_via_shim(
            reason: str = "focus_changed",
            *,
            rpc_deadline: float | None = None,
        ) -> PasteOutcome:
            if not _confirm_commit():
                return PasteOutcome(False, False, "cancelled", "")
            fb_req: dict[str, Any] = {
                "cmd": "paste",
                "seq_id": seq_id,
                "text": text,
                "target_hwnd": eff_hwnd,
                "expect_terminal": expect_terminal,
                "expect_process": origin_proc,
                "paste_chord": paste_chord,
                "force_clipboard_only": True,
                "deadline_ms": 3800,
            }
            if fallback_clipboard_text is not None:
                fb_req["fallback_text"] = fallback_clipboard_text
            if bool(suppress_beep() if callable(suppress_beep) else suppress_beep):
                fb_req["suppress_beep"] = True
            try:
                res_fb = self._call_dispatch_paste_rpc(fb_req, timeout_sec=5.0, deadline=rpc_deadline)
            except Exception:
                return PasteOutcome(False, False, "shim_paste_unconfirmed", origin_proc, used_clipboard_paste=False)
            if not isinstance(res_fb, dict) or res_fb.get("ok") is False or "error" in res_fb or "clipboard" not in res_fb:
                return PasteOutcome(False, False, "shim_paste_unconfirmed", origin_proc, used_clipboard_paste=False)
            clip_ok = bool(res_fb.get("clipboard"))
            fg_proc_fb = str(res_fb.get("fg_process") or "")
            return PasteOutcome(
                False,
                clip_ok,
                reason if clip_ok else str(res_fb.get("reason") or "clipboard_failed"),
                fg_proc_fb,
                used_clipboard_paste=False,
            )

        if cancelled_fn():
            return PasteOutcome(False, False, "cancelled", "")
        if before_clipboard_write is not None:
            before_clipboard_write()
        if cancelled_fn():
            return PasteOutcome(False, False, "cancelled", "")
        if origin_window is not None and origin_window.origin_drifted:
            return _fallback_clipboard_via_shim()
        orig_session_tok = ""
        if (
            origin_window is not None
            and is_windows_terminal_process(origin_proc)
            and (orig_hint := parse_window_title_hint(origin_window.title)) is not None
        ):
            orig_session_tok = orig_hint.session_token

        hold_timeout_sec = self._effective_paste_hold_timeout_sec()
        ptt_dynamic_idle = (
            self._paste_hold_timeout_sec is None
            and self.cfg.hotkey.trigger_mode == "ptt"
        )
        idle_timeout = self._idle_paste_hold_timeout_sec() if ptt_dynamic_idle else 0.0
        hold_tracker = PasteHoldDeadlineTracker(
            start_ts=time.monotonic(),
            hold_timeout_sec=hold_timeout_sec,
            ptt_dynamic_idle=ptt_dynamic_idle,
            idle_timeout_sec=idle_timeout,
        )
        waited_for_key = False
        if not self._closed and self._shim is not None and self._shim.poll() is None:
            while True:
                if cancelled_fn():
                    return PasteOutcome(False, False, "cancelled", "")
                if self._closed or self._shim is None or self._shim.poll() is not None:
                    break
                poll_started = time.monotonic()
                eff_hold_dl = hold_tracker.effective_deadline(poll_started, is_recording=self.is_recording)
                rem_before = eff_hold_dl - poll_started
                if waited_for_key and rem_before <= 0.0:
                    return _fallback_clipboard_via_shim("hotkey_held")
                single_zero_probe = (not waited_for_key) and (hold_timeout_sec <= 0.0)
                ks_timeout = 0.8 if single_zero_probe else min(0.8, max(0.05, rem_before))
                try:
                    ks = self._call_dispatch_paste_rpc(
                        {"cmd": "key_state"},
                        timeout_sec=ks_timeout,
                        deadline=None if single_zero_probe else eff_hold_dl,
                    )
                except Exception:
                    ks_fb = _fallback_clipboard_via_shim(
                        "key_state_unavailable",
                        rpc_deadline=deadline_after(WSL_DELIVER_WORK_BUDGET_SEC, clock=time.monotonic),
                    )
                    if ks_fb.clipboard:
                        return ks_fb
                    return PasteOutcome(
                        False,
                        False,
                        "key_state_unavailable" if ks_fb.reason == "shim_paste_unconfirmed" else ks_fb.reason,
                        origin_proc,
                        used_clipboard_paste=False,
                    )
                if cancelled_fn():
                    return PasteOutcome(False, False, "cancelled", "")
                if not isinstance(ks, dict) or ks.get("ok") is False or "error" in ks:
                    ks_fb = _fallback_clipboard_via_shim(
                        "key_state_unavailable",
                        rpc_deadline=deadline_after(WSL_DELIVER_WORK_BUDGET_SEC, clock=time.monotonic),
                    )
                    if ks_fb.clipboard:
                        return ks_fb
                    return PasteOutcome(
                        False,
                        False,
                        "key_state_unavailable" if ks_fb.reason == "shim_paste_unconfirmed" else ks_fb.reason,
                        origin_proc,
                        used_clipboard_paste=False,
                    )
                hold_tracker.clear_key_state_unavailable()
                if not ks.get("hotkey_held"):
                    now_flush = time.monotonic()
                    rem_flush = hold_tracker.remaining(now_flush, is_recording=self.is_recording)
                    if (waited_for_key or hold_timeout_sec > 0.0) and rem_flush <= 0.0:
                        return _fallback_clipboard_via_shim("hotkey_held")
                    flush_wait = min(0.05, max(0.005, rem_flush)) if rem_flush > 0.0 else 0.005
                    flushed = self._flush_shim_events(timeout_sec=flush_wait)
                    if cancelled_fn():
                        return PasteOutcome(False, False, "cancelled", "")
                    if not flushed:
                        waited_for_key = True
                        now_after_flush = time.monotonic()
                        rem = hold_tracker.remaining(now_after_flush, is_recording=self.is_recording)
                        if rem <= 0.0:
                            return _fallback_clipboard_via_shim("hotkey_held")
                        if (now_after_flush - now_flush) < 0.005:
                            sleep_cooperative(min(0.05, rem), sleep_fn=time.sleep, is_cancelled=cancelled_fn)
                        continue
                    if (
                        (waited_for_key or hold_timeout_sec > 0.0)
                        and hold_tracker.remaining(time.monotonic(), is_recording=self.is_recording) <= 0.0
                    ):
                        return _fallback_clipboard_via_shim("hotkey_held")
                    break
                rem_ks = hold_tracker.remaining(time.monotonic(), is_recording=self.is_recording)
                if rem_ks <= 0.0:
                    return _fallback_clipboard_via_shim("hotkey_held")
                waited_for_key = True
                sleep_cooperative(min(0.05, rem_ks), sleep_fn=time.sleep, is_cancelled=cancelled_fn)

        if cancelled_fn():
            return PasteOutcome(False, False, "cancelled", "")
        # Post-release delivery work gets its own independent safety net, separate from key-release wait.
        work_deadline = deadline_after(WSL_DELIVER_WORK_BUDGET_SEC, clock=time.monotonic)
        if same_window_verifier is not None:
            try:
                fg_dl = min(
                    work_deadline,
                    deadline_after(WSL_DELIVER_FG_RECHECK_BUDGET_SEC, clock=time.monotonic),
                )
                cur_fg = self._query_paste_foreground_window(deadline=fg_dl)
                verified = (
                    (not cur_fg.origin_drifted)
                    and time.monotonic() < fg_dl
                    and invoke_same_window_verifier(same_window_verifier, cur_fg, deadline=fg_dl)
                    and time.monotonic() < fg_dl
                )
                if verified:
                    # Single lightweight post-verifier foreground check: catches in-window
                    # conversation switches (e.g. A -> B with unchanged hwnd) during slow DB check.
                    post_fg = self._query_paste_foreground_window(deadline=fg_dl)
                    verified = (
                        time.monotonic() < fg_dl
                        and foreground_identity_matches(cur_fg, post_fg)
                    )
            except Exception:
                verified = False
            if not verified:
                return _fallback_clipboard_via_shim(rpc_deadline=work_deadline)
        if not _confirm_commit():
            return PasteOutcome(False, False, "cancelled", "")
        req: dict[str, Any] = {
            "cmd": "paste",
            "seq_id": seq_id,
            "text": text,
            "target_hwnd": eff_hwnd,
            "expect_terminal": expect_terminal,
            "expect_process": origin_proc,
            "paste_chord": paste_chord,
            "deadline_ms": 3800,
        }
        if orig_session_tok:
            req["expect_session_token"] = orig_session_tok
        if fallback_clipboard_text is not None and fallback_clipboard_text != text:
            req["fallback_text"] = fallback_clipboard_text
        if bool(suppress_beep() if callable(suppress_beep) else suppress_beep):
            req["suppress_beep"] = True
        try:
            res = self._call_dispatch_paste_rpc(
                req, timeout_sec=5.0, deadline=work_deadline, raise_not_sent=True
            )
        except (_ShimWriteTimeout, BrokenPipeError) as exc:
            if isinstance(exc, BrokenPipeError) or exc.write_status == "not_sent":
                # Confirmed zero bytes sent for paste RPC: safe to try one bounded clipboard-only fallback.
                ns_fb = _fallback_clipboard_via_shim("paste_not_sent", rpc_deadline=work_deadline)
                if ns_fb.clipboard:
                    return ns_fb
                return PasteOutcome(
                    False,
                    False,
                    "paste_not_sent" if ns_fb.reason == "shim_paste_unconfirmed" else ns_fb.reason,
                    origin_proc,
                    used_clipboard_paste=False,
                )
            return PasteOutcome(False, False, "shim_paste_unconfirmed", origin_proc, used_clipboard_paste=False)
        except Exception:
            # RPC timed out or reply lost: NEVER send a second blind clipboard-overwrite RPC;
            # return unconfirmed so daemon stashes WAV in failed/ for retry.
            return PasteOutcome(False, False, "shim_paste_unconfirmed", origin_proc, used_clipboard_paste=False)
        if not isinstance(res, dict) or res.get("ok") is False or "error" in res or "clipboard" not in res:
            return PasteOutcome(False, False, "shim_paste_unconfirmed", origin_proc, used_clipboard_paste=False)
        pasted = bool(res.get("pasted"))
        clip_ok = bool(res.get("clipboard"))
        reason = str(res.get("reason") or ("ok" if pasted else ("clipboard_only" if clip_ok else "clipboard_failed")))
        fg_proc = str(res.get("fg_process") or "")
        return PasteOutcome(
            pasted,
            clip_ok,
            reason,
            fg_proc,
            used_clipboard_paste=bool(pasted and clip_ok),
        )
